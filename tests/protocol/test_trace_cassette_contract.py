"""Replay recorded real Home Assistant trace responses through the real transport."""

import json
from collections import deque
from datetime import UTC, datetime
from pathlib import Path
from typing import Any
from unittest.mock import patch

from tools.traces import _do_get_automation_execution_evidence
from tools.ws_transport import HaWebSocketSession, TransportLimits

_CASSETTE = json.loads(
    Path(__file__)
    .with_name("cassettes")
    .joinpath("recorded_traces.json")
    .read_text(encoding="utf-8")
)
_NOW = datetime(2026, 11, 28, 22, 10, tzinfo=UTC)
_ITEM_ID = "lab_qualification_automation"


class _TraceCassetteConnection:
    """Script only the recorded upstream frames, preserving the real wire shapes."""

    def __init__(self, *, nonadmin: bool = False) -> None:
        self._nonadmin = nonadmin
        self._queue: deque[str] = deque(
            [json.dumps({"type": "auth_required", "ha_version": "2026.11.3"})]
        )
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def send(self, raw: str) -> None:
        message = json.loads(raw)
        self.sent.append(message)
        if message.get("type") == "auth":
            self._queue.append(json.dumps({"type": "auth_ok", "ha_version": "2026.11.3"}))
            return
        command = message["type"]
        response: dict[str, Any] = {"id": message["id"], "type": "result", "success": True}
        if command == "get_config":
            response["result"] = _CASSETTE["websocket"]["get_config"]
        elif command == "trace/list" and self._nonadmin:
            response["success"] = False
            response["error"] = _CASSETTE["websocket"]["nonadmin_trace/list"]
        elif command == "trace/list":
            response["result"] = _CASSETTE["websocket"]["trace/list"]
        elif command == "trace/get":
            response["result"] = _CASSETTE["websocket"]["trace/get"]
        else:
            raise AssertionError(f"recorded trace cassette has no response for {command}")
        self._queue.append(json.dumps(response))

    def recv(self, timeout: float = 10.0) -> str:
        del timeout
        return self._queue.popleft()

    def close(self) -> None:
        self.closed = True


def _read(*, nonadmin: bool = False) -> tuple[dict[str, Any], _TraceCassetteConnection]:
    connection = _TraceCassetteConnection(nonadmin=nonadmin)
    session = HaWebSocketSession(
        connection,
        access_token="recorded-lab-token",
        limits=TransportLimits(command_timeout_s=1.0, session_deadline_s=5.0),
    )
    with (
        patch("tools.traces._open_session", return_value=session),
        patch("tools.traces._now_utc", return_value=_NOW),
    ):
        result = json.loads(
            _do_get_automation_execution_evidence(
                "automation",
                _ITEM_ID,
                None,
                24,
                5,
                "http://127.0.0.1:18080",
                "recorded-lab-token",
            )
        )
    return result, connection


def test_recorded_admin_trace_is_consumed_through_the_real_transport() -> None:
    result, connection = _read()

    assert result["success"] is True
    assert result["ha_version"] == "2026.11.3"
    assert result["source"]["endpoints"] == ["get_config", "trace/list", "trace/get"]
    assert result["selected_run_ids"] == ["6993d4f9df3ce854d6d2ffde68d00c95"]
    assert result["retention"]["completeness"] == "RETAINED_TRACES_ONLY"
    assert result["evidence"][0]["run_error"] is True
    assert [frame["type"] for frame in connection.sent[1:]] == [
        "get_config",
        "trace/list",
        "trace/get",
    ]
    assert connection.closed is True


def test_recorded_trace_replay_keeps_the_evidence_digest_stable() -> None:
    first, _ = _read()
    second, _ = _read()

    assert first["success"] is True
    assert second["success"] is True
    assert first["evidence_digest"] == second["evidence_digest"]


def test_recorded_non_admin_trace_denial_fails_closed() -> None:
    result, connection = _read(nonadmin=True)

    assert result["success"] is False
    assert result["error"]["code"] == "TRACE_UNAUTHORIZED"
    assert result["error"]["retryable"] is False
    assert [frame["type"] for frame in connection.sent[1:]] == ["get_config", "trace/list"]
    assert connection.closed is True
