"""Small reusable authenticated Home Assistant WebSocket command transport.

This module owns the official ``auth_required``/``auth``/``auth_ok`` handshake,
request-id correlation, deadline/timeout enforcement, and a per-frame byte
bound. It never falls back to frontend cookies or REST trace endpoints and
never caches credentials. Every failure is classified into a typed exception
so callers can map transport outcomes onto their own error contracts.

Transport security has one owner shared with the REST client: a cleartext
destination is refused unless every resolved address is private, and the
connection is then pinned to a validated address while the configured
hostname keeps driving the ``Host`` header and TLS identity. The transport
never uses a configured proxy and never follows redirects, because Home
Assistant receives the token in an ``auth`` frame after the handshake rather
than in a header a redirect could strip. Name resolution and the TCP connect
are each bounded by the connect budget, so a stalled resolver never holds the
worker thread running the session.
"""

from __future__ import annotations

import json
import logging
import socket
import time
from dataclasses import dataclass
from typing import Any
from urllib.parse import urlparse

from websockets.exceptions import ConnectionClosed

from tools.utils import (
    HostnameResolutionTimeout,
    _private_target,
    resolve_addresses,
)

_LOGGER = logging.getLogger(__name__)


# websockets resolves ``logger=None`` to its default client logger, which can
# dump the authentication frame at DEBUG. Every connection owned by this
# transport uses a logger that drops DEBUG and lower records while preserving
# INFO and ERROR.
class _FrameDumpSuppressingLogger(logging.Logger):
    """Drop DEBUG frame records regardless of the application's log level.

    The authentication frame carries the access token. Relying on a logger
    level would let any later ``setLevel(DEBUG)`` re-enable those dumps, so the
    suppression lives in ``handle`` and cannot be undone by configuration.
    """

    def handle(self, record: logging.LogRecord) -> None:
        if record.levelno <= logging.DEBUG:
            return
        super().handle(record)


# Construct through the manager so the logger keeps its real hierarchy (and
# therefore propagates INFO/ERROR), then swap in the suppressing class.
_FRAME_SILENT_LOGGER = logging.getLogger("ha_mcp.ws_transport.frames")
_FRAME_SILENT_LOGGER.__class__ = _FrameDumpSuppressingLogger
_FRAME_SILENT_LOGGER.setLevel(logging.DEBUG)  # level never gates frames; handle() does

WS_PATH = "/api/websocket"
DEFAULT_CONNECT_TIMEOUT_S = 10.0
DEFAULT_COMMAND_TIMEOUT_S = 10.0
DEFAULT_SESSION_DEADLINE_S = 30.0
DEFAULT_MAX_FRAME_BYTES = 8 * 1024 * 1024
CLOSE_TIMEOUT_S = 3.0
_MAX_UNMATCHED_FRAMES = 32
# Addresses tried per connection. Each attempt gets the full connect budget, so
# the total connect wait is bounded by this many budgets.
_MAX_CONNECT_ATTEMPTS = 3
# RFC 6455 close code the client uses when a frame exceeds ``max_size``.
_MESSAGE_TOO_BIG_CLOSE_CODE = 1009
_REFUSED_MESSAGE = (
    "refusing to send the access token over a cleartext WebSocket to a "
    "non-local destination; use HTTPS or a local address"
)


class WebSocketTransportError(Exception):
    """Base class for classified WebSocket transport failures."""

    code = "TRANSPORT_ERROR"


class WebSocketAuthError(WebSocketTransportError):
    """Home Assistant rejected the long-lived access token."""

    code = "AUTH_FAILED"


class WebSocketInsecureTransportError(WebSocketTransportError):
    """The token would have crossed a cleartext connection to a non-local destination."""

    code = "INSECURE_TRANSPORT"


class WebSocketProtocolError(WebSocketTransportError):
    """Frames deviated from the Home Assistant WebSocket protocol contract."""

    code = "PROTOCOL_ERROR"


class WebSocketDeadlineError(WebSocketTransportError):
    """The handshake or a command exceeded its wait budget."""

    code = "DEADLINE_EXCEEDED"


class WebSocketOversizedError(WebSocketTransportError):
    """A frame exceeded the configured byte bound."""

    code = "RESPONSE_TOO_LARGE"


class WebSocketRemoteError(WebSocketTransportError):
    """Home Assistant answered a command with success=false."""

    code = "REMOTE_ERROR"

    def __init__(self, remote_code: str, message: str) -> None:
        super().__init__(f"{remote_code}: {message}")
        self.remote_code = remote_code
        self.message = message


def websocket_url(ha_url: str) -> str:
    """Derive the Home Assistant WebSocket endpoint from the configured base URL.

    Args:
        ha_url: Configured Home Assistant base URL (http or https).

    Returns:
        The ``/api/websocket`` endpoint using the ws or wss scheme.

    Raises:
        ValueError: When the base URL does not use http or https.
    """
    base = ha_url.rstrip("/")
    if base.startswith("https://"):
        return "wss://" + base[len("https://") :] + WS_PATH
    if base.startswith("http://"):
        return "ws://" + base[len("http://") :] + WS_PATH
    raise ValueError("HA_URL must use http or https")


def _assert_http_https(ha_url: str) -> None:
    """Reject non-HTTP(S) targets before any token leaves the process."""
    if urlparse(ha_url).scheme not in {"http", "https"}:
        raise ValueError("HA_URL must use http or https")


def _connect_tcp(info: tuple[Any, ...], timeout: float) -> socket.socket:
    """Connect one already-resolved stream address within the timeout.

    The connect timeout is cleared before the socket is returned. websockets
    only clears it for sockets it creates itself, and a leftover timeout on a
    caller-provided cleartext socket would turn a quiet period into a lost
    session.

    Args:
        info: One ``getaddrinfo`` entry.
        timeout: TCP connect budget in seconds.

    Returns:
        The connected socket with no timeout set.

    Raises:
        TimeoutError: The TCP connect exceeded its budget.
        OSError: The TCP connect failed.
    """
    family, socktype, proto, _canonical, address = info
    sock = socket.socket(family, socktype, proto)
    try:
        sock.settimeout(timeout)
        sock.connect(address)
    except BaseException:
        _close_quietly(sock)
        raise
    sock.settimeout(None)
    return sock


def _remaining_timeout(timeout: float, deadline_monotonic: float | None) -> float:
    """Return the smaller of a phase budget and the remaining absolute deadline."""
    if deadline_monotonic is None:
        return timeout
    return max(0.0, min(timeout, deadline_monotonic - time.monotonic()))


def _open_transport_socket(
    ha_url: str, timeout: float, *, deadline_monotonic: float | None = None
) -> socket.socket:
    """Open the TCP socket the WebSocket handshake will run on.

    Name resolution and the TCP connect each finish, or are abandoned, within
    ``timeout``. A stalled resolver is left on its own daemon thread and never
    holds the calling worker.

    Args:
        ha_url: Configured Home Assistant base URL.
        timeout: Budget in seconds for name resolution and for the TCP connect.
        deadline_monotonic: Optional absolute deadline shared by resolution,
            TCP connect, WebSocket upgrade, and the authenticated session.

    Returns:
        A connected socket. For ``http`` it is pinned to a validated private
        address of the configured hostname; for ``https`` it is the ordinary
        resolution of that hostname.

    Raises:
        WebSocketInsecureTransportError: A cleartext destination did not
            resolve, or did not resolve exclusively to private addresses.
        WebSocketDeadlineError: Name resolution or the TCP connect exceeded the
            budget.
        WebSocketTransportError: The name could not be resolved, or the TCP
            connect failed.

    At most ``_MAX_CONNECT_ATTEMPTS`` resolved addresses are tried. A connect
    timeout on one address does not hide a working address behind it, which
    matters for dual-stack hosts whose first record is unreachable.
    """
    parsed = urlparse(ha_url)
    secure = parsed.scheme == "https"
    host, port = parsed.hostname or "", parsed.port or (443 if secure else 80)
    try:
        # socket.getaddrinfo does not apply IDNA itself; keep non-ASCII hosts resolvable.
        ascii_host = host.encode("idna").decode("ascii") if not host.isascii() else host
        resolution_timeout = _remaining_timeout(timeout, deadline_monotonic)
        if resolution_timeout <= 0:
            raise WebSocketDeadlineError("the absolute connect deadline was exhausted")
        infos = resolve_addresses(ascii_host, port, resolution_timeout)
    except HostnameResolutionTimeout as exc:
        raise WebSocketDeadlineError(f"hostname resolution exceeded its budget: {exc}") from exc
    except (OSError, UnicodeError) as exc:
        if not secure:
            raise WebSocketInsecureTransportError(_REFUSED_MESSAGE) from exc
        raise WebSocketTransportError(f"connect failed: {type(exc).__name__}") from exc

    if secure:
        candidates = infos
    else:
        target = _private_target(infos)
        if target is None:
            raise WebSocketInsecureTransportError(_REFUSED_MESSAGE)
        candidates = [target]

    failure: Exception | None = None
    timed_out: TimeoutError | None = None
    for info in candidates[:_MAX_CONNECT_ATTEMPTS]:
        connect_timeout = _remaining_timeout(timeout, deadline_monotonic)
        if connect_timeout <= 0:
            raise WebSocketDeadlineError("the absolute connect deadline was exhausted")
        try:
            return _connect_tcp(info, connect_timeout)
        except TimeoutError as exc:
            timed_out = exc
        except (OSError, UnicodeError) as exc:
            failure = exc
    if timed_out is not None:
        raise WebSocketDeadlineError(f"connect exceeded its budget: {timed_out}") from timed_out
    kind = type(failure).__name__ if failure is not None else "no address"
    raise WebSocketTransportError(f"connect failed: {kind}") from failure


def _close_quietly(closable: Any) -> None:
    """Close a connection or socket without masking the failure being handled."""
    try:
        closable.close()
    except Exception as exc:
        _LOGGER.debug("WebSocket close failed: %s", type(exc).__name__)


def _closed_because_frame_too_large(exc: Exception) -> bool:
    """Report whether the connection was closed over a frame above ``max_size``.

    The close frame can sit on either side: the peer rejects a frame it
    received, or the client itself fails the connection and discards incoming
    frames.

    Args:
        exc: The exception raised by the underlying ``recv``.

    Returns:
        True when either close frame carries the ``message too big`` code.
    """
    for side in ("rcvd", "sent"):
        code = getattr(getattr(exc, side, None), "code", None)
        if isinstance(code, int) and code == _MESSAGE_TOO_BIG_CLOSE_CODE:
            return True
    return False


@dataclass(frozen=True)
class TransportLimits:
    """Bounded wait and size budgets for one WebSocket session."""

    connect_timeout_s: float = DEFAULT_CONNECT_TIMEOUT_S
    command_timeout_s: float = DEFAULT_COMMAND_TIMEOUT_S
    session_deadline_s: float = DEFAULT_SESSION_DEADLINE_S
    max_frame_bytes: int = DEFAULT_MAX_FRAME_BYTES


class HaWebSocketSession:
    """One authenticated Home Assistant WebSocket session.

    The session performs the official token handshake on construction,
    correlates every request with a monotonically increasing id, bounds each
    command by both the per-command timeout and the remaining session
    deadline, and rejects frames larger than the configured byte bound.
    """

    def __init__(
        self,
        connection: Any,
        *,
        access_token: str,
        limits: TransportLimits | None = None,
        deadline_monotonic: float | None = None,
    ) -> None:
        """Wrap an already-open WebSocket connection and authenticate it.

        Args:
            connection: Object providing ``send(str)``, ``recv(timeout)`` and
                ``close()`` with the ``websockets.sync.client`` semantics.
            access_token: Long-lived access token for the ``auth`` frame.
            limits: Wait and size budgets.
            deadline_monotonic: Optional original absolute invocation deadline.

        Raises:
            WebSocketAuthError: The token was rejected.
            WebSocketProtocolError: The handshake deviated from the protocol.
            WebSocketDeadlineError: The handshake exceeded its wait budget.
            WebSocketTransportError: Any other handshake failure.
        """
        self._connection = connection
        self._access_token = access_token
        self._limits = limits if limits is not None else TransportLimits()
        self._deadline = time.monotonic() + self._limits.session_deadline_s
        if deadline_monotonic is not None:
            self._deadline = min(self._deadline, deadline_monotonic)
        self._closed = False
        self._next_id = 1
        self._authenticate()

    @classmethod
    def connect(
        cls,
        ha_url: str,
        ha_token: str,
        *,
        limits: TransportLimits | None = None,
        deadline_monotonic: float | None = None,
    ) -> HaWebSocketSession:
        """Open and authenticate a real WebSocket session.

        The TCP socket is opened here and handed to the client so that a
        cleartext connection is pinned to a validated private address, the
        configured hostname keeps driving ``Host`` and TLS identity, no proxy
        is used, and no redirect can carry the ``auth`` frame to another host.

        Args:
            ha_url: Configured Home Assistant base URL.
            ha_token: Long-lived access token used for the ``auth`` frame.
            limits: Wait and size budgets.
            deadline_monotonic: Optional absolute invocation deadline shared by
                connection setup and all subsequent commands.

        Returns:
            An authenticated session ready for bounded commands.

        Raises:
            WebSocketAuthError: The token was rejected.
            WebSocketInsecureTransportError: A cleartext destination is not a
                validated local address.
            WebSocketProtocolError: The handshake deviated from the protocol.
            WebSocketDeadlineError: The handshake exceeded its wait budget.
            WebSocketOversizedError: The server sent an oversized frame.
            WebSocketTransportError: Connection, redirect, or transport failure.
            ValueError: The base URL is not http or https.
        """
        _assert_http_https(ha_url)
        active_limits = limits if limits is not None else TransportLimits()
        if deadline_monotonic is not None and deadline_monotonic <= time.monotonic():
            raise WebSocketDeadlineError("the absolute invocation deadline was exhausted")
        sock = _open_transport_socket(
            ha_url,
            active_limits.connect_timeout_s,
            deadline_monotonic=deadline_monotonic,
        )
        from websockets.sync.client import connect as ws_connect

        upgrade_timeout = _remaining_timeout(active_limits.connect_timeout_s, deadline_monotonic)
        if upgrade_timeout <= 0:
            _close_quietly(sock)
            raise WebSocketDeadlineError("the absolute connect deadline was exhausted")
        try:
            connection = ws_connect(
                websocket_url(ha_url),
                sock=sock,
                open_timeout=upgrade_timeout,
                close_timeout=CLOSE_TIMEOUT_S,
                max_size=active_limits.max_frame_bytes,
                proxy=None,
                # The auth frame carries the access token; raw frame dumps at
                # DEBUG would expose it. Frame logging is disabled for every
                # connection owned by this transport.
                logger=_FRAME_SILENT_LOGGER,
            )
        except TimeoutError as exc:
            _close_quietly(sock)
            raise WebSocketDeadlineError(f"connect exceeded its budget: {exc}") from exc
        except Exception as exc:
            _close_quietly(sock)
            raise WebSocketTransportError(f"connect failed: {type(exc).__name__}") from exc
        if deadline_monotonic is not None and deadline_monotonic <= time.monotonic():
            _close_quietly(connection)
            raise WebSocketDeadlineError("the absolute invocation deadline was exhausted")
        try:
            return cls(
                connection,
                access_token=ha_token,
                limits=active_limits,
                deadline_monotonic=deadline_monotonic,
            )
        except BaseException:
            # The caller never sees this connection, so nothing else could close it.
            _close_quietly(connection)
            raise

    def _remaining_time(self) -> float:
        return self._deadline - time.monotonic()

    def _bounded_wait(self, deadline: float) -> float:
        """Return the largest legal receive wait, or fail when no budget remains.

        Args:
            deadline: Monotonic deadline of the command being executed.

        Returns:
            The smaller of the remaining command and remaining session budgets.

        Raises:
            WebSocketDeadlineError: Either budget is already exhausted.
        """
        remaining = min(deadline, self._deadline) - time.monotonic()
        if remaining <= 0:
            raise WebSocketDeadlineError("the wait budget was exhausted before the next frame")
        return min(self._limits.command_timeout_s, remaining)

    def _recv_json(self, wait: float) -> dict[str, Any]:
        try:
            raw = self._connection.recv(timeout=wait)
        except TimeoutError as exc:
            raise WebSocketDeadlineError(f"recv exceeded its budget: {exc}") from exc
        except Exception as exc:
            if isinstance(exc, WebSocketTransportError):
                raise
            if _closed_because_frame_too_large(exc):
                raise WebSocketOversizedError(
                    f"frame exceeds {self._limits.max_frame_bytes} bytes"
                ) from exc
            raise WebSocketTransportError(f"recv failed: {type(exc).__name__}") from exc
        if isinstance(raw, bytes):
            raw = raw.decode("utf-8", errors="replace")
        if len(raw) > self._limits.max_frame_bytes:
            raise WebSocketOversizedError(f"frame exceeds {self._limits.max_frame_bytes} bytes")
        try:
            payload = json.loads(raw)
        except (ValueError, TypeError) as exc:
            raise WebSocketProtocolError("frame is not valid JSON") from exc
        if not isinstance(payload, dict):
            raise WebSocketProtocolError("frame is not a JSON object")
        return payload

    @staticmethod
    def _map_send_error(exc: BaseException) -> None:
        """Map a send-side failure onto the transport's classified errors."""
        if isinstance(exc, TimeoutError):
            raise WebSocketDeadlineError("the frame send exceeded its wait budget") from exc
        if isinstance(exc, OSError):
            raise WebSocketTransportError("the connection closed while sending") from exc
        cause = getattr(exc, "__cause__", None)
        if isinstance(cause, TimeoutError):
            raise WebSocketDeadlineError("the frame send exceeded its wait budget") from exc
        raise WebSocketTransportError("the connection closed while sending") from exc

    def _send_json(self, payload: dict[str, Any], deadline: float) -> None:
        """Send one frame without letting a blocking socket outlive the deadline."""
        raw = json.dumps(payload)
        wait = self._bounded_wait(deadline)
        sock = getattr(self._connection, "socket", None)
        if sock is None or not hasattr(sock, "settimeout"):
            try:
                self._connection.send(raw)
            except (ConnectionClosed, TimeoutError) as exc:
                self._map_send_error(exc)
            if time.monotonic() > min(deadline, self._deadline):
                raise WebSocketDeadlineError("the response send arrived after its wait budget")
            return
        previous_timeout = sock.gettimeout()
        try:
            sock.settimeout(wait)
            self._connection.send(raw)
        except (ConnectionClosed, TimeoutError) as exc:
            self._map_send_error(exc)
        except OSError as exc:
            # The peer may have closed the socket before timeout setup.
            raise WebSocketTransportError("the connection closed while sending") from exc
        finally:
            try:
                sock.settimeout(previous_timeout)
            except OSError:
                _LOGGER.debug("WebSocket socket closed before send timeout restoration")
        if time.monotonic() > min(deadline, self._deadline):
            raise WebSocketDeadlineError("the frame send arrived after its wait budget")

    def _authenticate(self) -> None:
        handshake_deadline = time.monotonic() + self._limits.command_timeout_s
        first = self._recv_json(self._bounded_wait(handshake_deadline))
        if first.get("type") != "auth_required":
            raise WebSocketProtocolError("Home Assistant did not request authentication")
        self._send_json({"type": "auth", "access_token": self._access_token}, handshake_deadline)
        reply = self._recv_json(self._bounded_wait(handshake_deadline))
        reply_type = reply.get("type")
        if reply_type == "auth_ok":
            return
        if reply_type == "auth_invalid":
            raise WebSocketAuthError("Home Assistant rejected the access token")
        raise WebSocketProtocolError("unexpected authentication reply")

    def request(self, command: str, payload: dict[str, Any] | None = None) -> Any:
        """Send one command and return the successful result payload.

        An absolute per-command deadline bounds the whole exchange: it is
        checked before the request is sent, every receive wait is the smaller
        of the remaining command and session budgets, an unmatched frame never
        restarts the budget, and a result that lands after either deadline is
        discarded.

        Args:
            command: WebSocket command type (e.g. ``trace/list``).
            payload: Additional command fields.

        Returns:
            The ``result`` value of the matching response frame.

        Raises:
            WebSocketRemoteError: Home Assistant answered success=false.
            WebSocketProtocolError: The response stream deviated.
            WebSocketDeadlineError: No matching response within the budget.
            WebSocketOversizedError: A frame exceeded the byte bound.
        """
        if self._closed:
            raise WebSocketProtocolError("session is closed")
        command_deadline = time.monotonic() + self._limits.command_timeout_s
        self._bounded_wait(command_deadline)
        request_id = self._next_id
        self._next_id += 1
        frame: dict[str, Any] = {"id": request_id, "type": command}
        if payload:
            frame.update(payload)
        self._send_json(frame, command_deadline)
        unmatched = 0
        while True:
            response = self._recv_json(self._bounded_wait(command_deadline))
            # A frame handed over inside its wait is on time; one that lands after the
            # deadline must not be mistaken for an answer inside the budget.
            if time.monotonic() > min(command_deadline, self._deadline):
                raise WebSocketDeadlineError("the response arrived after its wait budget")
            if response.get("id") != request_id:
                unmatched += 1
                if unmatched > _MAX_UNMATCHED_FRAMES:
                    raise WebSocketProtocolError(
                        "could not correlate the request with a response frame"
                    )
                continue
            if response.get("type") != "result":
                raise WebSocketProtocolError("response frame is not a result")
            if response.get("success") is True:
                return response.get("result")
            error = response.get("error")
            if not isinstance(error, dict):
                error = {"code": "unknown_error", "message": "command failed"}
            raise WebSocketRemoteError(
                str(error.get("code", "unknown_error")),
                str(error.get("message", "command failed")),
            )

    def close(self) -> None:
        """Close the underlying connection; safe to call more than once."""
        if self._closed:
            return
        self._closed = True
        _close_quietly(self._connection)
