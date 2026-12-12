"""Regression tests for registry reads over local storage and the HA WebSocket API."""

import asyncio
import json
import time
from unittest.mock import patch

import pytest

from tools.storage import register_storage_tools
from tools.ws_transport import WebSocketAuthError


@pytest.fixture
def config_path(tmp_path) -> str:
    return str(tmp_path)


@pytest.fixture
def mock_mcp():
    class MockMCP:
        def __init__(self):
            self._tools = {}

        def tool(self):
            def decorator(func):
                self._tools[func.__name__] = func
                return func

            return decorator

    return MockMCP()


def _registry(entities=None, devices=None, areas=None):
    return {
        "core.entity_registry": {"data": {"entities": entities or []}},
        "core.device_registry": {"data": {"devices": devices or []}},
        "core.area_registry": {"data": {"areas": areas or []}},
    }


def _entity(entity_id: str) -> dict:
    return {"entity_id": entity_id, "name": entity_id, "platform": "mqtt"}


def _device(device_id: str) -> dict:
    return {"id": device_id, "name": device_id}


def _area(area_id: str) -> dict:
    return {"id": area_id, "name": area_id}


class FakeSession:
    """Minimal stand-in for HaWebSocketSession."""

    def __init__(self, result=None, error: Exception | None = None):
        self.result = result
        self.error = error
        self.commands: list[str] = []
        self.closed = False

    def request(self, command, payload=None):
        self.commands.append(command)
        if self.error is not None:
            raise self.error
        return self.result

    def close(self):
        self.closed = True


def _register(mock_mcp, config_path, ha_url=None, ha_token=None):
    register_storage_tools(mock_mcp, config_path, ha_url, ha_token)
    return mock_mcp._tools


class TestPaginationValidation:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("limit", "offset", "message"),
        [
            (0, 0, "limit must be at least 1"),
            (-1, 0, "limit must be at least 1"),
            (1001, 0, "limit must not exceed 1000"),
            (200, -1, "offset must be at least 0"),
            (True, 0, "limit must be an integer"),
            (200, False, "offset must be an integer"),
        ],
    )
    async def test_invalid_page_is_rejected_before_io(
        self, mock_mcp, config_path, limit, offset, message
    ):
        def _must_not_read(*args, **kwargs):
            raise AssertionError("registry must not be read for invalid pagination")

        with patch("tools.storage.load_registry", side_effect=_must_not_read):
            tools = _register(mock_mcp, config_path)
            data = json.loads(await tools["get_entity_registry"](limit=limit, offset=offset))

        assert data["success"] is False
        assert message in data["error"]

    @pytest.mark.asyncio
    async def test_invalid_page_is_rejected_before_websocket_io(self, mock_mcp, config_path):
        with patch("tools.ws_transport.HaWebSocketSession.connect") as connect:
            tools = _register(mock_mcp, config_path, "http://ha", "token")
            data = json.loads(await tools["get_area_registry"](limit=0))
        assert data["success"] is False
        assert "limit must be at least 1" in data["error"]
        connect.assert_not_called()


class TestLocalRegistrySemantics:
    @pytest.mark.asyncio
    async def test_source_and_counts(self, mock_mcp, config_path):
        payload = _registry(entities=[_entity("sensor.one"), _entity("sensor.two")])
        with patch(
            "tools.storage.load_registry", side_effect=lambda n, p, use_cache=True: payload[n]
        ):
            tools = _register(mock_mcp, config_path)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is True
        assert data["source"] == "local_storage"
        assert data["total_entities"] == 2
        assert data["returned_entities"] == 2
        assert data["_meta"]["total_count"] == 2
        assert data["_meta"]["has_more"] is False
        assert data["_meta"]["next_offset"] is None
        assert data["_meta"]["limit"] == 200
        assert data["_meta"]["offset"] == 0
        assert data["entities"][0]["aliases"] == []

    @pytest.mark.asyncio
    async def test_middle_and_last_page_progress(self, mock_mcp, config_path):
        payload = _registry(entities=[_entity(f"sensor.{i}") for i in range(5)])
        with patch(
            "tools.storage.load_registry", side_effect=lambda n, p, use_cache=True: payload[n]
        ):
            tools = _register(mock_mcp, config_path)
            middle = json.loads(await tools["get_entity_registry"](limit=2, offset=2))
            last = json.loads(await tools["get_entity_registry"](limit=2, offset=4))

        assert middle["total_entities"] == 2
        assert middle["_meta"]["total_count"] == 5
        assert middle["_meta"]["has_more"] is True
        assert middle["_meta"]["next_offset"] == 4
        assert last["total_entities"] == 1
        assert last["_meta"]["has_more"] is False
        assert last["_meta"]["next_offset"] is None

    @pytest.mark.asyncio
    async def test_offset_beyond_range_returns_empty_page(self, mock_mcp, config_path):
        payload = _registry(areas=[_area("kitchen"), _area("office")])
        with patch(
            "tools.storage.load_registry", side_effect=lambda n, p, use_cache=True: payload[n]
        ):
            tools = _register(mock_mcp, config_path)
            data = json.loads(await tools["get_area_registry"](limit=10, offset=50))

        assert data["success"] is True
        assert data["total_areas"] == 0
        assert data["areas"] == []
        assert data["_meta"]["total_count"] == 2
        assert data["_meta"]["has_more"] is False

    @pytest.mark.asyncio
    async def test_empty_registry_is_success(self, mock_mcp, config_path):
        payload = _registry()
        with patch(
            "tools.storage.load_registry", side_effect=lambda n, p, use_cache=True: payload[n]
        ):
            tools = _register(mock_mcp, config_path)
            data = json.loads(await tools["get_device_registry"]())

        assert data["success"] is True
        assert data["total_devices"] == 0
        assert data["_meta"]["total_count"] == 0
        assert data["_meta"]["has_more"] is False

    @pytest.mark.asyncio
    async def test_malformed_entries_are_skipped_and_reported(self, mock_mcp, config_path):
        payload = _registry(devices=[_device("dev1"), "not-a-record", 42])
        with patch(
            "tools.storage.load_registry", side_effect=lambda n, p, use_cache=True: payload[n]
        ):
            tools = _register(mock_mcp, config_path)
            data = json.loads(await tools["get_device_registry"]())

        assert data["success"] is True
        assert data["total_devices"] == 1
        assert data["_meta"]["skipped_entries"] == 2

    @pytest.mark.asyncio
    async def test_non_list_registry_payload_is_an_error(self, mock_mcp, config_path):
        payload = {"core.entity_registry": {"data": {"entities": {"unexpected": True}}}}
        with patch(
            "tools.storage.load_registry", side_effect=lambda n, p, use_cache=True: payload[n]
        ):
            tools = _register(mock_mcp, config_path)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert "Unexpected entity registry response" in data["error"]

    @pytest.mark.asyncio
    async def test_area_identifier_is_normalized(self, mock_mcp, config_path):
        payload = _registry(areas=[{"id": "kitchen", "name": "Kitchen"}])
        with patch(
            "tools.storage.load_registry", side_effect=lambda n, p, use_cache=True: payload[n]
        ):
            tools = _register(mock_mcp, config_path)
            data = json.loads(await tools["get_area_registry"]())

        assert data["areas"][0]["id"] == "kitchen"


class TestRemoteRegistrySemantics:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_name", "command", "field"),
        [
            ("get_entity_registry", "config/entity_registry/list", "entities"),
            ("get_device_registry", "config/device_registry/list", "devices"),
            ("get_area_registry", "config/area_registry/list", "areas"),
        ],
    )
    async def test_each_registry_uses_its_read_command(
        self, mock_mcp, config_path, tool_name, command, field
    ):
        session = FakeSession(result=[])
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, config_path, "http://ha", "token")
            data = json.loads(await tools[tool_name]())

        assert data["success"] is True
        assert data["source"] == "home_assistant_websocket"
        assert session.commands == [command]
        assert session.closed is True
        assert data[field] == []

    @pytest.mark.asyncio
    async def test_only_read_list_commands_are_issued(self, mock_mcp, config_path):
        session = FakeSession(result=[])
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, config_path, "http://ha", "token")
            await tools["get_entity_registry"]()
            await tools["get_device_registry"]()
            await tools["get_area_registry"]()

        assert set(session.commands) == {
            "config/entity_registry/list",
            "config/device_registry/list",
            "config/area_registry/list",
        }
        assert all(command.endswith("/list") for command in session.commands)

    @pytest.mark.asyncio
    async def test_area_records_use_upstream_area_id_as_id(self, mock_mcp, config_path):
        upstream = [
            {
                "area_id": "area_1",
                "name": "Living Room",
                "aliases": ["lounge"],
                "icon": None,
                "picture": None,
                "floor_id": "floor_1",
                "labels": [],
                "created_at": 0.0,
            }
        ]
        session = FakeSession(result=upstream)
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, config_path, "http://ha", "token")
            data = json.loads(await tools["get_area_registry"]())

        assert data["areas"][0]["id"] == "area_1"
        assert data["areas"][0]["floor_id"] == "floor_1"
        assert data["_meta"]["total_count"] == 1

    @pytest.mark.asyncio
    async def test_malformed_upstream_entries_are_skipped(self, mock_mcp, config_path):
        session = FakeSession(result=[{"entity_id": "sensor.one"}, "garbage", None])
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, config_path, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["total_entities"] == 1
        assert data["_meta"]["skipped_entries"] == 2

    @pytest.mark.asyncio
    async def test_non_list_upstream_response_is_an_error(self, mock_mcp, config_path):
        session = FakeSession(result={"entity_id": "sensor.one"})
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, config_path, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert "Unexpected entity registry response" in data["error"]


class TestRemoteFailureSemantics:
    @pytest.mark.asyncio
    async def test_authentication_failure_does_not_fall_back_to_local(self, mock_mcp, config_path):
        def _must_not_read(*args, **kwargs):
            raise AssertionError("local fallback must not run when live read fails")

        session = FakeSession(error=WebSocketAuthError("Home Assistant rejected the token"))
        with (
            patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session),
            patch("tools.storage.load_registry", side_effect=_must_not_read),
        ):
            tools = _register(mock_mcp, config_path, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert "rejected the token" in data["error"]
        assert session.closed is True

    @pytest.mark.asyncio
    async def test_connection_is_closed_when_the_command_fails(self, mock_mcp, config_path):
        session = FakeSession(error=RuntimeError("command failed"))
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, config_path, "http://ha", "token")
            data = json.loads(await tools["get_device_registry"]())

        assert data["success"] is False
        assert session.closed is True

    @pytest.mark.asyncio
    async def test_synthetic_token_is_never_echoed(self, mock_mcp, config_path):
        token = "synthetic-token-abc123"
        session = FakeSession(error=WebSocketAuthError("Home Assistant rejected the token"))
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, config_path, "http://ha", token)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert token not in json.dumps(data)


class TestAsyncOffload:
    @pytest.mark.asyncio
    async def test_blocking_websocket_read_does_not_block_the_event_loop(
        self, mock_mcp, config_path
    ):
        def slow_remote(ha_url, ha_token, limit=200, offset=0):
            time.sleep(0.3)
            return {
                "source": "home_assistant_websocket",
                "total_entities": 0,
                "returned_entities": 0,
                "entities": [],
                "_meta": {
                    "truncated": False,
                    "has_more": False,
                    "next_offset": None,
                    "total_count": 0,
                    "returned": 0,
                    "limit": limit,
                    "offset": offset,
                },
            }

        tools = _register(mock_mcp, config_path, "http://ha", "token")
        with patch("tools.storage._do_get_entity_registry_remote", side_effect=slow_remote):
            task = asyncio.create_task(tools["get_entity_registry"]())
            ticks = 0
            while not task.done():
                await asyncio.sleep(0.01)
                ticks += 1
            result = json.loads(await task)

        assert result["success"] is True
        assert ticks >= 5, "event loop stalled while the sync WebSocket read was running"

    @pytest.mark.asyncio
    async def test_blocking_local_read_does_not_block_the_event_loop(self, mock_mcp, config_path):
        def slow_local(config_path, limit=200, offset=0):
            time.sleep(0.3)
            return {
                "source": "local_storage",
                "total_entities": 0,
                "returned_entities": 0,
                "entities": [],
                "_meta": {
                    "truncated": False,
                    "has_more": False,
                    "next_offset": None,
                    "total_count": 0,
                    "returned": 0,
                    "limit": limit,
                    "offset": offset,
                },
            }

        tools = _register(mock_mcp, config_path)
        with patch("tools.storage._do_get_entity_registry", side_effect=slow_local):
            task = asyncio.create_task(tools["get_entity_registry"]())
            ticks = 0
            while not task.done():
                await asyncio.sleep(0.01)
                ticks += 1
            result = json.loads(await task)

        assert result["success"] is True
        assert ticks >= 5, "event loop stalled while the local read was running"
