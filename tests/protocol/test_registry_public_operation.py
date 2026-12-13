"""Public registry operation evidence through the real tool and invocation boundary.

The success path replays the recorded Home Assistant registry responses from
``cassettes/recorded_ha_upstream.json`` through the real ``HaWebSocketSession``.
A recorded upstream *denial* for these three commands is not available in the
cassettes, so the failure path uses an explicitly synthetic denial frame; it
verifies the public typed/sanitized error projection, not upstream behaviour.
"""

import json
from collections import deque
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tools.operations import OperationRegistry
from tools.storage import register_storage_tools
from tools.ws_transport import HaWebSocketSession, TransportLimits

_CASSETTE = json.loads(
    Path(__file__)
    .with_name("cassettes")
    .joinpath("recorded_ha_upstream.json")
    .read_text(encoding="utf-8")
)
_WS = _CASSETTE["websocket"]
_HA_VERSION = "2026.11.3"


class _CassetteConnection:
    """Replay recorded frames; the optional denial frame is synthetic."""

    def __init__(self, *, deny: bool = False) -> None:
        self._deny = deny
        self._queue: deque[str] = deque(
            [json.dumps({"type": "auth_required", "ha_version": _HA_VERSION})]
        )
        self.sent: list[dict[str, Any]] = []
        self.closed = False

    def send(self, raw: str) -> None:
        message = json.loads(raw)
        self.sent.append(message)
        if message.get("type") == "auth":
            self._queue.append(json.dumps({"type": "auth_ok", "ha_version": _HA_VERSION}))
            return
        command = message["type"]
        assert command in _WS, f"cassette has no response for {command}"
        if self._deny:
            response: dict[str, Any] = {
                "id": message["id"],
                "type": "result",
                "success": False,
                "error": {"code": "unauthorized", "message": "Admin required"},
            }
        else:
            response = {
                "id": message["id"],
                "type": "result",
                "success": True,
                "result": _WS[command],
            }
        self._queue.append(json.dumps(response))

    def recv(self, timeout: float = 10.0) -> str:
        del timeout
        return self._queue.popleft()

    def close(self) -> None:
        self.closed = True


class _MockMCP:
    def __init__(self) -> None:
        self._tools: dict[str, Any] = {}

    def tool(self):
        def decorator(func):
            self._tools[func.__name__] = func
            return func

        return decorator


def _public_operation(tool_name: str, *, deny: bool = False):
    mcp = _MockMCP()
    register_storage_tools(mcp, "/synthetic/ha-config", "http://ha", "token")
    operation = OperationRegistry().register(tool_name, mcp._tools[tool_name])
    connection = _CassetteConnection(deny=deny)

    def fake_connect(ha_url, ha_token, **kwargs):
        return HaWebSocketSession(
            connection,
            access_token=ha_token,
            limits=kwargs.get("limits")
            or TransportLimits(command_timeout_s=1.0, session_deadline_s=5.0),
            deadline_monotonic=kwargs.get("deadline_monotonic"),
        )

    return operation, connection, fake_connect


@pytest.mark.asyncio
async def test_public_entity_registry_operation_returns_recorded_projection() -> None:
    operation, connection, fake_connect = _public_operation("get_entity_registry")
    with patch("tools.ws_transport.HaWebSocketSession.connect", side_effect=fake_connect):
        payload = json.loads(await operation.fn(limit=1000))

    assert payload["success"] is True
    assert payload["source"] == "home_assistant_websocket"
    assert payload["_meta"]["complete"] is True
    assert payload["_meta"]["source_state"] == "complete"
    assert payload["_meta"]["request_id"], "public envelope metadata is missing"
    assert payload["total_entities"] == len(_WS["config/entity_registry/list"])
    assert payload["entities"][0]["entity_id"] == _WS["config/entity_registry/list"][0]["entity_id"]
    assert connection.closed is True


@pytest.mark.asyncio
async def test_public_registry_denial_returns_typed_sanitized_error() -> None:
    operation, connection, fake_connect = _public_operation("get_device_registry", deny=True)
    with patch("tools.ws_transport.HaWebSocketSession.connect", side_effect=fake_connect):
        payload = json.loads(await operation.fn(limit=5))

    assert payload["success"] is False
    assert payload["error"]["code"] == "REMOTE_ERROR"
    assert payload["error"]["remote_code"] == "unauthorized"
    assert "Admin required" not in json.dumps(payload)
    assert payload["_meta"]["request_id"]
    assert connection.closed is True
