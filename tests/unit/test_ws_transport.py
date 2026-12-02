"""Tests for the bounded authenticated Home Assistant WebSocket transport."""

import json
import logging
import socket
import time
from collections.abc import Iterator
from contextlib import contextmanager
from typing import Any
from unittest.mock import MagicMock, patch

import pytest
from websockets.exceptions import ConnectionClosedError, ConnectionClosedOK
from websockets.frames import Close, CloseCode

from tools.ws_transport import (
    HaWebSocketSession,
    TransportLimits,
    WebSocketAuthError,
    WebSocketDeadlineError,
    WebSocketOversizedError,
    WebSocketProtocolError,
    WebSocketRemoteError,
    WebSocketTransportError,
    websocket_url,
)

AUTH_OK_SESSION = [
    json.dumps({"type": "auth_required", "ha_version": "2026.9.1"}),
    json.dumps({"type": "auth_ok", "ha_version": "2026.9.1"}),
]


class FakeConnection:
    """Deterministic in-memory WebSocket connection matching the sync client surface."""

    def __init__(self, frames: list[str], recv_error: Exception | None = None):
        self.sent: list[dict[str, Any]] = []
        self._frames = list(frames)
        self._recv_error = recv_error
        self.closed = False

    def send(self, raw: str) -> None:
        self.sent.append(json.loads(raw))

    def recv(self, timeout: float | None = None) -> str:
        assert timeout is not None
        if self._frames:
            return self._frames.pop(0)
        raise self._recv_error if self._recv_error is not None else TimeoutError("timed out")

    def close(self) -> None:
        self.closed = True


def _session(connection: FakeConnection) -> HaWebSocketSession:
    return HaWebSocketSession(connection, access_token="token-value")


class TestWebsocketUrl:
    def test_http_maps_to_ws(self) -> None:
        assert websocket_url("http://ha.local:8123") == "ws://ha.local:8123/api/websocket"

    def test_https_maps_to_wss(self) -> None:
        assert websocket_url("https://ha.local") == "wss://ha.local/api/websocket"

    def test_trailing_slash_is_removed(self) -> None:
        assert websocket_url("http://ha.local:8123/") == "ws://ha.local:8123/api/websocket"

    def test_unsupported_scheme_is_refused(self) -> None:
        with pytest.raises(ValueError, match="http or https"):
            websocket_url("ftp://ha.local")


class TestHandshake:
    def test_auth_handshake_completes_and_sends_token(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        _session(connection).close()
        assert connection.sent == [{"type": "auth", "access_token": "token-value"}]

    def test_missing_first_frame_is_protocol_error(self) -> None:
        connection = FakeConnection([json.dumps({"type": "result"})])
        with pytest.raises(WebSocketProtocolError, match="authentication"):
            _session(connection)

    def test_auth_invalid_is_auth_error(self) -> None:
        connection = FakeConnection(
            [
                json.dumps({"type": "auth_required", "ha_version": "2026.9.1"}),
                json.dumps({"type": "auth_invalid", "message": "Invalid access token"}),
            ]
        )
        with pytest.raises(WebSocketAuthError):
            _session(connection)

    def test_unexpected_auth_reply_is_protocol_error(self) -> None:
        connection = FakeConnection(
            [
                json.dumps({"type": "auth_required"}),
                json.dumps({"type": "pong"}),
            ]
        )
        with pytest.raises(WebSocketProtocolError):
            _session(connection)

    def test_handshake_timeout_is_deadline_error(self) -> None:
        connection = FakeConnection([], recv_error=TimeoutError("handshake"))
        with pytest.raises(WebSocketDeadlineError):
            _session(connection)

    def test_handshake_transport_failure_is_transport_error(self) -> None:
        connection = FakeConnection([], recv_error=ConnectionError("reset"))
        with pytest.raises(WebSocketTransportError) as caught:
            _session(connection)
        assert not isinstance(caught.value, WebSocketDeadlineError)


class TestRequestCorrelation:
    def test_result_for_matching_id_is_returned(self) -> None:
        connection = FakeConnection(
            [
                *AUTH_OK_SESSION,
                json.dumps({"id": 1, "type": "result", "success": True, "result": [1, 2]}),
            ]
        )
        session = _session(connection)
        assert session.request("trace/list", {"domain": "automation"}) == [1, 2]
        assert connection.sent[-1] == {
            "id": 1,
            "type": "trace/list",
            "domain": "automation",
        }

    def test_request_ids_correlate_monotonically(self) -> None:
        connection = FakeConnection(
            [
                *AUTH_OK_SESSION,
                json.dumps({"id": 1, "type": "result", "success": True, "result": "a"}),
                json.dumps({"id": 2, "type": "result", "success": True, "result": "b"}),
            ]
        )
        session = _session(connection)
        session.request("config/get")
        session.request("trace/list")
        assert [frame["id"] for frame in connection.sent[1:]] == [1, 2]

    def test_unmatched_frames_are_skipped_up_to_a_bound(self) -> None:
        stray = {"type": "event", "event": "noise"}
        connection = FakeConnection(
            [
                *AUTH_OK_SESSION,
                *[json.dumps(stray)] * 32,
                json.dumps({"id": 1, "type": "result", "success": True, "result": "ok"}),
            ]
        )
        session = _session(connection)
        assert session.request("trace/list") == "ok"

    def test_excessive_unmatched_frames_are_protocol_errors(self) -> None:
        stray = {"type": "event", "event": "noise"}
        connection = FakeConnection(
            [
                *AUTH_OK_SESSION,
                *[json.dumps(stray)] * 33,
            ]
        )
        session = _session(connection)
        with pytest.raises(WebSocketProtocolError, match="correlat"):
            session.request("trace/list")

    def test_non_result_frame_for_matching_id_is_protocol_error(self) -> None:
        connection = FakeConnection([*AUTH_OK_SESSION, json.dumps({"id": 1, "type": "pong"})])
        session = _session(connection)
        with pytest.raises(WebSocketProtocolError):
            session.request("trace/list")

    def test_non_dict_frame_is_protocol_error(self) -> None:
        connection = FakeConnection([*AUTH_OK_SESSION, json.dumps(["not", "a", "dict"])])
        session = _session(connection)
        with pytest.raises(WebSocketProtocolError):
            session.request("trace/list")

    def test_invalid_json_frame_is_protocol_error(self) -> None:
        connection = FakeConnection([*AUTH_OK_SESSION, "{not json"])
        session = _session(connection)
        with pytest.raises(WebSocketProtocolError):
            session.request("trace/list")


class TestRemoteErrors:
    def test_unauthorized_remote_error_is_classified(self) -> None:
        connection = FakeConnection(
            [
                *AUTH_OK_SESSION,
                json.dumps(
                    {
                        "id": 1,
                        "type": "result",
                        "success": False,
                        "error": {"code": "unauthorized", "message": "user not admin"},
                    }
                ),
            ]
        )
        session = _session(connection)
        with pytest.raises(WebSocketRemoteError) as caught:
            session.request("trace/list")
        assert caught.value.remote_code == "unauthorized"
        assert caught.value.message == "user not admin"

    def test_other_remote_error_is_classified(self) -> None:
        connection = FakeConnection(
            [
                *AUTH_OK_SESSION,
                json.dumps(
                    {
                        "id": 1,
                        "type": "result",
                        "success": False,
                        "error": {"code": "unknown_command", "message": "nope"},
                    }
                ),
            ]
        )
        session = _session(connection)
        with pytest.raises(WebSocketRemoteError) as caught:
            session.request("bogus/command")
        assert caught.value.remote_code == "unknown_command"


class TestDeadlineAndSize:
    def test_recv_timeout_is_deadline_error(self) -> None:
        connection = FakeConnection([*AUTH_OK_SESSION])
        session = _session(connection)
        with pytest.raises(WebSocketDeadlineError):
            session.request("trace/list")

    def test_session_deadline_bounds_command_wait(self) -> None:
        connection = FakeConnection(
            [
                *AUTH_OK_SESSION,
            ]
        )
        limits = TransportLimits(session_deadline_s=0.5)
        session = HaWebSocketSession(connection, access_token="token-value", limits=limits)
        with pytest.raises(WebSocketDeadlineError):
            session.request("trace/list")
        # The wait used the remaining session deadline, not the longer default.
        assert session._remaining_time() <= 0.5

    def test_oversized_frame_is_oversized_error(self) -> None:
        connection = FakeConnection(
            [
                *AUTH_OK_SESSION,
                json.dumps({"garbage": "x" * 4096}),
            ]
        )
        limits = TransportLimits(max_frame_bytes=256)
        session = HaWebSocketSession(connection, access_token="token-value", limits=limits)
        with pytest.raises(WebSocketOversizedError):
            session.request("trace/list")


class TestLifecycle:
    def test_close_is_idempotent(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        session = _session(connection)
        session.close()
        session.close()
        assert connection.closed

    def test_request_after_close_is_refused(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        session = _session(connection)
        session.close()
        with pytest.raises(WebSocketProtocolError, match="closed"):
            session.request("trace/list")


def _addrinfo(*addresses: str, port: int = 0) -> list[tuple[int, int, int, str, tuple]]:
    """Build a ``getaddrinfo``-shaped answer for the given literal addresses."""
    return [(10 if ":" in address else 2, 1, 6, "", (address, port)) for address in addresses]


def _fake_socket() -> MagicMock:
    """A TCP socket double that records how the transport configures it."""
    sock = MagicMock()
    sock.family = socket.AF_INET
    return sock


def _refused(ha_url: str) -> None:
    from tools.ws_transport import WebSocketInsecureTransportError

    with pytest.raises(WebSocketInsecureTransportError) as caught:
        HaWebSocketSession.connect(ha_url, "synthetic-admin-token")
    assert caught.value.code == "INSECURE_TRANSPORT"


class TestConnectDestination:
    """The token may only cross a cleartext socket to a validated private address."""

    @pytest.mark.parametrize(
        "ha_url",
        ["http://ha.example.com:8123", "http://8.8.8.8", "http://[2001:4860:4860::8888]:8123"],
    )
    def test_public_cleartext_destination_is_refused_before_connect(self, ha_url: str) -> None:
        ws_connect = MagicMock()
        with (
            patch("tools.utils.socket.getaddrinfo", return_value=_addrinfo("93.184.216.34")),
            patch("tools.ws_transport.socket.socket") as socket_factory,
            patch("websockets.sync.client.connect", ws_connect),
        ):
            _refused(ha_url)
        socket_factory.assert_not_called()
        ws_connect.assert_not_called()

    def test_mixed_public_and_private_answers_are_refused(self) -> None:
        ws_connect = MagicMock()
        with (
            patch(
                "tools.utils.socket.getaddrinfo",
                return_value=_addrinfo("10.0.0.5", "93.184.216.34", port=8123),
            ),
            patch("tools.ws_transport.socket.socket") as socket_factory,
            patch("websockets.sync.client.connect", ws_connect),
        ):
            _refused("http://ha.local:8123")
        socket_factory.assert_not_called()
        ws_connect.assert_not_called()

    def test_unresolvable_cleartext_host_is_refused(self) -> None:
        with (
            patch("tools.utils.socket.getaddrinfo", side_effect=socket.gaierror("not resolvable")),
            patch("tools.ws_transport.socket.socket") as socket_factory,
            patch("websockets.sync.client.connect") as ws_connect,
        ):
            _refused("http://ha.local:8123")
        socket_factory.assert_not_called()
        ws_connect.assert_not_called()

    @pytest.mark.parametrize(
        ("ha_url", "address"),
        [
            ("http://10.0.0.9", ("10.0.0.9", 80)),
            ("http://127.0.0.1:8123", ("127.0.0.1", 8123)),
            ("http://[::1]:8123", ("::1", 8123)),
        ],
    )
    def test_literal_private_cleartext_hosts_are_pinned(
        self, ha_url: str, address: tuple[str, int]
    ) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        sock = _fake_socket()
        with (
            patch("tools.ws_transport.socket.socket", return_value=sock),
            patch("websockets.sync.client.connect", return_value=connection) as ws_connect,
        ):
            HaWebSocketSession.connect(ha_url, "synthetic-admin-token").close()
        # Literal addresses resolve locally, so the real resolver is used here; only the
        # socket is a double, and nothing is dialled.
        assert tuple(sock.connect.call_args.args[0])[:2] == address
        assert ws_connect.call_args.kwargs["sock"] is sock
        assert ws_connect.call_args.kwargs["proxy"] is None
        # The auth frame carries the token: raw frame logging must be off.
        frame_logger = ws_connect.call_args.kwargs["logger"]
        assert frame_logger is not None
        # Frame suppression must survive an application that sets DEBUG, and
        # INFO/ERROR must still reach a real application handler.
        frame_logger.setLevel(logging.DEBUG)
        records: list[logging.LogRecord] = []

        class _Collect(logging.Handler):
            def emit(self, record: logging.LogRecord) -> None:
                records.append(record)

        collector = _Collect()
        root = logging.getLogger()
        previous = root.level
        root.setLevel(logging.DEBUG)
        root.addHandler(collector)
        try:
            frame_logger.debug('> TEXT \'{"type": "auth", "access_token": "dummy"}\'')
            frame_logger.error("internal transport error")
            frame_logger.info("connected")
        finally:
            root.removeHandler(collector)
            root.setLevel(previous)

        messages = [record.getMessage() for record in records]
        assert not any("access_token" in message for message in messages)
        assert "internal transport error" in messages
        assert "connected" in messages

    def test_private_cleartext_host_keeps_original_authority_on_a_pinned_socket(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        sock = _fake_socket()
        with (
            patch(
                "tools.utils.socket.getaddrinfo",
                return_value=_addrinfo("10.0.0.5", "10.0.0.6", port=8123),
            ),
            patch("tools.ws_transport.socket.socket", return_value=sock) as socket_factory,
            patch("websockets.sync.client.connect", return_value=connection) as ws_connect,
        ):
            HaWebSocketSession.connect("http://ha.local:8123", "synthetic-admin-token").close()
        # Only the first validated address is dialled.
        assert sock.connect.call_args.args[0] == ("10.0.0.5", 8123)
        assert socket_factory.call_args.args[:3] == (socket.AF_INET, socket.SOCK_STREAM, 6)
        # websockets leaves the timeout of a caller-provided cleartext socket in place, so
        # its receive thread would otherwise turn a quiet period into a lost session.
        assert sock.settimeout.call_args.args[0] is None
        # The URI keeps the configured hostname, so Host and TLS identity are never rewritten.
        assert ws_connect.call_args.args[0] == "ws://ha.local:8123/api/websocket"
        assert ws_connect.call_args.kwargs["sock"] is sock
        assert ws_connect.call_args.kwargs["proxy"] is None

    def test_cleartext_port_defaults_to_80(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        sock = _fake_socket()
        with (
            patch("tools.utils.socket.getaddrinfo", return_value=_addrinfo("10.0.0.5", port=80)),
            patch("tools.ws_transport.socket.socket", return_value=sock),
            patch("websockets.sync.client.connect", return_value=connection),
        ):
            HaWebSocketSession.connect("http://ha.local", "synthetic-admin-token").close()
        assert sock.connect.call_args.args[0] == ("10.0.0.5", 80)

    @pytest.mark.parametrize("ha_url", ["https://ha.example.com", "https://10.0.0.5:8123"])
    def test_https_socket_uses_normal_resolution_and_proxy_is_disabled(self, ha_url: str) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        sock = _fake_socket()
        with (
            patch(
                "tools.utils.socket.getaddrinfo",
                return_value=_addrinfo("93.184.216.34", port=443),
            ) as getaddrinfo,
            patch("tools.ws_transport.socket.socket", return_value=sock),
            patch("websockets.sync.client.connect", return_value=connection) as ws_connect,
        ):
            HaWebSocketSession.connect(ha_url, "synthetic-admin-token").close()
        # HTTPS is never subject to the private-address rule: TLS authenticates the hostname.
        assert getaddrinfo.call_args.args[0] == ha_url[len("https://") :].split(":")[0]
        assert sock.connect.call_args.args[0] == ("93.184.216.34", 443)
        assert sock.settimeout.call_args.args[0] is None
        assert ws_connect.call_args.args[0] == f"wss://{ha_url[len('https://') :]}/api/websocket"
        # A caller-provided socket keeps Host/TLS identity on the configured hostname and
        # makes the client refuse every redirect instead of carrying the auth frame elsewhere.
        assert ws_connect.call_args.kwargs["sock"] is sock
        assert ws_connect.call_args.kwargs["proxy"] is None

    def test_pinned_socket_is_closed_when_the_handshake_fails(self) -> None:
        sock = _fake_socket()
        with (
            patch("tools.utils.socket.getaddrinfo", return_value=_addrinfo("10.0.0.5", port=8123)),
            patch("tools.ws_transport.socket.socket", return_value=sock),
            patch("websockets.sync.client.connect", side_effect=OSError("refused")),
            pytest.raises(WebSocketTransportError),
        ):
            HaWebSocketSession.connect("http://ha.local:8123", "synthetic-admin-token")
        sock.close.assert_called_once_with()

    def test_failed_tcp_connect_is_a_transport_error_and_closes_the_socket(self) -> None:
        sock = _fake_socket()
        sock.connect.side_effect = OSError("connection refused")
        with (
            patch("tools.utils.socket.getaddrinfo", return_value=_addrinfo("10.0.0.5", port=8123)),
            patch("tools.ws_transport.socket.socket", return_value=sock),
            pytest.raises(WebSocketTransportError),
        ):
            HaWebSocketSession.connect("http://ha.local:8123", "synthetic-admin-token")
        sock.close.assert_called_once_with()

    @pytest.mark.parametrize("ha_url", ["http://ha.local:8123", "https://ha.local:8123"])
    def test_stalled_resolver_releases_the_caller_within_the_connect_budget(
        self, ha_url: str
    ) -> None:
        def stalled(*_args: Any, **_kwargs: Any) -> list[Any]:
            time.sleep(1.0)
            return _addrinfo("10.0.0.5", port=8123)

        with (
            patch("tools.utils.socket.getaddrinfo", stalled),
            patch("tools.ws_transport.socket.socket") as socket_factory,
            pytest.raises(WebSocketDeadlineError),
        ):
            HaWebSocketSession.connect(
                ha_url,
                "synthetic-admin-token",
                limits=TransportLimits(connect_timeout_s=0.15),
            )
        # The caller got its deadline back; nothing was dialled with a late answer.
        socket_factory.assert_not_called()

    def test_absolute_deadline_bounds_connect_and_session(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        sock = _fake_socket()
        clock = FakeClock()
        deadline = clock.now + 5.0

        def open_socket(*_args: Any, **_kwargs: Any) -> Any:
            clock.now += 3.0
            return sock

        with (
            patch("tools.ws_transport.time.monotonic", clock.monotonic),
            patch(
                "tools.ws_transport._open_transport_socket", side_effect=open_socket
            ) as open_transport,
            patch("websockets.sync.client.connect", return_value=connection) as ws_connect,
        ):
            session = HaWebSocketSession.connect(
                "https://ha.local:8123",
                "synthetic-admin-token",
                limits=TransportLimits(connect_timeout_s=10.0, session_deadline_s=20.0),
                deadline_monotonic=deadline,
            )
            remaining = session._remaining_time()
            session.close()

        assert open_transport.call_args.kwargs["deadline_monotonic"] == deadline
        assert ws_connect.call_args.kwargs["open_timeout"] == pytest.approx(2.0)
        assert remaining == pytest.approx(2.0)

    def test_expired_absolute_deadline_refuses_to_connect(self) -> None:
        clock = FakeClock()
        with (
            patch("tools.ws_transport.time.monotonic", clock.monotonic),
            patch("tools.ws_transport._open_transport_socket") as open_transport,
            pytest.raises(WebSocketDeadlineError),
        ):
            HaWebSocketSession.connect(
                "https://ha.local:8123",
                "synthetic-admin-token",
                deadline_monotonic=clock.now,
            )
        open_transport.assert_not_called()

    def test_https_connect_timeout_tries_the_next_resolved_address(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        blackholed, working = _fake_socket(), _fake_socket()
        blackholed.connect.side_effect = TimeoutError("unreachable AAAA record")
        with (
            patch(
                "tools.utils.socket.getaddrinfo",
                return_value=_addrinfo("2001:db8::1", "10.0.0.5", port=443),
            ),
            patch(
                "tools.ws_transport.socket.socket", side_effect=[blackholed, working]
            ) as socket_factory,
            patch("websockets.sync.client.connect", return_value=connection) as ws_connect,
        ):
            HaWebSocketSession.connect("https://ha.example.com", "synthetic-admin-token").close()
        # A blackholed first address must not hide the working one behind it.
        assert socket_factory.call_count == 2
        blackholed.close.assert_called_once_with()
        working.connect.assert_called_once_with(("10.0.0.5", 443))
        assert ws_connect.call_args.kwargs["sock"] is working

    def test_connect_attempts_are_capped(self) -> None:
        sockets = [_fake_socket() for _ in range(5)]
        for sock in sockets:
            sock.connect.side_effect = TimeoutError("blackholed")
        with (
            patch(
                "tools.utils.socket.getaddrinfo",
                return_value=_addrinfo(*(f"10.0.0.{index}" for index in range(5)), port=443),
            ),
            patch("tools.ws_transport.socket.socket", side_effect=sockets) as socket_factory,
            pytest.raises(WebSocketDeadlineError),
        ):
            HaWebSocketSession.connect("https://ha.example.com", "synthetic-admin-token")
        # The total wait stays bounded: at most three addresses are tried.
        assert socket_factory.call_count == 3


class TestConnectFailureCleanup:
    def _connect_expecting(self, connection: FakeConnection, error: type[Exception]) -> None:
        with (
            patch("tools.utils.socket.getaddrinfo", return_value=_addrinfo("10.0.0.5", port=8123)),
            patch("tools.ws_transport.socket.socket", return_value=_fake_socket()),
            patch("websockets.sync.client.connect", return_value=connection),
            pytest.raises(error),
        ):
            HaWebSocketSession.connect("https://ha.local:8123", "synthetic-admin-token")
        assert connection.closed is True

    def test_rejected_token_closes_the_opened_connection(self) -> None:
        connection = FakeConnection(
            [
                json.dumps({"type": "auth_required", "ha_version": "2026.9.1"}),
                json.dumps({"type": "auth_invalid", "message": "Invalid access token"}),
            ]
        )
        self._connect_expecting(connection, WebSocketAuthError)

    def test_handshake_timeout_closes_the_opened_connection(self) -> None:
        self._connect_expecting(
            FakeConnection([], recv_error=TimeoutError("handshake")), WebSocketDeadlineError
        )


class FakeClock:
    """Deterministic replacement for ``time.monotonic``."""

    def __init__(self) -> None:
        self.now = 100.0

    def monotonic(self) -> float:
        return self.now


class ClockedConnection(FakeConnection):
    """``recv()`` advances the fake clock by its whole wait, like a blocking socket.

    ``lag`` adds time between the wait elapsing and the frame being handed over,
    which models a frame that lands after the deadline.
    """

    def __init__(
        self,
        clock: FakeClock,
        frames: list[str],
        recv_error: Exception | None = None,
        *,
        lag: float = 0.0,
        step: float | None = None,
    ):
        super().__init__(frames, recv_error=recv_error)
        self.clock = clock
        self.lag = lag
        self.step = step
        self.waits: list[float] = []
        # Handshake frames are instant; only command receives consume time.
        self.advance = False

    def recv(self, timeout: float | None = None) -> str:
        assert timeout is not None
        if self.advance:
            self.waits.append(timeout)
            # ``step`` models frames that arrive quickly; the default consumes the whole wait.
            self.clock.now += self.step if self.step is not None else timeout + self.lag
        return super().recv(timeout)


@contextmanager
def _clocked_session(
    connection: ClockedConnection, limits: TransportLimits
) -> Iterator[HaWebSocketSession]:
    """Run a session on the fake clock and always restore ``time.monotonic`` afterwards."""
    with patch("tools.ws_transport.time.monotonic", connection.clock.monotonic):
        session = HaWebSocketSession(connection, access_token="token-value", limits=limits)
        connection.advance = True
        yield session


class SendTimeoutSocket:
    """Minimal socket double that records the timeout applied to a blocking send."""

    def __init__(self) -> None:
        self.timeout: float | None = None

    def gettimeout(self) -> float | None:
        return self.timeout

    def settimeout(self, timeout: float | None) -> None:
        self.timeout = timeout


class BlockingSendConnection(FakeConnection):
    """Fail a command send only after the transport applies a socket timeout."""

    def __init__(self) -> None:
        super().__init__(list(AUTH_OK_SESSION))
        self.socket = SendTimeoutSocket()

    def send(self, raw: str) -> None:
        message = json.loads(raw)
        if message.get("type") == "auth":
            super().send(raw)
            return
        if self.socket.timeout is None:
            raise AssertionError("command send has no deadline")
        raise TimeoutError("simulated blocked send")


class WrappedTimeoutConnection(FakeConnection):
    """Model websockets wrapping a socket timeout in ConnectionClosedError."""

    def __init__(self) -> None:
        super().__init__(list(AUTH_OK_SESSION))
        self.socket = SendTimeoutSocket()

    def send(self, raw: str) -> None:
        message = json.loads(raw)
        if message.get("type") == "auth":
            super().send(raw)
            return
        try:
            raise TimeoutError("simulated blocked send")
        except TimeoutError as exc:
            raise ConnectionClosedError(
                None, Close(CloseCode.INTERNAL_ERROR, "send failed")
            ) from exc


class TestCommandDeadlines:
    def test_blocking_command_send_is_bounded_by_the_remaining_budget(self) -> None:
        connection = BlockingSendConnection()
        session = HaWebSocketSession(
            connection,
            access_token="token-value",
            limits=TransportLimits(command_timeout_s=0.4, session_deadline_s=2.0),
        )
        with pytest.raises(WebSocketDeadlineError, match="send"):
            session.request("trace/list", {"domain": "automation", "item_id": "x" * 100})
        assert connection.socket.timeout is None

    def test_wrapped_send_timeout_is_a_deadline_error(self) -> None:
        connection = WrappedTimeoutConnection()
        session = HaWebSocketSession(
            connection,
            access_token="token-value",
            limits=TransportLimits(command_timeout_s=0.4, session_deadline_s=2.0),
        )
        with pytest.raises(WebSocketDeadlineError, match="send"):
            session.request("trace/list")
        assert connection.socket.timeout is None

    def test_deadline_expiry_during_serialization_prevents_the_send(self) -> None:
        clock = FakeClock()
        connection = FakeConnection(list(AUTH_OK_SESSION))
        connection.socket = SendTimeoutSocket()
        real_dumps = json.dumps

        def slow_dumps(payload, *args, **kwargs):
            encoded = real_dumps(payload, *args, **kwargs)
            if payload.get("type") == "trace/list":
                clock.now += 1.0
            return encoded

        with patch("tools.ws_transport.time.monotonic", clock.monotonic):
            session = HaWebSocketSession(
                connection,
                access_token="token-value",
                limits=TransportLimits(command_timeout_s=0.4, session_deadline_s=2.0),
            )
            with patch("tools.ws_transport.json.dumps", side_effect=slow_dumps):
                with pytest.raises(WebSocketDeadlineError):
                    session.request("trace/list")
            session.close()

        assert [frame["type"] for frame in connection.sent] == ["auth"]
        assert connection.socket.timeout is None

    def test_constructor_preserves_the_original_absolute_deadline(self) -> None:
        clock = FakeClock()
        clock.now = 103.0
        connection = FakeConnection(list(AUTH_OK_SESSION))
        with patch("tools.ws_transport.time.monotonic", clock.monotonic):
            session = HaWebSocketSession(
                connection,
                access_token="token-value",
                limits=TransportLimits(command_timeout_s=5.0, session_deadline_s=20.0),
                deadline_monotonic=105.0,
            )
            clock.now = 104.0
            assert session._remaining_time() == pytest.approx(1.0)
            session.close()

    def test_expired_session_deadline_raises_before_the_request_is_sent(self) -> None:
        connection = ClockedConnection(FakeClock(), list(AUTH_OK_SESSION))
        with _clocked_session(
            connection, TransportLimits(command_timeout_s=5.0, session_deadline_s=0.05)
        ) as session:
            connection.clock.now += 0.1
            with pytest.raises(WebSocketDeadlineError, match="before the next frame"):
                session.request("trace/list")
        # Only the auth frame was sent; the request never left after the deadline.
        assert connection.sent == [{"type": "auth", "access_token": "token-value"}]

    def test_unmatched_frames_do_not_restart_the_command_budget(self) -> None:
        stray = json.dumps({"type": "event", "event": "noise"})
        late = json.dumps({"id": 1, "type": "result", "success": True, "result": "late"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, stray, stray, late])
        with _clocked_session(
            connection, TransportLimits(command_timeout_s=0.12, session_deadline_s=5.0)
        ) as session:
            started = connection.clock.now
            with pytest.raises(WebSocketDeadlineError, match="before the next frame"):
                session.request("trace/list")
        # The command stopped at its own 0.12 s budget, not at the 5 s session deadline.
        assert connection.clock.now - started == pytest.approx(0.12)
        assert connection.waits == pytest.approx([0.12])

    def test_result_received_after_the_session_deadline_is_not_returned(self) -> None:
        late = json.dumps({"id": 1, "type": "result", "success": True, "result": "late"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, late], lag=0.001)
        with _clocked_session(
            connection, TransportLimits(command_timeout_s=1.0, session_deadline_s=0.3)
        ) as session:
            with pytest.raises(WebSocketDeadlineError, match="after its wait budget"):
                session.request("trace/list")
        assert connection.waits == pytest.approx([0.3])

    def test_result_received_after_the_command_deadline_is_not_returned(self) -> None:
        late = json.dumps({"id": 1, "type": "result", "success": True, "result": "late"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, late], lag=0.001)
        with _clocked_session(
            connection, TransportLimits(command_timeout_s=1.0, session_deadline_s=5.0)
        ) as session:
            # The wait is capped at 1.0 s by the command budget; the frame lands just after it.
            with pytest.raises(WebSocketDeadlineError, match="after its wait budget"):
                session.request("trace/list")
        assert connection.waits == pytest.approx([1.0])

    def test_result_received_inside_the_budget_is_returned(self) -> None:
        result = json.dumps({"id": 1, "type": "result", "success": True, "result": "on time"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, result])
        with _clocked_session(
            connection, TransportLimits(command_timeout_s=1.0, session_deadline_s=5.0)
        ) as session:
            assert session.request("trace/list") == "on time"

    def test_each_wait_is_bounded_by_the_smallest_remaining_budget(self) -> None:
        stray = json.dumps({"type": "event", "event": "noise"})
        result = json.dumps({"id": 1, "type": "result", "success": True, "result": "ok"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, stray, result], step=0.1)
        with _clocked_session(
            connection, TransportLimits(command_timeout_s=0.5, session_deadline_s=0.4)
        ) as session:
            assert session.request("trace/list") == "ok"
        assert connection.waits == pytest.approx([0.4, 0.3])

    def test_a_failed_handshake_still_restores_the_real_clock(self) -> None:
        connection = ClockedConnection(FakeClock(), [json.dumps({"type": "result"})])
        with pytest.raises(WebSocketProtocolError), _clocked_session(connection, TransportLimits()):
            pass  # pragma: no cover - construction itself raises
        from tools.ws_transport import time as transport_time

        assert transport_time.monotonic is time.monotonic


class TestOversizedClassification:
    def test_peer_message_too_big_close_is_oversized_error(self) -> None:
        # The peer rejected a frame of ours and closed the connection with 1009.
        too_big = ConnectionClosedError(
            Close(CloseCode.MESSAGE_TOO_BIG, "message too big"), None, None
        )
        session = _session(FakeConnection(list(AUTH_OK_SESSION), recv_error=too_big))
        with pytest.raises(WebSocketOversizedError):
            session.request("trace/list")

    def test_local_size_limit_failure_is_oversized_error(self) -> None:
        # When the client itself rejects an oversized frame it fails the connection with
        # 1009 and discards incoming frames: the close frame is sent, not received.
        too_big = ConnectionClosedError(
            None, Close(CloseCode.MESSAGE_TOO_BIG, "message too big"), None
        )
        session = _session(FakeConnection(list(AUTH_OK_SESSION), recv_error=too_big))
        with pytest.raises(WebSocketOversizedError):
            session.request("trace/list")

    def test_peer_close_with_another_code_stays_a_transport_error(self) -> None:
        abnormal = ConnectionClosedError(Close(1006, "abnormal closure"), None, None)
        session = _session(FakeConnection(list(AUTH_OK_SESSION), recv_error=abnormal))
        with pytest.raises(WebSocketTransportError) as caught:
            session.request("trace/list")
        assert not isinstance(caught.value, WebSocketOversizedError)

    def test_local_close_with_another_code_stays_a_transport_error(self) -> None:
        protocol_error = ConnectionClosedError(None, Close(1002, "protocol error"), None)
        session = _session(FakeConnection(list(AUTH_OK_SESSION), recv_error=protocol_error))
        with pytest.raises(WebSocketTransportError) as caught:
            session.request("trace/list")
        assert not isinstance(caught.value, WebSocketOversizedError)


class TestSendErrorMapping:
    """Both send paths map send-side failures onto the classified hierarchy."""

    def _message(self, side_effect: Exception, *, with_socket: bool = False) -> str:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        if with_socket:
            connection.socket = _fake_socket()  # type: ignore[attr-defined]
        with patch("tools.ws_transport.socket.socket", return_value=_fake_socket()):
            session = HaWebSocketSession(connection, access_token="synthetic-admin-token")
        # Fail only the frame under test, after the auth handshake succeeded.
        session._connection.send = lambda raw: (_ for _ in ()).throw(side_effect)  # type: ignore[method-assign]  # noqa: SLF001
        try:
            session._send_json({"type": "ping"}, time.monotonic() + 5)  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            return type(exc).__name__
        raise AssertionError("send did not fail")

    @pytest.mark.parametrize("with_socket", [False, True])
    @pytest.mark.parametrize(
        "closure",
        [ConnectionClosedError(None, None), ConnectionClosedOK(None, None)],
    )
    def test_plain_closure_is_a_transport_failure(
        self, with_socket: bool, closure: Exception
    ) -> None:
        assert self._message(closure, with_socket=with_socket) == "WebSocketTransportError"

    def test_closed_socket_before_timeout_setup_is_a_transport_failure(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        with patch("tools.ws_transport.socket.socket", return_value=_fake_socket()):
            session = HaWebSocketSession(connection, access_token="synthetic-admin-token")
        # Break the socket only after the auth handshake succeeded.
        sock = _fake_socket()
        sock.settimeout.side_effect = OSError(9, "Bad file descriptor")
        connection.socket = sock  # type: ignore[attr-defined]
        try:
            session._send_json({"type": "ping"}, time.monotonic() + 5)  # noqa: SLF001
        except Exception as exc:  # noqa: BLE001
            assert type(exc).__name__ == "WebSocketTransportError"
        else:  # pragma: no cover - the send must fail
            raise AssertionError("send did not fail")

    @pytest.mark.parametrize("with_socket", [False, True])
    def test_wrapped_timeout_is_a_deadline_failure(self, with_socket: bool) -> None:
        error = ConnectionClosedError(None, None)
        error.__cause__ = TimeoutError("slow")
        assert self._message(error, with_socket=with_socket) == "WebSocketDeadlineError"

    @pytest.mark.parametrize("with_socket", [False, True])
    def test_bare_timeout_is_a_deadline_failure(self, with_socket: bool) -> None:
        assert (
            self._message(TimeoutError("slow"), with_socket=with_socket) == "WebSocketDeadlineError"
        )
