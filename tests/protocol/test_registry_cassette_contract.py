"""Replay recorded real Home Assistant registry responses through the real transport."""

import json
from collections import deque
from pathlib import Path
from typing import Any
from unittest.mock import patch

import pytest

from tools.storage import (
    _do_get_area_registry_remote,
    _do_get_device_registry_remote,
    _do_get_entity_registry_remote,
)
from tools.ws_transport import HaWebSocketSession, TransportLimits, WebSocketRemoteError

_CASSETTE = json.loads(
    Path(__file__)
    .with_name("cassettes")
    .joinpath("recorded_ha_upstream.json")
    .read_text(encoding="utf-8")
)
_WS = _CASSETTE["websocket"]
_HA_VERSION = "2026.11.3"


class _RegistryCassetteConnection:
    """Script only the recorded upstream frames, preserving the real wire shapes."""

    def __init__(self, *, deny: str | None = None) -> None:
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
        assert command in _WS, f"recorded registry cassette has no response for {command}"
        if self._deny is not None and command == self._deny:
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


def _read(reader, command: str, *, deny: str | None = None):
    connection = _RegistryCassetteConnection(deny=deny)

    def fake_connect(ha_url, ha_token, **kwargs):
        return HaWebSocketSession(
            connection,
            access_token=ha_token,
            limits=kwargs.get("limits")
            or TransportLimits(command_timeout_s=1.0, session_deadline_s=5.0),
            deadline_monotonic=kwargs.get("deadline_monotonic"),
        )

    with patch("tools.ws_transport.HaWebSocketSession.connect", side_effect=fake_connect):
        payload = reader(
            "http://127.0.0.1:18080",
            "recorded-lab-token",
            limit=1000,
        )
    return payload, connection


def test_recorded_entity_registry_is_consumed_through_the_real_transport() -> None:
    payload, connection = _read(_do_get_entity_registry_remote, "config/entity_registry/list")
    recorded = _WS["config/entity_registry/list"]

    assert payload["source"] == "home_assistant_websocket"
    assert payload["_meta"]["source_state"] == "complete"
    assert payload["_meta"]["complete"] is True
    assert payload["_meta"]["total_count"] == len(recorded)
    assert payload["total_entities"] == len(recorded)
    assert [item["entity_id"] for item in payload["entities"]] == [
        item["entity_id"] for item in recorded
    ]
    assert "aliases" in payload["entities"][0]
    assert [frame["type"] for frame in connection.sent[1:]] == ["config/entity_registry/list"]
    assert connection.closed is True


def test_recorded_device_registry_is_consumed_through_the_real_transport() -> None:
    payload, connection = _read(_do_get_device_registry_remote, "config/device_registry/list")
    recorded = _WS["config/device_registry/list"]

    assert payload["_meta"]["source_state"] == "complete"
    assert payload["_meta"]["total_count"] == len(recorded)
    assert [item["id"] for item in payload["devices"]] == [item["id"] for item in recorded]
    assert connection.closed is True


def test_recorded_area_registry_normalizes_area_id_to_id() -> None:
    payload, connection = _read(_do_get_area_registry_remote, "config/area_registry/list")
    recorded = _WS["config/area_registry/list"]

    assert payload["_meta"]["source_state"] == "complete"
    assert payload["_meta"]["total_count"] == len(recorded)
    assert [item["id"] for item in payload["areas"]] == [item["area_id"] for item in recorded]
    assert payload["areas"][0]["floor_id"] == recorded[0]["floor_id"]
    assert connection.closed is True


@pytest.mark.parametrize(
    ("reader", "command"),
    [
        (_do_get_entity_registry_remote, "config/entity_registry/list"),
        (_do_get_device_registry_remote, "config/device_registry/list"),
        (_do_get_area_registry_remote, "config/area_registry/list"),
    ],
)
def test_recorded_denial_surfaces_as_a_typed_remote_error(reader, command) -> None:
    with pytest.raises(WebSocketRemoteError) as excinfo:
        _read(reader, command, deny=command)

    assert excinfo.value.code == "REMOTE_ERROR"
    assert excinfo.value.remote_code == "unauthorized"
