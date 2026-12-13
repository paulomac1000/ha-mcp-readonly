"""Regression tests for registry reads over local storage and the HA WebSocket API."""

import asyncio
import json
import time
from unittest.mock import patch

import pytest

from tests.fixtures import (
    ENTITY_ID_BINARY_SENSOR,
    ENTITY_ID_LIGHT,
    MOCK_AREA_REGISTRY,
    MOCK_DEVICE_REGISTRY,
    MOCK_ENTITY_REGISTRY,
)
from tools.invocation import KERNEL
from tools.storage import (
    REGISTRY_COMMAND_TIMEOUT_S,
    REGISTRY_SESSION_DEADLINE_S,
    register_storage_tools,
)
from tools.utils import RegistryPayload
from tools.ws_transport import WebSocketAuthError

# Never touched: every storage read is mocked in this module, so the suite
# performs no filesystem I/O at all.
CONFIG_PATH = "/synthetic/ha-config"

_FIXTURE_ENTITIES = MOCK_ENTITY_REGISTRY["data"]["entities"]
_FIXTURE_DEVICES = MOCK_DEVICE_REGISTRY["data"]["devices"]
_FIXTURE_AREAS = MOCK_AREA_REGISTRY["data"]["areas"]


def _entity(entity_id: str = ENTITY_ID_LIGHT) -> dict:
    return next(dict(item) for item in _FIXTURE_ENTITIES if item["entity_id"] == entity_id)


def _device(device_id: str) -> dict:
    return next(dict(item) for item in _FIXTURE_DEVICES if item["id"] == device_id)


def _area(area_id: str) -> dict:
    return next(dict(item) for item in _FIXTURE_AREAS if item["id"] == area_id)


def _upstream_area(area_id: str) -> dict:
    """Adapt a local area fixture to the Home Assistant WebSocket representation."""
    record = _area(area_id)
    record["area_id"] = record.pop("id")
    return record


def _payload(list_key: str, records, *, present: bool = True) -> RegistryPayload:
    payload = RegistryPayload({"data": {list_key: records}})
    payload.present = present
    payload.readable = True
    return payload


def _unreadable_payload() -> RegistryPayload:
    payload = RegistryPayload()
    payload.present = True
    payload.readable = False
    return payload


def _missing_payload() -> RegistryPayload:
    payload = RegistryPayload()
    payload.present = False
    payload.readable = True
    return payload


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


def token_for_test() -> str:
    return "synthetic-token-remote-xyz789"


def _register(mock_mcp, ha_url=None, ha_token=None):
    register_storage_tools(mock_mcp, CONFIG_PATH, ha_url, ha_token)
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
    async def test_invalid_page_is_rejected_before_io(self, mock_mcp, limit, offset, message):
        def _must_not_read(*args, **kwargs):
            raise AssertionError("registry must not be read for invalid pagination")

        with patch("tools.storage.load_registry_with_status", side_effect=_must_not_read):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_entity_registry"](limit=limit, offset=offset))

        assert data["success"] is False
        assert message in data["error"]

    @pytest.mark.asyncio
    async def test_invalid_page_is_rejected_before_websocket_io(self, mock_mcp):
        with patch("tools.ws_transport.HaWebSocketSession.connect") as connect:
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_area_registry"](limit=0))
        assert data["success"] is False
        assert "limit must be at least 1" in data["error"]
        connect.assert_not_called()


class TestLocalSourceStates:
    @pytest.mark.asyncio
    async def test_complete_source(self, mock_mcp):
        payload = _payload("entities", [_entity(ENTITY_ID_LIGHT), _entity(ENTITY_ID_BINARY_SENSOR)])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is True
        assert data["source"] == "local_storage"
        assert data["total_entities"] == 2
        assert data["returned_entities"] == 2
        assert data["_meta"]["total_count"] == 2
        assert data["_meta"]["source_state"] == "complete"
        assert data["_meta"]["complete"] is True
        assert data["_meta"]["has_more"] is False
        assert data["_meta"]["next_offset"] is None

    @pytest.mark.asyncio
    async def test_valid_empty_registry_is_not_missing(self, mock_mcp):
        payload = _payload("devices", [])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_device_registry"]())

        assert data["success"] is True
        assert data["total_devices"] == 0
        assert data["_meta"]["source_state"] == "empty"
        assert data["_meta"]["complete"] is True

    @pytest.mark.asyncio
    async def test_missing_source_is_reported_as_missing_not_empty(self, mock_mcp):
        with patch(
            "tools.storage.load_registry_with_status", return_value=(_missing_payload(), True)
        ):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is True
        assert data["total_entities"] == 0
        assert data["_meta"]["source_state"] == "missing"
        assert data["_meta"]["complete"] is False

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("tool_name", "field"),
        [
            ("get_entity_registry", "entities"),
            ("get_device_registry", "devices"),
            ("get_area_registry", "areas"),
        ],
    )
    async def test_unreadable_source_fails_closed_for_every_registry(
        self, mock_mcp, tool_name, field
    ):
        with patch(
            "tools.storage.load_registry_with_status",
            return_value=(_unreadable_payload(), False),
        ):
            tools = _register(mock_mcp)
            data = json.loads(await tools[tool_name]())

        assert data["success"] is False
        assert "could not be read" in data["error"]
        assert field not in data

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "tool_name",
        ["get_entity_registry", "get_device_registry", "get_area_registry"],
    )
    async def test_structurally_unexpected_payload_fails_closed(self, mock_mcp, tool_name):
        payload = RegistryPayload({"data": {}})
        payload.present = True
        payload.readable = True
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools[tool_name]())

        assert data["success"] is False
        assert "Unexpected" in data["error"]

    @pytest.mark.asyncio
    async def test_partial_source_reports_partial_state(self, mock_mcp):
        payload = _payload("entities", [_entity(ENTITY_ID_LIGHT), "not-a-record"])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is True
        assert data["total_entities"] == 1
        assert data["_meta"]["source_state"] == "partial"
        assert data["_meta"]["complete"] is False
        assert data["_meta"]["skipped_entries"] == 1

    @pytest.mark.asyncio
    async def test_middle_and_last_page_progress(self, mock_mcp):
        records = [_entity(item["entity_id"]) for item in _FIXTURE_ENTITIES]
        payload = _payload("entities", records)
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            middle = json.loads(await tools["get_entity_registry"](limit=2, offset=2))
            last = json.loads(await tools["get_entity_registry"](limit=2, offset=6))

        assert middle["total_entities"] == 2
        assert middle["_meta"]["total_count"] == len(records)
        assert middle["_meta"]["has_more"] is True
        assert middle["_meta"]["next_offset"] == 4
        assert last["total_entities"] == 1
        assert last["_meta"]["has_more"] is False
        assert last["_meta"]["next_offset"] is None

    @pytest.mark.asyncio
    async def test_offset_beyond_range_returns_empty_page(self, mock_mcp):
        payload = _payload("areas", [_area("living_room"), _area("office")])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_area_registry"](limit=10, offset=50))

        assert data["success"] is True
        assert data["total_areas"] == 0
        assert data["areas"] == []
        assert data["_meta"]["total_count"] == 2
        assert data["_meta"]["has_more"] is False

    @pytest.mark.asyncio
    async def test_local_area_identifier_is_normalized(self, mock_mcp):
        payload = _payload("areas", [_area("living_room")])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_area_registry"]())

        assert data["areas"][0]["id"] == "living_room"


class TestRecordIdentity:
    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "invalid",
        [
            {},
            {"entity_id": None},
            {"entity_id": ""},
            {"entity_id": 42},
            "not-a-record",
            None,
        ],
    )
    async def test_entity_records_without_identity_are_skipped(self, mock_mcp, invalid):
        payload = _payload("entities", [_entity(ENTITY_ID_LIGHT), invalid])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is True
        assert data["total_entities"] == 1
        assert data["entities"][0]["entity_id"] == ENTITY_ID_LIGHT
        assert data["_meta"]["skipped_entries"] == 1
        assert data["_meta"]["source_state"] == "partial"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("invalid", [{}, {"id": None}, {"id": ""}, {"id": 7}])
    async def test_device_records_without_identity_are_skipped(self, mock_mcp, invalid):
        payload = _payload("devices", [_device("zigbee_hub_device_001"), invalid])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_device_registry"]())

        assert data["success"] is True
        assert data["total_devices"] == 1
        assert data["_meta"]["skipped_entries"] == 1

    @pytest.mark.asyncio
    async def test_area_records_without_identity_are_skipped(self, mock_mcp):
        without_id = dict(_area("office"))
        without_id.pop("id")
        payload = _payload("areas", [_area("living_room"), without_id])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_area_registry"]())

        assert data["success"] is True
        assert data["total_areas"] == 1
        assert data["areas"][0]["id"] == "living_room"
        assert data["_meta"]["skipped_entries"] == 1

    @pytest.mark.asyncio
    async def test_all_unusable_records_fail_closed(self, mock_mcp):
        payload = _payload("entities", [{}, {"entity_id": None}, "garbage"])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert "no usable records" in data["error"]

    @pytest.mark.asyncio
    async def test_pagination_counts_only_usable_records(self, mock_mcp):
        records = [_entity(ENTITY_ID_LIGHT), {}, _entity(ENTITY_ID_BINARY_SENSOR), "garbage"]
        payload = _payload("entities", records)
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_entity_registry"](limit=1, offset=1))

        assert data["success"] is True
        assert data["_meta"]["total_count"] == 2
        assert data["total_entities"] == 1
        assert data["_meta"]["skipped_entries"] == 2
        assert data["_meta"]["has_more"] is False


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
    async def test_each_registry_uses_its_read_command(self, mock_mcp, tool_name, command, field):
        session = FakeSession(result=[])
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools[tool_name]())

        assert data["success"] is True
        assert data["source"] == "home_assistant_websocket"
        assert data["_meta"]["source_state"] == "empty"
        assert data["_meta"]["complete"] is True
        assert session.commands == [command]
        assert session.closed is True
        assert data[field] == []

    @pytest.mark.asyncio
    async def test_only_read_list_commands_are_issued(self, mock_mcp):
        session = FakeSession(result=[])
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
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
    async def test_upstream_area_id_is_exposed_as_id(self, mock_mcp):
        session = FakeSession(result=[_upstream_area("living_room")])
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_area_registry"]())

        assert data["areas"][0]["id"] == "living_room"
        assert data["_meta"]["source_state"] == "complete"

    @pytest.mark.asyncio
    async def test_remote_partial_state_counts_unusable_records(self, mock_mcp):
        session = FakeSession(result=[_entity(ENTITY_ID_LIGHT), {"entity_id": None}, "garbage"])
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["total_entities"] == 1
        assert data["_meta"]["source_state"] == "partial"
        assert data["_meta"]["skipped_entries"] == 2

    @pytest.mark.asyncio
    async def test_non_list_upstream_response_is_an_error(self, mock_mcp):
        session = FakeSession(result={"entity_id": ENTITY_ID_LIGHT})
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert "Unexpected entity registry response" in data["error"]

    @pytest.mark.asyncio
    async def test_all_unusable_upstream_records_fail_closed(self, mock_mcp):
        session = FakeSession(result=[{}, "garbage"])
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_device_registry"]())

        assert data["success"] is False
        assert "no usable records" in data["error"]


class TestRemoteFailureSemantics:
    @pytest.mark.asyncio
    async def test_authentication_failure_does_not_fall_back_to_local(self, mock_mcp):
        def _must_not_read(*args, **kwargs):
            raise AssertionError("local fallback must not run when live read fails")

        session = FakeSession(error=WebSocketAuthError("Home Assistant rejected the token"))
        with (
            patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session),
            patch("tools.storage.load_registry_with_status", side_effect=_must_not_read),
        ):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert data["error"]["code"] == "AUTH_FAILED"
        assert "rejected" in data["error"]["message"]
        assert session.closed is True

    @pytest.mark.asyncio
    async def test_connection_is_closed_when_the_command_fails(self, mock_mcp):
        session = FakeSession(error=RuntimeError("command failed"))
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_device_registry"]())

        assert data["success"] is False
        assert session.closed is True

    @pytest.mark.asyncio
    async def test_synthetic_token_is_never_echoed(self, mock_mcp):
        token = "synthetic-token-abc123"
        # Worst case: a transport defect puts the credential into its message.
        session = FakeSession(error=WebSocketAuthError(f"invalid token {token}"))
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", token)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert data["error"]["code"] == "AUTH_FAILED"
        assert token not in json.dumps(data)
        assert "invalid token" not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_remote_error_exposes_only_the_stable_code(self, mock_mcp):
        from tools.ws_transport import WebSocketRemoteError

        session = FakeSession(
            error=WebSocketRemoteError("unknown_command", f"echo {token_for_test()}")
        )
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert data["error"]["code"] == "REMOTE_ERROR"
        assert data["error"]["remote_code"] == "unknown_command"
        assert "echo" not in json.dumps(data)


class TestDeadlinePropagation:
    @pytest.mark.asyncio
    async def test_invocation_deadline_reaches_the_transport(self, mock_mcp):
        captured: dict = {}

        def fake_connect(ha_url, ha_token, **kwargs):
            captured.update(kwargs)
            return FakeSession(result=[])

        tools = _register(mock_mcp, "http://ha", "token")
        with patch("tools.ws_transport.HaWebSocketSession.connect", side_effect=fake_connect):
            result = await KERNEL.invoke_blocking_coroutine(
                "get_entity_registry", tools["get_entity_registry"], limit=2
            )

        assert json.loads(result)["success"] is True
        deadline = captured["deadline_monotonic"]
        assert deadline is not None, "invocation deadline was not propagated"
        remaining = deadline - time.monotonic()
        assert 0 < remaining <= 15.05
        limits = captured["limits"]
        assert limits.command_timeout_s == REGISTRY_COMMAND_TIMEOUT_S
        assert 0 < limits.session_deadline_s <= REGISTRY_SESSION_DEADLINE_S

    @pytest.mark.asyncio
    async def test_without_invocation_deadline_the_session_uses_its_own_budget(self, mock_mcp):
        captured: dict = {}

        def fake_connect(ha_url, ha_token, **kwargs):
            captured.update(kwargs)
            return FakeSession(result=[])

        tools = _register(mock_mcp, "http://ha", "token")
        with patch("tools.ws_transport.HaWebSocketSession.connect", side_effect=fake_connect):
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is True
        assert captured["deadline_monotonic"] is None
        assert captured["limits"].session_deadline_s == REGISTRY_SESSION_DEADLINE_S

    @pytest.mark.asyncio
    async def test_slow_registry_read_does_not_block_the_kernel_event_loop(self, mock_mcp):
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
                    "source_state": "empty",
                    "complete": True,
                },
            }

        tools = _register(mock_mcp, "http://ha", "token")
        with patch("tools.storage._do_get_entity_registry_remote", side_effect=slow_remote):
            task = asyncio.create_task(
                KERNEL.invoke_blocking_coroutine(
                    "get_entity_registry", tools["get_entity_registry"], limit=2
                )
            )
            ticks = 0
            while not task.done():
                await asyncio.sleep(0.01)
                ticks += 1
            result = json.loads(await task)

        assert result["success"] is True
        assert ticks >= 5, "invocation kernel event loop stalled during the registry read"


class TestWhitespaceIdentities:
    @pytest.mark.asyncio
    @pytest.mark.parametrize("blank", ["   ", "\t\n", " \u00a0 "])
    async def test_entity_blank_identity_is_skipped(self, mock_mcp, blank):
        payload = _payload("entities", [_entity(ENTITY_ID_LIGHT), {"entity_id": blank}])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is True
        assert data["total_entities"] == 1
        assert data["_meta"]["skipped_entries"] == 1
        assert data["_meta"]["source_state"] == "partial"

    @pytest.mark.asyncio
    async def test_device_blank_identity_is_skipped(self, mock_mcp):
        payload = _payload("devices", [_device("zigbee_hub_device_001"), {"id": "   "}])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_device_registry"]())

        assert data["total_devices"] == 1
        assert data["_meta"]["skipped_entries"] == 1

    @pytest.mark.asyncio
    async def test_area_blank_identities_are_skipped(self, mock_mcp):
        blank = dict(_area("office"))
        blank["id"] = "   "
        payload = _payload("areas", [_area("living_room"), blank])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_area_registry"]())

        assert data["total_areas"] == 1
        assert data["_meta"]["skipped_entries"] == 1

    @pytest.mark.asyncio
    async def test_blank_area_id_falls_back_to_valid_local_id(self, mock_mcp):
        record = dict(_area("office"))
        record["area_id"] = "   "
        payload = _payload("areas", [record])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_area_registry"]())

        assert data["total_areas"] == 1
        assert data["areas"][0]["id"] == "office"
        assert "skipped_entries" not in data["_meta"]

    @pytest.mark.asyncio
    async def test_all_blank_identities_fail_closed(self, mock_mcp):
        payload = _payload("entities", [{"entity_id": "   "}, {"entity_id": "\t"}])
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert "no usable records" in data["error"]

    @pytest.mark.asyncio
    async def test_remote_blank_identity_is_skipped(self, mock_mcp):
        session = FakeSession(result=[{"entity_id": ENTITY_ID_LIGHT}, {"entity_id": "  "}])
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["total_entities"] == 1
        assert data["_meta"]["skipped_entries"] == 1
        assert data["_meta"]["source_state"] == "partial"

    @pytest.mark.asyncio
    async def test_pagination_progresses_over_usable_records(self, mock_mcp):
        records = [
            _entity(ENTITY_ID_LIGHT),
            {"entity_id": "   "},
            _entity(ENTITY_ID_BINARY_SENSOR),
        ]
        payload = _payload("entities", records)
        with patch("tools.storage.load_registry_with_status", return_value=(payload, True)):
            tools = _register(mock_mcp)
            page = json.loads(await tools["get_entity_registry"](limit=1, offset=1))

        assert page["_meta"]["total_count"] == 2
        assert page["total_entities"] == 1
        assert page["_meta"]["has_more"] is False
        assert page["_meta"]["skipped_entries"] == 1


class TestRemoteCodeProjection:
    def _denial(self, code: object, message: str):
        from tools.ws_transport import WebSocketRemoteError

        return WebSocketRemoteError(code, message)  # type: ignore[arg-type]

    @pytest.mark.asyncio
    async def test_known_remote_code_is_preserved(self, mock_mcp):
        session = FakeSession(error=self._denial("unauthorized", "Admin required"))
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert data["error"]["code"] == "REMOTE_ERROR"
        assert data["error"]["remote_code"] == "unauthorized"
        assert "Admin required" not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_unknown_remote_code_is_dropped(self, mock_mcp):
        session = FakeSession(error=self._denial("synthetic-token-abc123", "boom"))
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert "remote_code" not in data["error"]
        assert "synthetic-token-abc123" not in json.dumps(data)

    @pytest.mark.asyncio
    async def test_secret_in_message_is_not_forwarded(self, mock_mcp):
        token = "synthetic-token-message-xyz"
        session = FakeSession(error=self._denial("unauthorized", f"echo {token}"))
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", token)
            data = json.loads(await tools["get_entity_registry"]())

        assert token not in json.dumps(data)
        assert "echo" not in json.dumps(data)
        assert data["error"]["remote_code"] == "unauthorized"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("bad_code", [42, ["x"], {"code": "unauthorized"}, None])
    async def test_unexpected_remote_code_type_is_dropped(self, mock_mcp, bad_code):
        session = FakeSession(error=self._denial(bad_code, "boom"))
        with patch("tools.ws_transport.HaWebSocketSession.connect", return_value=session):
            tools = _register(mock_mcp, "http://ha", "token")
            data = json.loads(await tools["get_entity_registry"]())

        assert data["success"] is False
        assert data["error"]["code"] == "REMOTE_ERROR"
        assert "remote_code" not in data["error"]
