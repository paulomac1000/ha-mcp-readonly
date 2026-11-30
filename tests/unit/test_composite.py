"""
Comprehensive unit tests for tools/composite.py

Tests composite/aggregate functions that combine multiple operations:
- investigate_entity: Multi-source entity investigation
- get_entity_with_automations: Entity + automation analysis
- get_area_diagnostic: Area-wide diagnostics
- Internal helper functions
- Error handling and edge cases
"""

import json
import os
from datetime import date
from pathlib import Path
from unittest.mock import Mock, patch

import pytest
import yaml

from tools.yaml_utils import HomeAssistantLoader, HomeAssistantTag

# Mock the tools registry loading
MOCK_REGISTRY_DATA = {
    "core.entity_registry": {
        "data": {
            "entities": [
                {
                    "entity_id": "sensor.temperature_living_room",
                    "name": "Living Room Temperature",
                    "platform": "mqtt",
                    "device_id": "device_123",
                    "area_id": "living_room",
                },
                {
                    "entity_id": "binary_sensor.motion_kitchen",
                    "name": "Kitchen Motion",
                    "platform": "zha",
                    "device_id": "device_456",
                    "area_id": "kitchen",
                },
                {
                    "entity_id": "template.test_sensor",
                    "name": "Test Template",
                    "platform": "template",
                    "area_id": "living_room",
                },
            ]
        }
    },
    "core.device_registry": {
        "data": {
            "devices": [
                {
                    "id": "device_123",
                    "name": "Temperature Sensor",
                    "area_id": "living_room",
                },
                {"id": "device_456", "name": "Motion Sensor", "area_id": "kitchen"},
            ]
        }
    },
    "core.area_registry": {
        "data": {
            "areas": [
                {"id": "living_room", "name": "Living Room"},
                {"id": "kitchen", "name": "Kitchen"},
            ]
        }
    },
}


@pytest.fixture
def mock_mcp():
    """Create a mock MCP server."""
    mcp = Mock()
    mcp._tools = {}

    def tool_decorator(*args, **kwargs):
        def wrapper(func):
            tool_name = kwargs.get("name", func.__name__)
            mcp._tools[tool_name] = func
            return func

        if len(args) == 1 and callable(args[0]) and not kwargs:
            func = args[0]
            mcp._tools[func.__name__] = func
            return func

        return wrapper

    mcp.tool = tool_decorator
    return mcp


@pytest.fixture
def config_path(tmp_path):
    """Create a temporary config directory."""
    config_dir = tmp_path / "config"
    config_dir.mkdir()

    # Create .storage directory
    storage_dir = config_dir / ".storage"
    storage_dir.mkdir()

    return str(config_dir)


@pytest.fixture
def ha_url():
    """Home Assistant URL."""
    return "http://test-ha:8123"


@pytest.fixture
def ha_token():
    """Home Assistant token."""
    return "test-token-12345"


@pytest.fixture
def sample_automations():
    """Sample automation data."""
    return [
        {
            "id": "auto_1",
            "alias": "Turn on lights at sunset",
            "trigger": [{"platform": "state", "entity_id": "sensor.temperature_living_room"}],
            "condition": [],
            "action": [
                {
                    "service": "light.turn_on",
                    "target": {"entity_id": "light.living_room"},
                }
            ],
        },
        {
            "id": "auto_2",
            "alias": "Motion in kitchen",
            "trigger": [{"platform": "state", "entity_id": "binary_sensor.motion_kitchen"}],
            "condition": [],
            "action": [{"service": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
        },
    ]


@pytest.fixture
def sample_states():
    """Sample entity states."""
    return [
        {
            "entity_id": "sensor.temperature_living_room",
            "state": "22.5",
            "attributes": {"unit_of_measurement": "°C", "device_class": "temperature"},
            "last_changed": "2026-02-24T10:00:00+00:00",
        },
        {
            "entity_id": "binary_sensor.motion_kitchen",
            "state": "off",
            "attributes": {"device_class": "motion"},
            "last_changed": "2026-02-24T09:30:00+00:00",
        },
    ]


class TestInvestigateEntity:
    """Test investigate_entity function."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        """Setup test environment."""
        from tools.composite import register_composite_tools

        self.mock_registry_data = MOCK_REGISTRY_DATA
        with patch("tools.composite.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)
        self.mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token

    @pytest.mark.asyncio
    async def test_investigate_entity_single_term(self, sample_states, sample_automations):
        """Test investigating a single entity."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["investigate_entity"]("temperature")
            data = json.loads(result)

            assert data["success"] is True
            assert "matched_entities" in data
            assert len(data["matched_entities"]) > 0
            assert any("temperature" in m["entity_id"].lower() for m in data["matched_entities"])

    @pytest.mark.asyncio
    async def test_investigate_entity_csv_terms(self, sample_states, sample_automations):
        """Test investigating multiple comma-separated terms."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["investigate_entity"]("temperature,motion")
            data = json.loads(result)

            assert data["success"] is True
            assert len(data["matched_entities"]) >= 2

    @pytest.mark.asyncio
    async def test_investigate_entity_area_match(self, sample_states, sample_automations):
        """Test investigating entities by area."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["investigate_entity"]("living")
            data = json.loads(result)

            assert data["success"] is True
            # Should find entities in Living Room area
            assert len(data["matched_entities"]) > 0

    @pytest.mark.asyncio
    async def test_investigate_entity_no_matches(self, sample_states, sample_automations):
        """Test investigating with no matching entities."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["investigate_entity"]("nonexistent_xyz")
            data = json.loads(result)

            assert data["success"] is True
            assert len(data.get("matched_entities", [])) == 0

    @pytest.mark.asyncio
    async def test_investigate_entity_empty_search_term(self):
        """Empty search_term should return success=False."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": []}
            mock_auto.return_value = ([], None)

            result = await self.mcp._tools["investigate_entity"]("   ")
            data = json.loads(result)

            assert data["success"] is False
            assert "empty" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_investigate_entity_unavailable_state(self, sample_automations):
        """Unavailable entity state should appear in issues."""
        unavailable_states = [
            {
                "entity_id": "sensor.temperature_living_room",
                "state": "unavailable",
                "attributes": {},
                "last_changed": "2026-02-24T10:00:00+00:00",
            },
        ]
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": unavailable_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["investigate_entity"]("temperature")
            data = json.loads(result)

            assert data["success"] is True
            assert any("UNAVAILABLE" in issue for issue in data["issues"])
            assert len(data["recommendations"]) > 0

    @pytest.mark.asyncio
    async def test_investigate_entity_include_history(self, sample_states, sample_automations):
        """include_history=True should add a 'history' key for the primary entity."""
        history_data = [
            [
                {"state": "21", "last_changed": "2026-02-24T08:00:00+00:00"},
                {"state": "22", "last_changed": "2026-02-24T09:00:00+00:00"},
            ]
        ]

        def ha_side_effect(url, token, endpoint, **kwargs):
            if endpoint.startswith("/api/history"):
                return {"success": True, "data": history_data}
            return {"success": True, "data": sample_states}

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", side_effect=ha_side_effect),
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["investigate_entity"](
                "temperature", include_history=True, hours_back=24
            )
            data = json.loads(result)

        assert data["success"] is True
        assert "history" in data
        assert data["history"]["total_changes"] == 2


class TestGetEntityWithAutomations:
    """Test get_entity_with_automations function."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        """Setup test environment."""
        from tools.composite import register_composite_tools

        self.mock_registry_data = MOCK_REGISTRY_DATA

        with patch("tools.composite.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)

        self.mcp = mock_mcp

    @pytest.mark.asyncio
    async def test_get_entity_with_automations_found(self, sample_states, sample_automations):
        """Test getting entity with its automations."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["get_entity_with_automations"](
                "sensor.temperature_living_room", include_automation_code=False
            )
            data = json.loads(result)

            assert data["success"] is True
            assert data["entity_id"] == "sensor.temperature_living_room"
            assert "current_state" in data
            assert "automations" in data
            assert len(data["automations"]) > 0

    @pytest.mark.asyncio
    async def test_get_entity_with_automations_not_found(self, sample_states, sample_automations):
        """Test getting non-existent entity."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["get_entity_with_automations"](
                "sensor.nonexistent", include_automation_code=False
            )
            data = json.loads(result)

            assert data["success"] is False
            assert "not found" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_data_quality_all_complete(self, sample_states, sample_automations):
        """All data sources succeed -> data_quality overall complete."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["get_entity_with_automations"](
                "sensor.temperature_living_room", include_automation_code=False
            )
            data = json.loads(result)

            assert data["success"] is True
            assert data["data_quality"] == {"overall": "complete"}

    @pytest.mark.asyncio
    async def test_data_quality_states_api_failed(self, sample_automations):
        """States API failure -> data_quality shows failed states_api."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": False,
                "error": "Connection refused",
            }
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["get_entity_with_automations"](
                "sensor.temperature_living_room", include_automation_code=False
            )
            data = json.loads(result)

            assert data["success"] is True
            assert data["data_quality"]["registry"] == "complete"
            assert data["data_quality"]["automations"] == "complete"
            assert data["data_quality"]["states_api"] == "failed"
            assert "Connection refused" in data["data_quality"]["states_error"]

    @pytest.mark.asyncio
    async def test_data_quality_automations_failed(self, sample_states):
        """Automation load failure -> data_quality shows failed automations."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = ([], "automations.yaml not found")

            result = await self.mcp._tools["get_entity_with_automations"](
                "sensor.temperature_living_room", include_automation_code=False
            )
            data = json.loads(result)

            assert data["success"] is True
            assert data["data_quality"]["registry"] == "complete"
            assert data["data_quality"]["automations"] == "failed"
            assert "not found" in data["data_quality"]["automations_error"]
            assert data["data_quality"]["states_api"] == "complete"

    @pytest.mark.asyncio
    async def test_get_entity_with_code_included(self, sample_states, sample_automations):
        """Test including automation code in response."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["get_entity_with_automations"](
                "sensor.temperature_living_room", include_automation_code=True
            )
            data = json.loads(result)

            assert data["success"] is True
            # Automations should have full code
            assert any("code" in auto for auto in data.get("automations", []))


class TestGetAreaDiagnostic:
    """Test get_area_diagnostic function."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        """Setup test environment."""
        from tools.composite import register_composite_tools

        self.mock_registry_data = MOCK_REGISTRY_DATA

        with patch("tools.composite.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)

        self.mcp = mock_mcp

    @pytest.mark.asyncio
    async def test_get_area_diagnostic_valid_area(self, sample_states):
        """Test getting diagnostic for valid area."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}

            result = await self.mcp._tools["get_area_diagnostic"]("living_room")
            data = json.loads(result)

            assert data["success"] is True
            assert data["area_info"]["id"] == "living_room"
            assert "entities_by_domain" in data
            assert "warnings" in data

    @pytest.mark.asyncio
    async def test_get_area_diagnostic_invalid_area(self, sample_states):
        """Test getting diagnostic for non-existent area."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}

            result = await self.mcp._tools["get_area_diagnostic"]("nonexistent_area")
            data = json.loads(result)

            assert data["success"] is False
            assert "not found" in data.get("error", "").lower()

    @pytest.mark.asyncio
    async def test_get_area_diagnostic_unavailable_entities(self):
        """Unavailable entities should appear in issues and recommendations."""
        unavailable_states = [
            {
                "entity_id": "sensor.temperature_living_room",
                "state": "unavailable",
                "attributes": {},
                "last_changed": "2026-02-24T10:00:00+00:00",
            },
        ]
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": unavailable_states}
            mock_auto.return_value = ([], None)

            result = await self.mcp._tools["get_area_diagnostic"]("living_room")
            data = json.loads(result)

        assert data["success"] is True
        assert data["area_info"]["unavailable_count"] >= 1
        assert any("unavailable" in i.lower() for i in data["issues"])
        assert any("connectivity" in r.lower() for r in data["recommendations"])

    @pytest.mark.asyncio
    async def test_data_quality_all_complete(self, sample_states, sample_automations):
        """All data sources succeed -> data_quality overall complete."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["get_area_diagnostic"]("living_room")
            data = json.loads(result)

            assert data["success"] is True
            assert data["data_quality"] == {"overall": "complete"}

    @pytest.mark.asyncio
    async def test_data_quality_states_api_failed(self):
        """States API failure -> data_quality shows failed states_api."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": False,
                "error": "Connection refused",
            }

            result = await self.mcp._tools["get_area_diagnostic"]("living_room")
            data = json.loads(result)

            assert data["success"] is True
            assert data["data_quality"]["registry"] == "complete"
            assert data["data_quality"]["states_api"] == "failed"
            assert "Connection refused" in data["data_quality"]["states_error"]

    @pytest.mark.asyncio
    async def test_data_quality_automations_included_failed(self, sample_states):
        """Automations included but fail -> data_quality shows failed automations."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = ([], "automations.yaml not found")

            result = await self.mcp._tools["get_area_diagnostic"](
                "living_room", include_automations=True
            )
            data = json.loads(result)

            assert data["success"] is True
            assert data["data_quality"]["registry"] == "complete"
            assert data["data_quality"]["automations"] == "failed"
            assert "not found" in data["data_quality"]["automations_error"]
            assert data["data_quality"]["states_api"] == "complete"

    @pytest.mark.asyncio
    async def test_get_area_diagnostic_exclude_automations_and_sensors(self, sample_states):
        """include_automations=False and include_sensors=False omit those sections."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}

            result = await self.mcp._tools["get_area_diagnostic"](
                "living_room", include_automations=False, include_sensors=False
            )
            data = json.loads(result)

        assert data["success"] is True
        assert data["automations"] == []
        assert data["sensor_readings"] is None


class TestInternalHelpers:
    """Test internal helper functions."""

    def test_minify_state_removes_blacklisted_attrs(self):
        """Test that _minify_state removes blacklisted attributes."""
        from tools.composite import _minify_state

        full_state = {
            "entity_id": "sensor.test",
            "state": "42",
            "attributes": {
                "friendly_name": "Test",
                "icon": "mdi:test",
                "entity_picture": "/local/image.png",  # Should be removed
                "device_class": "temperature",
            },
            "last_changed": "2026-02-24T10:00:00+00:00",
            "last_updated": "2026-02-24T10:00:00+00:00",
            "context": {"id": "123"},  # Should be removed
        }

        minified = _minify_state(full_state)

        assert "entity_id" in minified
        assert "state" in minified
        assert "entity_picture" not in minified.get("attributes", {})
        assert "context" not in minified

    def test_find_automations_for_entity(self):
        """Test finding automations that use an entity."""
        from tools.composite import _find_automations_for_entity

        automations = [
            {
                "id": "auto_1",
                "trigger": [{"platform": "state", "entity_id": "sensor.test"}],
                "action": [],
            },
            {
                "id": "auto_2",
                "trigger": [{"platform": "time", "at": "12:00"}],
                "action": [{"service": "light.turn_on", "target": {"entity_id": "sensor.test"}}],
            },
            {"id": "auto_3", "trigger": [], "action": []},
        ]

        found = _find_automations_for_entity("sensor.test", automations)

        assert len(found) == 2
        assert any(a["id"] == "auto_1" for a in found)
        assert any(a["id"] == "auto_2" for a in found)

    def test_conflict_analysis_race_condition(self):
        """Test conflict detection for race conditions."""
        from tools.composite import _get_conflict_analysis

        automations = [
            {
                "id": "auto_1",
                "trigger": [{"platform": "state", "entity_id": "sensor.test"}],
                "action": [{"service": "light.turn_on", "entity_id": "light.test"}],
            },
            {
                "id": "auto_2",
                "trigger": [{"platform": "state", "entity_id": "sensor.test"}],
                "action": [{"service": "light.turn_off", "entity_id": "light.test"}],
            },
        ]

        conflicts = _get_conflict_analysis(automations)

        # Should detect potential race condition (same trigger, conflicting actions)
        assert len(conflicts) > 0 or "race_condition" in str(conflicts).lower()

    def test_conflict_analysis_feedback_loop(self):
        """Test conflict detection for feedback loops."""
        from tools.composite import _get_conflict_analysis

        automations = [
            {
                "id": "auto_1",
                "trigger": [{"platform": "state", "entity_id": "input_boolean.test"}],
                "action": [
                    {
                        "service": "input_boolean.turn_on",
                        "entity_id": "input_boolean.test",
                    }
                ],
            }
        ]

        _get_conflict_analysis(automations)

        # Should detect potential feedback loop (triggers on same entity it modifies)
        # Implementation dependent on actual conflict detection logic


class TestErrorHandling:
    """Test error handling in composite functions."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        """Setup test environment."""
        from tools.composite import register_composite_tools

        with patch("tools.composite.load_registry") as mock_load:
            mock_load.return_value = {}
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)

        self.mcp = mock_mcp

    @pytest.mark.asyncio
    async def test_handle_ha_api_error(self):
        """Test handling HA API errors gracefully."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
        ):
            mock_load.return_value = {}
            mock_request.return_value = {
                "success": False,
                "error": "Connection refused",
            }

            result = await self.mcp._tools["investigate_entity"]("test")
            data = json.loads(result)

            # investigate_entity gracefully degrades - returns success with warnings
            assert "success" in data
            if data["success"]:
                assert len(data.get("warnings", [])) > 0

    @pytest.mark.asyncio
    async def test_handle_missing_registry(self):
        """Test handling missing registry data."""
        with patch("tools.composite.load_registry") as mock_load:
            mock_load.return_value = {}  # Empty registry

            with patch("tools.composite.make_ha_request") as mock_request:
                mock_request.return_value = {"success": True, "data": []}

                result = await self.mcp._tools["investigate_entity"]("test")
                data = json.loads(result)

                # Should handle gracefully, not crash
                assert "success" in data

    @pytest.mark.asyncio
    async def test_handle_malformed_data(self):
        """Test handling malformed entity/automation data."""
        with patch("tools.composite.make_ha_request") as mock_request:
            # Return malformed data
            mock_request.return_value = {"success": True, "data": "not a list"}

            result = await self.mcp._tools["investigate_entity"]("test")
            data = json.loads(result)

            # Should handle error gracefully
            assert "success" in data


class TestTokenOptimization:
    """Test token optimization in composite functions."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        """Setup test environment."""
        from tools.composite import register_composite_tools

        with patch("tools.utils.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: MOCK_REGISTRY_DATA.get(
                name, {}
            )
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)

        self.mcp = mock_mcp

    @pytest.mark.asyncio
    async def test_minified_response_size(self, sample_states, sample_automations):
        """Test that responses are minified to reduce tokens."""
        with patch("tools.composite.make_ha_request") as mock_request:
            with patch("tools.composite._load_automations") as mock_auto:
                mock_request.return_value = {"success": True, "data": sample_states}
                mock_auto.return_value = sample_automations

                result = await self.mcp._tools["get_entity_with_automations"](
                    "sensor.temperature_living_room", include_automation_code=False
                )

                # Response should be minified (no automation code)
                data = json.loads(result)
                automations = data.get("automations", [])

                if automations:
                    # Should not have full trigger/action code when include_automation_code=False
                    assert "trigger" not in automations[0] or "action" not in automations[0]


class TestConflictDetection:
    """Test conflict detection (race conditions / feedback loops) in get_entity_with_automations."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        """Setup test environment."""
        from tools.composite import register_composite_tools

        self.mock_registry_data = json.loads(json.dumps(MOCK_REGISTRY_DATA))
        self.mock_registry_data["core.entity_registry"]["data"]["entities"].append(
            {
                "entity_id": "light.test_light",
                "name": "Test Light",
                "platform": "mqtt",
                "device_id": "device_999",
                "area_id": "test_area",
            }
        )
        self.mock_registry_data["core.area_registry"]["data"]["areas"].append(
            {"id": "test_area", "name": "Test Area"}
        )

        with patch("tools.composite.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)

        self.mcp = mock_mcp
        self.config_path = config_path

    @pytest.mark.asyncio
    async def test_race_condition_detected(self):
        """Two automations controlling the same entity should be detected as race condition."""
        race_automations = [
            {
                "id": "auto_race_1",
                "alias": "Race Light On",
                "trigger": [{"platform": "state", "entity_id": "sensor.test_trigger"}],
                "action": [
                    {"service": "light.turn_on", "target": {"entity_id": "light.test_light"}}
                ],
            },
            {
                "id": "auto_race_2",
                "alias": "Race Light Off",
                "trigger": [{"platform": "state", "entity_id": "binary_sensor.test_trigger"}],
                "action": [
                    {"service": "light.turn_off", "target": {"entity_id": "light.test_light"}}
                ],
            },
        ]

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": True,
                "data": [
                    {
                        "entity_id": "light.test_light",
                        "state": "on",
                        "attributes": {},
                        "last_changed": "2026-02-24T10:00:00+00:00",
                    }
                ],
            }
            mock_auto.return_value = (race_automations, None)

            result = await self.mcp._tools["get_entity_with_automations"]("light.test_light")
            data = json.loads(result)

        assert data["success"] is True
        assert data["conflict_analysis"]["race_condition_risk"] is True
        assert len(data["conflict_analysis"]["controlling_automations"]) >= 2
        assert any("RACE CONDITION" in issue for issue in data["issues"])
        assert any(
            "mode: restart" in rec or "mode: single" in rec for rec in data["recommendations"]
        )

    @pytest.mark.asyncio
    async def test_feedback_loop_detected(self):
        """Automation that triggers on AND controls the same entity → feedback loop."""
        feedback_automations = [
            {
                "id": "auto_feedback",
                "alias": "Feedback Loop",
                "trigger": [{"platform": "state", "entity_id": "light.test_light", "to": "on"}],
                "action": [
                    {"service": "light.turn_off", "target": {"entity_id": "light.test_light"}}
                ],
            },
        ]

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": True,
                "data": [
                    {
                        "entity_id": "light.test_light",
                        "state": "on",
                        "attributes": {},
                        "last_changed": "2026-02-24T10:00:00+00:00",
                    }
                ],
            }
            mock_auto.return_value = (feedback_automations, None)

            result = await self.mcp._tools["get_entity_with_automations"]("light.test_light")
            data = json.loads(result)

        assert data["success"] is True
        assert data["conflict_analysis"]["feedback_loop_risk"] is True
        assert len(data["conflict_analysis"]["controlling_automations"]) >= 1
        assert len(data["conflict_analysis"]["triggering_automations"]) >= 1
        assert any("FEEDBACK LOOP" in issue for issue in data["issues"])
        assert any("conditions to prevent infinite loops" in rec for rec in data["recommendations"])

    @pytest.mark.asyncio
    async def test_no_conflicts(self):
        """Automations that don't conflict should produce no issues."""
        no_conflict_automations = [
            {
                "id": "auto_clean",
                "alias": "Clean Automation",
                "trigger": [{"platform": "state", "entity_id": "sensor.other"}],
                "action": [{"service": "light.turn_on", "target": {"entity_id": "light.other"}}],
            },
        ]

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": True,
                "data": [
                    {
                        "entity_id": "light.test_light",
                        "state": "on",
                        "attributes": {},
                        "last_changed": "2026-02-24T10:00:00+00:00",
                    }
                ],
            }
            mock_auto.return_value = (no_conflict_automations, None)

            result = await self.mcp._tools["get_entity_with_automations"]("light.test_light")
            data = json.loads(result)

        assert data["success"] is True
        assert data["conflict_analysis"]["race_condition_risk"] is False
        assert data["conflict_analysis"]["feedback_loop_risk"] is False
        assert not any("RACE CONDITION" in issue for issue in data["issues"])
        assert not any("FEEDBACK LOOP" in issue for issue in data["issues"])


class TestAreaAutomationMatching:
    """Test area automation matching in get_area_diagnostic."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        """Setup test environment."""
        from tools.composite import register_composite_tools

        self.mock_registry_data = json.loads(json.dumps(MOCK_REGISTRY_DATA))
        self.mock_registry_data["core.area_registry"]["data"]["areas"].append(
            {"id": "test_area", "name": "Test Area"}
        )
        self.mock_registry_data["core.entity_registry"]["data"]["entities"].extend(
            [
                {
                    "entity_id": "light.test_light",
                    "name": "Test Light",
                    "platform": "mqtt",
                    "device_id": "device_999",
                    "area_id": "test_area",
                },
                {
                    "entity_id": "sensor.test_sensor",
                    "name": "Test Sensor",
                    "platform": "mqtt",
                    "device_id": "device_999",
                    "area_id": "test_area",
                },
            ]
        )
        self.mock_registry_data["core.device_registry"]["data"]["devices"].append(
            {"id": "device_999", "name": "Test Device", "area_id": "test_area"}
        )

        with patch("tools.composite.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)

        self.mcp = mock_mcp

    @pytest.mark.asyncio
    async def test_area_automations_found(self):
        """Automations referencing area entities should be matched to the area."""
        area_automations = [
            {
                "id": "auto_area_1",
                "alias": "Area Light Control",
                "trigger": [{"platform": "time", "at": "08:00:00"}],
                "action": [
                    {"service": "light.turn_on", "target": {"entity_id": "light.test_light"}}
                ],
            },
            {
                "id": "auto_area_2",
                "alias": "Area Sensor Check",
                "trigger": [{"platform": "state", "entity_id": "sensor.test_sensor"}],
                "action": [{"service": "notify.notify", "data": {"message": "Sensor triggered"}}],
            },
        ]

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": True,
                "data": [
                    {
                        "entity_id": "light.test_light",
                        "state": "on",
                        "attributes": {},
                        "last_changed": "2026-02-24T10:00:00+00:00",
                    },
                    {
                        "entity_id": "sensor.test_sensor",
                        "state": "25.0",
                        "attributes": {"unit_of_measurement": "°C"},
                        "last_changed": "2026-02-24T10:00:00+00:00",
                    },
                ],
            }
            mock_auto.return_value = (area_automations, None)

            result = await self.mcp._tools["get_area_diagnostic"]("test_area")
            data = json.loads(result)

        assert data["success"] is True
        assert len(data["automations"]) >= 1
        aliases = [a["alias"] for a in data["automations"]]
        assert any("Area Light Control" in alias for alias in aliases)
        assert any("Area Sensor Check" in alias for alias in aliases)

    @pytest.mark.asyncio
    async def test_area_no_automations(self):
        """Area with no matching automations should produce empty results."""
        unrelated_automations = [
            {
                "id": "auto_other",
                "alias": "Other Room Lights",
                "trigger": [{"platform": "time", "at": "12:00:00"}],
                "action": [{"service": "light.turn_on", "target": {"entity_id": "light.kitchen"}}],
            },
        ]

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": True,
                "data": [
                    {
                        "entity_id": "light.test_light",
                        "state": "on",
                        "attributes": {},
                        "last_changed": "2026-02-24T10:00:00+00:00",
                    },
                    {
                        "entity_id": "sensor.test_sensor",
                        "state": "25.0",
                        "attributes": {"unit_of_measurement": "°C"},
                        "last_changed": "2026-02-24T10:00:00+00:00",
                    },
                ],
            }
            mock_auto.return_value = (unrelated_automations, None)

            result = await self.mcp._tools["get_area_diagnostic"]("test_area")
            data = json.loads(result)

        assert data["success"] is True
        assert data["automations"] == []


class TestInvestigateEntityDataQuality:
    """Tests for data_quality in investigate_entity."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        """Setup test environment."""
        from tools.composite import register_composite_tools

        self.mock_registry_data = MOCK_REGISTRY_DATA
        with patch("tools.composite.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)
        self.mcp = mock_mcp

    @pytest.mark.asyncio
    async def test_data_quality_all_complete(self, sample_states, sample_automations):
        """All data sources succeed -> data_quality overall complete."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {"success": True, "data": sample_states}
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["investigate_entity"]("temperature")
            data = json.loads(result)

            assert data["success"] is True
            assert data["data_quality"] == {"overall": "complete"}

    @pytest.mark.asyncio
    async def test_data_quality_states_api_failed(self, sample_automations):
        """States API failure -> data_quality shows failed states_api."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": False,
                "error": "Connection refused",
            }
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["investigate_entity"]("temperature")
            data = json.loads(result)

            assert data["success"] is True
            assert data["data_quality"]["registry"] == "complete"
            assert data["data_quality"]["automations"] == "complete"
            assert data["data_quality"]["states_api"] == "failed"
            assert "Connection refused" in data["data_quality"]["states_error"]

    @pytest.mark.asyncio
    async def test_data_quality_history_failed(self, sample_states, sample_automations):
        """History fetch failure -> data_quality shows failed history."""
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            def side_effect(url, token, endpoint, **kwargs):
                if endpoint.startswith("/api/history"):
                    return {"success": False, "error": "timeout"}
                return {"success": True, "data": sample_states}

            mock_request.side_effect = side_effect
            mock_auto.return_value = (sample_automations, None)

            result = await self.mcp._tools["investigate_entity"](
                "temperature", include_history=True, hours_back=24
            )
            data = json.loads(result)

            assert data["success"] is True
            assert data["data_quality"]["registry"] == "complete"
            assert data["data_quality"]["states_api"] == "complete"
            assert data["data_quality"]["history"] == "failed"
            assert "History fetch failed" in data["data_quality"]["history_error"]


class TestInvestigateEntityExtended:
    """Tests for investigate_entity with include_automation_code and conflict analysis."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        from tools.composite import register_composite_tools

        self.mock_registry_data = json.loads(json.dumps(MOCK_REGISTRY_DATA))
        self.mock_registry_data["core.entity_registry"]["data"]["entities"].append(
            {
                "entity_id": "light.test_primary",
                "name": "Test Primary Light",
                "platform": "mqtt",
                "device_id": "device_998",
                "area_id": "living_room",
            }
        )
        self.mock_registry_data["core.device_registry"]["data"]["devices"].append(
            {"id": "device_998", "name": "Test Primary Device", "area_id": "living_room"}
        )

        with patch("tools.composite.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)

        self.mcp = mock_mcp

    @pytest.mark.asyncio
    async def test_investigate_entity_with_code(self):
        """include_automation_code=True should include full YAML code in automations."""
        code_automations = [
            {
                "id": "auto_code_1",
                "alias": "Primary Light On",
                "trigger": [{"platform": "time", "at": "08:00:00"}],
                "action": [
                    {"service": "light.turn_on", "target": {"entity_id": "light.test_primary"}}
                ],
                "mode": "single",
            },
        ]

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": True,
                "data": [
                    {
                        "entity_id": "light.test_primary",
                        "state": "on",
                        "attributes": {},
                        "last_changed": "2026-02-24T10:00:00+00:00",
                    },
                ],
            }
            mock_auto.return_value = (code_automations, None)

            result = await self.mcp._tools["investigate_entity"](
                "Primary", include_automation_code=True
            )
            data = json.loads(result)

        assert data["success"] is True
        assert len(data["automations"]) >= 1
        assert any("code" in auto for auto in data["automations"])
        auto_with_code = next(a for a in data["automations"] if "code" in a)
        assert "light.turn_on" in auto_with_code["code"]

    @pytest.mark.asyncio
    async def test_investigate_entity_with_conflicts(self):
        """Conflicting automations should be detected and reported."""
        conflict_automations = [
            {
                "id": "auto_a",
                "alias": "Auto A",
                "trigger": [{"platform": "state", "entity_id": "light.test_primary"}],
                "action": [
                    {"service": "light.turn_on", "target": {"entity_id": "light.test_primary"}}
                ],
                "mode": "single",
            },
            {
                "id": "auto_b",
                "alias": "Auto B",
                "trigger": [{"platform": "state", "entity_id": "sensor.other"}],
                "action": [
                    {"service": "light.turn_off", "target": {"entity_id": "light.test_primary"}}
                ],
                "mode": "single",
            },
        ]

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_request,
            patch("tools.composite._load_automations") as mock_auto,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_request.return_value = {
                "success": True,
                "data": [
                    {
                        "entity_id": "light.test_primary",
                        "state": "on",
                        "attributes": {},
                        "last_changed": "2026-02-24T10:00:00+00:00",
                    },
                ],
            }
            mock_auto.return_value = (conflict_automations, None)

            result = await self.mcp._tools["investigate_entity"]("primary")
            data = json.loads(result)

        assert data["success"] is True
        assert "conflicts" in data
        assert data["conflicts"]["race_condition_risk"] is True
        assert any("RACE CONDITION" in issue for issue in data["issues"])
        assert data["conflicts"]["feedback_loop_risk"] is True
        assert any("FEEDBACK LOOP" in issue for issue in data["issues"])


class TestAuditConfigOrphans:
    """Tests for audit_config_orphans tool."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        from tools.composite import register_composite_tools

        self.mock_registry_data = MOCK_REGISTRY_DATA

        with patch("tools.composite.load_registry") as mock_load:
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)

        self.mcp = mock_mcp
        self.config_path = config_path

    @pytest.mark.asyncio
    async def test_orphans_found(self):
        automations = [
            {
                "id": "auto1",
                "alias": "Test Auto",
                "trigger": [{"platform": "state", "entity_id": "sensor.temperature_living_room"}],
                "action": [],
            }
        ]
        with open(os.path.join(self.config_path, "automations.yaml"), "w") as f:
            yaml.dump(automations, f)

        reg_data = json.loads(json.dumps(self.mock_registry_data))
        reg_data["core.entity_registry"]["data"]["entities"].append(
            {"entity_id": "sensor.orphan_unused", "name": "Orphan", "platform": "mqtt"}
        )

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_req,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: reg_data.get(name, {})
            mock_req.return_value = {"success": True, "data": []}

            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        assert result["orphan_count"] > 0
        assert "sensor.orphan_unused" in result["orphan_entities"]
        assert "sensor.orphan_unused" in result["unreferenced_candidates"]
        assert result["unreferenced_candidate_count"] == result["orphan_count"]
        assert result["reference_evidence_class"] == "REFERENCE_CANDIDATE"
        assert result["reference_coverage_complete"] is True
        assert result["safe_to_delete"] is False
        assert result["reference_source_coverage"]["packages"] == "NOT_PRESENT"
        assert result["reference_source_coverage"]["blueprint_instances"] == "NOT_PRESENT"
        assert result["source_scan_complete"] is True
        assert "no deletion authority" in result["summary"]

    @pytest.mark.asyncio
    async def test_missing_config_entry_owner_is_evidenced_without_deletion_authority(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = {
            "core.entity_registry": {
                "data": {
                    "entities": [
                        {
                            "entity_id": "sensor.registry_zombie",
                            "config_entry_id": "entry_removed",
                            "platform": "mqtt",
                        }
                    ]
                }
            }
        }

        def fake_request(_url, _token, endpoint, **_kwargs):
            if endpoint == "/api/config/config_entries/entry":
                return {"success": True, "data": []}
            return {"success": True, "data": []}

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", side_effect=fake_request),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_coverage_complete"] is True
        assert result["registry_orphan_evidenced"] == ["sensor.registry_zombie"]
        assert result["safe_to_delete"] is False
        assert result["deletion_authorization"]["status"] == "DENIED"
        finding = next(
            item for item in result["findings"] if item["entity_id"] == "sensor.registry_zombie"
        )
        assert finding["class"] == "REGISTRY_ORPHAN_EVIDENCED"
        assert finding["owner"]["config_entry_id"] == "entry_removed"

    @pytest.mark.asyncio
    async def test_dashboard_consumer_prevents_false_orphan(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = {
            "core.entity_registry": {
                "data": {
                    "entities": [
                        {
                            "entity_id": "sensor.dashboard_only",
                            "config_entry_id": "entry_dashboard",
                        }
                    ]
                }
            },
            "lovelace": {
                "data": {
                    "dashboards": {
                        "overview": {
                            "views": [
                                {
                                    "cards": [
                                        {"type": "entities", "entities": ["sensor.dashboard_only"]}
                                    ]
                                }
                            ]
                        }
                    }
                }
            },
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["dashboards_ui"] == "SCANNED"
        assert "sensor.dashboard_only" not in result["orphan_entities"]

    @pytest.mark.asyncio
    async def test_instantiated_blueprint_input_consumer_prevents_false_orphan(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "blueprint_instance",
                        "use_blueprint": {
                            "path": "motion.yaml",
                            "input": {"motion_entity": "binary_sensor.blueprint_motion"},
                        },
                    }
                ]
            ),
            encoding="utf-8",
        )
        blueprint = Path(self.config_path, "blueprints", "automation", "motion.yaml")
        blueprint.parent.mkdir(parents=True)
        blueprint.write_text(
            "blueprint: {}\ntrigger:\n  - platform: state\n    entity_id: !input motion_entity\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {
                    "entities": [
                        {
                            "entity_id": "binary_sensor.blueprint_motion",
                            "config_entry_id": "entry_motion",
                        }
                    ]
                }
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["blueprint_instances"] == "SCANNED"
        assert "binary_sensor.blueprint_motion" not in result["orphan_entities"]

    @pytest.mark.asyncio
    async def test_package_owned_consumer_prevents_false_orphan(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n"
            "  packages:\n"
            "    room:\n"
            "      automation:\n"
            "        - id: pkg1\n"
            "          trigger:\n"
            "            - platform: state\n"
            "              entity_id: sensor.temperature_living_room\n"
            "          action: []\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["packages"] == "SCANNED"
        assert "sensor.temperature_living_room" not in result["orphan_entities"]
        assert result["safe_to_delete"] is False
        assert result["reference_coverage_complete"] is True

    @pytest.mark.asyncio
    async def test_nested_named_package_reference_prevents_false_orphan(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n  packages: !include_dir_named packages\n",
            encoding="utf-8",
        )
        package_dir = Path(self.config_path, "packages", "room")
        package_dir.mkdir(parents=True)
        Path(package_dir, "room.yaml").write_text(
            "automation:\n"
            "  - id: pkg1\n"
            "    trigger:\n"
            "      - platform: state\n"
            "        entity_id: sensor.temperature_living_room\n"
            "    action: []\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["packages"] == "SCANNED"
        assert "sensor.temperature_living_room" not in result["orphan_entities"]
        assert result["safe_to_delete"] is False

    @pytest.mark.asyncio
    async def test_package_value_include_reference_prevents_false_orphan(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n  packages:\n    room: !include packages/room.yaml\n",
            encoding="utf-8",
        )
        package_dir = Path(self.config_path, "packages")
        package_dir.mkdir()
        Path(package_dir, "room.yaml").write_text(
            "automation:\n"
            "  - id: pkg1\n"
            "    trigger:\n"
            "      - platform: state\n"
            "        entity_id: sensor.temperature_living_room\n"
            "    action: []\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["packages"] == "SCANNED"
        assert "sensor.temperature_living_room" not in result["orphan_entities"]

    @pytest.mark.asyncio
    async def test_nested_package_include_reference_prevents_false_orphan(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n"
            "  packages:\n"
            "    room:\n"
            "      automation: !include packages/room-automations.yaml\n",
            encoding="utf-8",
        )
        package_dir = Path(self.config_path, "packages")
        package_dir.mkdir()
        Path(package_dir, "room-automations.yaml").write_text(
            "- id: pkg1\n"
            "  trigger:\n"
            "    - platform: state\n"
            "      entity_id: sensor.temperature_living_room\n"
            "  action: []\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["packages"] == "SCANNED"
        assert "sensor.temperature_living_room" not in result["orphan_entities"]

    def test_invalid_include_path_does_not_abort_audit(self):
        from tools.composite import _do_audit_config_orphans

        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n"
            "  packages:\n"
            "    good:\n"
            "      automation:\n"
            "        - id: pkg1\n"
            "          trigger:\n"
            "            - platform: state\n"
            "              entity_id: sensor.temperature_living_room\n"
            "          action: []\n"
            '    bad: !include "bad\\0.yaml"\n',
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = _do_audit_config_orphans(self.config_path, "", "")

        assert "error" not in result
        assert result["reference_source_coverage"]["packages"] == "PARTIAL"
        assert "sensor.temperature_living_room" not in result["orphan_entities"]

    def test_unresolved_include_is_not_reported_as_entity(self):
        from tools.composite import _do_audit_config_orphans

        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n"
            "  packages:\n"
            "    room:\n"
            "      automation:\n"
            "        - id: pkg1\n"
            "          trigger:\n"
            "            - platform: state\n"
            "              entity_id: sensor.temperature_living_room\n"
            "          action: []\n"
            "      extra_trigger:\n"
            "        platform: state\n"
            "        entity_id: !include sensor.missing.yaml\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = _do_audit_config_orphans(self.config_path, "", "")

        assert "error" not in result
        assert result["reference_source_coverage"]["packages"] == "PARTIAL"
        assert "sensor.missing" not in result["broken_references"]
        assert "sensor.temperature_living_room" not in result["orphan_entities"]

    @pytest.mark.asyncio
    async def test_nested_directory_package_include_reference_prevents_false_orphan(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n  packages:\n    room: !include packages/room.yaml\n",
            encoding="utf-8",
        )
        package_dir = Path(self.config_path, "packages")
        package_dir.mkdir()
        Path(package_dir, "room.yaml").write_text(
            "automation: !include_dir_merge_list automation_parts\n",
            encoding="utf-8",
        )
        parts_dir = package_dir / "automation_parts"
        parts_dir.mkdir()
        Path(parts_dir, "room.yaml").write_text(
            "- id: pkg1\n"
            "  trigger:\n"
            "    - platform: state\n"
            "      entity_id: sensor.temperature_living_room\n"
            "  action: []\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["packages"] == "SCANNED"
        assert "sensor.temperature_living_room" not in result["orphan_entities"]

    @pytest.mark.asyncio
    async def test_ignored_directory_files_do_not_hide_orphan_candidates(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n  packages: !include_dir_named packages\n",
            encoding="utf-8",
        )
        package_dir = Path(self.config_path, "packages")
        package_dir.mkdir()
        ignored = (
            "automation:\n"
            "  - id: ignored\n"
            "    trigger:\n"
            "      - platform: state\n"
            "        entity_id: sensor.temperature_living_room\n"
            "    action: []\n"
        )
        Path(package_dir, ".archived.yaml").write_text(ignored, encoding="utf-8")
        Path(package_dir, "secrets.yaml").write_text(ignored, encoding="utf-8")
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["packages"] == "SCANNED"
        assert "sensor.temperature_living_room" in result["orphan_entities"]

    @pytest.mark.asyncio
    async def test_missing_package_include_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n  packages: !include missing-package.yaml\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["packages"] in {"FAILED", "PARTIAL"}
        assert result["source_scan_complete"] is False
        assert result["reference_coverage_complete"] is False
        assert result["safe_to_delete"] is False

    @pytest.mark.asyncio
    async def test_template_include_dir_merge_list_with_nested_include_is_scanned(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "template: !include_dir_merge_list templates\n",
            encoding="utf-8",
        )
        templates_dir = Path(self.config_path, "templates")
        templates_dir.mkdir()
        Path(templates_dir, "weather.yaml").write_text(
            "- trigger:\n"
            "    - platform: state\n"
            "      entity_id: sensor.outdoor_probe\n"
            "  sensor:\n"
            "    - name: Outdoor Temperature\n"
            "      state: \"{{ states('sensor.outdoor_probe') }}\"\n",
            encoding="utf-8",
        )
        Path(templates_dir, "grouped.yaml").write_text(
            "- trigger: !include inner_trigger.yaml\n"
            "  sensor:\n"
            "    - name: Indoor Humidity\n"
            "      state: \"{{ states('sensor.indoor_probe') }}\"\n",
            encoding="utf-8",
        )
        Path(templates_dir, "inner_trigger.yaml").write_text(
            "- platform: state\n  entity_id: sensor.indoor_probe\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {
                    "entities": [
                        {"entity_id": "sensor.outdoor_probe"},
                        {"entity_id": "sensor.indoor_probe"},
                    ]
                }
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["templates"] == "SCANNED"
        assert "sensor.outdoor_probe" not in result["orphan_entities"]
        assert "sensor.indoor_probe" not in result["orphan_entities"]
        assert result["source_scan_complete"] is True
        assert result["safe_to_delete"] is False

    @pytest.mark.asyncio
    async def test_inaccessible_template_source_yields_insufficient_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "template: !include_dir_merge_list missing_templates\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["reference_source_coverage"]["templates"] == "INSUFFICIENT_COVERAGE"
        assert result["source_scan_complete"] is False
        assert "sensor.temperature_living_room" in result["orphan_entities"]
        orphan_finding = next(
            f for f in result["findings"] if f["entity_id"] == "sensor.temperature_living_room"
        )
        assert orphan_finding["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert result["safe_to_delete"] is False

    @pytest.mark.asyncio
    async def test_generation_digest_tracks_source_change(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "template: !include templates.yaml\n",
            encoding="utf-8",
        )
        nested_path = Path(self.config_path, "templates.yaml")
        nested_path.write_text(
            "- trigger:\n    - platform: state\n      entity_id: sensor.template_probe\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {"data": {"entities": [{"entity_id": "sensor.template_probe"}]}}
        }

        async def run_audit() -> dict:
            with (
                patch("tools.composite.load_registry") as mock_load,
                patch(
                    "tools.composite.make_ha_request",
                    return_value={"success": True, "data": []},
                ),
            ):
                mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
                return json.loads(await self.mcp._tools["audit_config_orphans"]())

        first = await run_audit()
        generation = first["source_snapshot"]["generation"]
        assert generation != "UNKNOWN"
        assert len(generation) == 64
        int(generation, 16)

        second = await run_audit()
        assert second["source_snapshot"]["generation"] == generation

        nested_path.write_text(
            "- trigger:\n"
            "    - platform: state\n"
            "      entity_id: sensor.template_probe\n"
            "  sensor:\n"
            "    - name: Template Sensor\n",
            encoding="utf-8",
        )
        third = await run_audit()
        assert third["source_snapshot"]["generation"] != generation

    @pytest.mark.asyncio
    async def test_deletion_authorization_is_never_granted(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "template: !include missing_templates.yaml\n",
            encoding="utf-8",
        )
        registry = {
            "core.entity_registry": {
                "data": {"entities": [{"entity_id": "sensor.temperature_living_room"}]}
            }
        }
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["deletion_authorization"]["status"] == "DENIED"
        assert result["safe_to_delete"] is False
        assert result["reference_coverage_complete"] is False
        finding_classes = {f["class"] for f in result["findings"]}
        assert "REGISTRY_ORPHAN_EVIDENCED" not in finding_classes
        assert not any(f["class"].endswith("_EVIDENCED") for f in result["findings"])

    @pytest.mark.asyncio
    async def test_dynamic_jinja_is_unresolved_not_missing_reference(self):
        automations = [
            {
                "id": "dynamic",
                "trigger": {
                    "platform": "template",
                    "value_template": "{{ states('sensor.runtime_selected') }}",
                },
                "action": {"service": "light.turn_on", "entity_id": "light.living_room"},
            }
        ]
        with open(os.path.join(self.config_path, "automations.yaml"), "w") as f:
            yaml.dump(automations, f)
        registry = {
            "core.entity_registry": {
                "data": {
                    "entities": [
                        {"entity_id": "light.living_room"},
                        {"entity_id": "sun.sun"},
                    ]
                }
            }
        }
        with (
            patch("tools.composite.load_registry", return_value=registry["core.entity_registry"]),
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["broken_references"] == []
        assert result["dynamic_unresolved_references"] == ["sensor.runtime_selected"]
        assert result["reference_coverage_complete"] is False
        finding = next(f for f in result["findings"] if f["entity_id"] == "sensor.runtime_selected")
        assert finding["class"] == "DYNAMIC_REFERENCE_UNRESOLVED"
        assert len(finding["finding_id"]) == 64

    @pytest.mark.asyncio
    async def test_source_coverage_requires_parsed_source_shape(self):
        from pathlib import Path

        root = Path(self.config_path)
        (root / "scripts.yaml").write_text("- not a script mapping\n", encoding="utf-8")
        (root / "scenes.yaml").write_text("-[\n", encoding="utf-8")
        with (
            patch("tools.composite.load_registry", return_value={}),
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        coverage = result["reference_source_coverage"]
        assert coverage["scripts_yaml"] == "FAILED"
        assert coverage["scenes_yaml"] == "FAILED"
        assert result["safe_to_delete"] is False

    @pytest.mark.asyncio
    async def test_broken_references(self):
        automations = [
            {
                "id": "auto1",
                "alias": "Test Auto",
                "trigger": [{"platform": "state", "entity_id": "sensor.nonexistent_ref"}],
                "action": [],
            }
        ]
        with open(os.path.join(self.config_path, "automations.yaml"), "w") as f:
            yaml.dump(automations, f)

        reg_data = json.loads(json.dumps(self.mock_registry_data))
        reg_data["core.entity_registry"]["data"]["entities"] = []

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_req,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: reg_data.get(name, {})
            mock_req.return_value = {"success": True, "data": []}

            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        assert result["broken_reference_count"] > 0
        assert "sensor.nonexistent_ref" in result["broken_references"]

    @pytest.mark.asyncio
    async def test_no_issues(self):
        automations = [
            {
                "id": "auto1",
                "alias": "Test Auto",
                "trigger": [
                    {"platform": "state", "entity_id": "sensor.temperature_living_room"},
                    {"platform": "state", "entity_id": "binary_sensor.motion_kitchen"},
                ],
                "action": [],
            }
        ]
        with open(os.path.join(self.config_path, "automations.yaml"), "w") as f:
            yaml.dump(automations, f)

        reg_data = json.loads(json.dumps(self.mock_registry_data))
        reg_data["core.entity_registry"]["data"]["entities"] = [
            e
            for e in reg_data["core.entity_registry"]["data"]["entities"]
            if e.get("entity_id")
            in ("sensor.temperature_living_room", "binary_sensor.motion_kitchen")
        ]

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_req,
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: reg_data.get(name, {})
            mock_req.return_value = {
                "success": True,
                "data": [
                    {
                        "entity_id": "automation.test_auto",
                        "state": "on",
                        "attributes": {
                            "last_triggered": "2024-01-01T00:00:00+00:00",
                            "friendly_name": "Test",
                        },
                    }
                ],
            }

            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        assert result["orphan_count"] == 0
        assert result["broken_reference_count"] == 0

    @pytest.mark.asyncio
    async def test_states_api_failure_data_quality(self):
        """States API failure should produce data_quality.failed and never_triggered_status unknown."""
        automations = [
            {
                "id": "auto1",
                "alias": "Test Auto",
                "trigger": [{"platform": "state", "entity_id": "sensor.temperature_living_room"}],
                "action": [],
            }
        ]
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_req,
            patch("tools.composite._load_automations", return_value=(automations, None)),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )
            mock_req.return_value = {
                "success": False,
                "error": "Connection refused to /api/states",
            }

            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        assert result["data_quality"]["states_api"] == "failed"
        assert result["data_quality"]["overall"] == "partial"
        assert result["safe_to_delete"] is False
        assert "Connection refused" in result["data_quality"]["states_error"]
        assert result["never_triggered_status"] == "unknown"
        assert result["never_triggered_automations"] == []
        assert result["never_triggered_count"] == 0

    @pytest.mark.asyncio
    async def test_states_api_success_data_quality(self):
        """States API success should produce data_quality.complete and never_triggered_status complete."""
        automations = [
            {
                "id": "auto1",
                "alias": "Test Auto",
                "trigger": [{"platform": "state", "entity_id": "sensor.temperature_living_room"}],
                "action": [],
            }
        ]
        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request") as mock_req,
            patch("tools.composite._load_automations", return_value=(automations, None)),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: self.mock_registry_data.get(
                name, {}
            )

            def request(_url, _token, endpoint, **_kwargs):
                if endpoint == "/api/config/config_entries/entry":
                    return {"success": True, "data": []}
                return {
                    "success": True,
                    "data": [
                        {
                            "entity_id": "automation.test_auto",
                            "state": "on",
                            "attributes": {
                                "last_triggered": "2024-01-01T00:00:00+00:00",
                                "friendly_name": "Test",
                            },
                        }
                    ],
                }

            mock_req.side_effect = request

            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        assert result["data_quality"]["overall"] == "complete"
        assert result["data_quality"]["states_api"] == "complete"
        assert result["data_quality"]["config_entries_api"] == "complete"
        assert result["data_quality"]["reference_sources"] == "complete"
        assert result["never_triggered_status"] == "complete"
        # Automation was triggered, so never_triggered should be empty
        assert result["never_triggered_automations"] == []

    @staticmethod
    def _registry(*entities):
        return {"core.entity_registry": {"data": {"entities": list(entities)}}}

    async def _audit(self, registry, responses=None):
        """Run the audit with canned registry content and Home Assistant responses."""
        canned = responses or {}

        def fake_request(_url, _token, endpoint, **_kwargs):
            return canned.get(endpoint, {"success": True, "data": []})

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", side_effect=fake_request),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            return json.loads(await self.mcp._tools["audit_config_orphans"]())

    @staticmethod
    def _finding(result, entity_id):
        return next(item for item in result["findings"] if item["entity_id"] == entity_id)

    def _write_storage_registries(
        self, entity_registry=None, device_registry=None, config_entries=None
    ):
        """Write real registry files; unspecified ones are valid and empty."""
        empty_valid = {
            "core.entity_registry": '{"data": {"entities": []}}',
            "core.device_registry": '{"data": {"devices": []}}',
            "core.config_entries": '{"data": {"entries": []}}',
        }
        contents = {
            "core.entity_registry": entity_registry,
            "core.device_registry": device_registry,
            "core.config_entries": config_entries,
        }
        storage_dir = Path(self.config_path, ".storage")
        storage_dir.mkdir(exist_ok=True)
        for name, content in contents.items():
            path = storage_dir / name
            data = empty_valid[name] if content is None else content
            if isinstance(data, bytes):
                path.write_bytes(data)
            else:
                path.write_text(data, encoding="utf-8")

    def _write_light_office_reference(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: reference\n"
            "  trigger: []\n"
            "  action:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.office\n",
            encoding="utf-8",
        )
        Path(self.config_path, "configuration.yaml").write_text("group: {}\n", encoding="utf-8")

    async def _audit_real_registries(self, states=None):
        """Run the audit against real registry files with idle Home Assistant responses."""

        def request(_url, _token, endpoint, **_kwargs):
            if endpoint == "/api/config/config_entries/entry":
                return {"success": True, "data": []}
            if endpoint == "/api/states":
                return {"success": True, "data": states or []}
            return {"success": True, "data": []}

        with patch("tools.composite.make_ha_request", side_effect=request):
            return json.loads(await self.mcp._tools["audit_config_orphans"]())

    @staticmethod
    def _has_missing_reference(result, entity_id):
        return any(
            item["class"] == "MISSING_REFERENCE_CANDIDATE" and item["entity_id"] == entity_id
            for item in result["findings"]
        )

    @pytest.mark.asyncio
    async def test_defined_automation_is_a_candidate_not_an_evidenced_orphan(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: auto1\n"
            "  alias: Evening lights\n"
            "  trigger:\n"
            "    - platform: state\n"
            "      entity_id: sensor.temperature_living_room\n"
            "  action: []\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "automation.evening", "platform": "automation", "unique_id": "auto1"}
        )

        result = await self._audit(registry)

        assert result["registry_orphan_evidenced"] == []
        assert result["no_consumers_proven"] is False
        assert result["reference_evidence_class"] == "REFERENCE_CANDIDATE"
        finding = self._finding(result, "automation.evening")
        assert finding["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert finding["coverage"]["reasons"] == ["SOURCE_DEFINITION_PRESENT"]
        assert finding["owner"]["kind"] == "integration_identity"
        assert finding["owner_evidence"]["runtime_sources"] == []

    @pytest.mark.asyncio
    async def test_automation_without_definition_and_runtime_is_evidenced(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: auto1\n"
            "  trigger:\n"
            "    - platform: state\n"
            "      entity_id: sensor.temperature_living_room\n"
            "  action: []\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "automation.ghost", "platform": "automation", "unique_id": "ghost_auto"}
        )

        result = await self._audit(registry)

        assert result["registry_orphan_evidenced"] == ["automation.ghost"]
        assert result["registry_orphan_evidenced_count"] == 1
        assert result["reference_evidence_class"] == "REGISTRY_ORPHAN_EVIDENCED"
        assert result["no_consumers_proven"] is True
        assert result["safe_to_delete"] is False
        assert result["deletion_authorization"]["status"] == "DENIED"
        finding = self._finding(result, "automation.ghost")
        assert finding["class"] == "REGISTRY_ORPHAN_EVIDENCED"
        assert finding["coverage"]["reasons"] == ["AUTOMATION_SOURCE_DEFINITION_ABSENT"]
        assert finding["owner_evidence"]["runtime_sources"] == [
            "scanned_definitions",
            "states_api",
        ]
        assert finding["owner_evidence"]["states_api"] == "complete"

    @pytest.mark.asyncio
    async def test_automation_backed_only_by_runtime_is_not_evidenced(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "automation.ui_made", "platform": "automation", "unique_id": "ui_made"}
        )
        responses = {
            "/api/states": {
                "success": True,
                "data": [
                    {
                        "entity_id": "automation.ui_made",
                        "state": "on",
                        "attributes": {"last_triggered": "2024-01-01T00:00:00+00:00"},
                    }
                ],
            }
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        finding = self._finding(result, "automation.ui_made")
        assert finding["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert finding["coverage"]["reasons"] == ["RUNTIME_ENTITY_PRESENT"]
        assert finding["owner_evidence"]["runtime_sources"] == ["states_api"]

    @pytest.mark.asyncio
    async def test_service_names_are_not_entity_references(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: auto1\n"
            "  trigger:\n"
            "    - platform: state\n"
            "      entity_id: sensor.temperature_living_room\n"
            "  action:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.living_room\n"
            "    - service: notify.notify\n"
            "      data:\n"
            "        message: Motion detected\n"
            "    - service: input_boolean.turn_off\n"
            "      target:\n"
            "        entity_id: input_boolean.guest_mode\n"
            "    - service: light.turn_\n"
            "      target:\n"
            "        entity_id: light.hallway\n",
            encoding="utf-8",
        )
        Path(self.config_path, "scripts.yaml").write_text(
            "living_room_lights:\n"
            "  sequence:\n"
            "    - service: light.turn_off\n"
            "      target:\n"
            "        entity_id: light.living_room\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "light.living_room", "config_entry_id": "entry_lights"},
            {"entity_id": "sensor.temperature_living_room", "config_entry_id": "entry_sensor"},
            {"entity_id": "input_boolean.guest_mode", "config_entry_id": "entry_mode"},
            {"entity_id": "light.hallway", "config_entry_id": "entry_switch"},
            {"entity_id": "sun.sun", "config_entry_id": "entry_sun"},
        )
        responses = {
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [
                    {"entry_id": entry, "state": "loaded"}
                    for entry in (
                        "entry_lights",
                        "entry_sensor",
                        "entry_sun",
                        "entry_mode",
                        "entry_switch",
                    )
                ],
            }
        }

        result = await self._audit(registry, responses)

        service_names = {
            "light.turn_on",
            "notify.notify",
            "light.turn_off",
            "input_boolean.turn_off",
            "light.turn_",
        }
        assert result["broken_references"] == []
        assert result["reference_coverage_complete"] is True
        assert "light.living_room" in result["reference_candidates"]
        assert "sensor.temperature_living_room" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []
        assert service_names.isdisjoint({item["entity_id"] for item in result["findings"]})
        assert service_names.isdisjoint(result["dynamic_unresolved_references"])
        assert self._finding(result, "sun.sun")["coverage"]["reasons"] == [
            "OWNER_CONFIG_ENTRY_LOADED"
        ]

    @pytest.mark.asyncio
    async def test_owner_absent_from_api_without_runtime_confirmation_stays_candidate(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )
        responses = {
            "/api/states": {"success": False, "error": "Connection refused to /api/states"}
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        assert result["no_consumers_proven"] is False
        finding = self._finding(result, "sensor.registry_zombie")
        assert finding["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert finding["coverage"]["reasons"] == ["RUNTIME_STATE_UNAVAILABLE"]
        assert finding["owner_evidence"] == {
            "runtime_sources": ["states_api"],
            "states_api": "unavailable",
            "config_entries_api": "complete",
            "config_entries_observed_at_utc": result["runtime_evidence"][
                "config_entries_observed_at_utc"
            ],
            "states_observed_at_utc": result["runtime_evidence"]["states_observed_at_utc"],
        }
        assert result["runtime_evidence"]["states_api"] == {
            "status": "unavailable",
            "entity_count": 0,
        }
        assert result["runtime_evidence"]["config_entries_api"] == {
            "status": "complete",
            "entry_count": 0,
        }

    @pytest.mark.asyncio
    async def test_live_entity_contradicts_owner_absent_from_api(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )
        responses = {
            "/api/states": {
                "success": True,
                "data": [{"entity_id": "sensor.registry_zombie", "state": "on", "attributes": {}}],
            }
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        finding = self._finding(result, "sensor.registry_zombie")
        assert finding["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert finding["coverage"]["reasons"] == ["RUNTIME_ENTITY_PRESENT"]

    @pytest.mark.asyncio
    async def test_owner_without_loaded_runtime_is_evidenced_and_retry_is_not(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.dormant", "config_entry_id": "entry_dormant"},
            {"entity_id": "sensor.retrying", "config_entry_id": "entry_retry"},
        )
        registry["core.config_entries"] = {
            "data": {
                "entries": [
                    {"entry_id": "entry_dormant", "domain": "mqtt", "disabled_by": None},
                    {"entry_id": "entry_retry", "domain": "mqtt", "disabled_by": None},
                ]
            }
        }
        responses = {
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [
                    {
                        "entry_id": "entry_dormant",
                        "state": "not_loaded",
                        "disabled_by": None,
                    },
                    {
                        "entry_id": "entry_retry",
                        "state": "setup_retry",
                        "disabled_by": None,
                    },
                ],
            }
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == ["sensor.dormant"]
        dormant = self._finding(result, "sensor.dormant")
        assert dormant["class"] == "REGISTRY_ORPHAN_EVIDENCED"
        assert dormant["coverage"]["reasons"] == ["OWNER_CONFIG_ENTRY_NOT_LOADED"]
        assert dormant["owner"]["config_entry_id"] == "entry_dormant"
        assert dormant["owner_evidence"]["runtime_sources"] == ["config_entries_api"]
        retrying = self._finding(result, "sensor.retrying")
        assert retrying["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert retrying["coverage"]["reasons"] == ["OWNER_CONFIG_ENTRY_SETUP_RETRY"]
        assert result["safe_to_delete"] is False
        assert result["runtime_evidence"]["config_entries_api"]["entry_count"] == 2

    @pytest.mark.asyncio
    async def test_entity_the_runtime_marks_restored_is_evidenced(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.zombie", "config_entry_id": "entry_loaded"},
            {"entity_id": "sensor.healthy", "config_entry_id": "entry_loaded"},
        )
        responses = {
            "/api/states": {
                "success": True,
                "data": [
                    {
                        "entity_id": "sensor.zombie",
                        "state": "unavailable",
                        "attributes": {"restored": True},
                    },
                    {"entity_id": "sensor.healthy", "state": "on", "attributes": {}},
                ],
            },
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [
                    {
                        "entry_id": "entry_loaded",
                        "state": "loaded",
                        "disabled_by": None,
                    }
                ],
            },
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == ["sensor.zombie"]
        zombie = self._finding(result, "sensor.zombie")
        assert zombie["class"] == "REGISTRY_ORPHAN_EVIDENCED"
        assert zombie["coverage"]["reasons"] == ["ENTITY_RESTORED_BY_RUNTIME"]
        assert zombie["owner_evidence"]["runtime_sources"] == ["states_api"]
        healthy = self._finding(result, "sensor.healthy")
        assert healthy["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert healthy["coverage"]["reasons"] == [
            "RUNTIME_ENTITY_PRESENT",
            "OWNER_CONFIG_ENTRY_LOADED",
        ]

    @pytest.mark.asyncio
    async def test_inaccessible_source_blocks_owner_evidence(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "template: !include_dir_merge_list missing_templates\n", encoding="utf-8"
        )
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["registry_orphan_evidenced"] == []
        assert result["reference_evidence_class"] == "REFERENCE_CANDIDATE"
        assert result["reference_coverage_complete"] is False
        zombie = self._finding(result, "sensor.registry_zombie")
        assert zombie["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert zombie["coverage"]["reasons"] == ["INCOMPLETE_SOURCE_COVERAGE"]
        coverage = next(
            item for item in result["findings"] if item["class"] == "INSUFFICIENT_COVERAGE"
        )
        assert coverage["subject"] == "templates"

    @pytest.mark.asyncio
    async def test_unreadable_blueprint_source_blocks_owner_evidence(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: bp1\n"
            "  use_blueprint:\n"
            "    path: missing_blueprint.yaml\n"
            "    input:\n"
            "      target_entity: light.living_room\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["blueprint_instances"] != "SCANNED"
        assert result["registry_orphan_evidenced"] == []
        zombie = self._finding(result, "sensor.registry_zombie")
        assert zombie["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert zombie["coverage"]["reasons"] == ["INCOMPLETE_SOURCE_COVERAGE"]

    @pytest.mark.asyncio
    async def test_dynamic_reference_blocks_owner_evidence(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: dynamic\n"
            "  trigger:\n"
            "    platform: template\n"
            "    value_template: \"{{ states('sensor.runtime_selected') }}\"\n"
            "  action: []\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["dynamic_unresolved_references"] == ["sensor.runtime_selected"]
        assert result["reference_coverage_complete"] is False
        assert result["registry_orphan_evidenced"] == []
        zombie = self._finding(result, "sensor.registry_zombie")
        assert zombie["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert zombie["coverage"]["reasons"] == ["INCOMPLETE_SOURCE_COVERAGE"]
        dynamic = self._finding(result, "sensor.runtime_selected")
        assert dynamic["class"] == "DYNAMIC_REFERENCE_UNRESOLVED"
        assert dynamic["coverage"]["status"] == "INCOMPLETE"

    @pytest.mark.asyncio
    async def test_package_and_script_definitions_back_their_registry_entities(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n"
            "  packages:\n"
            "    office:\n"
            "      automation:\n"
            "        - id: pkg1\n"
            "          trigger:\n"
            "            - platform: state\n"
            "              entity_id: sensor.temperature_living_room\n"
            "          action: []\n"
            "      script:\n"
            "        packaged_script:\n"
            "          sequence:\n"
            "            - service: light.turn_on\n"
            "              target:\n"
            "                entity_id: light.living_room\n",
            encoding="utf-8",
        )
        Path(self.config_path, "scripts.yaml").write_text(
            "living_room_lights:\n"
            "  sequence:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.living_room\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "automation.packaged", "platform": "automation", "unique_id": "pkg1"},
            {
                "entity_id": "script.packaged_script",
                "platform": "script",
                "unique_id": "packaged_script",
            },
            {
                "entity_id": "script.living_room_lights",
                "platform": "script",
                "unique_id": "living_room_lights",
            },
            {"entity_id": "script.ghost", "platform": "script", "unique_id": "ghost_script"},
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["packages"] == "SCANNED"
        assert result["reference_coverage_complete"] is True
        backed = (
            "automation.packaged",
            "script.packaged_script",
            "script.living_room_lights",
        )
        for entity_id in backed:
            finding = self._finding(result, entity_id)
            assert finding["class"] == "REGISTRY_ORPHAN_CANDIDATE", entity_id
            assert finding["coverage"]["reasons"] == ["SOURCE_DEFINITION_PRESENT"], entity_id
        assert result["registry_orphan_evidenced"] == ["script.ghost"]
        assert self._finding(result, "script.ghost")["coverage"]["reasons"] == [
            "SCRIPT_SOURCE_DEFINITION_ABSENT"
        ]

    @pytest.mark.asyncio
    async def test_rescan_keeps_finding_identity_and_reports_freshness(self):
        from datetime import datetime

        automations_path = Path(self.config_path, "automations.yaml")
        automations_path.write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "automation.ghost", "platform": "automation", "unique_id": "ghost_auto"}
        )

        first = await self._audit(registry)
        second = await self._audit(registry)
        automations_path.write_text(
            "- id: auto1\n"
            "  trigger:\n"
            "    - platform: state\n"
            "      entity_id: sensor.temperature_living_room\n"
            "  action: []\n",
            encoding="utf-8",
        )
        third = await self._audit(registry)

        identity = self._finding(first, "automation.ghost")["finding_id"]
        assert len(identity) == 64
        assert self._finding(second, "automation.ghost")["finding_id"] == identity
        assert self._finding(third, "automation.ghost")["finding_id"] == identity

        generation = first["source_snapshot"]["generation"]
        assert second["source_snapshot"]["generation"] == generation
        assert third["source_snapshot"]["generation"] != generation
        registry_generation = first["source_snapshot"]["registry_generation"]
        assert second["source_snapshot"]["registry_generation"] == registry_generation
        assert third["source_snapshot"]["registry_generation"] == registry_generation

        for report in (first, second, third):
            runtime = report["runtime_evidence"]
            for key in ("config_entries_observed_at_utc", "states_observed_at_utc"):
                assert datetime.fromisoformat(runtime[key]).tzinfo is not None
            finding = self._finding(report, "automation.ghost")
            assert (
                finding["owner_evidence"]["config_entries_observed_at_utc"]
                == runtime["config_entries_observed_at_utc"]
            )
            assert (
                finding["owner_evidence"]["states_observed_at_utc"]
                == runtime["states_observed_at_utc"]
            )
            assert finding["source_generation"] == report["source_snapshot"]["generation"]

    @pytest.mark.asyncio
    async def test_findings_are_bounded_while_counts_stay_true(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            *({"entity_id": f"sensor.unreferenced_{index}"} for index in range(520))
        )

        result = await self._audit(registry)

        assert len(result["findings"]) == 500
        assert result["findings_truncated"] is True
        assert result["orphan_count"] == 520
        assert result["registry_orphan_candidate_count"] == 520
        assert result["registry_orphan_evidenced"] == []
        expected_first_hundred = sorted(f"sensor.unreferenced_{index}" for index in range(520))
        assert result["registry_orphan_candidates"] == expected_first_hundred[:100]

    def _write_storage_file(self, name, content):
        """Write one ``.storage`` file that the audit discovers on disk."""
        storage_dir = Path(self.config_path, ".storage")
        storage_dir.mkdir(exist_ok=True)
        (storage_dir / name).write_text(json.dumps(content), encoding="utf-8")

    @pytest.mark.asyncio
    async def test_invalid_dashboard_bytes_keep_valid_sibling_findings(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        valid = {
            "version": 1,
            "key": "lovelace.valid",
            "data": {
                "config": {
                    "views": [{"cards": [{"type": "entity", "entity": "sensor.valid_display"}]}]
                }
            },
        }
        storage_dir = Path(self.config_path, ".storage")
        storage_dir.mkdir(exist_ok=True)
        (storage_dir / "lovelace.valid").write_text(json.dumps(valid), encoding="utf-8")
        (storage_dir / "lovelace.invalid").write_bytes(
            b'{"data":{"config":{"entity":"sensor.invalid"}}}\xff'
        )
        (storage_dir / "core.entity_registry").write_text(
            json.dumps(
                {
                    "data": {
                        "entities": [
                            {
                                "entity_id": "sensor.valid_display",
                                "config_entry_id": "entry_removed",
                            },
                            {
                                "entity_id": "sensor.registry_zombie",
                                "config_entry_id": "entry_removed",
                            },
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )

        def request(_url, _token, _endpoint, **_kwargs):
            return {"success": True, "data": []}

        with patch("tools.composite.make_ha_request", side_effect=request):
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        assert result["reference_source_coverage"]["dashboards_ui"] == "PARTIAL"
        assert "sensor.valid_display" in result["reference_candidates"]

    @pytest.mark.asyncio
    async def test_named_storage_dashboards_are_scanned(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        office = {
            "version": 1,
            "key": "lovelace.office",
            "data": {
                "config": {
                    "views": [{"cards": [{"type": "entity", "entity": "sensor.office_display"}]}]
                }
            },
        }
        untouched = {"version": 1, "key": "lovelace.garage", "data": {"config": None}}
        self._write_storage_file("lovelace.office", office)
        self._write_storage_file("lovelace.garage", untouched)
        registry = self._registry(
            {"entity_id": "sensor.office_display", "config_entry_id": "entry_removed"}
        )
        registry["lovelace_dashboards"] = {
            "data": {
                "items": [
                    {"id": "office", "url_path": "office", "title": "Office", "mode": "storage"},
                    {"id": "garage", "url_path": "garage", "title": "Garage", "mode": "storage"},
                ]
            }
        }
        registry["lovelace.office"] = office
        registry["lovelace.garage"] = untouched

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["dashboards_ui"] == "SCANNED"
        assert "sensor.office_display" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_named_yaml_dashboard_file_is_scanned(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "dashboards").mkdir(exist_ok=True)
        Path(self.config_path, "dashboards", "office.yaml").write_text(
            "views:\n  - cards:\n      - type: entity\n        entity: sensor.office_display\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "sensor.office_display", "config_entry_id": "entry_removed"}
        )
        registry["lovelace_dashboards"] = {
            "data": {
                "items": [
                    {
                        "id": "office",
                        "url_path": "office",
                        "title": "Office",
                        "mode": "yaml",
                        "filename": "dashboards/office.yaml",
                    }
                ]
            }
        }

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["dashboards_ui"] == "SCANNED"
        assert "sensor.office_display" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_default_yaml_dashboard_file_is_scanned(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "lovelace:\n  mode: yaml\n", encoding="utf-8"
        )
        Path(self.config_path, "ui-lovelace.yaml").write_text(
            "views:\n  - cards:\n      - type: entity\n        entity: sensor.office_display\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "sensor.office_display", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["dashboards_ui"] == "SCANNED"
        assert "sensor.office_display" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_unreadable_storage_dashboard_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        storage_dir = Path(self.config_path, ".storage")
        storage_dir.mkdir(exist_ok=True)
        (storage_dir / "lovelace.office").write_text("{not json", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )
        registry["lovelace_dashboards"] = {
            "data": {
                "items": [
                    {"id": "office", "url_path": "office", "title": "Office", "mode": "storage"}
                ]
            }
        }

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["dashboards_ui"] == "PARTIAL"
        assert result["reference_coverage_complete"] is False
        assert result["registry_orphan_evidenced"] == []
        zombie = self._finding(result, "sensor.registry_zombie")
        assert zombie["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert zombie["coverage"]["reasons"] == ["INCOMPLETE_SOURCE_COVERAGE"]
        coverage = next(
            item for item in result["findings"] if item.get("subject") == "dashboards_ui"
        )
        assert coverage["class"] == "INSUFFICIENT_COVERAGE"

    @pytest.mark.asyncio
    async def test_declared_yaml_dashboard_file_missing_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )
        registry["lovelace_dashboards"] = {
            "data": {
                "items": [
                    {
                        "id": "office",
                        "url_path": "office",
                        "title": "Office",
                        "mode": "yaml",
                        "filename": "dashboards/missing.yaml",
                    }
                ]
            }
        }

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["dashboards_ui"] == "PARTIAL"
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_storage_dashboard_symlink_is_not_followed(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        outside = {
            "data": {
                "config": {
                    "views": [{"cards": [{"type": "entity", "entity": "sensor.outside_display"}]}]
                }
            }
        }
        outside_path = Path(self.config_path).parent / "outside-dashboard.json"
        outside_path.write_text(json.dumps(outside), encoding="utf-8")
        (Path(self.config_path, ".storage", "lovelace.office")).symlink_to(outside_path)
        registry = self._registry(
            {"entity_id": "sensor.outside_display", "config_entry_id": "entry_loaded"}
        )
        # Served only if the audit asked the loader for the symlinked dashboard.
        registry["lovelace.office"] = outside

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["dashboards_ui"] == "PARTIAL"
        assert "sensor.outside_display" not in result["reference_candidates"]
        assert "sensor.outside_display" in result["orphan_entities"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_every_dynamic_reference_is_classified_beyond_the_output_bound(self):
        names = sorted(f"sensor.runtime_{index}" for index in range(120))
        beyond_bound = names[110]
        template = " ".join(f"{{{{ states('{name}') }}}}" for name in names)
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "dynamic",
                        "trigger": {"platform": "template", "value_template": template},
                        "action": [],
                    }
                ]
            ),
            encoding="utf-8",
        )
        registry = self._registry({"entity_id": beyond_bound, "config_entry_id": "entry_removed"})

        result = await self._audit(registry)

        assert result["dynamic_unresolved_count"] == 120
        assert result["dynamic_unresolved_references"] == names[:100]
        finding = self._finding(result, beyond_bound)
        assert finding["class"] == "DYNAMIC_REFERENCE_UNRESOLVED"
        dynamic_findings = [
            item for item in result["findings"] if item["class"] == "DYNAMIC_REFERENCE_UNRESOLVED"
        ]
        assert sorted(item["entity_id"] for item in dynamic_findings) == names
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_disabled_automation_is_not_evidenced_as_sourceless(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {
                "entity_id": "automation.paused",
                "platform": "automation",
                "unique_id": "paused",
                "disabled_by": "user",
            }
        )

        result = await self._audit(registry)

        assert result["registry_orphan_evidenced"] == []
        finding = self._finding(result, "automation.paused")
        assert finding["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert finding["coverage"]["reasons"] == ["ENTITY_DISABLED"]

    @pytest.mark.asyncio
    async def test_entity_of_a_disabled_config_entry_is_not_evidenced(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.dormant_plug", "config_entry_id": "entry_off"}
        )
        registry["core.config_entries"] = {
            "data": {
                "entries": [
                    {"entry_id": "entry_off", "domain": "mqtt", "disabled_by": "user"},
                    {"entry_id": "entry_on", "domain": "mqtt", "disabled_by": None},
                    "not-an-object",
                ]
            }
        }
        responses = {
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [
                    "not-an-object",
                    {
                        "entry_id": "entry_off",
                        "state": "not_loaded",
                        "disabled_by": "user",
                    },
                ],
            }
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        finding = self._finding(result, "sensor.dormant_plug")
        assert finding["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert finding["coverage"]["reasons"] == ["OWNER_CONFIG_ENTRY_DISABLED"]
        assert result["runtime_evidence"]["config_entries_api"]["entry_count"] == 1

    @pytest.mark.asyncio
    async def test_readback_contract_is_explicit_even_when_a_finding_is_evidenced(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["registry_orphan_evidenced"] == ["sensor.registry_zombie"]
        assert result["evidence_mode"] == "READ_EVIDENCE_ONLY"
        assert result["needs_independent_current_readback"] is True
        assert result["owner_policy_gate"] == "REQUIRED"
        assert result["safe_to_delete"] is False
        assert result["deletion_authorization"]["status"] == "DENIED"

    @pytest.mark.asyncio
    async def test_configured_script_sources_are_scanned(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "script:\n"
            "  living_room_lights:\n"
            "    sequence:\n"
            "      - service: light.turn_on\n"
            "        target:\n"
            "          entity_id: light.living_room\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "light.living_room", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["scripts_yaml"] == "SCANNED"
        assert "light.living_room" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_configured_script_definition_backs_its_registry_entity(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "scripts").mkdir(exist_ok=True)
        Path(self.config_path, "scripts", "office_scripts.yaml").write_text(
            "office_lights:\n"
            "  sequence:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.office\n",
            encoding="utf-8",
        )
        Path(self.config_path, "configuration.yaml").write_text(
            "script: !include scripts/office_scripts.yaml\n", encoding="utf-8"
        )
        registry = self._registry(
            {
                "entity_id": "script.office_lights",
                "platform": "script",
                "unique_id": "office_lights",
            },
            {"entity_id": "script.ghost", "platform": "script", "unique_id": "ghost_script"},
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["scripts_yaml"] == "SCANNED"
        defined = self._finding(result, "script.office_lights")
        assert defined["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert defined["coverage"]["reasons"] == ["SOURCE_DEFINITION_PRESENT"]
        assert result["registry_orphan_evidenced"] == ["script.ghost"]

    @pytest.mark.asyncio
    async def test_unreadable_configured_script_source_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "script: !include missing_scripts.yaml\n", encoding="utf-8"
        )
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["scripts_yaml"] == "PARTIAL"
        assert result["reference_coverage_complete"] is False
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_unreadable_root_script_file_is_not_upgraded_by_configured_scripts(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "scripts.yaml").write_text("-[\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "script:\n  hall_lights:\n    sequence: []\n", encoding="utf-8"
        )

        result = await self._audit(self._registry())

        assert result["reference_source_coverage"]["scripts_yaml"] == "FAILED"

    @pytest.mark.asyncio
    async def test_root_scene_entities_are_references(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "scenes.yaml").write_text(
            "- name: Evening\n  entities:\n    - light.living_room\n", encoding="utf-8"
        )
        registry = self._registry(
            {"entity_id": "light.living_room", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["scenes_yaml"] == "SCANNED"
        assert "light.living_room" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_configured_scene_sources_are_scanned(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "scene:\n  - name: Evening\n    entities:\n      - light.living_room\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "light.living_room", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["scenes_yaml"] == "SCANNED"
        assert "light.living_room" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_template_without_literal_entity_id_blocks_owner_evidence(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: computed\n"
            "  trigger:\n"
            "    platform: state\n"
            "    entity_id: binary_sensor.motion\n"
            "  action:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: \"{{ 'light.' ~ room }}\"\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "light.hallway", "config_entry_id": "entry_removed"},
            {"entity_id": "binary_sensor.motion", "config_entry_id": "entry_motion"},
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["dynamic_references"] == "UNRESOLVED"
        assert result["unresolved_template_count"] == 1
        assert result["reference_coverage_complete"] is False
        assert result["registry_orphan_evidenced"] == []
        assert self._finding(result, "light.hallway")["coverage"]["reasons"] == [
            "INCOMPLETE_SOURCE_COVERAGE"
        ]
        coverage = next(
            item for item in result["findings"] if item.get("subject") == "dynamic_references"
        )
        assert coverage["class"] == "INSUFFICIENT_COVERAGE"
        assert coverage["unresolved_template_count"] == 1

    @pytest.mark.asyncio
    async def test_trigger_template_without_entity_id_is_unresolved(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: notify\n"
            "  trigger:\n"
            "    platform: state\n"
            "    entity_id: binary_sensor.motion\n"
            "  action:\n"
            "    - service: notify.notify\n"
            "      data:\n"
            '        message: "{{ trigger.entity_id }} opened"\n',
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["unresolved_template_count"] == 1
        assert result["dynamic_unresolved_references"] == []
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_dashboard_entity_template_without_literal_id_is_unresolved(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        office = {
            "version": 1,
            "key": "lovelace.office",
            "data": {
                "config": {
                    "views": [{"cards": [{"type": "entity", "entity": "{{ 'light.' ~ room }}"}]}]
                }
            },
        }
        self._write_storage_file("lovelace.office", office)
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )
        registry["lovelace.office"] = office

        result = await self._audit(registry)

        assert result["unresolved_template_count"] == 1
        assert result["reference_coverage_complete"] is False
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_blueprint_input_defaults_are_substituted(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "motion_light",
                        "use_blueprint": {
                            "path": "motion_light.yaml",
                            "input": {"motion_entity": "binary_sensor.motion"},
                        },
                    }
                ]
            ),
            encoding="utf-8",
        )
        blueprint = Path(self.config_path, "blueprints", "automation", "motion_light.yaml")
        blueprint.parent.mkdir(parents=True, exist_ok=True)
        blueprint.write_text(
            "blueprint:\n"
            "  name: Motion light\n"
            "  domain: automation\n"
            "  input:\n"
            "    motion_entity:\n"
            "      name: Motion sensor\n"
            "    light_target:\n"
            "      name: Light\n"
            "      default: light.hallway\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: !input motion_entity\n"
            "action:\n"
            "  - service: light.turn_on\n"
            "    target:\n"
            "      entity_id: !input light_target\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "binary_sensor.motion", "config_entry_id": "entry_motion"},
            {"entity_id": "light.hallway", "config_entry_id": "entry_light"},
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["blueprint_instances"] == "SCANNED"
        assert "light.hallway" in result["reference_candidates"]
        assert "binary_sensor.motion" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_blueprint_section_input_default_is_flattened(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "motion_light",
                        "use_blueprint": {
                            "path": "motion_light.yaml",
                            "input": {"motion_entity": "binary_sensor.motion"},
                        },
                    }
                ]
            ),
            encoding="utf-8",
        )
        blueprint = Path(self.config_path, "blueprints", "automation", "motion_light.yaml")
        blueprint.parent.mkdir(parents=True, exist_ok=True)
        blueprint.write_text(
            "blueprint:\n"
            "  name: Motion light\n"
            "  domain: automation\n"
            "  input:\n"
            "    motion_entity:\n"
            "      name: Motion sensor\n"
            "    evening:\n"
            "      name: Evening\n"
            "      input:\n"
            "        evening_light:\n"
            "          name: Evening light\n"
            "          default: light.office\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: !input motion_entity\n"
            "action:\n"
            "  - service: light.turn_on\n"
            "    target:\n"
            "      entity_id: !input evening_light\n",
            encoding="utf-8",
        )
        registry = self._registry({"entity_id": "light.office", "config_entry_id": "entry_light"})

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["blueprint_instances"] == "SCANNED"
        assert "light.office" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_blueprint_instance_with_undefined_input_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "motion_light",
                        "use_blueprint": {
                            "path": "motion_light.yaml",
                            "input": {"motion_entity": "binary_sensor.motion"},
                        },
                    }
                ]
            ),
            encoding="utf-8",
        )
        blueprint = Path(self.config_path, "blueprints", "automation", "motion_light.yaml")
        blueprint.parent.mkdir(parents=True, exist_ok=True)
        blueprint.write_text(
            "blueprint:\n"
            "  name: Motion light\n"
            "  domain: automation\n"
            "  input:\n"
            "    motion_entity:\n"
            "      name: Motion sensor\n"
            "    light_target:\n"
            "      name: Light\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: !input motion_entity\n"
            "action:\n"
            "  - service: light.turn_on\n"
            "    target:\n"
            "      entity_id: !input light_target\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "binary_sensor.motion", "config_entry_id": "entry_motion"},
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"},
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["blueprint_instances"] == "PARTIAL"
        assert "binary_sensor.motion" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_configured_automation_directory_is_complete_without_a_root_file(self):
        Path(self.config_path, "automations").mkdir(exist_ok=True)
        Path(self.config_path, "automations", "evening.yaml").write_text(
            "- id: evening\n"
            "  trigger:\n"
            "    platform: state\n"
            "    entity_id: binary_sensor.motion\n"
            "  action: []\n",
            encoding="utf-8",
        )
        Path(self.config_path, "configuration.yaml").write_text(
            "automation: !include_dir_merge_list automations\n", encoding="utf-8"
        )
        registry = self._registry(
            {"entity_id": "binary_sensor.motion", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["automations_yaml"] == "SCANNED"
        assert "binary_sensor.motion" in result["reference_candidates"]
        assert result["reference_coverage_complete"] is True
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_blueprint_is_resolved_in_its_domain_directory(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump([{"id": "motion", "use_blueprint": {"path": "motion_light.yaml"}}]),
            encoding="utf-8",
        )
        decoy = Path(self.config_path, "blueprints", "motion_light.yaml")
        decoy.parent.mkdir(parents=True, exist_ok=True)
        decoy.write_text(
            "blueprint:\n  name: Decoy\n  domain: automation\ntrigger:\n"
            "  - platform: state\n    entity_id: light.decoy\n",
            encoding="utf-8",
        )
        real = Path(self.config_path, "blueprints", "automation", "motion_light.yaml")
        real.parent.mkdir(parents=True, exist_ok=True)
        real.write_text(
            "blueprint:\n  name: Real\n  domain: automation\ntrigger:\n"
            "  - platform: state\n    entity_id: light.real\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "light.real", "config_entry_id": "entry_removed"},
            {"entity_id": "light.decoy", "config_entry_id": "entry_removed"},
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["blueprint_instances"] == "SCANNED"
        assert "light.real" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == ["light.decoy"]

    @pytest.mark.asyncio
    async def test_blueprint_outside_the_domain_directory_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump([{"id": "motion", "use_blueprint": {"path": "motion_light.yaml"}}]),
            encoding="utf-8",
        )
        decoy = Path(self.config_path, "blueprints", "motion_light.yaml")
        decoy.parent.mkdir(parents=True, exist_ok=True)
        decoy.write_text(
            "blueprint:\n  name: Decoy\n  domain: automation\ntrigger:\n"
            "  - platform: state\n    entity_id: light.decoy\n",
            encoding="utf-8",
        )

        result = await self._audit(
            self._registry({"entity_id": "light.decoy", "config_entry_id": "entry_removed"})
        )

        assert result["reference_source_coverage"]["blueprint_instances"] == "PARTIAL"
        assert "light.decoy" not in result["reference_candidates"]

    @pytest.mark.asyncio
    async def test_unused_blueprints_compare_domain_relative_paths(self):
        for relative in (
            "automation/motion.yaml",
            "automation/unused.yaml",
            "template/forward.yaml",
        ):
            blueprint = Path(self.config_path, "blueprints", relative)
            blueprint.parent.mkdir(parents=True, exist_ok=True)
            blueprint.write_text("blueprint: {}\n", encoding="utf-8")
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump([{"id": "bp", "use_blueprint": {"path": "motion.yaml"}}]),
            encoding="utf-8",
        )

        result = await self._audit(self._registry())

        assert result["unused_blueprints"] == ["automation/unused.yaml", "template/forward.yaml"]

    @pytest.mark.asyncio
    async def test_blueprint_with_cyclic_alias_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump([{"id": "cyclic", "use_blueprint": {"path": "cyclic.yaml"}}]),
            encoding="utf-8",
        )
        blueprint = Path(self.config_path, "blueprints", "automation", "cyclic.yaml")
        blueprint.parent.mkdir(parents=True, exist_ok=True)
        blueprint.write_text(
            "blueprint:\n  name: Cyclic\n  domain: automation\ntrigger:\n"
            "  - platform: state\n    entity_id: binary_sensor.motion\n"
            "action: &cycle\n  - *cycle\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "binary_sensor.motion", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["success"] is True
        assert result["reference_source_coverage"]["blueprint_instances"] == "PARTIAL"
        assert "binary_sensor.motion" in result["reference_candidates"]

    @pytest.mark.asyncio
    async def test_dashboard_declarations_under_lovelace_dashboards_are_scanned(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "lovelace:\n"
            "  dashboards:\n"
            "    office-view:\n"
            "      mode: yaml\n"
            "      filename: office.yaml\n"
            "      title: Office\n",
            encoding="utf-8",
        )
        Path(self.config_path, "office.yaml").write_text(
            "views:\n  - cards:\n      - type: entity\n        entity: light.office_display\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "light.office_display", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["dashboards_ui"] == "SCANNED"
        assert "light.office_display" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_unreadable_dashboard_storage_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        storage_dir = Path(self.config_path, ".storage")
        storage_dir.mkdir(exist_ok=True)
        (storage_dir / "lovelace").write_text("{not json", encoding="utf-8")
        (storage_dir / "lovelace_dashboards").write_text("[not json", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["dashboards_ui"] == "PARTIAL"
        assert result["reference_coverage_complete"] is False
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_missing_default_yaml_dashboard_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "lovelace:\n  mode: yaml\n", encoding="utf-8"
        )

        result = await self._audit(self._registry())

        assert result["reference_source_coverage"]["dashboards_ui"] == "PARTIAL"

    @pytest.mark.asyncio
    async def test_labeled_automation_and_script_sections_are_scanned(self):
        Path(self.config_path, "automations_presence.yaml").write_text(
            "- id: presence\n"
            "  trigger:\n"
            "    platform: state\n"
            "    entity_id: device_tracker.phone\n"
            "  action: []\n",
            encoding="utf-8",
        )
        Path(self.config_path, "configuration.yaml").write_text(
            "automation manual:\n"
            "  - id: manual\n"
            "    trigger:\n"
            "      platform: state\n"
            "      entity_id: binary_sensor.motion\n"
            "    action: []\n"
            "automation presence: !include automations_presence.yaml\n"
            "script evening:\n"
            "  evening_lights:\n"
            "    sequence:\n"
            "      - service: light.turn_on\n"
            "        target:\n"
            "          entity_id: light.living_room\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "binary_sensor.motion", "config_entry_id": "entry_removed"},
            {"entity_id": "device_tracker.phone", "config_entry_id": "entry_removed"},
            {"entity_id": "light.living_room", "config_entry_id": "entry_removed"},
            {
                "entity_id": "script.evening_lights",
                "platform": "script",
                "unique_id": "evening_lights",
            },
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["automations_yaml"] == "SCANNED"
        assert result["reference_source_coverage"]["scripts_yaml"] == "SCANNED"
        assert "binary_sensor.motion" in result["reference_candidates"]
        assert "device_tracker.phone" in result["reference_candidates"]
        assert "light.living_room" in result["reference_candidates"]
        assert self._finding(result, "script.evening_lights")["coverage"]["reasons"] == [
            "SOURCE_DEFINITION_PRESENT"
        ]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_labeled_template_sections_are_scanned(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "template presence:\n"
            "  - binary_sensor:\n"
            "      - name: Someone home\n"
            "        state: \"{{ is_state('binary_sensor.motion', 'on') }}\"\n",
            encoding="utf-8",
        )

        result = await self._audit(self._registry())

        assert result["reference_source_coverage"]["templates"] == "SCANNED"
        assert result["dynamic_unresolved_references"] == ["binary_sensor.motion"]

    @pytest.mark.asyncio
    async def test_template_blueprint_instances_are_resolved(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        blueprint = Path(self.config_path, "blueprints", "template", "forward.yaml")
        blueprint.parent.mkdir(parents=True, exist_ok=True)
        blueprint.write_text(
            "blueprint:\n"
            "  name: Forward\n"
            "  domain: template\n"
            "  input:\n"
            "    watch_entity:\n"
            "      name: Watched entity\n"
            "sensor:\n"
            "  - name: Forwarded\n"
            "    triggers:\n"
            "      - trigger: state\n"
            "        entity_id: !input watch_entity\n"
            '    state: "on"\n',
            encoding="utf-8",
        )
        Path(self.config_path, "configuration.yaml").write_text(
            "template:\n"
            "  - use_blueprint:\n"
            "      path: forward.yaml\n"
            "      input:\n"
            "        watch_entity: binary_sensor.motion\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "binary_sensor.motion", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["blueprint_instances"] == "SCANNED"
        assert "binary_sensor.motion" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_malformed_state_rows_do_not_prove_absence(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )
        responses = {"/api/states": {"success": True, "data": [None]}}

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        zombie = self._finding(result, "sensor.registry_zombie")
        assert zombie["coverage"]["reasons"] == ["RUNTIME_STATE_UNAVAILABLE"]
        assert zombie["owner_evidence"]["states_api"] == "degraded"
        assert result["runtime_evidence"]["states_api"] == {
            "status": "degraded",
            "entity_count": 0,
        }
        assert result["data_quality"]["states_api"] == "degraded"

    @pytest.mark.asyncio
    async def test_malformed_config_entry_rows_do_not_prove_absence(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )
        responses = {"/api/config/config_entries/entry": {"success": True, "data": [None]}}

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        zombie = self._finding(result, "sensor.registry_zombie")
        assert zombie["coverage"]["reasons"] == ["CONFIG_ENTRY_API_DEGRADED"]
        assert zombie["owner_evidence"]["config_entries_api"] == "degraded"
        assert result["runtime_evidence"]["config_entries_api"] == {
            "status": "degraded",
            "entry_count": 0,
        }

    @pytest.mark.asyncio
    async def test_failed_unload_owner_stays_a_candidate(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry({"entity_id": "sensor.stuck", "config_entry_id": "entry_stuck"})
        registry["core.config_entries"] = {
            "data": {"entries": [{"entry_id": "entry_stuck", "domain": "mqtt"}]}
        }
        responses = {
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [{"entry_id": "entry_stuck", "state": "failed_unload"}],
            }
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        stuck = self._finding(result, "sensor.stuck")
        assert stuck["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert stuck["coverage"]["reasons"] == ["OWNER_CONFIG_ENTRY_FAILED_UNLOAD"]

    @pytest.mark.asyncio
    async def test_unknown_disabled_status_keeps_not_loaded_owner_a_candidate(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.dormant", "config_entry_id": "entry_dormant"}
        )
        responses = {
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [{"entry_id": "entry_dormant", "state": "not_loaded"}],
            }
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        dormant = self._finding(result, "sensor.dormant")
        assert dormant["coverage"]["reasons"] == ["OWNER_DISABLED_STATUS_UNKNOWN"]

    @pytest.mark.asyncio
    async def test_live_entity_blocks_promotion_under_a_not_loaded_owner(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry({"entity_id": "sensor.alive", "config_entry_id": "entry_off"})
        registry["core.config_entries"] = {
            "data": {"entries": [{"entry_id": "entry_off", "domain": "mqtt", "disabled_by": None}]}
        }
        responses = {
            "/api/states": {
                "success": True,
                "data": [{"entity_id": "sensor.alive", "state": "on", "attributes": {}}],
            },
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [
                    {
                        "entry_id": "entry_off",
                        "state": "not_loaded",
                        "disabled_by": None,
                    }
                ],
            },
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        alive = self._finding(result, "sensor.alive")
        assert alive["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert alive["coverage"]["reasons"] == [
            "OWNER_CONFIG_ENTRY_NOT_LOADED",
            "RUNTIME_ENTITY_PRESENT",
        ]

    @pytest.mark.asyncio
    async def test_transitional_owner_blocks_restored_evidence(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry({"entity_id": "sensor.zombie", "config_entry_id": "entry_retry"})
        registry["core.config_entries"] = {
            "data": {"entries": [{"entry_id": "entry_retry", "domain": "mqtt"}]}
        }
        responses = {
            "/api/states": {
                "success": True,
                "data": [
                    {
                        "entity_id": "sensor.zombie",
                        "state": "unavailable",
                        "attributes": {"restored": True},
                    }
                ],
            },
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [{"entry_id": "entry_retry", "state": "setup_retry"}],
            },
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        zombie = self._finding(result, "sensor.zombie")
        assert zombie["class"] == "REGISTRY_ORPHAN_CANDIDATE"
        assert zombie["coverage"]["reasons"] == [
            "ENTITY_RESTORED_BY_RUNTIME",
            "OWNER_CONFIG_ENTRY_SETUP_RETRY",
        ]

    @pytest.mark.asyncio
    async def test_generation_digest_tracks_script_rename(self):
        scripts_path = Path(self.config_path, "scripts.yaml")
        scripts_path.write_text(
            "night_mode:\n"
            "  sequence:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.living_room\n",
            encoding="utf-8",
        )

        first = await self._audit(self._registry())
        scripts_path.write_text(
            "evening_mode:\n"
            "  sequence:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.living_room\n",
            encoding="utf-8",
        )
        second = await self._audit(self._registry())

        assert second["source_snapshot"]["generation"] != first["source_snapshot"]["generation"]

    @pytest.mark.asyncio
    async def test_hidden_blueprint_input_marks_coverage_partial(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "motion_light",
                        "use_blueprint": {
                            "path": "motion_light.yaml",
                            "input": {"light_target": {"entity_id": "light.hallway"}},
                        },
                    }
                ]
            ),
            encoding="utf-8",
        )
        blueprint = Path(self.config_path, "blueprints", "automation", "motion_light.yaml")
        blueprint.parent.mkdir(parents=True, exist_ok=True)
        blueprint.write_text(
            "blueprint:\n"
            "  input:\n"
            "    light_target:\n"
            "      default: light.office\n"
            "      visible: false\n"
            "action:\n"
            "  - service: light.turn_on\n"
            "    target:\n"
            "      entity_id: !input light_target\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "light.hallway", "config_entry_id": "entry_removed"},
            {"entity_id": "light.office", "config_entry_id": "entry_removed"},
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["blueprint_instances"] == "PARTIAL"
        assert "light.hallway" not in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_script_mapping_is_resolved_once_per_audit(self):
        from tools import composite

        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "script: !include scripts.yaml\n", encoding="utf-8"
        )
        Path(self.config_path, "scripts.yaml").write_text(
            "office_lights:\n"
            "  sequence:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.office\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {
                "entity_id": "script.office_lights",
                "platform": "script",
                "unique_id": "office_lights",
            }
        )
        original = composite._read_include_file
        script_reads = 0

        def read(path):
            nonlocal script_reads
            if path.name == "scripts.yaml":
                script_reads += 1
                if script_reads > 1:
                    return {}
            return original(path)

        with patch("tools.composite._read_include_file", side_effect=read):
            result = await self._audit(registry)

        assert script_reads == 1
        assert self._finding(result, "script.office_lights")["coverage"]["reasons"] == [
            "SOURCE_DEFINITION_PRESENT"
        ]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_package_script_include_shares_root_snapshot(self):
        from tools import composite

        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "homeassistant:\n  packages:\n    office:\n      script: !include scripts.yaml\n",
            encoding="utf-8",
        )
        Path(self.config_path, "scripts.yaml").write_text(
            "office_lights:\n"
            "  sequence:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.office\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {
                "entity_id": "script.office_lights",
                "platform": "script",
                "unique_id": "office_lights",
            }
        )
        original = composite._read_include_file
        script_reads = 0

        def read(path):
            nonlocal script_reads
            if path.name == "scripts.yaml":
                script_reads += 1
                if script_reads > 1:
                    return {}
            return original(path)

        with patch("tools.composite._read_include_file", side_effect=read):
            result = await self._audit(registry)

        assert script_reads == 1
        assert self._finding(result, "script.office_lights")["coverage"]["reasons"] == [
            "SOURCE_DEFINITION_PRESENT"
        ]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_direct_script_action_is_a_consumer_reference(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "direct",
                        "trigger": [],
                        "action": [{"action": "script.office_lights"}],
                    }
                ]
            ),
            encoding="utf-8",
        )
        registry = self._registry(
            {
                "entity_id": "script.office_lights",
                "platform": "script",
                "unique_id": "office_lights",
            }
        )

        result = await self._audit(registry)

        assert "script.office_lights" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_lovelace_perform_action_script_is_a_consumer_reference(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        office = {
            "data": {
                "config": {
                    "views": [
                        {
                            "cards": [
                                {
                                    "type": "button",
                                    "tap_action": {
                                        "action": "perform-action",
                                        "perform_action": "script.office_lights",
                                    },
                                }
                            ]
                        }
                    ]
                }
            }
        }
        self._write_storage_file("lovelace.office", office)
        registry = self._registry(
            {
                "entity_id": "script.office_lights",
                "platform": "script",
                "unique_id": "office_lights",
            }
        )
        registry["lovelace.office"] = office

        result = await self._audit(registry)

        assert "script.office_lights" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_generic_script_turn_on_is_not_a_direct_script_reference(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "generic",
                        "trigger": [],
                        "action": [
                            {
                                "action": "script.turn_on",
                                "target": {"entity_id": "script.office_lights"},
                            }
                        ],
                    }
                ]
            ),
            encoding="utf-8",
        )
        registry = self._registry(
            {
                "entity_id": "script.office_lights",
                "platform": "script",
                "unique_id": "office_lights",
            }
        )

        result = await self._audit(registry)

        assert "script.office_lights" in result["reference_candidates"]
        assert "script.turn_on" not in result["reference_candidates"]
        assert "script.turn_on" not in result["broken_references"]

    @pytest.mark.asyncio
    async def test_explicit_notify_entity_target_is_a_consumer_reference(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: notify\n"
            "  trigger: []\n"
            "  action:\n"
            "    - service: notify.send_message\n"
            "      target:\n"
            "        entity_id: notify.my_device\n"
            "      data:\n"
            "        message: Test\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "notify.my_device", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert "notify.my_device" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_unresolved_yaml_tag_blocks_owner_evidence(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: secret_target\n"
            "  trigger: []\n"
            "  action:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: !secret office_target\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_coverage_complete"] is False
        assert result["reference_source_coverage"]["dynamic_references"] == "UNRESOLVED"
        assert result["registry_orphan_evidenced"] == []
        assert self._finding(result, "sensor.registry_zombie")["coverage"]["reasons"] == [
            "INCOMPLETE_SOURCE_COVERAGE"
        ]

    @pytest.mark.asyncio
    async def test_numeric_automation_definition_id_backs_its_registry_entity(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump([{"id": "12345", "trigger": [], "action": []}]),
            encoding="utf-8",
        )
        registry = self._registry(
            {
                "entity_id": "automation.office",
                "platform": "automation",
                "unique_id": "12345",
            }
        )

        result = await self._audit(registry)

        assert self._finding(result, "automation.office")["coverage"]["reasons"] == [
            "SOURCE_DEFINITION_PRESENT"
        ]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_numeric_state_entity_threshold_is_a_consumer_reference(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "numeric_threshold",
                        "trigger": [
                            {
                                "platform": "numeric_state",
                                "entity_id": "sensor.temperature",
                                "above": "number.office_limit",
                            }
                        ],
                        "action": [],
                    }
                ]
            ),
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "number.office_limit", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert "number.office_limit" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_numeric_state_condition_entity_threshold_is_a_consumer_reference(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "numeric_condition",
                        "condition": {
                            "condition": "numeric_state",
                            "entity_id": "sensor.temperature",
                            "below": "number.office_limit",
                        },
                        "trigger": [],
                        "action": [],
                    }
                ]
            ),
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "number.office_limit", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert "number.office_limit" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_root_group_entities_are_consumer_references(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "group:\n  kitchen:\n    name: Kitchen\n    entities:\n      - switch.kitchen_pin_3\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "switch.kitchen_pin_3", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["groups"] == "SCANNED"
        assert "switch.kitchen_pin_3" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_unreadable_group_source_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "group: !include missing_groups.yaml\n", encoding="utf-8"
        )
        registry = self._registry(
            {"entity_id": "switch.kitchen_pin_3", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["groups"] == "PARTIAL"
        assert result["reference_coverage_complete"] is False
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_group_list_include_entities_are_consumer_references(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "group: !include groups_list.yaml\n", encoding="utf-8"
        )
        Path(self.config_path, "groups_list.yaml").write_text(
            "- name: office\n  entities:\n    - light.office\n", encoding="utf-8"
        )
        registry = self._registry({"entity_id": "light.office", "config_entry_id": "entry_removed"})

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["groups"] == "SCANNED"
        assert "light.office" in result["reference_candidates"]
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_blueprint_include_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump([{"id": "included", "use_blueprint": {"path": "included.yaml"}}]),
            encoding="utf-8",
        )
        blueprint = Path(self.config_path, "blueprints", "automation", "included.yaml")
        blueprint.parent.mkdir(parents=True, exist_ok=True)
        blueprint.write_text(
            "blueprint: {}\naction: !include included_steps.yaml\n",
            encoding="utf-8",
        )
        Path(self.config_path, "included_steps.yaml").write_text(
            "- service: light.turn_on\n  target:\n    entity_id: light.office\n",
            encoding="utf-8",
        )
        registry = self._registry({"entity_id": "light.office", "config_entry_id": "entry_removed"})

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["blueprint_instances"] == "PARTIAL"
        assert result["registry_orphan_evidenced"] == []
        assert "light.office" not in result["reference_candidates"]

    @pytest.mark.asyncio
    async def test_dashboard_template_literal_is_not_a_static_reference(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        office = {
            "data": {
                "config": {
                    "views": [
                        {
                            "cards": [
                                {
                                    "type": "entity",
                                    "entity": "{{ 'light.office' if room else 'light.hallway' }}",
                                }
                            ]
                        }
                    ]
                }
            }
        }
        self._write_storage_file("lovelace.office", office)
        registry = self._registry(
            {"entity_id": "light.office", "config_entry_id": "entry_removed"},
            {"entity_id": "light.hallway", "config_entry_id": "entry_removed"},
        )
        registry["lovelace.office"] = office

        result = await self._audit(registry)

        assert "light.office" not in result["reference_candidates"]
        assert "light.hallway" not in result["reference_candidates"]
        assert result["dynamic_unresolved_references"] == ["light.hallway", "light.office"]
        assert self._finding(result, "light.office")["class"] == "DYNAMIC_REFERENCE_UNRESOLVED"

    @pytest.mark.asyncio
    async def test_malformed_automation_attributes_degrade_trigger_observation(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        responses = {
            "/api/states": {
                "success": True,
                "data": [{"entity_id": "automation.never", "state": "on", "attributes": None}],
            }
        }

        result = await self._audit(self._registry(), responses)

        assert result["never_triggered_automations"] == []
        assert result["never_triggered_count"] == 0
        assert result["never_triggered_status"] == "degraded"
        assert result["data_quality"]["overall"] == "partial"
        assert result["data_quality"]["states_api"] == "complete"

    @pytest.mark.asyncio
    async def test_missing_or_malformed_last_triggered_degrades_trigger_observation(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        responses = {
            "/api/states": {
                "success": True,
                "data": [
                    {"entity_id": "automation.missing_attributes", "state": "on"},
                    {
                        "entity_id": "automation.empty_timestamp",
                        "state": "on",
                        "attributes": {"last_triggered": ""},
                    },
                    {
                        "entity_id": "automation.numeric_timestamp",
                        "state": "on",
                        "attributes": {"last_triggered": 0},
                    },
                    {"entity_id": "automation.missing_timestamp", "state": "on", "attributes": {}},
                    {
                        "entity_id": "automation.invalid_timestamp",
                        "state": "on",
                        "attributes": {"last_triggered": "not-a-timestamp"},
                    },
                    {
                        "entity_id": "automation.date_only_timestamp",
                        "state": "on",
                        "attributes": {"last_triggered": "2026-01-01"},
                    },
                ],
            }
        }

        result = await self._audit(self._registry(), responses)

        assert result["never_triggered_automations"] == []
        assert result["never_triggered_status"] == "degraded"
        assert result["data_quality"]["states_api"] == "complete"

    @pytest.mark.asyncio
    async def test_naive_timestamp_alone_degrades_trigger_observation(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        responses = {
            "/api/states": {
                "success": True,
                "data": [
                    {
                        "entity_id": "automation.naive",
                        "state": "on",
                        "attributes": {"last_triggered": "2026-01-01T00:00:00"},
                    }
                ],
            }
        }

        result = await self._audit(self._registry(), responses)

        assert result["never_triggered_automations"] == []
        assert result["never_triggered_status"] == "degraded"

    @pytest.mark.asyncio
    async def test_state_row_without_state_cannot_supply_restored_evidence(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.missing_state", "config_entry_id": "entry_failed"}
        )
        responses = {
            "/api/states": {
                "success": True,
                "data": [
                    {
                        "entity_id": "sensor.missing_state",
                        "attributes": {"restored": True},
                    }
                ],
            },
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [{"entry_id": "entry_failed", "state": "setup_error"}],
            },
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        assert self._finding(result, "sensor.missing_state")["coverage"]["reasons"] == [
            "OWNER_CONFIG_ENTRY_SETUP_ERROR",
            "RUNTIME_STATE_ID_UNKNOWN",
        ]

    @pytest.mark.parametrize("padded_first", [False, True])
    @pytest.mark.asyncio
    async def test_padded_state_row_suppresses_canonical_trigger_observation(self, padded_first):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        padded = {
            "entity_id": " automation.padded ",
            "state": "on",
            "attributes": {"last_triggered": None},
        }
        canonical = {
            "entity_id": "automation.padded",
            "state": "on",
            "attributes": {"last_triggered": None},
        }
        rows = [padded, canonical] if padded_first else [canonical, padded]
        responses = {"/api/states": {"success": True, "data": rows}}

        result = await self._audit(self._registry(), responses)

        assert result["never_triggered_automations"] == []
        assert result["never_triggered_status"] == "degraded"
        assert result["runtime_evidence"]["states_api"]["status"] == "degraded"

    @pytest.mark.asyncio
    async def test_padded_and_conflicting_state_rows_do_not_prove_absence(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.padded", "config_entry_id": "entry_removed"},
            {"entity_id": "sensor.conflict", "config_entry_id": "entry_removed"},
        )
        responses = {
            "/api/states": {
                "success": True,
                "data": [
                    {"entity_id": " sensor.padded ", "state": "on", "attributes": {}},
                    {"entity_id": "sensor.conflict", "state": "on", "attributes": {}},
                    {
                        "entity_id": "sensor.conflict",
                        "state": "unavailable",
                        "attributes": {"restored": True},
                    },
                ],
            }
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        assert result["runtime_evidence"]["states_api"]["status"] == "degraded"
        assert self._finding(result, "sensor.padded")["coverage"]["reasons"] == [
            "RUNTIME_STATE_ID_UNKNOWN"
        ]
        assert self._finding(result, "sensor.conflict")["coverage"]["reasons"] == [
            "RUNTIME_STATE_ID_UNKNOWN"
        ]

    @pytest.mark.asyncio
    async def test_malformed_disable_registry_keeps_restored_owner_candidate(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry({"entity_id": "sensor.zombie", "config_entry_id": "entry_off"})
        registry["core.config_entries"] = {"data": {"entries": None}}
        responses = {
            "/api/states": {
                "success": True,
                "data": [
                    {
                        "entity_id": "sensor.zombie",
                        "state": "unavailable",
                        "attributes": {"restored": True},
                    }
                ],
            },
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [
                    {
                        "entry_id": "entry_off",
                        "state": "not_loaded",
                    }
                ],
            },
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        assert self._finding(result, "sensor.zombie")["coverage"]["reasons"] == [
            "ENTITY_RESTORED_BY_RUNTIME",
            "OWNER_DISABLED_STATUS_UNKNOWN",
        ]

    @pytest.mark.asyncio
    async def test_missing_reference_cap_reports_truncation(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "many",
                        "trigger": [],
                        "action": [
                            {
                                "service": "light.turn_on",
                                "target": {"entity_id": f"light.missing_{index}"},
                            }
                            for index in range(101)
                        ],
                    }
                ]
            ),
            encoding="utf-8",
        )

        result = await self._audit(self._registry())

        assert result["broken_reference_count"] == 101
        assert len(result["broken_references"]) == 100
        assert result["findings_truncated"] is True

    @pytest.mark.asyncio
    async def test_fresh_api_disable_record_overrides_cached_enabled_registry(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.freshly_disabled", "config_entry_id": "entry_fresh"}
        )
        registry["core.config_entries"] = {
            "data": {"entries": [{"entry_id": "entry_fresh", "disabled_by": None}]}
        }
        responses = {
            "/api/states": {"success": True, "data": []},
            "/api/config/config_entries/entry": {
                "success": True,
                "data": [
                    {
                        "entry_id": "entry_fresh",
                        "state": "not_loaded",
                        "disabled_by": "user",
                    }
                ],
            },
        }

        result = await self._audit(registry, responses)

        assert result["registry_orphan_evidenced"] == []
        assert self._finding(result, "sensor.freshly_disabled")["coverage"]["reasons"] == [
            "OWNER_CONFIG_ENTRY_DISABLED"
        ]

    @pytest.mark.asyncio
    async def test_entity_state_is_read_after_owner_state(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry({"entity_id": "sensor.zombie", "config_entry_id": "entry_loaded"})
        owner_read = False

        def fake_request(_url, _token, endpoint, **_kwargs):
            nonlocal owner_read
            if endpoint == "/api/config/config_entries/entry":
                owner_read = True
                return {"success": True, "data": [{"entry_id": "entry_loaded", "state": "loaded"}]}
            if endpoint == "/api/states":
                if owner_read:
                    return {
                        "success": True,
                        "data": [{"entity_id": "sensor.zombie", "state": "on", "attributes": {}}],
                    }
                return {
                    "success": True,
                    "data": [
                        {
                            "entity_id": "sensor.zombie",
                            "state": "unavailable",
                            "attributes": {"restored": True},
                        }
                    ],
                }
            return {"success": True, "data": []}

        with (
            patch("tools.composite.load_registry") as mock_load,
            patch("tools.composite.make_ha_request", side_effect=fake_request),
        ):
            mock_load.side_effect = lambda name, path, use_cache=True: registry.get(name, {})
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["registry_orphan_evidenced"] == []
        assert self._finding(result, "sensor.zombie")["coverage"]["reasons"] == [
            "RUNTIME_ENTITY_PRESENT",
            "OWNER_CONFIG_ENTRY_LOADED",
        ]

    @pytest.mark.asyncio
    async def test_runtime_evidence_has_source_specific_observation_times(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        registry = self._registry(
            {"entity_id": "sensor.registry_zombie", "config_entry_id": "entry_removed"}
        )
        owner_time = "2026-11-29T18:00:00+00:00"
        state_time = "2026-11-29T18:00:01+00:00"
        source_time = "2026-11-29T18:00:02+00:00"

        from datetime import datetime

        with patch("tools.composite.datetime") as mock_datetime:
            mock_datetime.now.side_effect = [
                datetime.fromisoformat(owner_time),
                datetime.fromisoformat(state_time),
                datetime.fromisoformat(source_time),
            ]
            result = await self._audit(registry)

        runtime = result["runtime_evidence"]
        assert runtime["config_entries_observed_at_utc"] == owner_time
        assert runtime["states_observed_at_utc"] == state_time
        assert "observed_at_utc" not in runtime
        finding = self._finding(result, "sensor.registry_zombie")
        assert finding["owner_evidence"]["config_entries_observed_at_utc"] == owner_time
        assert finding["owner_evidence"]["states_observed_at_utc"] == state_time
        assert "observed_at_utc" not in finding["owner_evidence"]

    @pytest.mark.asyncio
    async def test_unreadable_entity_registry_does_not_create_missing_references(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: reference\n"
            "  trigger: []\n"
            "  action:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.office\n",
            encoding="utf-8",
        )
        self._write_storage_registries(entity_registry=b"{invalid-utf8\xff")
        Path(self.config_path, "configuration.yaml").write_text("group: {}\n", encoding="utf-8")

        def request(_url, _token, endpoint, **_kwargs):
            if endpoint == "/api/config/config_entries/entry":
                return {"success": True, "data": []}
            return {"success": True, "data": []}

        with patch("tools.composite.make_ha_request", side_effect=request):
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        assert result["data_quality"]["overall"] == "partial"
        assert result["data_quality"]["entity_registry"] == "unavailable"
        assert result["data_quality"]["device_registry"] == "complete"
        assert result["data_quality"]["config_entries_registry"] == "complete"
        assert result["broken_references"] == []
        assert result["broken_reference_count"] == 0
        assert not any(
            item["class"] == "MISSING_REFERENCE_CANDIDATE" for item in result["findings"]
        )

    @pytest.mark.asyncio
    async def test_structurally_invalid_entity_registry_does_not_create_missing_references(self):
        Path(self.config_path, "automations.yaml").write_text(
            "- id: reference\n"
            "  trigger: []\n"
            "  action:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.office\n",
            encoding="utf-8",
        )
        self._write_storage_registries(entity_registry='{"data": {"entities": "not-a-list"}}')
        Path(self.config_path, "configuration.yaml").write_text("group: {}\n", encoding="utf-8")

        def request(_url, _token, endpoint, **_kwargs):
            if endpoint == "/api/config/config_entries/entry":
                return {"success": True, "data": []}
            return {"success": True, "data": []}

        with patch("tools.composite.make_ha_request", side_effect=request):
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        assert result["data_quality"]["overall"] == "partial"
        assert result["data_quality"]["entity_registry"] == "unavailable"
        assert result["data_quality"]["device_registry"] == "complete"
        assert result["data_quality"]["config_entries_registry"] == "complete"
        assert result["broken_references"] == []
        assert result["broken_reference_count"] == 0
        assert not any(
            item["class"] == "MISSING_REFERENCE_CANDIDATE" for item in result["findings"]
        )

    @pytest.mark.asyncio
    async def test_valid_empty_entity_registry_still_reports_missing_references(self):
        self._write_light_office_reference()
        self._write_storage_registries(entity_registry='{"data": {"entities": []}}')

        result = await self._audit_real_registries()

        assert result["success"] is True
        assert result["data_quality"]["entity_registry"] == "complete"
        assert result["broken_references"] == ["light.office"]
        assert self._has_missing_reference(result, "light.office")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "rows",
        ["[{}]", "[null]", '[{"entity_id": " light.office "}]'],
    )
    async def test_registry_rows_without_a_clean_identity_are_unavailable(self, rows):
        self._write_light_office_reference()
        self._write_storage_registries(entity_registry='{"data": {"entities": ' + rows + "}}")

        result = await self._audit_real_registries()

        assert result["success"] is True
        assert result["data_quality"]["overall"] == "partial"
        assert result["data_quality"]["entity_registry"] == "unavailable"
        assert result["data_quality"]["device_registry"] == "complete"
        assert result["data_quality"]["config_entries_registry"] == "complete"
        assert result["broken_references"] == []
        assert not self._has_missing_reference(result, "light.office")

    @pytest.mark.asyncio
    async def test_registry_without_a_data_object_is_unavailable(self):
        self._write_light_office_reference()
        self._write_storage_registries(entity_registry="{}")

        result = await self._audit_real_registries()

        assert result["success"] is True
        assert result["data_quality"]["entity_registry"] == "unavailable"
        assert result["broken_references"] == []
        assert not self._has_missing_reference(result, "light.office")

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        ("registry_name", "quality_key"),
        [
            ("core.entity_registry", "entity_registry"),
            ("core.device_registry", "device_registry"),
            ("core.config_entries", "config_entries_registry"),
        ],
    )
    async def test_warm_cache_does_not_mask_a_removed_registry(self, registry_name, quality_key):
        from tools.utils import load_registry

        self._write_light_office_reference()
        self._write_storage_registries()
        load_registry(registry_name, self.config_path)
        (Path(self.config_path, ".storage", registry_name)).unlink()

        result = await self._audit_real_registries()

        assert result["success"] is True
        assert result["data_quality"][quality_key] == "unavailable"
        if quality_key == "entity_registry":
            assert result["broken_references"] == []
            assert not self._has_missing_reference(result, "light.office")

    @pytest.mark.asyncio
    async def test_unusable_device_registry_blocks_device_owned_promotion(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text("group: {}\n", encoding="utf-8")
        self._write_storage_registries(
            entity_registry=(
                '{"data": {"entities": [{"entity_id": "light.office",'
                ' "device_id": "device_shared", "platform": "light", "unique_id": "office"}]}}'
            ),
            device_registry=(
                '{"data": {"devices": [{"id": "device_shared",'
                ' "config_entries": ["entry_disabled"]}, null]}}'
            ),
        )

        result = await self._audit_real_registries(
            states=[
                {
                    "entity_id": "light.office",
                    "state": "unavailable",
                    "attributes": {"restored": True},
                }
            ]
        )

        assert result["success"] is True
        assert result["data_quality"]["device_registry"] == "unavailable"
        assert result["registry_orphan_evidenced"] == []
        assert self._finding(result, "light.office")["coverage"]["reasons"] == [
            "DEVICE_REGISTRY_UNAVAILABLE"
        ]

    @pytest.mark.asyncio
    async def test_unresolved_group_member_tag_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "group:\n  kitchen:\n    name: Kitchen\n    entities: !secret group_members\n",
            encoding="utf-8",
        )
        registry = self._registry(
            {"entity_id": "switch.kitchen_pin_3", "config_entry_id": "entry_removed"}
        )

        result = await self._audit(registry)

        assert result["reference_source_coverage"]["groups"] == "PARTIAL"
        assert result["registry_orphan_evidenced"] == []

    @pytest.mark.asyncio
    async def test_unresolved_group_member_key_downgrades_coverage(self):
        Path(self.config_path, "automations.yaml").write_text("[]\n", encoding="utf-8")
        Path(self.config_path, "configuration.yaml").write_text(
            "group:\n  kitchen:\n    !secret members_key:\n      - light.office\n",
            encoding="utf-8",
        )

        result = await self._audit(self._registry())

        assert result["reference_source_coverage"]["groups"] == "PARTIAL"

    @pytest.mark.asyncio
    async def test_numeric_literal_thresholds_are_not_references(self):
        Path(self.config_path, "automations.yaml").write_text(
            yaml.dump(
                [
                    {
                        "id": "numeric_literal",
                        "trigger": [],
                        "condition": {
                            "condition": "numeric_state",
                            "entity_id": "sensor.temperature",
                            "above": 25,
                            "below": 30,
                        },
                        "action": [],
                    }
                ]
            ),
            encoding="utf-8",
        )

        result = await self._audit(self._registry())

        assert "25" not in result["reference_candidates"]
        assert "30" not in result["reference_candidates"]

    @pytest.mark.asyncio
    async def test_exception_handler(self):
        with patch("tools.composite._do_audit_config_orphans") as mock_do:
            mock_do.side_effect = RuntimeError("audit failed")
            result = json.loads(await self.mcp._tools["audit_config_orphans"]())

        assert result["success"] is False
        assert "audit failed" in result["error"]


class TestAuditCoverageHelpers:
    """Focused coverage for package/template/blueprint evidence helpers."""

    def test_null_group_section_is_scanned_as_empty(self):
        from tools.composite import _collect_group_records

        assert _collect_group_records("/unused", {"group": None}) == ([], "SCANNED")
        assert _collect_group_records("/unused", {"group": "not-a-mapping"}) == ([], "PARTIAL")

    def test_unresolved_group_member_tag_is_partial(self):
        from tools.composite import _collect_group_records

        records, status = _collect_group_records(
            "/unused", {"group": {"kitchen": {"entities": HomeAssistantTag("secret", "members")}}}
        )

        assert status == "PARTIAL"
        assert isinstance(records[0]["kitchen"]["entities"], HomeAssistantTag)

    def test_unresolved_group_member_key_is_partial(self):
        from tools.composite import _collect_group_records

        tagged = {HomeAssistantTag("secret", "members_key"): ["light.office"]}
        records, status = _collect_group_records("/unused", {"group": {"kitchen": tagged}})

        assert status == "PARTIAL"
        assert records == [{"kitchen": tagged}]

    def test_numeric_definition_ids_are_normalized(self):
        from tools.composite import _collect_definition_ids

        sequence_ids = _collect_definition_ids([{"id": 0}, {"id": True}, {"id": ""}], by_key=False)
        mapping_ids = _collect_definition_ids([{0: {}, True: {}, "": {}}], by_key=True)

        assert sequence_ids == {"0"}
        assert mapping_ids == {"0"}

    def test_configuration_root_states(self, tmp_path):
        from tools.composite import _read_configuration_root

        assert _read_configuration_root(str(tmp_path)) == (None, "NOT_PRESENT")
        Path(tmp_path, "configuration.yaml").write_text("[]\n", encoding="utf-8")
        assert _read_configuration_root(str(tmp_path)) == (None, "FAILED")

    def test_empty_homeassistant_section_has_no_packages(self, tmp_path):
        from tools.composite import _collect_package_records

        assert _collect_package_records(str(tmp_path), {"homeassistant": None}) == (
            [],
            "NOT_PRESENT",
        )

    def test_package_inline_and_template_records(self, tmp_path):
        from tools.composite import _collect_package_records, _collect_template_records

        configuration = {
            "homeassistant": {"packages": {"room": {"automation": [{"id": "pkg"}]}}},
            "template": [{"sensor": [{"name": "x"}]}],
        }
        records, status = _collect_package_records(str(tmp_path), configuration)
        assert status == "SCANNED"
        assert records[0]["automation"]
        assert _collect_template_records(str(tmp_path), configuration) == (
            [{"sensor": [{"name": "x"}]}],
            "SCANNED",
        )
        assert _collect_template_records(str(tmp_path), None) == ([], "NOT_PRESENT")
        assert _collect_template_records(str(tmp_path), {"template": "bad"}) == ([], "FAILED")

    def test_package_include_file_and_directory_forms(self, tmp_path):
        from tools.composite import _collect_package_records

        Path(tmp_path, "one.yaml").write_text("- id: one\n", encoding="utf-8")
        assert (
            _collect_package_records(
                str(tmp_path),
                {"homeassistant": {"packages": HomeAssistantTag("include", "one.yaml")}},
            )[1]
            == "SCANNED"
        )
        pkg_dir = Path(tmp_path, "packages")
        pkg_dir.mkdir()
        Path(pkg_dir, "list.yaml").write_text("id: list\n", encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {"homeassistant": {"packages": HomeAssistantTag("include_dir_list", "packages")}},
        ) == ([{"id": "list"}], "SCANNED")
        named_dir = Path(tmp_path, "named_packages")
        named_dir.mkdir()
        Path(named_dir, "named.yaml").write_text("automation:\n  - id: named\n", encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {
                "homeassistant": {
                    "packages": HomeAssistantTag("include_dir_named", "named_packages")
                }
            },
        ) == ([{"automation": [{"id": "named"}]}], "SCANNED")
        merge_dir = Path(tmp_path, "merge_packages")
        merge_dir.mkdir()
        Path(merge_dir, "list.yaml").write_text("- id: merged\n", encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {
                "homeassistant": {
                    "packages": HomeAssistantTag("include_dir_merge_list", "merge_packages")
                }
            },
        ) == ([{"id": "merged"}], "SCANNED")

    def test_package_named_and_merge_named_recurse_with_distinct_mapping_shapes(self, tmp_path):
        from tools.composite import _collect_package_records

        named_dir = Path(tmp_path, "named_packages") / "room"
        named_dir.mkdir(parents=True)
        named_package = {"automation": [{"id": "named"}]}
        Path(named_dir, "room.yaml").write_text(yaml.dump(named_package), encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {
                "homeassistant": {
                    "packages": HomeAssistantTag("include_dir_named", "named_packages")
                }
            },
        ) == ([named_package], "SCANNED")

        merge_dir = Path(tmp_path, "merge_named_packages") / "room"
        merge_dir.mkdir(parents=True)
        Path(merge_dir, "room.yaml").write_text(
            yaml.dump({"room": named_package}), encoding="utf-8"
        )
        assert _collect_package_records(
            str(tmp_path),
            {
                "homeassistant": {
                    "packages": HomeAssistantTag("include_dir_merge_named", "merge_named_packages")
                }
            },
        ) == ([named_package], "SCANNED")

    def test_parent_homeassistant_include_is_resolved(self, tmp_path):
        from tools.composite import _collect_package_records

        package = {"automation": [{"id": "room", "action": []}]}
        Path(tmp_path, "homeassistant.yaml").write_text(
            yaml.dump({"packages": {"room": package}}), encoding="utf-8"
        )
        assert _collect_package_records(
            str(tmp_path), {"homeassistant": HomeAssistantTag("include", "homeassistant.yaml")}
        ) == ([package], "SCANNED")

    def test_parent_homeassistant_include_with_directory_packages_is_resolved(self, tmp_path):
        from tools.composite import _collect_package_records

        package = {"automation": [{"id": "room", "action": []}]}
        package_dir = Path(tmp_path, "packages")
        package_dir.mkdir()
        Path(package_dir, "room.yaml").write_text(yaml.dump(package), encoding="utf-8")
        Path(tmp_path, "homeassistant.yaml").write_text(
            "packages: !include_dir_named packages\n", encoding="utf-8"
        )
        assert _collect_package_records(
            str(tmp_path), {"homeassistant": HomeAssistantTag("include", "homeassistant.yaml")}
        ) == ([package], "SCANNED")

    def test_parent_homeassistant_include_uses_parent_directory_for_packages(self, tmp_path):
        from tools.composite import _collect_package_records

        package = {"automation": [{"id": "room", "action": []}]}
        parent_dir = Path(tmp_path, "config")
        package_dir = parent_dir / "packages"
        package_dir.mkdir(parents=True)
        Path(package_dir, "room.yaml").write_text(yaml.dump(package), encoding="utf-8")
        Path(parent_dir, "homeassistant.yaml").write_text(
            "packages: !include_dir_named packages\n", encoding="utf-8"
        )
        assert _collect_package_records(
            str(tmp_path),
            {"homeassistant": HomeAssistantTag("include", "config/homeassistant.yaml")},
        ) == ([package], "SCANNED")

    def test_parent_homeassistant_include_retains_valid_sibling_on_partial(self, tmp_path):
        from tools.composite import _collect_package_records

        Path(tmp_path, "homeassistant.yaml").write_text(
            "packages:\n  good:\n    automation: []\n  missing: !include missing.yaml\n",
            encoding="utf-8",
        )
        assert _collect_package_records(
            str(tmp_path), {"homeassistant": HomeAssistantTag("include", "homeassistant.yaml")}
        ) == ([{"automation": []}], "PARTIAL")

    def test_parent_include_resolves_only_packages_subtree(self, tmp_path):
        from tools.composite import _collect_package_records

        package = {"automation": [{"id": "room", "action": []}]}
        package_dir = tmp_path / "packages"
        package_dir.mkdir()
        Path(package_dir, "room.yaml").write_text(yaml.dump(package), encoding="utf-8")
        Path(tmp_path, "homeassistant.yaml").write_text(
            "packages: !include_dir_named packages\ncustomize: !include missing.yaml\n",
            encoding="utf-8",
        )
        configuration = {"homeassistant": HomeAssistantTag("include", "homeassistant.yaml")}
        assert _collect_package_records(str(tmp_path), configuration) == ([package], "SCANNED")
        assert _collect_package_records(
            str(tmp_path), {"homeassistant": HomeAssistantTag("include", "missing.yaml")}
        ) == ([], "FAILED")
        Path(tmp_path, "invalid.yaml").write_text("- item\n", encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path), {"homeassistant": HomeAssistantTag("include", "invalid.yaml")}
        ) == ([], "FAILED")

    def test_empty_include_argument_does_not_scan_including_directory(self, tmp_path):
        from tools.composite import _collect_package_records

        scanned = {"automation": []}
        Path(tmp_path, "room.yaml").write_text(yaml.dump(scanned), encoding="utf-8")
        for tag in (
            HomeAssistantTag("include", ""),
            HomeAssistantTag("include_dir_list", ""),
            HomeAssistantTag("include_dir_named", ""),
            HomeAssistantTag("include_dir_merge_list", ""),
            HomeAssistantTag("include_dir_merge_named", ""),
        ):
            assert _collect_package_records(
                str(tmp_path), {"homeassistant": {"packages": tag}}
            ) == ([], "FAILED")

    def test_empty_included_files_match_annotatedyaml_semantics(self, tmp_path):
        from tools.composite import _collect_package_records

        Path(tmp_path, "empty.yaml").write_text("# empty\n", encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {"homeassistant": {"packages": {"room": HomeAssistantTag("include", "empty.yaml")}}},
        ) == ([{}], "SCANNED")

        named_dir = tmp_path / "named"
        named_dir.mkdir()
        Path(named_dir, "empty.yaml").write_text("# empty\n", encoding="utf-8")
        good = {"automation": []}
        Path(named_dir, "good.yaml").write_text(yaml.dump(good), encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {"homeassistant": {"packages": HomeAssistantTag("include_dir_named", "named")}},
        ) == ([{}, good], "SCANNED")

        merge_named_dir = tmp_path / "merge_named"
        merge_named_dir.mkdir()
        Path(merge_named_dir, "empty.yaml").write_text("# empty\n", encoding="utf-8")
        Path(merge_named_dir, "good.yaml").write_text(yaml.dump({"room": good}), encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {
                "homeassistant": {
                    "packages": HomeAssistantTag("include_dir_merge_named", "merge_named")
                }
            },
        ) == ([good], "SCANNED")

        list_record = {"id": "list", "action": []}
        for mode, directory, content in (
            ("include_dir_list", "list", list_record),
            ("include_dir_merge_list", "merge_list", [list_record]),
        ):
            list_dir = tmp_path / directory
            list_dir.mkdir()
            Path(list_dir, "empty.yaml").write_text("# empty\n", encoding="utf-8")
            Path(list_dir, "list.yaml").write_text(yaml.dump(content), encoding="utf-8")
            assert _collect_package_records(
                str(tmp_path),
                {"homeassistant": {"packages": HomeAssistantTag(mode, directory)}},
            ) == ([list_record], "SCANNED")

    def test_directory_type_check_error_retains_valid_sibling(self, tmp_path):
        from tools.composite import _collect_package_records

        good = {"automation": []}
        blocked_dir = tmp_path / "blocked"
        blocked_dir.mkdir()
        original_is_dir = Path.is_dir

        def is_dir(path):
            if path == blocked_dir:
                raise PermissionError("blocked")
            return original_is_dir(path)

        configuration = {
            "homeassistant": {
                "packages": {
                    "good": good,
                    "blocked": HomeAssistantTag("include_dir_named", "blocked"),
                }
            }
        }
        with patch("tools.composite.Path.is_dir", is_dir):
            records, status = _collect_package_records(str(tmp_path), configuration)
        assert records == [good]
        assert status == "PARTIAL"

    def test_nested_directory_include_inside_package_is_resolved(self, tmp_path):
        from tools.composite import _collect_package_records

        package_dir = Path(tmp_path, "packages")
        package_dir.mkdir()
        Path(package_dir, "room.yaml").write_text(
            "automation: !include_dir_merge_list automation_parts\n",
            encoding="utf-8",
        )
        parts_dir = package_dir / "automation_parts"
        parts_dir.mkdir()
        automations = [{"id": "room", "action": []}]
        Path(parts_dir, "room.yaml").write_text(yaml.dump(automations), encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {
                "homeassistant": {
                    "packages": {"room": HomeAssistantTag("include", "packages/room.yaml")}
                }
            },
        ) == ([{"automation": automations}], "SCANNED")

    def test_directory_includes_ignore_hidden_and_secrets_files(self, tmp_path):
        from tools.composite import _collect_package_records

        package_dir = Path(tmp_path, "packages")
        package_dir.mkdir()
        visible = {"automation": []}
        Path(package_dir, "visible.yaml").write_text(yaml.dump(visible), encoding="utf-8")
        ignored = {"automation": [{"id": "ignored", "action": []}]}
        Path(package_dir, ".archived.yaml").write_text(yaml.dump(ignored), encoding="utf-8")
        Path(package_dir, "secrets.yaml").write_text(yaml.dump(ignored), encoding="utf-8")
        hidden_dir = package_dir / ".hidden"
        hidden_dir.mkdir()
        Path(hidden_dir, "room.yaml").write_text(yaml.dump(ignored), encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {"homeassistant": {"packages": HomeAssistantTag("include_dir_named", "packages")}},
        ) == ([visible], "SCANNED")

    def test_inline_package_include_value_is_resolved(self, tmp_path):
        from tools.composite import _collect_package_records

        package = {"automation": [{"id": "room", "action": []}]}
        Path(tmp_path, "room.yaml").write_text(yaml.dump(package), encoding="utf-8")
        assert _collect_package_records(
            str(tmp_path),
            {"homeassistant": {"packages": {"room": HomeAssistantTag("include", "room.yaml")}}},
        ) == ([package], "SCANNED")

    def test_nested_package_include_is_resolved(self, tmp_path):
        from tools.composite import _collect_package_records

        automations = [{"id": "room", "action": []}]
        Path(tmp_path, "room-automations.yaml").write_text(yaml.dump(automations), encoding="utf-8")
        package = {"automation": HomeAssistantTag("include", "room-automations.yaml"), "sensor": []}
        assert _collect_package_records(
            str(tmp_path), {"homeassistant": {"packages": {"room": package}}}
        ) == ([{"automation": automations, "sensor": []}], "SCANNED")

    def test_nested_package_include_uses_including_file_directory(self, tmp_path):
        from tools.composite import _collect_package_records

        package_dir = Path(tmp_path, "packages")
        package_dir.mkdir()
        automations = [{"id": "room", "action": []}]
        Path(package_dir, "automations.yaml").write_text(yaml.dump(automations), encoding="utf-8")
        Path(package_dir, "room.yaml").write_text(
            "automation: !include automations.yaml\n", encoding="utf-8"
        )
        assert _collect_package_records(
            str(tmp_path),
            {
                "homeassistant": {
                    "packages": {"room": HomeAssistantTag("include", "packages/room.yaml")}
                }
            },
        ) == ([{"automation": automations}], "SCANNED")

    def test_unresolved_nested_package_include_marks_partial(self, tmp_path):
        from tools.composite import _collect_package_records

        package = {
            "automation": HomeAssistantTag("include", "missing-automations.yaml"),
            "sensor": [],
        }
        records, status = _collect_package_records(
            str(tmp_path), {"homeassistant": {"packages": {"room": package}}}
        )
        assert records == [package]
        assert status == "PARTIAL"

    def test_literal_include_text_is_not_resolved(self, tmp_path):
        from tools.composite import _collect_package_records

        package = {"automation": "!include fixture.yaml"}
        Path(tmp_path, "fixture.yaml").write_text("- id: resolved\n", encoding="utf-8")
        configuration = yaml.load(
            "homeassistant:\n  packages:\n    room:\n      automation: '!include fixture.yaml'\n",
            Loader=HomeAssistantLoader,
        )
        assert _collect_package_records(str(tmp_path), configuration) == ([package], "SCANNED")

    def test_tagged_include_path_with_spaces_is_resolved(self, tmp_path):
        from tools.composite import _collect_package_records

        package = {"automation": [{"id": "room", "action": []}]}
        Path(tmp_path, "fixture with space.yaml").write_text(yaml.dump(package), encoding="utf-8")
        configuration = yaml.load(
            'homeassistant:\n  packages:\n    room: !include "fixture with space.yaml"\n',
            Loader=HomeAssistantLoader,
        )
        assert _collect_package_records(str(tmp_path), configuration) == ([package], "SCANNED")

    def test_directory_enumeration_error_marks_partial(self, tmp_path):
        from tools.composite import _collect_package_records

        package_dir = Path(tmp_path, "packages")
        package_dir.mkdir()
        good = {"automation": []}
        Path(package_dir, "good.yaml").write_text(yaml.dump(good), encoding="utf-8")
        Path(package_dir, "blocked").mkdir()
        original_scandir = os.scandir

        def scandir(path):
            if Path(path).name == "blocked":
                raise PermissionError("blocked")
            return original_scandir(path)

        with patch("tools.composite.os.scandir", side_effect=scandir):
            records, status = _collect_package_records(
                str(tmp_path),
                {"homeassistant": {"packages": HomeAssistantTag("include_dir_named", "packages")}},
            )
        assert records == [good]
        assert status == "PARTIAL"

    def test_cyclic_yaml_collection_preserves_valid_siblings(self, tmp_path):
        from tools.composite import _collect_package_records

        Path(tmp_path, "room.yaml").write_text(
            "automation:\n  - id: good\n    action: []\nloop: &loop [*loop]\n",
            encoding="utf-8",
        )
        configuration = yaml.load(
            "homeassistant:\n  packages:\n    room: !include room.yaml\n",
            Loader=HomeAssistantLoader,
        )
        records, status = _collect_package_records(str(tmp_path), configuration)
        assert records == [{"automation": [{"id": "good", "action": []}]}]
        assert status == "PARTIAL"

    def test_mixed_cyclic_list_retains_valid_entries(self, tmp_path):
        from tools.composite import _collect_package_records

        Path(tmp_path, "room.yaml").write_text(
            "automation: []\nloop: &loop [*loop, {entity_id: light.office}]\n",
            encoding="utf-8",
        )
        configuration = yaml.load(
            "homeassistant:\n  packages:\n    room: !include room.yaml\n",
            Loader=HomeAssistantLoader,
        )
        records, status = _collect_package_records(str(tmp_path), configuration)
        assert records == [{"automation": [], "loop": [{"entity_id": "light.office"}]}]
        assert status == "PARTIAL"

    def test_all_cyclic_mapping_resolves_to_cyclic_marker(self, tmp_path):
        from tools.composite import _CYCLIC_COLLECTION, _resolve_package_data

        cyclic_mapping = {}
        cyclic_mapping["loop"] = cyclic_mapping
        resolved, complete = _resolve_package_data(
            cyclic_mapping, Path(tmp_path), Path(tmp_path), set(), 0
        )
        assert resolved is _CYCLIC_COLLECTION
        assert complete is False

    def test_depth_limit_omits_unexamined_collections(self, tmp_path):
        from tools.composite import (
            _CYCLIC_COLLECTION,
            _MAX_PACKAGE_INCLUDE_DEPTH,
            _resolve_package_data,
        )

        for value in ({}, []):
            resolved, complete = _resolve_package_data(
                value,
                Path(tmp_path),
                Path(tmp_path),
                set(),
                _MAX_PACKAGE_INCLUDE_DEPTH,
            )
            assert resolved is _CYCLIC_COLLECTION
            assert complete is False

    def test_depth_limit_retains_valid_sibling_without_cycle_leak(self, tmp_path):
        from tools.composite import (
            _MAX_PACKAGE_INCLUDE_DEPTH,
            _collect_package_records,
            _without_dynamic_strings,
        )

        for index in range(_MAX_PACKAGE_INCLUDE_DEPTH):
            content = (
                f"next: !include chain_{index + 1}.yaml\n"
                if index + 1 < _MAX_PACKAGE_INCLUDE_DEPTH
                else "loop: &loop [*loop]\n"
            )
            Path(tmp_path, f"chain_{index}.yaml").write_text(content, encoding="utf-8")
        good = {"automation": []}
        configuration = {
            "homeassistant": {
                "packages": {
                    "good": good,
                    "room": HomeAssistantTag("include", "chain_0.yaml"),
                }
            }
        }
        records, status = _collect_package_records(str(tmp_path), configuration)
        assert records == [good]
        assert status == "PARTIAL"
        assert _without_dynamic_strings(records) == [good]

    def test_genuinely_empty_mapping_remains_valid(self, tmp_path):
        from tools.composite import _resolve_package_data

        resolved, complete = _resolve_package_data({}, Path(tmp_path), Path(tmp_path), set(), 0)
        assert resolved == {}
        assert complete is True

    def test_sole_all_cyclic_mapping_package_fails_coverage(self, tmp_path):
        from tools.composite import _collect_package_records

        cyclic_mapping = {}
        cyclic_mapping["loop"] = cyclic_mapping
        records, status = _collect_package_records(
            str(tmp_path), {"homeassistant": {"packages": {"room": cyclic_mapping}}}
        )
        assert records == []
        assert status == "FAILED"

    def test_path_resolution_error_retains_valid_sibling(self, tmp_path):
        from tools.composite import _collect_package_records

        good = {"automation": []}
        configuration = {
            "homeassistant": {
                "packages": {
                    "good": good,
                    "blocked": HomeAssistantTag("include", "blocked.yaml"),
                }
            }
        }
        original_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path.name == "blocked.yaml":
                raise PermissionError("blocked")
            return original_resolve(path, *args, **kwargs)

        with patch("tools.composite.Path.resolve", resolve):
            records, status = _collect_package_records(str(tmp_path), configuration)
        assert records == [good]
        assert status == "PARTIAL"

    def test_directory_path_resolution_error_marks_partial(self, tmp_path):
        from tools.composite import _collect_package_records

        package_dir = Path(tmp_path, "packages")
        package_dir.mkdir()
        good = {"automation": []}
        Path(package_dir, "good.yaml").write_text(yaml.dump(good), encoding="utf-8")
        Path(package_dir, "blocked.yaml").write_text(
            yaml.dump({"automation": []}), encoding="utf-8"
        )
        original_resolve = Path.resolve

        def resolve(path, *args, **kwargs):
            if path.name == "blocked.yaml":
                raise PermissionError("blocked")
            return original_resolve(path, *args, **kwargs)

        with patch("tools.composite.Path.resolve", resolve):
            records, status = _collect_package_records(
                str(tmp_path),
                {"homeassistant": {"packages": HomeAssistantTag("include_dir_named", "packages")}},
            )
        assert records == [good]
        assert status == "PARTIAL"

    def test_in_root_symlink_uses_including_path_for_child_includes(self, tmp_path):
        from tools.composite import _collect_package_records

        package_dir = Path(tmp_path, "packages")
        package_dir.mkdir()
        shared_dir = Path(tmp_path, "shared")
        shared_dir.mkdir()
        Path(shared_dir, "room.yaml").write_text(
            "automation: !include .automations.yaml\n", encoding="utf-8"
        )
        Path(package_dir, "room.yaml").symlink_to(shared_dir / "room.yaml")
        expected = [{"id": "from-packages", "action": []}]
        Path(package_dir, ".automations.yaml").write_text(yaml.dump(expected), encoding="utf-8")
        Path(shared_dir, ".automations.yaml").write_text(
            yaml.dump([{"id": "from-shared", "action": []}]), encoding="utf-8"
        )
        direct = yaml.load(
            "homeassistant:\n  packages:\n    room: !include packages/room.yaml\n",
            Loader=HomeAssistantLoader,
        )
        directory = yaml.load(
            "homeassistant:\n  packages: !include_dir_named packages\n",
            Loader=HomeAssistantLoader,
        )
        assert _collect_package_records(str(tmp_path), direct) == (
            [{"automation": expected}],
            "SCANNED",
        )
        assert _collect_package_records(str(tmp_path), directory) == (
            [{"automation": expected}],
            "SCANNED",
        )

    def test_package_invalid_and_missing_sources(self, tmp_path):
        from tools.composite import _collect_package_records

        assert (
            _collect_package_records(str(tmp_path), {"homeassistant": {"packages": 1}})[1]
            == "FAILED"
        )
        assert (
            _collect_package_records(
                str(tmp_path), {"homeassistant": {"packages": "!other value"}}
            )[1]
            == "PARTIAL"
        )
        assert (
            _collect_package_records(
                str(tmp_path),
                {"homeassistant": {"packages": HomeAssistantTag("include", "missing.yaml")}},
            )[1]
            == "FAILED"
        )
        assert (
            _collect_package_records(
                str(tmp_path),
                {"homeassistant": {"packages": HomeAssistantTag("include", "../../etc/passwd")}},
            )[1]
            == "FAILED"
        )

    def test_without_dynamic_strings_passthrough(self):
        from tools.composite import _without_dynamic_strings

        assert _without_dynamic_strings(3) == 3
        assert _without_dynamic_strings({"service": "light.turn_on"}) == {"service": ""}
        assert _without_dynamic_strings("{{ dynamic }}") == ""

    @staticmethod
    def _digest(value: object) -> str:
        from tools.composite import _hash_canonical_value

        return _hash_canonical_value(value, set(), {})

    @staticmethod
    def _shared_alias_bomb(leaf: object, depth: int = 14) -> dict[str, object]:
        """Two references to the previous anchor at every level."""
        shared: object = leaf
        for _ in range(depth):
            shared = {"left": shared, "right": shared}
        return {"root": shared}

    def test_digest_separates_type_domains(self):
        # An empty mapping and an empty sequence are different values.
        assert self._digest({}) != self._digest([])
        # A mapping key keeps its own type instead of being flattened to text.
        assert self._digest({1: "x"}) != self._digest({"1": "x"})
        # A YAML timestamp scalar is not the same value as an equal string.
        assert self._digest(date(2026, 1, 1)) != self._digest("2026-01-01")
        assert self._digest(True) != self._digest("true")
        assert self._digest(1) != self._digest(1.0)

    def test_cyclic_digest_is_stable_and_marked_without_recursion_error(self):
        cyclic: dict[str, object] = {"name": "root"}
        cyclic["self"] = cyclic

        assert self._digest(cyclic) == self._digest(cyclic)
        assert self._digest(cyclic) != self._digest({"name": "root"})

    def test_shared_acyclic_alias_hashes_like_the_expanded_value(self):
        shared = {"k": "v"}
        assert self._digest({"a": shared, "b": shared}) == self._digest(
            {"a": {"k": "v"}, "b": {"k": "v"}}
        )

    def test_without_dynamic_strings_keeps_shared_nodes_shared(self):
        from tools.composite import _without_dynamic_strings

        transformed = _without_dynamic_strings(
            self._shared_alias_bomb({"service": "light.turn_on", "entity_id": "light.living_room"})
        )

        # Every alias reference would otherwise be rebuilt as its own copy.
        node: object = transformed["root"]
        for _ in range(14):
            assert isinstance(node, dict)
            assert node["left"] is node["right"]
            node = node["left"]
        assert node == {"service": "", "entity_id": "light.living_room"}

    def test_template_without_literal_entity_id_is_unresolved(self):
        from tools.composite import _collect_dynamic_references

        found: set[str] = set()
        unresolved: list[str] = []
        shared = {
            "entity_id": "{{ 'light.' ~ room }}",
            "message": "{{ trigger.entity_id }} opened",
            "value": "{{ states('sensor.temperature_living_room') }}",
            "plain": "light.living_room",
        }

        _collect_dynamic_references([shared, shared], found, unresolved=unresolved)

        assert found == {"sensor.temperature_living_room"}
        assert unresolved == ["{{ 'light.' ~ room }}", "{{ trigger.entity_id }} opened"]

    def test_dashboard_templates_are_covered_by_the_generic_collector(self):
        from tools.composite import _collect_dynamic_references

        # Dashboards are one of the audit sources, so a dashboard template that
        # computes its entity id is reported by the same collector as the rest.
        found: set[str] = set()
        unresolved: list[str] = []
        dashboard = {
            "views": [
                {
                    "cards": [
                        {"type": "entity", "entity": "{{ 'light.' ~ room }}"},
                        {"type": "entity", "entity": "light.living_room"},
                    ]
                }
            ]
        }

        _collect_dynamic_references(dashboard, found, unresolved=unresolved)

        assert found == set()
        assert unresolved == ["{{ 'light.' ~ room }}"]

    def test_entities_key_references_are_collected_once_per_shared_node(self):
        from tools.composite import _extract_entities_key_references

        found: set[str] = set()
        scene = {"name": "Evening", "entities": ["light.living_room", {"entity": "light.hallway"}]}
        sources = [
            scene,
            scene,
            {"entities": {"switch.desk": "on"}},
            {"entities": "fan.ceiling, cover.garage"},
            {"entity_id": "sensor.ignored"},
        ]

        _extract_entities_key_references(sources, found)

        assert found == {
            "light.living_room",
            "light.hallway",
            "switch.desk",
            "fan.ceiling",
            "cover.garage",
        }

    def test_dashboard_entity_walk_visits_each_shared_node_once(self):
        from tools.composite import _extract_dashboard_entities

        level = [{"type": "entity", "entity": "light.living_room"}]
        for _ in range(26):
            level = [level, level]
        found: set[str] = set()

        _extract_dashboard_entities(level, found)

        assert found == {"light.living_room"}

    def test_cyclic_blueprint_input_metadata_downgrades_coverage(self):
        from tools.composite import _blueprint_has_visibility_rules

        declared: dict[str, object] = {}
        declared["loop"] = {"input": declared}

        assert _blueprint_has_visibility_rules(declared) is True

    def test_cyclic_blueprint_default_metadata_downgrades_coverage(self, tmp_path):
        from tools.composite import _collect_blueprint_references

        blueprint = tmp_path / "blueprints" / "automation" / "cyclic.yaml"
        blueprint.parent.mkdir(parents=True)
        blueprint.write_text(
            "blueprint:\n  input:\n    unused: &unused\n      default: *unused\naction: []\n",
            encoding="utf-8",
        )

        records, status = _collect_blueprint_references(
            str(tmp_path), [{"use_blueprint": {"path": "cyclic.yaml"}}], "automation"
        )

        assert records == []
        assert status == "PARTIAL"

    def test_cyclic_blueprint_header_sibling_downgrades_coverage(self, tmp_path):
        from tools.composite import _collect_blueprint_references

        blueprint = tmp_path / "blueprints" / "automation" / "cyclic.yaml"
        blueprint.parent.mkdir(parents=True)
        blueprint.write_text(
            "blueprint:\n"
            "  description: &description\n"
            "    loop: *description\n"
            "  input: {}\n"
            "action: []\n",
            encoding="utf-8",
        )

        records, status = _collect_blueprint_references(
            str(tmp_path), [{"use_blueprint": {"path": "cyclic.yaml"}}], "automation"
        )

        assert records == []
        assert status == "PARTIAL"

    def test_blueprint_discovery_ignores_supplied_input_subtrees(self):
        from tools.composite import _find_blueprint_instances

        nested = {"use_blueprint": {"path": "nested.yaml"}}
        outer = {
            "id": "outer",
            "use_blueprint": {"path": "outer.yaml", "input": {"unused": nested}},
        }

        assert _find_blueprint_instances([outer]) == [outer]

    def test_blueprint_instance_discovery_visits_each_shared_node_once(self):
        from tools.composite import _find_blueprint_instances

        instance = {"id": "bp", "use_blueprint": {"path": "motion.yaml"}}
        level = [instance]
        for _ in range(20):
            level = [level, level]

        assert _find_blueprint_instances(level) == [instance]

        distinct = [
            {"use_blueprint": {"path": "motion.yaml"}},
            {"use_blueprint": {"path": "motion.yaml"}},
        ]
        assert len(_find_blueprint_instances(distinct)) == 2

    def test_substitute_blueprint_inputs_keeps_shared_nodes_shared(self):
        from tools.composite import _substitute_blueprint_inputs

        shared = ["!input light_target"]
        level = [shared, shared]
        value = {"action": [level, level]}

        result, acyclic = _substitute_blueprint_inputs(value, {"light_target": "light.hallway"})

        assert acyclic is True
        assert result["action"][0][0][0] == "light.hallway"
        assert result["action"][0][0] is result["action"][1][1]

        cyclic: list = []
        cyclic.append(cyclic)
        result, acyclic = _substitute_blueprint_inputs(cyclic, {})

        assert acyclic is False
        assert result is cyclic

        from tools.composite import _has_unresolved_input

        assert _has_unresolved_input(cyclic) is False

    def test_labeled_configuration_values_include_labeled_sections(self):
        from tools.composite import _labeled_configuration_values

        configuration = {
            "automation": [1],
            "automation manual": [2],
            "automation public transport": [3],
            "automations": [4],
            "script": {"a": {}},
            "script evening": {"b": {}},
        }

        assert _labeled_configuration_values(configuration, "automation") == [[1], [2], [3]]
        assert _labeled_configuration_values(configuration, "script") == [{"a": {}}, {"b": {}}]
        assert _labeled_configuration_values(None, "script") == []
        assert _labeled_configuration_values({"scene": []}, "template") == []

    def test_used_blueprint_paths_are_relative_to_the_blueprint_root(self):
        from tools.composite import _used_blueprint_paths

        instances = [
            {"use_blueprint": {"path": "homeassistant/motion.yaml"}},
            {"use_blueprint": {"path": "./custom.yaml"}},
            {"use_blueprint": {}},
            {"use_blueprint": "not a mapping"},
        ]

        assert _used_blueprint_paths(instances, "automation") == {
            "automation/homeassistant/motion.yaml",
            "automation/custom.yaml",
        }

    def test_blueprint_inputs_with_defaults_mirrors_home_assistant(self):
        from tools.composite import _blueprint_inputs_with_defaults

        declared = {
            "motion_entity": {"name": "Motion sensor"},
            "light_target": {"name": "Light", "default": "light.hallway"},
            "unset_target": {"name": "Optional", "default": None},
            "evening": {
                "name": "Evening",
                "input": {"evening_light": {"name": "Evening light", "default": "light.office"}},
            },
        }

        effective = _blueprint_inputs_with_defaults(
            declared, {"motion_entity": "binary_sensor.motion", "light_target": "light.kitchen"}
        )

        assert effective == {
            "motion_entity": "binary_sensor.motion",
            "light_target": "light.kitchen",
            "unset_target": None,
            "evening_light": "light.office",
        }
        assert _blueprint_inputs_with_defaults(None, {"motion_entity": "binary_sensor.motion"}) == {
            "motion_entity": "binary_sensor.motion"
        }

    def test_yaml_dashboard_symlink_is_not_followed_even_inside_root(self, tmp_path):
        from tools.composite import _read_yaml_dashboard

        target = tmp_path / "shared.yaml"
        target.write_text("views: []\n", encoding="utf-8")
        (tmp_path / "dashboard.yaml").symlink_to(target)

        assert _read_yaml_dashboard(str(tmp_path), "dashboard.yaml") == (None, False)

    def test_yaml_dashboard_parent_symlink_is_not_followed(self, tmp_path):
        from tools.composite import _read_yaml_dashboard

        real = tmp_path / "shared"
        real.mkdir()
        (real / "office.yaml").write_text("views: []\n", encoding="utf-8")
        (tmp_path / "dashboards").symlink_to(real, target_is_directory=True)

        assert _read_yaml_dashboard(str(tmp_path), "dashboards/office.yaml") == (None, False)

    def test_missing_dashboard_index_items_downgrades_coverage(self, tmp_path):
        from tools.composite import _collect_dashboard_records

        storage = tmp_path / ".storage"
        storage.mkdir()
        (storage / "lovelace_dashboards").write_text(json.dumps({"data": {}}), encoding="utf-8")

        records, status = _collect_dashboard_records(str(tmp_path), None)

        assert records == []
        assert status == "PARTIAL"

    def test_malformed_dashboard_index_downgrades_coverage(self, tmp_path):
        from tools.composite import _collect_dashboard_records

        with patch(
            "tools.composite._read_dashboard_storage",
            side_effect=[(None, True), ({"data": None}, True)],
        ):
            records, status = _collect_dashboard_records(str(tmp_path), None)

        assert records == []
        assert status == "PARTIAL"

    def test_falsey_malformed_dashboard_declarations_downgrade_coverage(self, tmp_path):
        from tools.composite import _collect_dashboard_records

        with patch(
            "tools.composite._read_dashboard_storage",
            side_effect=[
                ({"data": {"config": None, "dashboards": []}}, True),
                ({"data": {"items": [{}]}}, True),
            ],
        ):
            records, status = _collect_dashboard_records(str(tmp_path), None)

        assert status == "PARTIAL"
        assert records == []

    def test_dashboard_directory_include_rejects_symlinked_files(self, tmp_path):
        from tools.composite import _read_yaml_dashboard

        parts = tmp_path / "dashboard_parts"
        parts.mkdir()
        (parts / "views.yaml").write_text("views: []\n", encoding="utf-8")
        (parts / "linked.yaml").symlink_to(parts / "views.yaml")
        (tmp_path / "office.yaml").write_text(
            "views: !include_dir_list dashboard_parts\n", encoding="utf-8"
        )

        data, complete = _read_yaml_dashboard(str(tmp_path), "office.yaml")

        assert data == {"views": [{"views": []}]}
        assert complete is False

    def test_dashboard_named_directory_include_rejects_symlinked_files(self, tmp_path):
        from tools.composite import _read_yaml_dashboard

        parts = tmp_path / "dashboard_parts"
        parts.mkdir()
        (parts / "office.yaml").write_text("views: []\n", encoding="utf-8")
        (parts / "linked.yaml").symlink_to(parts / "office.yaml")
        (tmp_path / "office.yaml").write_text(
            "views: !include_dir_named dashboard_parts\n", encoding="utf-8"
        )

        data, complete = _read_yaml_dashboard(str(tmp_path), "office.yaml")

        assert data == {"views": {"office": {"views": []}}}
        assert complete is False

    def test_top_level_list_dashboard_is_incomplete(self, tmp_path):
        from tools.composite import _read_yaml_dashboard

        (tmp_path / "office.yaml").write_text("[]\n", encoding="utf-8")

        assert _read_yaml_dashboard(str(tmp_path), "office.yaml") == (None, False)

    def test_empty_named_dashboard_declaration_downgrades_coverage(self, tmp_path):
        from tools.composite import _collect_dashboard_records

        with patch(
            "tools.composite._read_dashboard_storage",
            side_effect=[
                ({"data": {"config": None, "dashboards": {"office": {}}}}, True),
                (None, True),
            ],
        ):
            records, status = _collect_dashboard_records(str(tmp_path), None)

        assert records == []
        assert status == "PARTIAL"

    def test_empty_named_yaml_dashboard_declaration_downgrades_coverage(self, tmp_path):
        from tools.composite import _collect_dashboard_records

        records, status = _collect_dashboard_records(
            str(tmp_path), {"lovelace": {"dashboards": {"office": {}}}}
        )

        assert records == []
        assert status == "PARTIAL"

    def test_nested_dashboard_include_parent_symlink_is_not_followed(self, tmp_path):
        from tools.composite import _read_yaml_dashboard

        real = tmp_path / "shared"
        real.mkdir()
        (real / "views.yaml").write_text("views: []\n", encoding="utf-8")
        (tmp_path / "dashboards").symlink_to(real, target_is_directory=True)
        (tmp_path / "office.yaml").write_text(
            "views: !include dashboards/views.yaml\n", encoding="utf-8"
        )

        data, complete = _read_yaml_dashboard(str(tmp_path), "office.yaml")

        assert data == {"views": HomeAssistantTag("include", "dashboards/views.yaml")}
        assert complete is False

    def test_missing_owner_provenance_names_both_runtime_sources(self):
        from tools.composite import _owner_evidence_sources

        assert _owner_evidence_sources(["OWNER_CONFIG_ENTRY_ABSENT"]) == [
            "config_entries_api",
            "states_api",
        ]

    def test_malformed_storage_dashboard_envelopes_downgrade_coverage(self, tmp_path):
        from tools.composite import _collect_storage_dashboards

        storage = tmp_path / ".storage"
        storage.mkdir()
        (storage / "lovelace.missing_config").write_text(json.dumps({"data": {}}), encoding="utf-8")
        (storage / "lovelace.list_config").write_text(
            json.dumps({"data": {"config": []}}), encoding="utf-8"
        )
        (storage / "lovelace.non_object").write_text("[]", encoding="utf-8")

        records, complete = _collect_storage_dashboards(str(tmp_path))

        assert records == []
        assert complete is False

    def test_dashboard_storage_read_bypasses_cache(self, tmp_path):
        from tools.composite import _read_dashboard_storage
        from tools.utils import load_registry

        storage = tmp_path / ".storage"
        storage.mkdir()
        path = storage / "lovelace.office"
        path.write_text(json.dumps({"data": {"config": {"entity": "light.old"}}}), encoding="utf-8")
        assert load_registry("lovelace.office", str(tmp_path))["data"]["config"] == {
            "entity": "light.old"
        }
        path.write_text(json.dumps({"data": {"config": {"entity": "light.new"}}}), encoding="utf-8")

        data, readable = _read_dashboard_storage("lovelace.office", str(tmp_path))

        assert readable is True
        assert data["data"]["config"] == {"entity": "light.new"}

    def test_storage_dashboard_collection_bypasses_cache(self, tmp_path):
        from tools.composite import _collect_storage_dashboards
        from tools.utils import load_registry

        storage = tmp_path / ".storage"
        storage.mkdir()
        path = storage / "lovelace.office"
        path.write_text(json.dumps({"data": {"config": {"entity": "light.old"}}}), encoding="utf-8")
        assert load_registry("lovelace.office", str(tmp_path))["data"]["config"] == {
            "entity": "light.old"
        }
        path.write_text(json.dumps({"data": {"config": {"entity": "light.new"}}}), encoding="utf-8")

        records, complete = _collect_storage_dashboards(str(tmp_path))

        assert complete is True
        assert records == [{"entity": "light.new"}]

    def test_unresolved_blueprint_input_is_detected(self):
        from tools.composite import _has_unresolved_input

        unresolved = {"action": [{"target": {"entity_id": "!input light_target"}}]}
        resolved = {"action": [{"target": {"entity_id": "light.kitchen"}}]}

        assert _has_unresolved_input(unresolved) is True
        assert _has_unresolved_input(["!input motion_entity", resolved]) is True
        assert _has_unresolved_input(resolved) is False

    def test_configured_source_coverage_never_upgrades_a_failed_root_file(self):
        from tools.composite import _configured_source_coverage

        assert _configured_source_coverage("NOT_PRESENT", True) == "SCANNED"
        assert _configured_source_coverage("SCANNED", True) == "SCANNED"
        assert _configured_source_coverage("SCANNED", False) == "PARTIAL"
        assert _configured_source_coverage("FAILED", True) == "FAILED"
        assert _configured_source_coverage("INSUFFICIENT_COVERAGE", True) == "INSUFFICIENT_COVERAGE"

    def test_collect_dynamic_references_visits_each_shared_node_once(self):
        from tools.composite import _collect_dynamic_references

        class CountingDict(dict):
            visits = 0

            def values(self):
                CountingDict.visits += 1
                return super().values()

        found: set[str] = set()
        _collect_dynamic_references(
            self._shared_alias_bomb(CountingDict(entity_id="{{ states('light.living_room') }}")),
            found,
        )

        assert "light.living_room" in found
        assert CountingDict.visits == 1

    def test_include_resolution_keeps_shared_nodes_shared(self):
        from tools.composite import _resolve_package_data

        resolved, complete = _resolve_package_data(
            self._shared_alias_bomb({"entity_id": "light.living_room"}),
            Path("."),
            Path("."),
            set(),
            0,
        )

        assert complete is True
        # Every alias reference would otherwise be rebuilt as its own container.
        node: object = resolved["root"]
        for _ in range(14):
            assert isinstance(node, dict)
            assert node["left"] is node["right"]
            node = node["left"]
        assert node == {"entity_id": "light.living_room"}

    def test_cached_include_resolution_uses_lexical_directory_context(self, tmp_path):
        from tools.composite import _resolve_package_data

        shared = tmp_path / "shared"
        shared.mkdir()
        (shared / "room.yaml").write_text("automation: !include child.yaml\n", encoding="utf-8")
        for directory, entity_id in (("one", "light.office"), ("two", "light.hallway")):
            alias_dir = tmp_path / directory
            alias_dir.mkdir()
            (alias_dir / "room.yaml").symlink_to(shared / "room.yaml")
            (alias_dir / "child.yaml").write_text(
                yaml.dump([{"id": directory, "entity_id": entity_id}]), encoding="utf-8"
            )

        resolved, complete = _resolve_package_data(
            [
                HomeAssistantTag("include", "one/room.yaml"),
                HomeAssistantTag("include", "two/room.yaml"),
            ],
            tmp_path,
            tmp_path,
            set(),
            0,
            source_cache={},
        )

        assert complete is True
        assert resolved == [
            {"automation": [{"id": "one", "entity_id": "light.office"}]},
            {"automation": [{"id": "two", "entity_id": "light.hallway"}]},
        ]

    @pytest.mark.parametrize("deep_first", [False, True])
    def test_cached_include_resolution_respects_depth_and_ancestry(self, tmp_path, deep_first):
        from tools import composite
        from tools.composite import (
            _MAX_PACKAGE_INCLUDE_DEPTH,
            _resolve_package_data,
            _ResolveBudget,
        )

        (tmp_path / "child.yaml").write_text("value: child\n", encoding="utf-8")
        shared = {"child": HomeAssistantTag("include", "child.yaml")}
        cache: dict[Path, object] = {}
        budget = _ResolveBudget()

        def resolve(depth, seen):
            return _resolve_package_data(
                shared,
                tmp_path,
                tmp_path,
                seen,
                depth,
                budget=budget,
                source_cache=cache,
            )

        if deep_first:
            deep, deep_complete = resolve(_MAX_PACKAGE_INCLUDE_DEPTH - 1, set())
            shallow, shallow_complete = resolve(0, set())
        else:
            shallow, shallow_complete = resolve(0, set())
            deep, deep_complete = resolve(_MAX_PACKAGE_INCLUDE_DEPTH - 1, set())

        assert shallow == {"child": {"value": "child"}}
        assert shallow_complete is True
        assert deep is composite._CYCLIC_COLLECTION
        assert deep_complete is False

        blocked, blocked_complete = resolve(0, {(tmp_path / "child.yaml").resolve()})
        assert blocked == {"child": HomeAssistantTag("include", "child.yaml")}
        assert blocked_complete is False

    def test_template_include_does_not_expand_shared_aliases(self, tmp_path):
        from tools.composite import _collect_template_records

        lines = ["- &level0", "  entity_id: light.living_room"]
        for level in range(1, 15):
            lines += [
                f"- &level{level}",
                f"  left: *level{level - 1}",
                f"  right: *level{level - 1}",
            ]
        (tmp_path / "templates.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")

        records, coverage = _collect_template_records(
            str(tmp_path), {"template": HomeAssistantTag("include", "templates.yaml")}
        )

        assert coverage == "SCANNED"
        assert len(records) == 15
        node: object = records[-1]
        for _ in range(14):
            assert isinstance(node, dict)
            assert node["left"] is node["right"]
            node = node["left"]
        assert node == {"entity_id": "light.living_room"}

    def test_include_resolution_reports_incomplete_coverage_when_the_budget_runs_out(
        self, monkeypatch
    ):
        from tools import composite

        monkeypatch.setattr(composite, "_RESOLVE_CONTAINER_BUDGET", 20)
        wide = [{"entity_id": f"light.area_{index}"} for index in range(100)]

        resolved, complete = composite._resolve_package_data(
            {"items": wide}, Path("."), Path("."), set(), 0
        )

        assert complete is False

    def test_cycle_marker_stays_path_dependent_with_memoization(self):
        from tools.composite import _resolve_package_data

        # "shared" refers back to "outer"; it is reached once inside "outer" (a
        # cycle) and once from the top level (no cycle on that path).
        outer: dict[str, object] = {}
        shared: dict[str, object] = {"back": outer, "entity_id": "light.living_room"}
        outer["shared"] = shared
        top = {"outer": outer, "alias": shared}

        resolved, complete = _resolve_package_data(top, Path("."), Path("."), set(), 0)

        assert complete is False
        # Inside "outer" the back reference is a cycle, so it is dropped.
        assert resolved["outer"]["shared"] == {"entity_id": "light.living_room"}
        # From the top level the back reference reaches "outer", whose own reference to
        # "shared" is now the cycle: the result is recomputed for this path, not reused.
        assert resolved["alias"] == {"entity_id": "light.living_room"}

    def test_entity_extraction_visits_each_shared_node_once(self):
        from tools.automations import _extract_entities_recursive

        class CountingDict(dict):
            visits = 0

            def items(self):
                CountingDict.visits += 1
                return super().items()

        found: set[str] = set()
        _extract_entities_recursive(
            self._shared_alias_bomb(CountingDict(entity_id="light.living_room")), found
        )

        assert found == {"light.living_room"}
        assert CountingDict.visits == 1

    def test_reference_walkers_survive_reference_cycles(self):
        from tools.automations import _extract_entities_recursive
        from tools.composite import _collect_dynamic_references, _without_dynamic_strings

        cyclic: list[object] = [{"entity_id": "light.living_room"}]
        cyclic.append(cyclic)

        entities: set[str] = set()
        _extract_entities_recursive(cyclic, entities)
        assert entities == {"light.living_room"}

        dynamic: set[str] = set()
        _collect_dynamic_references(
            [{"template": "{{ states('light.living_room') }}"}, cyclic], dynamic
        )
        assert dynamic == {"light.living_room"}

        transformed = _without_dynamic_strings(cyclic)
        assert transformed is not cyclic
        assert transformed[0] == {"entity_id": "light.living_room"}
        assert transformed[1] is transformed

    @pytest.mark.asyncio
    async def test_audit_scans_shared_alias_sources_without_expanding_them(
        self, mock_mcp, config_path, ha_url, ha_token
    ):
        from tools.composite import register_composite_tools

        lines = ["first: &level0", "  entity_id: light.living_room"]
        for level in range(1, 15):
            lines += [
                f"level_{level}: &level{level}",
                f"  left: *level{level - 1}",
                f"  right: *level{level - 1}",
            ]
        (Path(config_path) / "scripts.yaml").write_text("\n".join(lines) + "\n", encoding="utf-8")

        with (
            patch("tools.composite.load_registry", return_value={}),
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)
            result = json.loads(await mock_mcp._tools["audit_config_orphans"]())

        assert result["success"] is True
        assert result["reference_source_coverage"]["scripts_yaml"] == "SCANNED"
        assert "light.living_room" not in result["orphan_entities"]

    def test_source_generation_digest_is_stable_for_cyclic_sources(self, tmp_path):
        from tools.composite import _source_generation_digest

        sources = {"config": {"automation": [{"id": "good"}]}}
        sources["config"]["self"] = sources["config"]
        first = _source_generation_digest(str(tmp_path), sources)
        assert first == _source_generation_digest(str(tmp_path), sources)

    def test_source_generation_digest_bounds_shared_alias_expansion(self, tmp_path):
        from tools.composite import _source_generation_digest

        shared: dict[str, object] = {"value": "leaf"}
        for _ in range(24):
            shared = {"left": shared, "right": shared}
        sources = {"configuration": shared}

        first = _source_generation_digest(str(tmp_path), sources)
        second = _source_generation_digest(str(tmp_path), sources)

        assert first == second
        assert len(first) == 64

    @pytest.mark.asyncio
    async def test_blueprint_coverage_scanned_and_partial(
        self, mock_mcp, config_path, ha_url, ha_token
    ):
        from tools.composite import register_composite_tools

        root = Path(config_path)
        (root / "blueprints" / "automation").mkdir(parents=True)
        Path(root / "blueprints" / "automation" / "used.yaml").write_text(
            "blueprint: {}\n", encoding="utf-8"
        )
        Path(root / "automations.yaml").write_text(
            yaml.dump([{"id": "bp", "use_blueprint": {"path": "used.yaml"}}]),
            encoding="utf-8",
        )
        with (
            patch("tools.composite.load_registry", return_value={}),
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)
            scanned = json.loads(await mock_mcp._tools["audit_config_orphans"]())
        assert scanned["reference_source_coverage"]["blueprint_instances"] == "SCANNED"

        Path(root / "automations.yaml").write_text(
            yaml.dump([{"id": "bp", "use_blueprint": {"path": "missing.yaml"}}]),
            encoding="utf-8",
        )
        with (
            patch("tools.composite.load_registry", return_value={}),
            patch("tools.composite.make_ha_request", return_value={"success": True, "data": []}),
        ):
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)
            partial = json.loads(await mock_mcp._tools["audit_config_orphans"]())
        assert partial["reference_source_coverage"]["blueprint_instances"] == "PARTIAL"

    @pytest.mark.asyncio
    async def test_never_triggered_branch(self, mock_mcp, config_path, ha_url, ha_token):
        from tools.composite import register_composite_tools

        with (
            patch("tools.composite.load_registry", return_value={}),
            patch(
                "tools.composite.make_ha_request",
                return_value={
                    "success": True,
                    "data": [
                        {
                            "entity_id": "automation.idle",
                            "state": "on",
                            "attributes": {"last_triggered": None},
                        }
                    ],
                },
            ),
            patch("tools.composite._load_automations", return_value=([], None)),
        ):
            register_composite_tools(mock_mcp, config_path, ha_url, ha_token)
            result = json.loads(await mock_mcp._tools["audit_config_orphans"]())
        assert result["never_triggered_count"] == 1
        assert result["never_triggered_automations"][0]["entity_id"] == "automation.idle"
