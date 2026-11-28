"""Tests for the bounded authenticated Home Assistant WebSocket transport."""

import json
import socket
from typing import Any
from unittest.mock import ANY, MagicMock, patch

import pytest
from websockets.exceptions import ConnectionClosedError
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


def _addrinfo(*addresses: str) -> list[tuple[int, int, int, str, tuple[str, int]]]:
    """Build a ``getaddrinfo``-shaped answer for the given literal addresses."""
    return [(10 if ":" in address else 2, 1, 6, "", (address, 0)) for address in addresses]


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
            patch("websockets.sync.client.connect", ws_connect),
        ):
            _refused(ha_url)
        ws_connect.assert_not_called()

    def test_mixed_public_and_private_answers_are_refused(self) -> None:
        ws_connect = MagicMock()
        with (
            patch(
                "tools.utils.socket.getaddrinfo",
                return_value=_addrinfo("10.0.0.5", "93.184.216.34"),
            ),
            patch("websockets.sync.client.connect", ws_connect),
        ):
            _refused("http://ha.local:8123")
        ws_connect.assert_not_called()

    def test_unresolvable_cleartext_host_is_refused(self) -> None:
        with (
            patch("tools.utils.socket.getaddrinfo", side_effect=socket.gaierror("not resolvable")),
            patch("websockets.sync.client.connect") as ws_connect,
        ):
            _refused("http://ha.local:8123")
        ws_connect.assert_not_called()

    @pytest.mark.parametrize(
        ("ha_url", "pinned"),
        [
            ("http://10.0.0.9", ("10.0.0.9", 80)),
            ("http://127.0.0.1:8123", ("127.0.0.1", 8123)),
            ("http://[::1]:8123", ("::1", 8123)),
        ],
    )
    def test_literal_private_cleartext_hosts_are_pinned(
        self, ha_url: str, pinned: tuple[str, int]
    ) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        sock = MagicMock()
        with (
            patch("tools.ws_transport.socket.create_connection", return_value=sock) as create,
            patch("websockets.sync.client.connect", return_value=connection) as ws_connect,
        ):
            session = HaWebSocketSession.connect(ha_url, "synthetic-admin-token")
        create.assert_called_once_with(pinned, ANY)
        assert ws_connect.call_args.kwargs["sock"] is sock
        assert ws_connect.call_args.kwargs["proxy"] is None
        session.close()

    def test_private_cleartext_host_keeps_original_authority_on_a_pinned_socket(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        sock = MagicMock()
        with (
            patch("tools.utils.socket.getaddrinfo", return_value=_addrinfo("10.0.0.5", "10.0.0.6")),
            patch("tools.ws_transport.socket.create_connection", return_value=sock) as create,
            patch("websockets.sync.client.connect", return_value=connection) as ws_connect,
        ):
            session = HaWebSocketSession.connect("http://ha.local:8123", "synthetic-admin-token")
            session.close()
        create.assert_called_once_with(("10.0.0.5", 8123), ANY)
        # The URI keeps the configured hostname, so Host and TLS identity are never rewritten.
        assert ws_connect.call_args.args[0] == "ws://ha.local:8123/api/websocket"
        assert ws_connect.call_args.kwargs["sock"] is sock
        assert ws_connect.call_args.kwargs["proxy"] is None

    def test_cleartext_port_defaults_to_80(self) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        with (
            patch("tools.utils.socket.getaddrinfo", return_value=_addrinfo("10.0.0.5")),
            patch(
                "tools.ws_transport.socket.create_connection", return_value=MagicMock()
            ) as create,
            patch("websockets.sync.client.connect", return_value=connection),
        ):
            HaWebSocketSession.connect("http://ha.local", "synthetic-admin-token").close()
        create.assert_called_once_with(("10.0.0.5", 80), ANY)

    @pytest.mark.parametrize(
        ("ha_url", "target"),
        [
            ("https://ha.example.com", ("ha.example.com", 443)),
            ("https://10.0.0.5:8123", ("10.0.0.5", 8123)),
        ],
    )
    def test_https_socket_uses_normal_resolution_and_proxy_is_disabled(
        self, ha_url: str, target: tuple[str, int]
    ) -> None:
        connection = FakeConnection(list(AUTH_OK_SESSION))
        sock = MagicMock()
        with (
            patch("tools.utils.socket.getaddrinfo") as getaddrinfo,
            patch("tools.ws_transport.socket.create_connection", return_value=sock) as create,
            patch("websockets.sync.client.connect", return_value=connection) as ws_connect,
        ):
            HaWebSocketSession.connect(ha_url, "synthetic-admin-token").close()
        # HTTPS is never subject to the private-address rule: TLS authenticates the hostname.
        getaddrinfo.assert_not_called()
        create.assert_called_once_with(target, ANY)
        assert ws_connect.call_args.args[0] == f"wss://{ha_url[len('https://') :]}/api/websocket"
        # A caller-provided socket keeps Host/TLS identity on the configured hostname and
        # makes the client refuse every redirect instead of carrying the auth frame elsewhere.
        assert ws_connect.call_args.kwargs["sock"] is sock
        assert ws_connect.call_args.kwargs["proxy"] is None

    def test_pinned_socket_is_closed_when_the_handshake_fails(self) -> None:
        sock = MagicMock()
        with (
            patch("tools.utils.socket.getaddrinfo", return_value=_addrinfo("10.0.0.5")),
            patch("tools.ws_transport.socket.create_connection", return_value=sock),
            patch("websockets.sync.client.connect", side_effect=OSError("refused")),
            pytest.raises(WebSocketTransportError),
        ):
            HaWebSocketSession.connect("http://ha.local:8123", "synthetic-admin-token")
        sock.close.assert_called_once_with()


class TestConnectFailureCleanup:
    def _connect_expecting(self, connection: FakeConnection, error: type[Exception]) -> None:
        with (
            patch("tools.ws_transport.socket.create_connection", return_value=MagicMock()),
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

    ``lag`` adds time between the wait elapsing and the frame being handed
    over, which models a frame that lands after the deadline.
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


def _clocked_session(
    connection: ClockedConnection, limits: TransportLimits
) -> tuple[HaWebSocketSession, patch]:
    running = patch("tools.ws_transport.time.monotonic", connection.clock.monotonic)
    running.start()
    session = HaWebSocketSession(connection, access_token="token-value", limits=limits)
    connection.advance = True
    return session, running


class TestCommandDeadlines:
    def test_expired_session_deadline_raises_before_the_request_is_sent(self) -> None:
        connection = ClockedConnection(FakeClock(), list(AUTH_OK_SESSION))
        session, running = _clocked_session(
            connection, TransportLimits(command_timeout_s=5.0, session_deadline_s=0.05)
        )
        try:
            connection.clock.now += 0.1
            with pytest.raises(WebSocketDeadlineError, match="before the next frame"):
                session.request("trace/list")
        finally:
            running.stop()
        # Only the auth frame was sent; the request never left after the deadline.
        assert connection.sent == [{"type": "auth", "access_token": "token-value"}]

    def test_unmatched_frames_do_not_restart_the_command_budget(self) -> None:
        stray = json.dumps({"type": "event", "event": "noise"})
        late = json.dumps({"id": 1, "type": "result", "success": True, "result": "late"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, stray, stray, late])
        session, running = _clocked_session(
            connection, TransportLimits(command_timeout_s=0.12, session_deadline_s=5.0)
        )
        try:
            started = connection.clock.now
            with pytest.raises(WebSocketDeadlineError, match="before the next frame"):
                session.request("trace/list")
        finally:
            running.stop()
        # The command stopped at its own 0.12 s budget, not at the 5 s session deadline.
        assert connection.clock.now - started == pytest.approx(0.12)
        assert connection.waits == pytest.approx([0.12])

    def test_result_received_after_the_session_deadline_is_not_returned(self) -> None:
        late = json.dumps({"id": 1, "type": "result", "success": True, "result": "late"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, late], lag=0.001)
        session, running = _clocked_session(
            connection, TransportLimits(command_timeout_s=1.0, session_deadline_s=0.3)
        )
        try:
            with pytest.raises(WebSocketDeadlineError, match="after its wait budget"):
                session.request("trace/list")
        finally:
            running.stop()
        assert connection.waits == pytest.approx([0.3])

    def test_result_received_after_the_command_deadline_is_not_returned(self) -> None:
        late = json.dumps({"id": 1, "type": "result", "success": True, "result": "late"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, late], lag=0.001)
        session, running = _clocked_session(
            connection, TransportLimits(command_timeout_s=1.0, session_deadline_s=5.0)
        )
        try:
            # The wait is capped at 1.0 s by the command budget; the frame lands just after it.
            with pytest.raises(WebSocketDeadlineError, match="after its wait budget"):
                session.request("trace/list")
        finally:
            running.stop()
        assert connection.waits == pytest.approx([1.0])

    def test_result_received_inside_the_budget_is_returned(self) -> None:
        result = json.dumps({"id": 1, "type": "result", "success": True, "result": "on time"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, result])
        session, running = _clocked_session(
            connection, TransportLimits(command_timeout_s=1.0, session_deadline_s=5.0)
        )
        try:
            assert session.request("trace/list") == "on time"
        finally:
            running.stop()

    def test_each_wait_is_bounded_by_the_smallest_remaining_budget(self) -> None:
        stray = json.dumps({"type": "event", "event": "noise"})
        result = json.dumps({"id": 1, "type": "result", "success": True, "result": "ok"})
        connection = ClockedConnection(FakeClock(), [*AUTH_OK_SESSION, stray, result], step=0.1)
        session, running = _clocked_session(
            connection, TransportLimits(command_timeout_s=0.5, session_deadline_s=0.4)
        )
        try:
            assert session.request("trace/list") == "ok"
        finally:
            running.stop()
        assert connection.waits == pytest.approx([0.4, 0.3])


class TestOversizedClassification:
    def test_client_message_too_big_close_is_oversized_error(self) -> None:
        too_big = ConnectionClosedError(
            Close(CloseCode.MESSAGE_TOO_BIG, "message too big"), None, None
        )
        session = _session(FakeConnection(list(AUTH_OK_SESSION), recv_error=too_big))
        with pytest.raises(WebSocketOversizedError):
            session.request("trace/list")

    def test_other_close_codes_stay_transport_errors(self) -> None:
        abnormal = ConnectionClosedError(Close(1006, "abnormal closure"), None, None)
        session = _session(FakeConnection(list(AUTH_OK_SESSION), recv_error=abnormal))
        with pytest.raises(WebSocketTransportError) as caught:
            session.request("trace/list")
        assert not isinstance(caught.value, WebSocketOversizedError)
