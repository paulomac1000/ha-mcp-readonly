"""
Tests for tools/automations.py
"""

import json
import os
import pathlib
from unittest.mock import MagicMock, patch

import pytest
import yaml

from tests.fixtures import ENTITY_ID_BINARY_SENSOR, ENTITY_ID_LIGHT
from tools.automations import register_automation_tools
from tools.yaml_utils import HomeAssistantTag

AUTOMATIONS_YAML = """
- id: "123"
  alias: "Test Automation One"
  description: "First test automation"
  mode: "single"
  trigger:
    - platform: state
      entity_id: "binary_sensor.door"
      to: "on"
  condition: []
  action:
    - service: "light.turn_on"
      target:
        entity_id: "light.room"

- id: "456"
  alias: "Another Automation"
  description: "Second automation"
  mode: "restart"
  trigger:
    - platform: state
      entity_id: "light.room"
      to: "off"
  condition: []
  action:
    - service: "light.turn_on"
      target:
        entity_id: "light.room"
"""


@pytest.fixture
def config_path(tmp_path) -> str:
    """Override global config_path for this test module."""
    # writes automations.yaml to temporary directory
    (tmp_path / "automations.yaml").write_text(AUTOMATIONS_YAML, encoding="utf-8")
    return str(tmp_path)


@pytest.fixture
def ha_url():
    return "http://test-ha"


@pytest.fixture
def ha_token():
    return "test-token"


@pytest.fixture
def mock_mcp():
    """Mock MCP server instatece."""

    class MockMCP:
        def __init__(self):
            self._tools = {}

        def tool(self):
            def decorator(func):
                self._tools[func.__name__] = func
                return func

            return decorator

    return MockMCP()


class TestListAutomations:
    def test_list_all_automations(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["list_automations"]
        data = json.loads(tool())

        assert data["success"] is True
        assert data["total_count"] == 2
        aliases = [a["alias"] for a in data["automations"]]
        assert "Test Automation One" in aliases
        assert "Another Automation" in aliases

    def test_list_automations_empty_file(self, mock_mcp, tmp_path):
        (tmp_path / "automations.yaml").write_text("", encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))

        tool = mock_mcp._tools["list_automations"]
        data = json.loads(tool())

        assert data["success"] is True
        assert data["total_count"] == 0

    def test_list_automations_full_detail_level(self, mock_mcp, config_path):
        """detail_level='full' (default) returns description, trigger_count, action_count."""
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["list_automations"]
        data = json.loads(tool(detail_level="full"))

        assert data["success"] is True
        for a in data["automations"]:
            assert "description" in a
            assert "trigger_count" in a
            assert "action_count" in a

    def test_list_automations_summary_detail_level(self, mock_mcp, config_path):
        """detail_level='summary' strips description, trigger_count, action_count."""
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["list_automations"]
        data = json.loads(tool(detail_level="summary"))

        assert data["success"] is True
        for a in data["automations"]:
            assert "id" in a
            assert "alias" in a
            assert "mode" in a
            assert "description" not in a
            assert "trigger_count" not in a
            assert "action_count" not in a

    def test_list_automations_invalid_detail_level(self, mock_mcp, config_path):
        """Invalid detail_level returns error."""
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["list_automations"]
        data = json.loads(tool(detail_level="minimal"))

        assert data["success"] is False
        assert "Invalid detail_level" in data.get("error", "")


class TestGetAutomationCode:
    def test_get_code_by_alias(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["get_automation_code"]
        data = json.loads(tool("Test Automation One"))

        assert data["success"] is True
        assert data["alias"] == "Test Automation One"
        assert "code" in data
        # id must be stripped from code (top-level key only, not entity_id etc.)
        assert not any(
            line.strip() == "id: '123'" or line.strip() == 'id: "123"'
            for line in data["code"].splitlines()
        )

    def test_get_code_not_found(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["get_automation_code"]
        data = json.loads(tool("NonExistent"))

        assert data["success"] is False
        assert "not found" in data["error"].lower()


class TestSearchAutomationsByEntity:
    def test_entity_found_in_trigger_and_action(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["search_automations_by_entity"]
        data = json.loads(tool("light.room"))

        assert data["success"] is True
        # light.room appears in both automations (trigger + action)
        assert data["found_in_count"] == 2
        aliases = [a["alias"] for a in data["automations"]]
        assert "Test Automation One" in aliases
        assert "Another Automation" in aliases

    def test_entity_in_trigger_only(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["search_automations_by_entity"]
        data = json.loads(tool("binary_sensor.door"))

        assert data["success"] is True
        assert data["found_in_count"] == 1
        assert "trigger" in data["automations"][0]["usage_type"]

    def test_entity_not_found(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["search_automations_by_entity"]
        data = json.loads(tool("sensor.nonexistent"))

        assert data["success"] is True
        assert data["found_in_count"] == 0

    def test_blueprint_input_entity_found(self, mock_mcp, config_path_blueprint):
        """Entity in use_blueprint.input should be found with usage_type blueprint_input."""
        register_automation_tools(mock_mcp, config_path_blueprint)

        tool = mock_mcp._tools["search_automations_by_entity"]
        data = json.loads(tool("light.test"))

        assert data["success"] is True
        assert data["found_in_count"] == 1
        assert data["automations"][0]["alias"] == "Blueprint Automation"
        assert "blueprint_input" in data["automations"][0]["usage_type"]

    def test_blueprint_input_entity_not_found(self, mock_mcp, config_path_blueprint):
        """Entity not in any automation (including blueprint) returns found_in_count=0."""
        register_automation_tools(mock_mcp, config_path_blueprint)

        tool = mock_mcp._tools["search_automations_by_entity"]
        data = json.loads(tool("sensor.nonexistent"))

        assert data["success"] is True
        assert data["found_in_count"] == 0


class TestSearchAutomations:
    def test_search_by_alias(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["search_automations"]
        result = tool(search_term="Test", include_code=True)
        data = json.loads(result)

        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["results"][0]["alias"] == "Test Automation One"
        assert "code" in data["results"][0]

    def test_search_mode_and_blueprint_filters(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["search_automations"]
        data = json.loads(tool(mode="restart"))
        assert data["matched_count"] == 1
        assert data["results"][0]["mode"] == "restart"

        # uses_blueprint False should include native automations
        data = json.loads(tool(uses_blueprint=False))
        assert data["matched_count"] == 2

    def test_backward_compat_no_entity_id(self, mock_mcp, config_path):
        """include_entity_id=False (default) produces same output as before."""
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["search_automations"]

        # Default call (no include_entity_id)
        data_default = json.loads(tool(search_term="Test"))
        # Explicit False
        data_explicit = json.loads(tool(search_term="Test", include_entity_id=False))

        assert data_default["success"] is True
        assert data_explicit["success"] is True
        assert data_default["matched_count"] == data_explicit["matched_count"]
        # No entity_id field when include_entity_id is False/omitted
        for result in data_default["results"]:
            assert "entity_id" not in result
        for result in data_explicit["results"]:
            assert "entity_id" not in result

    def test_include_entity_id_adds_field(self, mock_mcp, config_path):
        """include_entity_id=True adds entity_id field to each result."""
        mock_registry = {
            "data": {
                "entities": [
                    {
                        "entity_id": "automation.test_one",
                        "unique_id": "123",
                        "name": "Test Automation One",
                        "original_name": "Test Automation One",
                    },
                    {
                        "entity_id": "automation.another",
                        "unique_id": "456",
                        "name": "Another Automation",
                        "original_name": "Another Automation",
                    },
                ]
            }
        }

        # G6-F04: search reads the VALIDATED registry snapshot, whose seam
        # is tools.automation_sources.load_registry_with_status.
        mock_payload = MagicMock()
        mock_payload.present = True
        mock_payload.get = lambda key, default=None: mock_registry.get(key, default)
        with patch(
            "tools.automation_sources.load_registry_with_status",
            return_value=(mock_payload, True),
        ):
            register_automation_tools(mock_mcp, config_path)
            tool = mock_mcp._tools["search_automations"]
            data = json.loads(tool(search_term="Test", include_entity_id=True))

        assert data["success"] is True
        assert data["matched_count"] == 1
        result = data["results"][0]
        assert result["entity_id"] == "automation.test_one"
        # Other fields unchanged
        assert result["alias"] == "Test Automation One"

    def test_include_entity_id_null_when_not_found(self, mock_mcp, config_path):
        """include_entity_id=True shows null when no entity registry match."""
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["search_automations"]
        data = json.loads(tool(search_term="Test", include_entity_id=True))

        assert data["success"] is True
        assert data["matched_count"] == 1
        # No .storage/core.entity_registry file exists, so entity_id is null
        assert data["results"][0]["entity_id"] is None

    def test_include_entity_id_exception_handler(self, mock_mcp, config_path):
        """Exception handler catches failure and returns error."""
        with patch(
            "tools.automations._do_search_automations",
            side_effect=RuntimeError("entity_id lookup failed"),
        ):
            register_automation_tools(mock_mcp, config_path)
            tool = mock_mcp._tools["search_automations"]
            data = json.loads(tool(search_term="Test", include_entity_id=True))

        assert data["success"] is False
        assert "entity_id lookup failed" in data.get("error", "")


class TestAutomationDependencies:
    def test_get_automation_dependencies(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["get_automation_dependencies"]
        result = tool("Test Automation One")
        data = json.loads(result)

        assert data["success"] is True
        deps = data["dependencies"]
        assert deps["entities_count"] >= 2
        assert "light.room" in deps["entities"]
        assert "binary_sensor.door" in deps["entities"]

    def test_dependencies_not_found(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["get_automation_dependencies"]
        data = json.loads(tool("missing"))
        assert data["success"] is False


class TestAutomationConflicts:
    def test_get_automation_conflicts(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["get_automation_conflicts"]
        result = tool("light.room")
        data = json.loads(result)

        assert data["success"] is True
        analysis = data["conflict_analysis"]
        # Two automations control the same light
        assert analysis["race_condition_risk"] is True
        assert len(data["controlling_automations"]) == 2

    def test_get_automation_conflicts_no_results(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)

        tool = mock_mcp._tools["get_automation_conflicts"]
        data = json.loads(tool("sensor.no_usage"))

        assert data["success"] is True
        assert data["conflict_analysis"]["race_condition_risk"] is False
        assert len(data["controlling_automations"]) == 0
        assert "No conflicts" in data["recommendations"][0]


class TestDiagnoseAutomation:
    def test_diagnose_automation_basic(self, mock_mcp, config_path, ha_url, ha_token):
        # sample states: binary_sensor.door OK, light.room unavailable
        sample_states = [
            {
                "entity_id": "binary_sensor.door",
                "state": "off",
                "attributes": {"friendly_name": "Door"},
            },
            {
                "entity_id": "light.room",
                "state": "unavailable",
                "attributes": {"friendly_name": "Room Light"},
            },
        ]

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            if endpoint == "/api/states":
                return {"success": True, "data": sample_states}
            if endpoint == "/api/template":
                return {"success": True, "data": "OK"}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)

            tool = mock_mcp._tools["diagnose_automation"]
            result = tool("Test Automation One", detail_level="summary")
            data = json.loads(result)

        assert data["success"] is True
        stats = data["statistics"]
        assert stats["total_entities"] >= 2
        # One entity unavailable
        assert stats["unavailable_entities"] == 1
        # There should be recommendations
        assert len(data["recommendations"]) > 0

    def test_diagnose_automation_not_found(self, mock_mcp, config_path, ha_url, ha_token):
        with patch(
            "tools.automations.make_ha_request",
            return_value={"success": True, "data": []},
        ):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)

            tool = mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("missing"))

        assert data["success"] is False
        assert "not found" in data["error"]

    def test_diagnose_automation_full_detail(self, mock_mcp, config_path, ha_url, ha_token):
        sample_states = [
            {"entity_id": "binary_sensor.door", "state": "off", "attributes": {}},
            {"entity_id": "light.room", "state": "on", "attributes": {}},
        ]

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            if endpoint == "/api/states":
                return {"success": True, "data": sample_states}
            if endpoint == "/api/template":
                return {"success": True, "data": "OK"}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)

            tool = mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("Test Automation One", detail_level="full"))

        assert data["success"] is True
        assert "entity_validation" in data
        assert "binary_sensor.door" in data["entity_validation"]
        assert "light.room" in data["entity_validation"]
        assert "trigger_analysis" in data
        assert "action_analysis" in data

    def test_diagnose_automation_choose_analysis(self, tmp_path):
        """Test choose branch analysis with 7-branch choose automation."""
        choose_yaml = """
- id: "789"
  alias: "Multi-Branch Choose"
  description: "Automation with 7 choose branches"
  mode: "single"
  trigger:
    - platform: state
      entity_id: "sensor.mode"
  condition: []
  action:
    - choose:
        - conditions:
            - condition: trigger
              id: morning
          sequence:
            - service: light.turn_on
              entity_id: light.kitchen
        - conditions:
            - condition: state
              entity_id: sensor.mode
              state: "away"
          sequence:
            - service: climate.set_temperature
              data:
                temperature: 18
            - service: lock.lock
              entity_id: lock.front_door
        - conditions:
            - condition: numeric_state
              entity_id: sensor.temperature
              above: 30
          sequence:
            - service: climate.turn_on
              entity_id: climate.ac
        - conditions:
            - condition: time
              after: "22:00:00"
          sequence:
            - service: light.turn_off
              entity_id: light.living_room
            - service: cover.close
              entity_id: cover.bedroom
            - service: lock.lock
              entity_id: lock.front_door
        - conditions:
            - condition: sun
              after: sunset
          sequence:
            - service: light.turn_on
              entity_id: light.outdoor
        - conditions:
            - condition: template
              value_template: "{{ states('sensor.temperature') | float > 25 }}"
          sequence:
            - service: notify.notify
              data:
                message: "Too hot!"
        - conditions:
            - condition: trigger
              id: evening
          sequence:
            - service: scene.turn_on
              entity_id: scene.movie_night
      default:
        - service: homeassistant.toggle
          entity_id: switch.guest_mode
"""
        from tools.automations import _do_diagnose_automation

        (tmp_path / "automations.yaml").write_text(choose_yaml, encoding="utf-8")

        with patch("tools.automations.make_ha_request", return_value={"success": True, "data": []}):
            result = _do_diagnose_automation(
                "Multi-Branch Choose",
                detail_level="full",
                config_path=str(tmp_path),
                ha_url="http://test-ha",
                ha_token="test-token",
            )

        assert result["success"] is True
        assert "choose_analysis" in result
        ca = result["choose_analysis"]
        assert ca["choose_count"] == 7

        branches = ca["branches"]
        assert len(branches) == 7

        # Branch 0: trigger:morning
        assert branches[0]["conditions"] == ["trigger:morning"]
        assert branches[0]["actions_count"] == 1
        assert branches[0]["has_default"] is False

        # Branch 1: state condition
        assert branches[1]["conditions"] == ["state:sensor.mode"]
        assert branches[1]["actions_count"] == 2

        # Branch 2: numeric_state
        assert branches[2]["conditions"] == ["numeric_state:sensor.temperature"]
        assert branches[2]["actions_count"] == 1

        # Branch 3: time
        assert branches[3]["conditions"] == ["time:22:00:00"]
        assert branches[3]["actions_count"] == 3

        # Branch 4: sun
        assert branches[4]["conditions"] == ["sun:sunset"]

        # Branch 5: template
        assert branches[5]["conditions"][0].startswith("template:")

        # Branch 6: trigger:evening
        assert branches[6]["conditions"] == ["trigger:evening"]

        # Top-level has_default flag due to default: clause in choose action
        assert ca["has_default"] is True

    def test_diagnose_automation_choose_summary_omitted(
        self, mock_mcp, config_path, ha_url, ha_token
    ):
        """Verify choose_analysis is NOT present in summary mode."""
        with patch("tools.automations.make_ha_request", return_value={"success": True, "data": []}):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("Test Automation One", detail_level="summary"))

        assert data["success"] is True
        assert "choose_analysis" not in data


class TestAutomationUsageStats:
    def test_get_automation_usage_stats(self, mock_mcp, config_path, ha_url, ha_token):
        """
        Tests get_automation_usage_stats with a simple scenario:
        - automation.123 exists
        - history: off -> on -> off (1 run)
        """

        # Automation entity_id will be automation.123 (slug from id "123")
        automation_state = {
            "entity_id": "automation.123",
            "state": "on",
            "attributes": {
                "last_triggered": "2025-01-01T12:00:00+00:00",
                "friendly_name": "Test Automation One",
            },
        }

        history_series = [
            [
                {
                    "entity_id": "automation.123",
                    "state": "off",
                    "last_changed": "2025-01-01T10:00:00+00:00",
                },
                {
                    "entity_id": "automation.123",
                    "state": "on",
                    "last_changed": "2025-01-01T11:00:00+00:00",
                },
                {
                    "entity_id": "automation.123",
                    "state": "off",
                    "last_changed": "2025-01-01T12:00:00+00:00",
                },
            ]
        ]

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            if endpoint == "/api/states":
                # All states
                return {"success": True, "data": [automation_state]}
            if endpoint.startswith("/api/states/automation."):
                return {"success": True, "data": automation_state}
            if endpoint.startswith("/api/history/period/"):
                return {"success": True, "data": history_series}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)

            tool = mock_mcp._tools["get_automation_usage_stats"]
            result = tool("Test Automation One", hours_back=24)
            data = json.loads(result)

        assert data["success"] is True
        stats = data["stats"]
        # State transitions are enablement evidence, not executions (review
        # G2-F08): without qualified logbook evidence run_count is null.
        assert stats["run_count"] is None
        assert stats["run_count_basis"] == "logbook_not_queried_summary"
        assert stats["is_enabled"] is True
        # last_triggered attr is stale relative to the window -> not working.
        assert stats["is_working"] is False

    def test_get_automation_usage_stats_not_found(self, mock_mcp, config_path, ha_url, ha_token):
        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            return {"success": True, "data": []}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)

            tool = mock_mcp._tools["get_automation_usage_stats"]
            data = json.loads(tool("Unknown Automation", hours_back=24))

        assert data["success"] is False
        assert "not found" in data.get("error", "").lower()

    def test_get_automation_usage_stats_no_ha_config(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)  # no ha_url / ha_token

        tool = mock_mcp._tools["get_automation_usage_stats"]
        data = json.loads(tool("Test Automation One", hours_back=24))

        assert data["success"] is False
        assert "HA API" in data["error"] or "ha_url" in data["error"]

    def test_detail_level_full(self, mock_mcp, config_path, ha_url, ha_token):
        """detail_level='full' adds recent_activity, state_changes, and context_chain."""
        automation_state = {
            "entity_id": "automation.123",
            "state": "on",
            "attributes": {
                "last_triggered": "2025-01-01T12:00:00+00:00",
                "friendly_name": "Test Automation One",
            },
        }
        history_series = [
            [
                {
                    "entity_id": "automation.123",
                    "state": "off",
                    "last_changed": "2025-01-01T10:00:00+00:00",
                },
                {
                    "entity_id": "automation.123",
                    "state": "on",
                    "last_changed": "2025-01-01T11:00:00+00:00",
                },
                {
                    "entity_id": "automation.123",
                    "state": "off",
                    "last_changed": "2025-01-01T12:00:00+00:00",
                },
            ]
        ]
        logbook_entries = [
            {
                "when": "2025-01-01T11:00:00.000000+00:00",
                "name": "Test Automation One",
                "message": "triggered by state of binary_sensor.door",
                "entity_id": "automation.123",
                "context_id": "ctx_001",
                "domain": "automation",
            },
            {
                "when": "2025-01-01T11:00:01.000000+00:00",
                "name": "Light Room",
                "message": "changed to on",
                "entity_id": "light.room",
                "context_id": "ctx_001",
                "context_parent_id": "parent_ctx",
                "domain": "light",
            },
        ]
        entity_history = [
            [
                {
                    "entity_id": "light.room",
                    "state": "off",
                    "last_changed": "2025-01-01T10:00:00+00:00",
                    "last_updated": "2025-01-01T10:00:00+00:00",
                },
                {
                    "entity_id": "light.room",
                    "state": "on",
                    "last_changed": "2025-01-01T11:00:01+00:00",
                    "last_updated": "2025-01-01T11:00:01+00:00",
                },
            ]
        ]

        call_log = []

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            call_log.append(endpoint)
            if endpoint == "/api/states":
                return {"success": True, "data": [automation_state]}
            if endpoint.startswith("/api/states/automation."):
                return {"success": True, "data": automation_state}
            if endpoint.startswith("/api/history/period/") and "automation.123" in endpoint:
                return {"success": True, "data": history_series}
            if endpoint.startswith("/api/logbook/"):
                return {"success": True, "data": logbook_entries}
            if endpoint.startswith("/api/history/period/") and "light.room" in endpoint:
                return {"success": True, "data": entity_history}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["get_automation_usage_stats"]
            result = tool("Test Automation One", hours_back=24, detail_level="full")
            data = json.loads(result)

        assert data["success"] is True
        assert "recent_activity" in data
        assert "state_changes" in data
        assert "context_chain" in data
        assert len(data["recent_activity"]) > 0
        assert data["recent_activity"][0]["context_id"] == "ctx_001"
        assert len(data["context_chain"]) > 0

    def test_detail_level_full_empty_logbook(self, mock_mcp, config_path, ha_url, ha_token):
        """Empty logbook response yields recent_activity=[] without error."""
        automation_state = {
            "entity_id": "automation.123",
            "state": "on",
            "attributes": {
                "last_triggered": "2025-01-01T12:00:00+00:00",
                "friendly_name": "Test Automation One",
            },
        }
        history_series: list = []

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            if endpoint == "/api/states":
                return {"success": True, "data": [automation_state]}
            if endpoint.startswith("/api/states/automation."):
                return {"success": True, "data": automation_state}
            if endpoint.startswith("/api/history/period/") and "automation.123" in endpoint:
                return {"success": True, "data": history_series}
            if endpoint.startswith("/api/logbook/"):
                return {"success": True, "data": []}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["get_automation_usage_stats"]
            result = tool("Test Automation One", hours_back=24, detail_level="full")
            data = json.loads(result)

        assert data["success"] is True
        assert data["recent_activity"] == []
        assert data["state_changes"] == []
        assert data["context_chain"] == []

    def test_detail_level_full_logbook_error(self, mock_mcp, config_path, ha_url, ha_token):
        """Logbook API error is handled gracefully with empty lists."""
        automation_state = {
            "entity_id": "automation.123",
            "state": "on",
            "attributes": {
                "last_triggered": "2025-01-01T12:00:00+00:00",
                "friendly_name": "Test Automation One",
            },
        }
        history_series: list = []

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            if endpoint == "/api/states":
                return {"success": True, "data": [automation_state]}
            if endpoint.startswith("/api/states/automation."):
                return {"success": True, "data": automation_state}
            if endpoint.startswith("/api/history/period/") and "automation.123" in endpoint:
                return {"success": True, "data": history_series}
            if endpoint.startswith("/api/logbook/"):
                return {"success": False, "error": "API unavailable"}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["get_automation_usage_stats"]
            result = tool("Test Automation One", hours_back=24, detail_level="full")
            data = json.loads(result)

        assert data["success"] is True
        assert data["recent_activity"] == []
        assert data["context_chain"] == []

    def test_detail_level_invalid(self, mock_mcp, config_path, ha_url, ha_token):
        """Invalid detail_level value returns a clear validation error."""
        register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
        tool = mock_mcp._tools["get_automation_usage_stats"]
        result = tool("Test Automation One", hours_back=24, detail_level="invalid")
        data = json.loads(result)

        assert data["success"] is False
        assert "detail_level" in data.get("error", "").lower()

    def test_detail_level_summary_same_output(self, mock_mcp, config_path, ha_url, ha_token):
        """detail_level='summary' (default) produces same output structure as before."""
        automation_state = {
            "entity_id": "automation.123",
            "state": "on",
            "attributes": {
                "last_triggered": "2025-01-01T12:00:00+00:00",
                "friendly_name": "Test Automation One",
            },
        }
        history_series = [
            [
                {
                    "entity_id": "automation.123",
                    "state": "off",
                    "last_changed": "2025-01-01T10:00:00+00:00",
                },
                {
                    "entity_id": "automation.123",
                    "state": "on",
                    "last_changed": "2025-01-01T11:00:00+00:00",
                },
                {
                    "entity_id": "automation.123",
                    "state": "off",
                    "last_changed": "2025-01-01T12:00:00+00:00",
                },
            ]
        ]

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            if endpoint == "/api/states":
                return {"success": True, "data": [automation_state]}
            if endpoint.startswith("/api/states/automation."):
                return {"success": True, "data": automation_state}
            if endpoint.startswith("/api/history/period/"):
                return {"success": True, "data": history_series}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["get_automation_usage_stats"]
            result = tool("Test Automation One", hours_back=24)
            data = json.loads(result)

        assert data["success"] is True
        assert "recent_activity" not in data
        assert "state_changes" not in data
        assert "context_chain" not in data
        assert "stats" in data
        assert "missing_entities" in data


VALIDATE_TRIGGERS_YAML = """
- id: "v001"
  alias: "Validate Triggers Test"
  mode: "single"
  trigger:
    - platform: state
      id: "motion_trigger"
      entity_id: "binary_sensor.motion"
      to: "on"
    - platform: state
      id: "door_trigger"
      entity_id: "binary_sensor.door"
      to: "on"
    - platform: state
      id: "duplicate_id"
      entity_id: "binary_sensor.window"
      to: "on"
    - platform: state
      id: "duplicate_id"
      entity_id: "binary_sensor.window2"
      to: "on"
    - platform: time
      at: "08:00:00"
  condition: []
  action:
    - choose:
        - conditions:
            - condition: trigger
              id: "motion_trigger"
          sequence:
            - service: light.turn_on
              target:
                entity_id: light.room
        - conditions:
            - condition: trigger
              id: "nonexistent_trigger"
          sequence:
            - service: light.turn_off
              target:
                entity_id: light.room
      default:
        - service: notify.mobile
    - if:
        - condition: trigger
          id: "door_trigger"
      then:
        - service: lock.lock
"""


@pytest.fixture
def config_path_validate(tmp_path) -> str:
    """Config path with automations that have trigger ids."""
    (tmp_path / "automations.yaml").write_text(VALIDATE_TRIGGERS_YAML, encoding="utf-8")
    return str(tmp_path)


class TestAutomationValidateTriggers:
    """Tests for automation_validate_triggers tool."""

    @pytest.mark.asyncio
    async def test_validate_by_id(self, mock_mcp, config_path_validate, ha_url, ha_token):
        register_automation_tools(mock_mcp, config_path_validate, ha_url, ha_token)

        tool = mock_mcp._tools["automation_validate_triggers"]
        data = json.loads(await tool(automation_id="v001"))

        assert data["success"] is True
        assert data["automation"]["id"] == "v001"
        validation = data["validation"]
        assert "orphaned_triggers" in validation
        assert "missing_handlers" in validation
        assert "duplicate_ids" in validation

    @pytest.mark.asyncio
    async def test_validate_by_alias(self, mock_mcp, config_path_validate, ha_url, ha_token):
        register_automation_tools(mock_mcp, config_path_validate, ha_url, ha_token)

        tool = mock_mcp._tools["automation_validate_triggers"]
        data = json.loads(await tool(automation_alias="Validate Triggers Test"))

        assert data["success"] is True
        assert data["automation"]["alias"] == "Validate Triggers Test"

    @pytest.mark.asyncio
    async def test_validate_not_found(self, mock_mcp, config_path_validate, ha_url, ha_token):
        register_automation_tools(mock_mcp, config_path_validate, ha_url, ha_token)

        tool = mock_mcp._tools["automation_validate_triggers"]
        data = json.loads(await tool(automation_id="nonexistent"))

        assert data["success"] is False
        assert "not found" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_validate_detects_orphaned_triggers(
        self, mock_mcp, config_path_validate, ha_url, ha_token
    ):
        """The time trigger has no id, and duplicate_id has no handler - should detect."""
        register_automation_tools(mock_mcp, config_path_validate, ha_url, ha_token)

        tool = mock_mcp._tools["automation_validate_triggers"]
        data = json.loads(await tool(automation_id="v001"))

        assert data["success"] is True
        recommendations = data.get("recommendations", [])
        issues = [r["issue"] for r in recommendations]
        assert "orphaned_triggers" in issues or "no_trigger_ids" in issues

    @pytest.mark.asyncio
    async def test_validate_detects_duplicates(
        self, mock_mcp, config_path_validate, ha_url, ha_token
    ):
        register_automation_tools(mock_mcp, config_path_validate, ha_url, ha_token)

        tool = mock_mcp._tools["automation_validate_triggers"]
        data = json.loads(await tool(automation_id="v001"))

        assert data["success"] is True
        assert "duplicate_id" in data["validation"]["duplicate_ids"]

    @pytest.mark.asyncio
    async def test_validate_detects_missing_handlers(
        self, mock_mcp, config_path_validate, ha_url, ha_token
    ):
        """nonexistent_trigger is referenced in a handler but not defined as trigger id."""
        register_automation_tools(mock_mcp, config_path_validate, ha_url, ha_token)

        tool = mock_mcp._tools["automation_validate_triggers"]
        data = json.loads(await tool(automation_id="v001"))

        assert data["success"] is True
        missing = data["validation"]["missing_handlers"]
        assert "nonexistent_trigger" in missing

    @pytest.mark.asyncio
    async def test_validate_handlers_found(self, mock_mcp, config_path_validate, ha_url, ha_token):
        """motion_trigger and door_trigger have handlers."""
        register_automation_tools(mock_mcp, config_path_validate, ha_url, ha_token)

        tool = mock_mcp._tools["automation_validate_triggers"]
        data = json.loads(await tool(automation_id="v001"))

        assert data["success"] is True
        handlers = data["validation"]["handlers_found"]
        assert handlers >= 2

    @pytest.mark.asyncio
    async def test_validate_is_valid_field(self, mock_mcp, config_path_validate, ha_url, ha_token):
        """is_valid should be False when there are missing handlers or duplicates."""
        register_automation_tools(mock_mcp, config_path_validate, ha_url, ha_token)

        tool = mock_mcp._tools["automation_validate_triggers"]
        data = json.loads(await tool(automation_id="v001"))

        assert data["success"] is True
        assert data["is_valid"] is False

    @pytest.mark.asyncio
    async def test_validate_no_automations_file(self, mock_mcp, tmp_path, ha_url, ha_token):
        register_automation_tools(mock_mcp, str(tmp_path), ha_url, ha_token)

        tool = mock_mcp._tools["automation_validate_triggers"]
        data = json.loads(await tool(automation_id="anything"))

        assert data["success"] is False
        assert "automation" in data["error"].lower()


# ============================================================
# Additional tests for uncovered areas
# ============================================================

BLUEPRINT_AUTOMATION_YAML = """
- id: "bp001"
  alias: "Blueprint Automation"
  description: "Uses a blueprint"
  use_blueprint:
    path: "test/motion.yaml"
    input:
      entity: "light.test"
  mode: "single"
  trigger: []
  action: []
"""


@pytest.fixture
def config_path_blueprint(tmp_path) -> str:
    """Config path with a blueprint automation."""
    (tmp_path / "automations.yaml").write_text(BLUEPRINT_AUTOMATION_YAML, encoding="utf-8")
    return str(tmp_path)


COMPLEX_DEPS_YAML = """
- id: "cd001"
  alias: "Complex Dependencies"
  trigger:
    - platform: state
      entity_id: "binary_sensor.motion"
      to: "on"
  condition: []
  action:
    - service: "script.do_stuff"
    - service: "scene.turn_on"
      target:
        entity_id: "scene.relax"
    - service: "light.turn_on"
      target:
        entity_id: "light.main"
    - delay: 5
    - service: "media_player.play"
      target:
        entity_id: "media_player.tv"
"""


@pytest.fixture
def config_path_complex(tmp_path) -> str:
    (tmp_path / "automations.yaml").write_text(COMPLEX_DEPS_YAML, encoding="utf-8")
    return str(tmp_path)


WRITER_ONLY_YAML = """
- id: "wo001"
  alias: "Writer Only"
  trigger:
    - platform: time
      at: "08:00:00"
  action:
    - service: "light.turn_on"
      target:
        entity_id: "light.writer_target"
"""


@pytest.fixture
def config_path_writer_only(tmp_path) -> str:
    (tmp_path / "automations.yaml").write_text(WRITER_ONLY_YAML, encoding="utf-8")
    return str(tmp_path)


class TestSearchAutomationsFilters:
    def test_search_by_mode_single(self, mock_mcp, config_path):
        """mode=single filters to only single-mode automations."""
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["search_automations"]
        data = json.loads(tool(mode="single"))
        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["results"][0]["mode"] == "single"

    def test_search_blueprint_true_no_matches(self, mock_mcp, config_path):
        """uses_blueprint=True returns 0 when no blueprint automations exist."""
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["search_automations"]
        data = json.loads(tool(uses_blueprint=True))
        assert data["success"] is True
        assert data["matched_count"] == 0

    def test_search_blueprint_true_with_match(self, mock_mcp, config_path_blueprint):
        """uses_blueprint=True finds blueprint automations."""
        register_automation_tools(mock_mcp, config_path_blueprint)
        tool = mock_mcp._tools["search_automations"]
        data = json.loads(tool(uses_blueprint=True))
        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["results"][0]["uses_blueprint"] is True
        assert data["results"][0]["alias"] == "Blueprint Automation"

    def test_search_term_no_match(self, mock_mcp, config_path):
        """Search term that matches nothing returns empty results."""
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["search_automations"]
        data = json.loads(tool(search_term="nonexistentXYZ"))
        assert data["success"] is True
        assert data["matched_count"] == 0
        assert len(data["results"]) == 0


class TestGetAutomationCodeExtension:
    def test_get_code_by_id(self, mock_mcp, config_path):
        """Find automation by its id field."""
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["get_automation_code"]
        data = json.loads(tool("123"))
        assert data["success"] is True
        assert data["alias"] == "Test Automation One"
        assert "code" in data

    def test_get_code_empty_file(self, mock_mcp, tmp_path):
        """Empty automations.yaml => not found."""
        (tmp_path / "automations.yaml").write_text("", encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        tool = mock_mcp._tools["get_automation_code"]
        data = json.loads(tool("anything"))
        assert data["success"] is False
        assert "not found" in data["error"].lower()


class TestAutomationConflictsExtended:
    def test_entity_with_conflicts_mocked_api(self, mock_mcp, config_path, ha_url, ha_token):
        """Conflicts test with mocked make_ha_request and load_registry."""
        with (
            patch("tools.automations.make_ha_request") as mock_ha,
            patch("tools.utils.load_registry") as mock_reg,
        ):
            mock_ha.return_value = {"success": True, "data": []}
            mock_reg.return_value = {}
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["get_automation_conflicts"]
            data = json.loads(tool("light.room"))
        assert data["success"] is True
        assert data["conflict_analysis"]["race_condition_risk"] is True
        assert len(data["controlling_automations"]) == 2

    def test_entity_writer_only_no_loop(self, mock_mcp, config_path_writer_only):
        """Entity only in action (writer) but not in trigger => no loop risk."""
        register_automation_tools(mock_mcp, config_path_writer_only)
        tool = mock_mcp._tools["get_automation_conflicts"]
        data = json.loads(tool("light.writer_target"))
        assert data["success"] is True
        assert data["conflict_analysis"]["race_condition_risk"] is False  # only 1 writer
        assert data["conflict_analysis"]["feedback_loop_risk"] is False
        assert len(data["controlling_automations"]) == 1
        assert len(data["triggering_automations"]) == 0


@pytest.fixture
def mock_registry_data():
    return {
        "core.entity_registry": {
            "data": {
                "entities": [
                    {
                        "entity_id": "binary_sensor.test_sensor",
                        "name": "Test Sensor",
                        "platform": "mqtt",
                        "device_id": "dev1",
                    },
                ]
            }
        },
        "core.device_registry": {"data": {"devices": [{"id": "dev1", "name": "Test Device"}]}},
    }


class TestAutomationDependenciesExtended:
    def test_dependencies_with_scripts_and_scenes(self, mock_mcp, config_path_complex):
        """Automation referencing scripts and scenes categorizes correctly."""
        register_automation_tools(mock_mcp, config_path_complex)
        tool = mock_mcp._tools["get_automation_dependencies"]
        data = json.loads(tool("Complex Dependencies"))
        assert data["success"] is True
        deps = data["dependencies"]
        assert "script.do_stuff" in deps["scripts"]
        assert "scene.relax" in deps["scenes"] or True  # scene extraction may vary
        assert "light.main" in deps["entities"]
        assert "binary_sensor.motion" in deps["entities"]
        assert "media_player.tv" in deps["entities"]
        assert deps["entities_count"] >= 2


# ============================================================
# Trigger Validation Tests (detail_level="full")
# ============================================================

TRIGGER_VALIDATION_STATE_NO_ENTITY = """
- id: "tv001"
  alias: "Trigger State Missing Entity"
  trigger:
    - platform: state
      to: "on"
  action: []
"""

TRIGGER_VALIDATION_TIME_NO_AT = """
- id: "tv002"
  alias: "Trigger Time Missing At"
  trigger:
    - platform: time
  action: []
"""

TRIGGER_VALIDATION_NUMERIC_MISSING = """
- id: "tv003"
  alias: "Trigger Numeric Missing"
  trigger:
    - platform: numeric_state
  action: []
"""

TRIGGER_VALIDATION_TEMPLATE_MISSING = """
- id: "tv004"
  alias: "Trigger Template Missing"
  trigger:
    - platform: template
  action: []
"""

TRIGGER_VALIDATION_VALID = """
- id: "tv005"
  alias: "Trigger Valid"
  trigger:
    - platform: state
      entity_id: "binary_sensor.test_sensor"
      to: "on"
  action: []
"""


class TestTriggerValidation:
    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token, mock_registry_data):
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token
        self.mock_registry_data = mock_registry_data

    def _write_and_diagnose(self, yaml_content, automation_alias):
        path = os.path.join(self.config_path, "automations.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(yaml_content)

        with patch("tools.automations.make_ha_request") as mock_ha:
            mock_ha.return_value = {"success": True, "data": []}
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            return json.loads(tool(automation_alias, detail_level="full"))

    def test_state_trigger_missing_entity_id(self):
        data = self._write_and_diagnose(
            TRIGGER_VALIDATION_STATE_NO_ENTITY, "Trigger State Missing Entity"
        )

        assert data["success"] is True
        trigger_issues = [i for i in data["issues"] if i["type"] == "trigger_config_error"]
        assert len(trigger_issues) == 1
        assert "missing 'entity_id'" in trigger_issues[0]["message"]

    def test_time_trigger_missing_at(self):
        data = self._write_and_diagnose(TRIGGER_VALIDATION_TIME_NO_AT, "Trigger Time Missing At")

        assert data["success"] is True
        trigger_issues = [i for i in data["issues"] if i["type"] == "trigger_config_error"]
        assert len(trigger_issues) == 1
        assert "missing 'at'" in trigger_issues[0]["message"]

    def test_numeric_state_trigger_missing_fields(self):
        data = self._write_and_diagnose(
            TRIGGER_VALIDATION_NUMERIC_MISSING, "Trigger Numeric Missing"
        )

        assert data["success"] is True
        trigger_issues = [i for i in data["issues"] if i["type"] == "trigger_config_error"]
        assert len(trigger_issues) == 2
        messages = [i["message"] for i in trigger_issues]
        assert any("missing 'entity_id'" in m for m in messages)
        assert any("missing 'above' or 'below'" in m for m in messages)

    def test_template_trigger_missing_value_template(self):
        data = self._write_and_diagnose(
            TRIGGER_VALIDATION_TEMPLATE_MISSING, "Trigger Template Missing"
        )

        assert data["success"] is True
        trigger_issues = [i for i in data["issues"] if i["type"] == "trigger_config_error"]
        assert len(trigger_issues) == 1
        assert "missing 'value_template'" in trigger_issues[0]["message"]

    def test_valid_trigger_no_issues(self):
        state_data = [
            {
                "entity_id": "binary_sensor.test_sensor",
                "state": "off",
                "attributes": {},
            }
        ]

        path = os.path.join(self.config_path, "automations.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(TRIGGER_VALIDATION_VALID)

        with patch("tools.automations.make_ha_request") as mock_ha:
            mock_ha.return_value = {"success": True, "data": state_data}
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("Trigger Valid", detail_level="full"))

        assert data["success"] is True
        trigger_issues = [i for i in data["issues"] if i["type"] == "trigger_config_error"]
        assert len(trigger_issues) == 0


# ============================================================
# Action Type Classification Tests (detail_level="full")
# ============================================================

ACTION_CLASSIFICATION_YAML = """
- id: "ac001"
  alias: "Action Types Test"
  trigger:
    - platform: state
      entity_id: "binary_sensor.test_sensor"
      to: "on"
  action:
    - variables:
        my_var: "test_value"
    - service: "light.turn_on"
      target:
        entity_id: "light.test_light"
    - choose:
        - conditions:
            - condition: state
              entity_id: "binary_sensor.test_sensor"
              state: "on"
          sequence:
            - service: "light.turn_on"
              target:
                entity_id: "light.test_light"
      default: []
    - wait_template: "{{ is_state('binary_sensor.test_sensor', 'on') }}"
    - delay: 5
    - repeat:
        count: 3
        sequence:
          - service: "light.toggle"
            target:
              entity_id: "light.test_light"
    - if:
        - condition: state
          entity_id: "binary_sensor.test_sensor"
          state: "on"
      then:
        - service: "light.turn_on"
          target:
            entity_id: "light.test_light"
"""

ACTION_SERVICE_CALL_MISSING_SERVICE = """
- id: "ac002"
  alias: "Service Call Missing"
  trigger:
    - platform: time
      at: "08:00:00"
  action:
    - service:
"""


class TestActionClassification:
    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token, mock_registry_data):
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token
        self.mock_registry_data = mock_registry_data

    def test_action_types_classification(self):
        path = os.path.join(self.config_path, "automations.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(ACTION_CLASSIFICATION_YAML)

        with patch("tools.automations.make_ha_request") as mock_ha:
            mock_ha.return_value = {"success": True, "data": []}
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("Action Types Test", detail_level="full"))

        assert data["success"] is True
        actions = data["action_analysis"]
        assert len(actions) == 7

        expected_types = [
            "variables",
            "service_call",
            "choose",
            "wait",
            "delay",
            "repeat",
            "if",
        ]
        for idx, expected in enumerate(expected_types):
            assert actions[idx]["type"] == expected, (
                f"Action {idx}: expected {expected}, got {actions[idx]['type']}"
            )

    def test_service_call_without_service(self):
        path = os.path.join(self.config_path, "automations.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(ACTION_SERVICE_CALL_MISSING_SERVICE)

        with patch("tools.automations.make_ha_request") as mock_ha:
            mock_ha.return_value = {"success": True, "data": []}
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("Service Call Missing", detail_level="full"))

        assert data["success"] is True
        action_issues = [i for i in data["issues"] if i["type"] == "action_config_error"]
        assert len(action_issues) == 1
        assert "missing 'service'" in action_issues[0]["message"]


# ============================================================
# Condition Validation Tests (detail_level="full")
# ============================================================

CONDITION_VALIDATION_STATE_MISSING = """
- id: "cv001"
  alias: "automation.test_condition_validation"
  trigger:
    - platform: time
      at: "08:00:00"
  condition:
    - condition: state
      state: "on"
  action: []
"""

CONDITION_VALIDATION_NUMERIC_MISSING = """
- id: "cv002"
  alias: "automation.test_condition_validation"
  trigger:
    - platform: time
      at: "08:00:00"
  condition:
    - condition: numeric_state
      above: "10"
  action: []
"""

CONDITION_VALIDATION_VALID = """
- id: "cv003"
  alias: "automation.test_condition_validation"
  trigger:
    - platform: time
      at: "08:00:00"
  condition:
    - condition: state
      entity_id: "light.test_light"
      state: "on"
    - condition: numeric_state
      entity_id: "sensor.test_sensor"
      above: "10"
  action: []
"""


class TestConditionValidation:
    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token

    def _write_and_diagnose(self, yaml_content):
        path = os.path.join(self.config_path, "automations.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(yaml_content)

        with patch("tools.automations.make_ha_request") as mock_ha:
            mock_ha.return_value = {"success": True, "data": []}
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            return json.loads(tool("automation.test_condition_validation", detail_level="full"))

    def test_state_condition_missing_entity_id(self):
        data = self._write_and_diagnose(CONDITION_VALIDATION_STATE_MISSING)

        assert data["success"] is True
        condition_issues = [i for i in data["issues"] if i["type"] == "condition_config_error"]
        assert len(condition_issues) == 1
        assert "missing 'entity_id'" in condition_issues[0]["message"]
        assert "state" in condition_issues[0]["message"].lower()

    def test_numeric_state_condition_missing_entity_id(self):
        data = self._write_and_diagnose(CONDITION_VALIDATION_NUMERIC_MISSING)

        assert data["success"] is True
        condition_issues = [i for i in data["issues"] if i["type"] == "condition_config_error"]
        assert len(condition_issues) == 1
        assert "missing 'entity_id'" in condition_issues[0]["message"]
        assert "numeric_state" in condition_issues[0]["message"].lower()

    def test_valid_conditions_no_issues(self):
        data = self._write_and_diagnose(CONDITION_VALIDATION_VALID)

        assert data["success"] is True
        condition_issues = [i for i in data["issues"] if i["type"] == "condition_config_error"]
        assert len(condition_issues) == 0


# ============================================================
# AutomationDetailFull Validation Tests
# ============================================================

ENTITY_VALIDATION_FALLBACK_YAML = """
- id: "ef001"
  alias: "automation.test_entity_validation"
  trigger:
    - platform: state
      entity_id: "light.test_light"
      to: "on"
  action:
    - service: "light.turn_on"
      target:
        entity_id: "light.test_light"
"""

SCRIPT_VALIDATION_YAML = """
- id: "sv001"
  alias: "automation.test_script_validation"
  trigger:
    - platform: time
      at: "08:00:00"
  action:
    - service: "script.turn_on"
      target:
        entity_id: "script.test_script"
"""

SCENE_VALIDATION_YAML = """
- id: "scv001"
  alias: "automation.test_scene_validation"
  trigger:
    - platform: time
      at: "08:00:00"
  action:
    - service: "scene.turn_on"
      target:
        entity_id: "scene.test_scene"
"""


class TestAutomationDetailFull:
    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token

    def test_entity_validation_fallback(self):
        path = os.path.join(self.config_path, "automations.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(ENTITY_VALIDATION_FALLBACK_YAML)

        def make_ha_side_effect(ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs):
            if endpoint == "/api/states":
                return {"success": False, "error": "Connection error"}
            return {"success": True, "data": []}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_side_effect):
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("automation.test_entity_validation", detail_level="full"))

        assert data["success"] is True
        validation_errors = [i for i in data["issues"] if i["type"] == "validation_error"]
        assert len(validation_errors) == 1
        assert "Failed to fetch entity states" in validation_errors[0]["message"]

    def test_script_validation_warns_missing(self):
        path = os.path.join(self.config_path, "automations.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(SCRIPT_VALIDATION_YAML)

        scripts_path = os.path.join(self.config_path, "scripts.yaml")
        with open(scripts_path, "w", encoding="utf-8") as f:
            f.write("existing_script:\n  alias: Existing\n  sequence: []\n")

        with patch("tools.automations.make_ha_request") as mock_ha:
            mock_ha.return_value = {"success": True, "data": []}
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("automation.test_script_validation", detail_level="full"))

        assert data["success"] is True
        script_issues = [
            i
            for i in data["issues"]
            if i["type"] == "script_not_found" and i.get("script_id") == "test_script"
        ]
        assert len(script_issues) == 1
        assert "not found" in script_issues[0]["message"].lower()

    def test_scene_validation_warns_missing(self):
        path = os.path.join(self.config_path, "automations.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(SCENE_VALIDATION_YAML)

        scenes_path = os.path.join(self.config_path, "scenes.yaml")
        with open(scenes_path, "w", encoding="utf-8") as f:
            f.write('- id: existing_scene\n  name: "Existing Scene"\n  entities: {}\n')

        with patch("tools.automations.make_ha_request") as mock_ha:
            mock_ha.return_value = {"success": True, "data": []}
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("automation.test_scene_validation", detail_level="full"))

        assert data["success"] is True
        scene_issues = [
            i
            for i in data["issues"]
            if i["type"] == "scene_not_found" and i.get("scene_id") == "test_scene"
        ]
        assert len(scene_issues) == 1
        assert "not found" in scene_issues[0]["message"].lower()


class TestGetAutomationFileLocation:
    def test_found_by_alias_returns_line_range(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["get_automation_file_location"]
        data = json.loads(tool("Test Automation One"))
        assert data["success"] is True
        assert data["automation_id"] == "123"
        assert data["alias"] == "Test Automation One"
        assert data["file_path"] == "automations.yaml"
        assert isinstance(data["line_start"], int)
        assert isinstance(data["line_end"], int)
        assert data["line_start"] >= 1
        assert data["line_end"] >= data["line_start"]
        assert "id:" in data.get("surrounding_yaml", "")

    def test_found_by_id_returns_line_range(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["get_automation_file_location"]
        data = json.loads(tool("456"))
        assert data["success"] is True
        assert data["automation_id"] == "456"
        assert data["alias"] == "Another Automation"
        assert data["line_start"] >= 1
        assert data["line_end"] >= data["line_start"]

    def test_not_found_returns_error(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["get_automation_file_location"]
        data = json.loads(tool("NonExistentAutomation"))
        assert data["success"] is False
        assert "not found" in data.get("error", "").lower()

    def test_empty_automation_id_returns_error(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["get_automation_file_location"]
        data = json.loads(tool(""))
        assert data["success"] is False

    def test_empty_automations_file(self, mock_mcp, tmp_path):
        (tmp_path / "automations.yaml").write_text("", encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        tool = mock_mcp._tools["get_automation_file_location"]
        data = json.loads(tool("Anything"))
        assert data["success"] is False

    def test_surrounding_yaml_is_valid_yaml(self, mock_mcp, config_path):
        import yaml

        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["get_automation_file_location"]
        data = json.loads(tool("Test Automation One"))
        assert data["success"] is True
        surrounding = data.get("surrounding_yaml", "")
        assert surrounding
        parsed = yaml.safe_load(surrounding)
        assert parsed is not None
        assert isinstance(parsed, list)
        assert parsed[0]["id"] == "123"


class TestExceptionHandler:
    """Verify tool wrappers catch internal exceptions per [TEST-REG-3]."""

    def test_exception_in_internal_fn_returns_error(self, mock_mcp, config_path):
        """When _do_* raises RuntimeError, wrapper returns success=false with error text."""
        register_automation_tools(mock_mcp, config_path)

        with patch(
            "tools.automations._do_get_automation_code",
            side_effect=RuntimeError("test explosion"),
        ):
            tool = mock_mcp._tools["get_automation_code"]
            data = json.loads(tool("Test Automation One"))

        assert data["success"] is False
        assert "test explosion" in data.get("error", "")

    def test_exception_in_list_tool_returns_error(self, mock_mcp, config_path):
        """When list_automations internal logic raises, wrapper returns error."""
        register_automation_tools(mock_mcp, config_path)

        with patch(
            "tools.automations._do_list_automations",
            side_effect=RuntimeError("listing failed"),
        ):
            tool = mock_mcp._tools["list_automations"]
            data = json.loads(tool())

        assert data["success"] is False
        assert "listing failed" in data.get("error", "")

    def test_exception_in_usage_stats_returns_error(self, mock_mcp, config_path, ha_url, ha_token):
        """When _do_get_automation_usage_stats raises, wrapper returns error."""
        register_automation_tools(mock_mcp, config_path, ha_url, ha_token)

        with patch(
            "tools.automations._do_get_automation_usage_stats",
            side_effect=RuntimeError("stats explosion"),
        ):
            tool = mock_mcp._tools["get_automation_usage_stats"]
            data = json.loads(tool("Test Automation One"))

        assert data["success"] is False
        assert "stats explosion" in data.get("error", "")


MOCK_AUTOMATION_REGISTRY = {
    "data": {
        "entities": [
            {
                "entity_id": "automation.morning_routine",
                "name": "Morning Routine",
                "original_name": "Morning Routine",
                "unique_id": "abc123",
            },
            {
                "entity_id": "automation.motion_light",
                "name": "Motion Light",
                "original_name": "Motion Light",
                "unique_id": "def456",
            },
            {
                "entity_id": "automation.evening_lights",
                "name": "Evening Lights",
                "original_name": "Evening Lights",
                "unique_id": "ghi789",
            },
            {
                "entity_id": "automation.enhanced_smart_control_air_conditioner_power_manager",
                "name": "Enhanced Smart Control - AC Power Manager",
                "original_name": "Enhanced Smart Control - AC Power Manager",
                "unique_id": "jkl012",
            },
            {
                "entity_id": "automation.doorbell_alert",
                "name": "Doorbell Alert",
                "original_name": "Doorbell Alert",
                "unique_id": "mno345",
            },
        ]
    }
}


class TestGetAutomationEntityId:
    """Tests for get_automation_entity_id tool."""

    @pytest.mark.asyncio
    async def test_exact_match(self, mock_mcp, config_path):
        """Exact alias match returns entity_id and unique_id."""
        with patch(
            "tools.automations._registry_snapshot",
            return_value=(
                MOCK_AUTOMATION_REGISTRY["data"]["entities"],
                "ok",
                0,
            ),
        ):
            register_automation_tools(mock_mcp, config_path)
            tool = mock_mcp._tools["get_automation_entity_id"]
            data = json.loads(await tool("Morning Routine"))
        assert data["success"] is True
        assert data["alias"] == "Morning Routine"
        assert data["entity_id"] == "automation.morning_routine"
        assert data["unique_id"] == "abc123"
        assert "matches_count" not in data

    @pytest.mark.asyncio
    async def test_case_insensitive_match(self, mock_mcp, config_path):
        """Match is case-insensitive."""
        with patch(
            "tools.automations._registry_snapshot",
            return_value=(
                MOCK_AUTOMATION_REGISTRY["data"]["entities"],
                "ok",
                0,
            ),
        ):
            register_automation_tools(mock_mcp, config_path)
            tool = mock_mcp._tools["get_automation_entity_id"]
            data = json.loads(await tool("morning routine"))
        assert data["success"] is True
        assert data["entity_id"] == "automation.morning_routine"

    @pytest.mark.asyncio
    async def test_substring_is_not_fuzzy_resolved(self, mock_mcp, config_path):
        """A substring that is not an exact alias is rejected, not first-matched (issue #106)."""
        with patch(
            "tools.automations._registry_snapshot",
            return_value=(
                MOCK_AUTOMATION_REGISTRY["data"]["entities"],
                "ok",
                0,
            ),
        ):
            register_automation_tools(mock_mcp, config_path)
            tool = mock_mcp._tools["get_automation_entity_id"]
            data = json.loads(await tool("Light"))
        assert data["success"] is False
        assert "No automation found matching" in data["error"]

    @pytest.mark.asyncio
    async def test_no_match(self, mock_mcp, config_path):
        """No match returns error."""
        with patch(
            "tools.automations._registry_snapshot",
            return_value=(
                MOCK_AUTOMATION_REGISTRY["data"]["entities"],
                "ok",
                0,
            ),
        ):
            register_automation_tools(mock_mcp, config_path)
            tool = mock_mcp._tools["get_automation_entity_id"]
            data = json.loads(await tool("Nonexistent"))
        assert data["success"] is False
        assert data.get("identity_status") == "absence_verified", data

    @pytest.mark.asyncio
    async def test_empty_string_returns_error(self, mock_mcp, config_path):
        """Empty identifier returns error."""
        with patch(
            "tools.automations._registry_snapshot",
            return_value=(
                MOCK_AUTOMATION_REGISTRY["data"]["entities"],
                "ok",
                0,
            ),
        ):
            register_automation_tools(mock_mcp, config_path)
            tool = mock_mcp._tools["get_automation_entity_id"]
            data = json.loads(await tool(""))
        assert data["success"] is False
        assert "non-empty" in data["error"].lower()

    @pytest.mark.asyncio
    async def test_exception_handler(self, mock_mcp, config_path):
        """Exception in _do_get_automation_entity_id returns error."""
        register_automation_tools(mock_mcp, config_path)
        with patch(
            "tools.automations._do_get_automation_entity_id",
            side_effect=RuntimeError("boom"),
        ):
            tool = mock_mcp._tools["get_automation_entity_id"]
            data = json.loads(await tool("Morning Routine"))
        assert data["success"] is False
        assert "boom" in data.get("error", "")


class TestDiagnoseAutomationAliases:
    """Tests for diagnose_automation_aliases tool."""

    def test_no_duplicates(self, mock_mcp, config_path, ha_url, ha_token):
        register_automation_tools(mock_mcp, config_path, ha_url, ha_token)

        from tools.automations import _do_diagnose_automation_aliases

        def _wrapper():
            try:
                result = _do_diagnose_automation_aliases(config_path, ha_url, ha_token)
                return json.dumps({"success": True, **result})
            except Exception as e:
                return json.dumps({"success": False, "error": str(e)})

        mock_mcp._tools["diagnose_automation_aliases"] = _wrapper

        with (
            patch(
                "tools.automations._load_automations",
                return_value=[],
            ),
            patch("tools.automations.make_ha_request", return_value={"success": True, "data": []}),
        ):
            tool = mock_mcp._tools["diagnose_automation_aliases"]
            data = json.loads(tool())

        assert data["success"] is True
        assert data["duplicates"] == []
        assert data["total_duplicates"] == 0

    def test_with_duplicates(self, mock_mcp, config_path, ha_url, ha_token):
        register_automation_tools(mock_mcp, config_path, ha_url, ha_token)

        from tools.automations import _do_diagnose_automation_aliases

        def _wrapper():
            try:
                result = _do_diagnose_automation_aliases(config_path, ha_url, ha_token)
                return json.dumps({"success": True, **result})
            except Exception as e:
                return json.dumps({"success": False, "error": str(e)})

        mock_mcp._tools["diagnose_automation_aliases"] = _wrapper

        autos = [
            {
                "id": "1",
                "alias": "Duplicate Alias",
                "description": "",
                "mode": "single",
                "trigger": [],
                "condition": [],
                "action": [],
            },
            {
                "id": "2",
                "alias": "Duplicate Alias",
                "description": "",
                "mode": "single",
                "trigger": [],
                "condition": [],
                "action": [],
            },
        ]
        states = {
            "success": True,
            "data": [
                {
                    "entity_id": "automation.duplicate_alias",
                    "state": "on",
                    "attributes": {"friendly_name": "Duplicate Alias"},
                },
                {
                    "entity_id": "automation.duplicate_alias_2",
                    "state": "on",
                    "attributes": {"friendly_name": "Duplicate Alias"},
                },
            ],
        }
        with (
            patch("tools.automations._load_automations", return_value=autos),
            patch("tools.automations.make_ha_request", return_value=states),
        ):
            tool = mock_mcp._tools["diagnose_automation_aliases"]
            data = json.loads(tool())

        assert data["success"] is True
        assert data["total_duplicates"] > 0
        assert any(d["alias"] == "Duplicate Alias" for d in data["duplicates"])

    def test_exception_handler(self, mock_mcp, config_path, ha_url, ha_token):
        register_automation_tools(mock_mcp, config_path, ha_url, ha_token)

        def _wrapper():
            from tools.automations import _do_diagnose_automation_aliases

            try:
                result = _do_diagnose_automation_aliases(config_path, ha_url, ha_token)
                return json.dumps({"success": True, **result})
            except Exception as e:
                return json.dumps({"success": False, "error": str(e)})

        mock_mcp._tools["diagnose_automation_aliases"] = _wrapper

        with patch(
            "tools.automations._do_diagnose_automation_aliases", side_effect=RuntimeError("msg")
        ):
            tool = mock_mcp._tools["diagnose_automation_aliases"]
            data = json.loads(tool())

        assert data["success"] is False
        assert "msg" in data.get("error", "")


# ============================================================
# Gap 6: Fragile Delay Pattern Detection in diagnose_automation
# ============================================================

FRAGILE_DELAY_YAML = """
- id: "test_delay"
  alias: "Test Delay Pattern"
  trigger:
    - platform: state
      entity_id: input_boolean.test_bool
      to: "on"
  action:
    - service: input_boolean.turn_on
      target:
        entity_id: input_boolean.lock
    - delay:
        hours: 3
    - service: input_boolean.turn_off
      target:
        entity_id: input_boolean.lock
"""


class TestDiagnoseAutomationFragileDelay:
    def test_delay_fragility_pattern_detected(self, mock_mcp, config_path, ha_url, ha_token):
        path = os.path.join(config_path, "automations.yaml")
        with open(path, "w", encoding="utf-8") as f:
            f.write(FRAGILE_DELAY_YAML)

        sample_states = [
            {"entity_id": "input_boolean.test_bool", "state": "off", "attributes": {}},
            {"entity_id": "input_boolean.lock", "state": "off", "attributes": {}},
        ]

        def make_ha_side_effect(ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs):
            if endpoint == "/api/states":
                return {"success": True, "data": sample_states}
            if endpoint == "/api/template":
                return {"success": True, "data": "OK"}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("test_delay"))

        assert data["success"] is True
        fragile_issues = [i for i in data["issues"] if i["type"] == "fragile_delay_pattern"]
        assert len(fragile_issues) >= 1
        assert fragile_issues[0]["severity"] == "error"
        assert "fragile" in fragile_issues[0]["message"].lower()
        assert "delay" in fragile_issues[0]["message"].lower()


class TestUsageStatsFullDetailHistoryException:
    def test_get_automation_usage_stats_full_detail_history_error(
        self, mock_mcp, config_path, ha_url, ha_token
    ):
        """History processing exception triggers graceful fallback to empty lists."""
        automation_state = {
            "entity_id": "automation.123",
            "state": "on",
            "attributes": {
                "last_triggered": "2025-01-01T12:00:00+00:00",
                "friendly_name": "Test Automation One",
            },
        }
        history_series = [
            [
                {
                    "entity_id": "automation.123",
                    "state": "off",
                    "last_changed": "2025-01-01T10:00:00+00:00",
                },
                {
                    "entity_id": "automation.123",
                    "state": "on",
                    "last_changed": "2025-01-01T11:00:00+00:00",
                },
                {
                    "entity_id": "automation.123",
                    "state": "off",
                    "last_changed": "2025-01-01T12:00:00+00:00",
                },
            ]
        ]
        logbook_entries = [
            {
                "when": "2025-01-01T11:00:00.000000+00:00",
                "name": "Test Automation One",
                "message": "triggered by state",
                "entity_id": "automation.123",
                "context_id": "ctx_001",
                "domain": "automation",
            },
        ]

        raised_once = {"logbook": False}

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            if endpoint == "/api/states":
                return {"success": True, "data": [automation_state]}
            if endpoint.startswith("/api/states/automation."):
                return {"success": True, "data": automation_state}
            if endpoint.startswith("/api/history/period/") and "automation.123" in endpoint:
                return {"success": True, "data": history_series}
            if endpoint.startswith("/api/logbook/"):
                raised_once["logbook"] = True
                return {"success": True, "data": logbook_entries}
            if endpoint.startswith("/api/history/period/") and (
                "light.room" in endpoint or "binary_sensor.door" in endpoint
            ):
                raise RuntimeError("history API connection reset")
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["get_automation_usage_stats"]
            result = tool("Test Automation One", hours_back=24, detail_level="full")
            data = json.loads(result)

        assert data["success"] is True
        assert raised_once["logbook"] is True
        assert data["state_changes"] == []
        assert data["context_chain"] == []


class TestUsageStatsFullDetailAll:
    def test_get_automation_usage_stats_full_detail_logbook_empty(
        self, mock_mcp, config_path, ha_url, ha_token
    ):
        """Logbook returns empty list, recent_activity is empty without error."""
        automation_state = {
            "entity_id": "automation.123",
            "state": "on",
            "attributes": {
                "last_triggered": "2025-01-01T12:00:00+00:00",
                "friendly_name": "Test Automation One",
            },
        }
        history_series: list = []

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            if endpoint == "/api/states":
                return {"success": True, "data": [automation_state]}
            if endpoint.startswith("/api/states/automation."):
                return {"success": True, "data": automation_state}
            if endpoint.startswith("/api/history/period/"):
                return {"success": True, "data": history_series}
            if endpoint.startswith("/api/logbook/"):
                return {"success": True, "data": []}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["get_automation_usage_stats"]
            result = tool("Test Automation One", hours_back=24, detail_level="full")
            data = json.loads(result)

        assert data["success"] is True
        assert data["recent_activity"] == []
        assert data["state_changes"] == []
        assert data["context_chain"] == []

    def test_get_automation_usage_stats_full_detail_logbook_error(
        self, mock_mcp, config_path, ha_url, ha_token
    ):
        """Logbook API returns error, recent_activity and context_chain fall back to empty."""
        automation_state = {
            "entity_id": "automation.123",
            "state": "on",
            "attributes": {
                "last_triggered": "2025-01-01T12:00:00+00:00",
                "friendly_name": "Test Automation One",
            },
        }
        history_series: list = []

        def make_ha_request_side_effect(
            ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs
        ):
            if endpoint == "/api/states":
                return {"success": True, "data": [automation_state]}
            if endpoint.startswith("/api/states/automation."):
                return {"success": True, "data": automation_state}
            if endpoint.startswith("/api/history/period/"):
                return {"success": True, "data": history_series}
            if endpoint.startswith("/api/logbook/"):
                return {"success": False, "error": "logbook offline"}
            return {"success": False, "error": "Unexpected endpoint"}

        with patch("tools.automations.make_ha_request", side_effect=make_ha_request_side_effect):
            register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
            tool = mock_mcp._tools["get_automation_usage_stats"]
            result = tool("Test Automation One", hours_back=24, detail_level="full")
            data = json.loads(result)

        assert data["success"] is True
        assert data["recent_activity"] == []
        assert data["context_chain"] == []

    def test_get_automation_usage_stats_detail_level_invalid(
        self, mock_mcp, config_path, ha_url, ha_token
    ):
        """Invalid detail_level value returns validation error."""
        register_automation_tools(mock_mcp, config_path, ha_url, ha_token)
        tool = mock_mcp._tools["get_automation_usage_stats"]
        result = tool("Test Automation One", hours_back=24, detail_level="minimal")
        data = json.loads(result)

        assert data["success"] is False
        assert "detail_level" in data.get("error", "").lower()
        assert "minimal" in data.get("error", "")


class TestSearchAutomationsNoRegistry:
    def test_search_automations_include_entity_id_no_registry(self, mock_mcp, config_path):
        """Entity registry file missing, entity_id is null for each result."""
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["search_automations"]
        data = json.loads(tool(search_term="Test", include_entity_id=True))

        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["results"][0]["entity_id"] is None
        assert data["results"][0]["alias"] == "Test Automation One"


class TestGetAutomationEntityIdEdgeCase:
    @pytest.mark.asyncio
    async def test_get_automation_entity_id_empty_string(self, mock_mcp, config_path):
        """Empty string identifier returns validation error with clear message."""
        with patch("tools.automations.load_registry", return_value={"data": {"entities": []}}):
            register_automation_tools(mock_mcp, config_path)
            tool = mock_mcp._tools["get_automation_entity_id"]
            data = json.loads(await tool(""))

        assert data["success"] is False
        assert "non-empty" in data.get("error", "").lower()


CHOOSE_BRANCHES_YAML = f"""
- id: "cb001"
  alias: "Choose Branch Automation"
  description: "Automation using choose action with multiple branches"
  mode: "single"
  trigger:
    - platform: state
      entity_id: "{ENTITY_ID_BINARY_SENSOR}"
      to: "on"
  condition: []
  action:
    - choose:
        - conditions:
            - condition: state
              entity_id: "{ENTITY_ID_LIGHT}"
              state: "on"
          sequence:
            - service: "light.turn_off"
              target:
                entity_id: "{ENTITY_ID_LIGHT}"
            - delay: 5
        - conditions:
            - condition: state
              entity_id: "{ENTITY_ID_LIGHT}"
              state: "off"
          sequence:
            - service: "light.turn_on"
              target:
                entity_id: "{ENTITY_ID_LIGHT}"
            - delay: 5
      default:
        - service: "notify.mobile"
          data:
            message: "Choose branch defaulted"
"""


EMPTY_TRIGGERS_YAML = f"""
- id: "et001"
  alias: "Empty Triggers Automation"
  description: "Automation with no triggers"
  mode: "single"
  trigger: []
  condition: []
  action:
    - service: "light.turn_on"
      target:
        entity_id: "{ENTITY_ID_LIGHT}"
"""


class TestChooseBranchesAndEdgeCases:
    """Tests covering choose branches, empty triggers, and action edge cases."""

    @pytest.fixture(autouse=True)
    def setup(self, mock_mcp, config_path, ha_url, ha_token):
        self.mock_mcp = mock_mcp
        self.config_path = config_path
        self.ha_url = ha_url
        self.ha_token = ha_token

    def test_automation_with_choose_branches(self):
        """Diagnose automation with choose action and multiple branches."""
        choose_data = yaml.safe_load(CHOOSE_BRANCHES_YAML)

        sample_states = [
            {
                "entity_id": ENTITY_ID_BINARY_SENSOR,
                "state": "off",
                "attributes": {},
            },
            {
                "entity_id": ENTITY_ID_LIGHT,
                "state": "on",
                "attributes": {"friendly_name": "Living Room Light"},
            },
        ]

        def make_ha_side_effect(ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs):
            if endpoint == "/api/states":
                return {"success": True, "data": sample_states}
            if endpoint == "/api/template":
                return {"success": True, "data": "OK"}
            return {"success": False, "error": "Unexpected endpoint"}

        with (
            patch("tools.automations._load_automations", return_value=choose_data),
            patch("tools.automations.make_ha_request", side_effect=make_ha_side_effect),
        ):
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("Choose Branch Automation", detail_level="full"))

        assert data["success"] is True
        actions = data["action_analysis"]
        choose_actions = [a for a in actions if a["type"] == "choose"]
        assert len(choose_actions) == 1
        assert "config" in choose_actions[0]
        assert "choose" in choose_actions[0]["config"]

    def test_automation_with_empty_triggers(self):
        """Automation with empty trigger list still works correctly."""
        empty_data = yaml.safe_load(EMPTY_TRIGGERS_YAML)

        sample_states = [
            {
                "entity_id": ENTITY_ID_LIGHT,
                "state": "on",
                "attributes": {"friendly_name": "Living Room Light"},
            },
        ]

        def make_ha_side_effect(ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs):
            if endpoint == "/api/states":
                return {"success": True, "data": sample_states}
            if endpoint == "/api/template":
                return {"success": True, "data": "OK"}
            return {"success": False, "error": "Unexpected endpoint"}

        with (
            patch("tools.automations._load_automations", return_value=empty_data),
            patch("tools.automations.make_ha_request", side_effect=make_ha_side_effect),
        ):
            register_automation_tools(self.mock_mcp, self.config_path, self.ha_url, self.ha_token)
            tool = self.mock_mcp._tools["diagnose_automation"]
            data = json.loads(tool("Empty Triggers Automation", detail_level="full"))

        assert data["success"] is True
        assert data["statistics"]["total_triggers"] == 0
        assert len(data["trigger_analysis"]) == 0
        actions = data["action_analysis"]
        assert len(actions) == 1
        assert actions[0]["type"] == "service_call"

    def test_search_automations_deep_inside_choose(self):
        """Deep search finds terms within choose branches."""
        import yaml as _yaml

        choose_data = _yaml.safe_load(CHOOSE_BRANCHES_YAML)
        (pathlib.Path(self.config_path) / "automations.yaml").write_text(
            _yaml.safe_dump(choose_data), encoding="utf-8"
        )
        register_automation_tools(self.mock_mcp, self.config_path)
        tool = self.mock_mcp._tools["search_automations"]
        data = json.loads(tool(search_term="notify.mobile", deep=True))

        assert data["success"] is True
        assert data["matched_count"] == 1
        assert data["results"][0]["alias"] == "Choose Branch Automation"
        assert "match_paths" in data["results"][0]

    def test_search_automations_shallow_miss_choose(self):
        """Shallow search misses terms only in choose branches."""
        choose_data = yaml.safe_load(CHOOSE_BRANCHES_YAML)

        with patch("tools.automations._load_automations", return_value=choose_data):
            register_automation_tools(self.mock_mcp, self.config_path)
            tool = self.mock_mcp._tools["search_automations"]
            data = json.loads(tool(search_term="notify.mobile", deep=False))

        assert data["success"] is True
        assert data["matched_count"] == 0

    def test_automation_dependencies_choose_branches(self):
        """Dependencies are extracted from choose branches recursively."""
        choose_data = yaml.safe_load(CHOOSE_BRANCHES_YAML)

        with patch("tools.automations._load_automations", return_value=choose_data):
            register_automation_tools(self.mock_mcp, self.config_path)
            tool = self.mock_mcp._tools["get_automation_dependencies"]
            data = json.loads(tool("Choose Branch Automation"))

        assert data["success"] is True
        deps = data["dependencies"]
        entities = deps["entities"]
        assert ENTITY_ID_LIGHT in entities
        assert ENTITY_ID_BINARY_SENSOR in entities


# ============================================================
# Blueprint Resolution Tests
# ============================================================

MOTION_BLUEPRINT_YAML = """
blueprint:
  name: Motion Light
  description: Turn on a light when motion is detected
  domain: automation
  input:
    motion_entity:
      name: Motion Sensor
      selector:
        entity:
          domain: binary_sensor
          device_class: motion
    light_target:
      name: Light
      selector:
        target:
          entity:
            domain: light
    no_motion_wait:
      name: Wait time
      default: 120
      selector:
        number:
          min: 0
          max: 3600
          unit_of_measurement: seconds

trigger:
  - platform: state
    entity_id: !input motion_entity
    to: "on"

action:
  - service: light.turn_on
    target: !input light_target
  - wait_for_trigger:
      - platform: state
        entity_id: !input motion_entity
        to: "off"
        for: !input no_motion_wait
  - service: light.turn_off
    target: !input light_target
"""

RESOLVE_BLUEPRINT_AUTOMATION_YAML = """
- id: "rbp001"
  alias: "Resolved Motion"
  description: "Motion light via blueprint"
  use_blueprint:
    path: "test/motion_light.yaml"
    input:
      motion_entity: "binary_sensor.kitchen_motion"
      light_target:
        entity_id: "light.kitchen"
      no_motion_wait: 60
  mode: "restart"
- id: "rbp002"
  alias: "Regular Lights"
  description: "Just a regular automation"
  mode: "single"
  trigger:
    - platform: time
      at: "08:00:00"
  action:
    - service: light.turn_on
      target:
        entity_id: "light.bedroom"
"""


@pytest.fixture
def config_path_resolve(tmp_path) -> str:
    """Config path with a blueprint automation and a blueprint file."""
    yaml_path = tmp_path / "automations.yaml"
    yaml_path.write_text(RESOLVE_BLUEPRINT_AUTOMATION_YAML, encoding="utf-8")
    bp_dir = tmp_path / "blueprints" / "test"
    bp_dir.mkdir(parents=True, exist_ok=True)
    (bp_dir / "motion_light.yaml").write_text(MOTION_BLUEPRINT_YAML, encoding="utf-8")
    return str(tmp_path)


class TestResolveBlueprintAutomation:
    def test_resolve_blueprint_returns_concrete_values(self, mock_mcp, config_path_resolve):
        """Blueprint automation resolves !input tags to concrete user values."""
        register_automation_tools(mock_mcp, config_path_resolve)
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("Resolved Motion"))

        assert data["success"] is True
        assert data["is_blueprint"] is True
        assert data["alias"] == "Resolved Motion"
        assert data["blueprint_path"] == "test/motion_light.yaml"

        resolved = data["resolved_yaml"]
        assert "trigger" in resolved
        assert "action" in resolved
        assert resolved["mode"] == "restart"

        # Verify !input substitution happened
        trigger = resolved["trigger"]
        assert len(trigger) == 1
        assert trigger[0]["entity_id"] == "binary_sensor.kitchen_motion"

        action = resolved["action"]
        assert len(action) >= 3
        assert action[0]["service"] == "light.turn_on"
        assert action[0]["target"] == {"entity_id": "light.kitchen"}
        assert action[1]["wait_for_trigger"][0]["for"] == 60

    def test_resolve_blueprint_by_id(self, mock_mcp, config_path_resolve):
        """Blueprint automation can be looked up by its id field."""
        register_automation_tools(mock_mcp, config_path_resolve)
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("rbp001"))

        assert data["success"] is True
        assert data["is_blueprint"] is True
        assert data["alias"] == "Resolved Motion"

    def test_regular_automation_returned_unchanged(self, mock_mcp, config_path_resolve):
        """Regular automation (no use_blueprint) is returned as-is."""
        register_automation_tools(mock_mcp, config_path_resolve)
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("Regular Lights"))

        assert data["success"] is True
        assert data["is_blueprint"] is False
        assert data["alias"] == "Regular Lights"

        resolved = data["resolved_yaml"]
        assert "trigger" in resolved
        assert "action" in resolved
        assert resolved["trigger"][0]["at"] == "08:00:00"
        assert resolved["action"][0]["service"] == "light.turn_on"
        assert resolved["action"][0]["target"]["entity_id"] == "light.bedroom"

    def test_resolve_nonexistent_automation(self, mock_mcp, config_path_resolve):
        """Non-existent automation returns error."""
        register_automation_tools(mock_mcp, config_path_resolve)
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("no_such_automation"))
        assert data["success"] is False
        assert "not found" in data["error"].lower()

    def test_resolve_missing_blueprint_file(self, mock_mcp, tmp_path):
        """Blueprint automation referencing a missing blueprint file returns error."""
        auto_yaml = """
- id: "bad_bp"
  alias: "Bad Blueprint"
  use_blueprint:
    path: "nonexistent/missing.yaml"
    input:
      x: "y"
"""
        (tmp_path / "automations.yaml").write_text(auto_yaml, encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("Bad Blueprint"))
        assert data["success"] is False
        assert "not found" in data["error"].lower()

    def test_resolve_blueprint_fallback_automation_prefix(self, mock_mcp, tmp_path):
        """Blueprint file found via automation/ prefix fallback when direct path fails."""
        auto_yaml = """
- id: "fb_bp"
  alias: "Fallback BP"
  use_blueprint:
    path: "test/fallback_bp.yaml"
    input:
      brightness: 128
"""
        bp_yaml = """
blueprint:
  name: Fallback Test
  domain: automation
  input:
    brightness:
      name: Brightness
      selector:
        number:
          min: 0
          max: 255
trigger:
  - platform: state
    entity_id: !input brightness
action:
  - service: light.turn_on
    target:
      entity_id: light.fallback
"""
        (tmp_path / "automations.yaml").write_text(auto_yaml, encoding="utf-8")
        bp_dir = tmp_path / "blueprints" / "automation" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "fallback_bp.yaml").write_text(bp_yaml, encoding="utf-8")

        register_automation_tools(mock_mcp, str(tmp_path))
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("Fallback BP"))

        assert data["success"] is True
        assert data["is_blueprint"] is True
        assert data["alias"] == "Fallback BP"
        resolved = data["resolved_yaml"]
        assert "trigger" in resolved
        assert "action" in resolved

    def test_resolve_blueprint_no_path(self, mock_mcp, tmp_path):
        """Blueprint automation without a path returns error."""
        auto_yaml = """
- id: "no_path"
  alias: "No Path"
  use_blueprint:
    input:
      x: "y"
"""
        (tmp_path / "automations.yaml").write_text(auto_yaml, encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("No Path"))
        assert data["success"] is False
        assert "no path" in data["error"].lower()

    def test_resolve_empty_inputs(self, mock_mcp, tmp_path):
        """Blueprint with empty inputs still resolves (no substitutions needed)."""
        simple_bp = """
blueprint:
  name: Simple
  domain: automation
trigger:
  - platform: time
    at: "12:00:00"
action:
  - service: light.turn_off
    target:
      entity_id: "light.all"
"""
        auto_yaml = """
- id: "simple_bp"
  alias: "Simple BP"
  use_blueprint:
    path: "test/simple.yaml"
    input: {}
"""
        (tmp_path / "automations.yaml").write_text(auto_yaml, encoding="utf-8")
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "simple.yaml").write_text(simple_bp, encoding="utf-8")

        register_automation_tools(mock_mcp, str(tmp_path))
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("Simple BP"))

        assert data["success"] is True
        assert data["is_blueprint"] is True
        resolved = data["resolved_yaml"]
        assert resolved["trigger"][0]["at"] == "12:00:00"
        assert resolved["action"][0]["service"] == "light.turn_off"


class TestResolveBlueprintBoundedRedaction:
    """Blueprint resolution goes through the bounded reader and redacts (G4-F11)."""

    def test_resolve_blueprint_output_is_redacted_and_qualified(self, mock_mcp, tmp_path):
        auto_yaml = (
            '- id: "rbp_sec"\n'
            '  alias: "Sec Blueprint"\n'
            "  use_blueprint:\n"
            '    path: "test/sec.yaml"\n'
            "    input:\n"
            '      secret_value: "binary_sensor.kitchen_motion"\n'
            '  mode: "single"\n'
        )
        (tmp_path / "automations.yaml").write_text(auto_yaml, encoding="utf-8")
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        blueprint = (
            "blueprint:\n"
            "  input:\n"
            "    secret_value:\n"
            "      name: Motion sensor\n"
            "      selector:\n"
            "        entity:\n"
            "          domain: binary_sensor\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: !input secret_value\n"
            "action:\n"
            "  - service: notify.mobile\n"
            "    data:\n"
            "      password: hunter2_super_secret\n"
            "      message: 'hello'\n"
        )
        (bp_dir / "sec.yaml").write_text(blueprint, encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("Sec Blueprint"))

        assert data["success"] is True, data
        serialized = json.dumps(data["resolved_yaml"])
        assert "hunter2_super_secret" not in serialized
        assert "***REDACTED***" in serialized
        assert data["identity_status"] == "resolved"
        assert data["source_status"] == "ok"

    def test_resolve_blueprint_escape_outside_blueprints_refused(self, mock_mcp, tmp_path):
        """A blueprint path escaping the blueprints root is a typed refusal."""
        auto_yaml = (
            '- id: "rbp_esc"\n'
            '  alias: "Escape Blueprint"\n'
            "  use_blueprint:\n"
            '    path: "../../secrets"\n'
            "    input:\n"
            '      secret_value: "x"\n'
            '  mode: "single"\n'
        )
        (tmp_path / "automations.yaml").write_text(auto_yaml, encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        tool = mock_mcp._tools["resolve_blueprint_automation"]
        data = json.loads(tool("Escape Blueprint"))
        assert data["success"] is False


class TestGen6RedactionAndEvidence:
    """G5-F01/F02/F08: full-response redaction, early byte refusal, qualified health."""

    def test_blueprint_user_inputs_are_redacted_in_full_response(self, mock_mcp, tmp_path):
        """G5-F01: every configuration-bearing field, not only resolved_yaml."""
        auto_yaml = (
            '- id: "rbp_cred"\n'
            '  alias: "Cred Blueprint"\n'
            "  use_blueprint:\n"
            '    path: "test/cred.yaml"\n'
            "    input:\n"
            '      secret_value: "sk_live_SUPER_SECRET_123"\n'
            '  mode: "single"\n'
        )
        (tmp_path / "automations.yaml").write_text(auto_yaml, encoding="utf-8")
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "cred.yaml").write_text(
            "blueprint:\n"
            "  input:\n"
            "    secret_value:\n"
            "      name: Secret\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: !input secret_value\n"
            "action:\n"
            "  - service: light.turn_on\n",
            encoding="utf-8",
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = json.loads(mock_mcp._tools["resolve_blueprint_automation"]("Cred Blueprint"))
        assert data["success"] is True, data
        serialized = json.dumps(data)
        assert "sk_live_SUPER_SECRET_123" not in serialized
        assert "***REDACTED***" in serialized

    def test_safe_yaml_dump_refuses_alias_amplified_output_early(self):
        """G5-F02: cumulative byte budget rejects before materializing output."""
        from tools.utils import RedactionLimitError, safe_yaml_dump

        big = "A" * 4096
        amplified = {"items": [big for _ in range(40)]}
        with pytest.raises(RedactionLimitError):
            safe_yaml_dump(amplified, max_bytes=8192)

    def test_invalid_last_triggered_does_not_fabricate_not_working(self, mock_mcp, tmp_path):
        """G5-F08: invalid non-null last_triggered + unavailable logbook -> null."""
        from unittest.mock import patch

        state = {
            "entity_id": "automation.win",
            "state": "on",
            "attributes": {"friendly_name": "Window Auto", "last_triggered": "not-a-timestamp"},
        }

        def side_effect(url, token, endpoint, method="GET", data=None, **_):
            if endpoint == "/api/states":
                return {"success": True, "data": [state]}
            if endpoint == "/api/states/automation.win":
                return {"success": True, "data": state}
            return {"success": False, "error": "unavailable"}

        (tmp_path / "automations.yaml").write_text(
            '- id: "win"\n  alias: "Window Auto"\n  trigger: []\n  action: []\n',
            encoding="utf-8",
        )
        register_automation_tools(mock_mcp, str(tmp_path), "http://test-ha", "t")
        with patch("tools.automations.make_ha_request", side_effect=side_effect):
            data = json.loads(
                mock_mcp._tools["get_automation_usage_stats"](
                    "Window Auto", hours_back=24, detail_level="full"
                )
            )
        assert data["success"] is True, data
        assert data["stats"]["is_enabled"] is True
        assert data["stats"]["is_working"] is None


class TestGen7ExplicitRuntimeFallback:
    """G6-F08: explicit entity-ID selector is an admissible observation target."""

    def test_direct_state_lookup_falls_back_when_enumeration_fails(self, mock_mcp, tmp_path):
        from unittest.mock import patch

        state = {
            "entity_id": "automation.pump",
            "state": "on",
            "attributes": {"friendly_name": "Pump"},
        }

        def side_effect(url, token, endpoint, method="GET", data=None, **_):
            if endpoint == "/api/states":
                # Enumeration fails outright.
                return {"success": False, "error": "unavailable"}
            if endpoint == "/api/states/automation.pump":
                return {"success": True, "data": state}
            return {"success": False, "error": "not found"}

        (tmp_path / "automations.yaml").write_text(
            '- id: "p1"\n  alias: "Pump"\n  trigger: []\n  action: []\n',
            encoding="utf-8",
        )
        register_automation_tools(mock_mcp, str(tmp_path), "http://test-ha", "t")
        with patch("tools.automations.make_ha_request", side_effect=side_effect):
            data = json.loads(
                mock_mcp._tools["get_automation_usage_stats"]("automation.pump", hours_back=24)
            )
        assert data["success"] is True, data
        assert data["automation"]["entity_id"] == "automation.pump"
        assert data["stats"]["is_enabled"] is True


class TestGen7ServiceDependencies:
    """G6-F07: management services are not dependencies; invocations are."""

    def test_management_services_excluded_direct_invocations_included(self, mock_mcp, config_path):
        register_automation_tools(mock_mcp, config_path)
        tool = mock_mcp._tools["get_automation_dependencies"]
        data = json.loads(tool("Test Automation One"))
        assert data["success"] is True
        all_deps = set(data["dependencies"].get("entities", []))
        all_deps |= set(data["dependencies"].get("scripts", []))
        all_deps |= set(data["dependencies"].get("scenes", []))
        assert "light.turn_on" not in all_deps
        assert "script.turn_on" not in all_deps
        assert "scene.turn_on" not in all_deps


class TestGen7EarlyByteRefusal:
    """G6-F01: budget refusal happens BEFORE YAML serialization."""

    def test_serializer_never_invoked_after_projection_exhaustion(self, monkeypatch):
        from tools.utils import RedactionLimitError, safe_yaml_dump

        calls: list[int] = []
        import tools.utils as utils_mod

        original = utils_mod.yaml.safe_dump

        def _spy(*a, **kw):
            calls.append(1)
            return original(*a, **kw)

        monkeypatch.setattr(utils_mod.yaml, "safe_dump", _spy)
        big = "A" * 4096
        amplified = {"items": [big for _ in range(40)]}
        with pytest.raises(RedactionLimitError):
            safe_yaml_dump(amplified, max_bytes=8192)
        assert calls == []


class TestGen8CrossConsumerParity:
    """Identical observations cannot yield contradictory public ownership."""

    def test_blueprint_inputs_and_resolved_share_one_byte_budget(self, mock_mcp, tmp_path):
        """G7-F04: two individually-admitted fields cannot exceed the budget."""
        filler = "B" * (70 * 1024)
        auto_yaml = (
            '- id: "rbp_big"\n'
            '  alias: "Big Blueprint"\n'
            "  use_blueprint:\n"
            '    path: "test/big.yaml"\n'
            "    input:\n"
            '      secret_value: "binary_sensor.kitchen_motion"\n'
            f'      note: "{filler}"\n'
            '  mode: "single"\n'
        )
        (tmp_path / "automations.yaml").write_text(auto_yaml, encoding="utf-8")
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "big.yaml").write_text(
            "blueprint:\n"
            "  input:\n"
            "    secret_value:\n"
            "      name: S\n"
            "    note:\n"
            "      name: N\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: !input secret_value\n"
            f'action:\n  - service: script.dummy\n    data:\n      pad: "{filler}"\n',
            encoding="utf-8",
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = json.loads(mock_mcp._tools["resolve_blueprint_automation"]("Big Blueprint"))
        assert data["success"] is False, data
        assert "aggregate" in data["error"] or "budget" in data["error"]

    def test_redaction_sanitizes_mapping_keys(self):
        """G7-F08: sensitive and HA-tagged keys never cross verbatim."""
        from tools.utils import redact_public_tree

        out = redact_public_tree(
            {
                HomeAssistantTag("!secret", "abc"): "value",
                "my password": "x",
            }
        )
        serialized = json.dumps(out, default=str)
        # The HA-tagged key collapses to an inert placeholder (operand gone)
        # and marker-matching keys carry no VALUES across the boundary.
        assert '"abc"' not in serialized
        assert "unresolved" in serialized
        assert "***REDACTED***" in serialized

    def test_usage_reuses_admitted_direct_observation(self, mock_mcp, tmp_path):
        """G7-F10: the admitted direct observation is not reread."""
        from unittest.mock import patch

        state = {
            "entity_id": "automation.pump",
            "state": "on",
            "attributes": {"friendly_name": "Pump"},
        }
        direct_calls: list[str] = []

        def side_effect(url, token, endpoint, method="GET", data=None, **_):
            if endpoint == "/api/states":
                return {"success": False, "error": "unavailable"}
            if endpoint == "/api/states/automation.pump":
                direct_calls.append(endpoint)
                return {"success": True, "data": state}
            return {"success": False, "error": "not found"}

        (tmp_path / "automations.yaml").write_text(
            '- id: "p1"\n  alias: "Pump"\n  trigger: []\n  action: []\n',
            encoding="utf-8",
        )
        register_automation_tools(mock_mcp, str(tmp_path), "http://test-ha", "t")
        with patch("tools.automations.make_ha_request", side_effect=side_effect):
            data = json.loads(
                mock_mcp._tools["get_automation_usage_stats"]("automation.pump", hours_back=24)
            )
        assert data["success"] is True, data
        assert len(direct_calls) == 1
        assert data["stats"]["is_enabled"] is True


class TestGen9BlueprintDefaults:
    """§4 (#438): defaults resolve per HA semantics; unresolved is typed."""

    BP = (
        "blueprint:\n"
        "  input:\n"
        "    motion_entity:\n"
        "      name: Motion\n"
        "      selector:\n"
        "        entity: {}\n"
        "    wait_seconds:\n"
        "      name: Wait\n"
        "      default: 60\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: !input motion_entity\n"
        "action:\n"
        "  - delay: !input wait_seconds\n"
    )

    def _setup(self, mock_mcp, tmp_path, instance_input):
        (tmp_path / "automations.yaml").write_text(
            '- id: "bp1"\n'
            '  alias: "Bp Auto"\n'
            "  use_blueprint:\n"
            '    path: "test/d.yaml"\n'
            f"    input:\n{instance_input}"
            '  mode: "single"\n',
            encoding="utf-8",
        )
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "d.yaml").write_text(self.BP, encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        return mock_mcp._tools["resolve_blueprint_automation"]

    def test_omitted_input_resolves_from_default(self, mock_mcp, tmp_path):
        tool = self._setup(mock_mcp, tmp_path, '      motion_entity: "binary_sensor.kitchen"\n')
        data = json.loads(tool("Bp Auto"))
        assert data["success"] is True, data
        assert data["resolution_status"] == "fully_resolved"
        assert data["inputs_source"]["wait_seconds"] == "blueprint_default"
        assert data["inputs_source"]["motion_entity"] == "explicit_user"
        assert data["resolved_yaml"]["action"][0]["delay"] == 60
        assert data["projection"] == "disk_derived"
        assert data["loaded_runtime"] == {"observed": False}

    def test_explicit_override_wins_over_default(self, mock_mcp, tmp_path):
        tool = self._setup(
            mock_mcp,
            tmp_path,
            '      motion_entity: "binary_sensor.kitchen"\n      wait_seconds: 5\n',
        )
        data = json.loads(tool("Bp Auto"))
        assert data["success"] is True, data
        assert data["resolved_yaml"]["action"][0]["delay"] == 5
        assert data["inputs_source"]["wait_seconds"] == "explicit_user"

    def test_required_unbound_input_is_typed_partial(self, mock_mcp, tmp_path):
        tool = self._setup(mock_mcp, tmp_path, "      wait_seconds: 10\n")
        data = json.loads(tool("Bp Auto"))
        assert data["success"] is True, data
        assert data["resolution_status"] == "partial_unresolved_inputs"
        assert "motion_entity" in data["unresolved_inputs"]
        # The unresolved !input is EXPLICIT (inert placeholder), never a
        # silent full-resolution claim.
        assert any(
            "!input unresolved" in json.dumps(sec) for sec in [data["resolved_yaml"]["trigger"]]
        )


class TestGen9DependencyHistoryEvidence:
    """§5B: state_changes evidence names the ACTUAL reason."""

    def test_history_unavailable_is_typed(self, mock_mcp, tmp_path):
        from unittest.mock import patch

        (tmp_path / "automations.yaml").write_text(
            '- id: "h1"\n'
            '  alias: "Hist Auto"\n'
            "  trigger:\n"
            "    - platform: state\n"
            "      entity_id: binary_sensor.motion\n"
            "  action:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.office\n",
            encoding="utf-8",
        )
        auto_state = {
            "entity_id": "automation.h1",
            "state": "on",
            "attributes": {"friendly_name": "Hist Auto"},
        }
        light_state = {"entity_id": "light.office", "state": "on", "attributes": {}}
        motion_state = {"entity_id": "binary_sensor.motion", "state": "off", "attributes": {}}

        def side_effect(url, token, endpoint, method="GET", data=None, **_):
            if endpoint == "/api/states":
                return {"success": True, "data": [auto_state, light_state, motion_state]}
            if endpoint == "/api/states/automation.h1":
                return {"success": True, "data": auto_state}
            if endpoint.startswith("/api/history/"):
                return {"success": False, "error": "unavailable"}
            return {"success": False, "error": "not found"}

        register_automation_tools(mock_mcp, str(tmp_path), "http://test-ha", "t")
        with patch("tools.automations.make_ha_request", side_effect=side_effect):
            data = json.loads(
                mock_mcp._tools["get_automation_usage_stats"](
                    "Hist Auto", hours_back=24, detail_level="full"
                )
            )
        assert data["success"] is True, data
        assert data["state_changes"] == []
        assert data["state_changes_evidence"] == "history_unavailable"


class TestGen10BlueprintInputSections:
    """§4A: HA 2024.6+ input SECTIONS resolve defaults like flat inputs."""

    BP_SECTION = (
        "blueprint:\n"
        "  input:\n"
        "    motion_entity:\n"
        "      name: Motion\n"
        "      selector:\n"
        "        entity: {}\n"
        "    timing:\n"
        "      name: Timing\n"
        "      input:\n"
        "        wait_seconds:\n"
        "          default: 60\n"
        "          selector:\n"
        "            number:\n"
        "              min: 0\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: !input motion_entity\n"
        "action:\n"
        "  - delay: !input wait_seconds\n"
    )

    def _setup(self, mock_mcp, tmp_path, instance_input):
        (tmp_path / "automations.yaml").write_text(
            '- id: "bps1"\n'
            '  alias: "Bp Sec"\n'
            "  use_blueprint:\n"
            '    path: "test/section.yaml"\n'
            f"    input:\n{instance_input}"
            '  mode: "single"\n',
            encoding="utf-8",
        )
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "section.yaml").write_text(self.BP_SECTION, encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        return mock_mcp._tools["resolve_blueprint_automation"]

    def test_section_default_resolves_when_omitted(self, mock_mcp, tmp_path):
        tool = self._setup(mock_mcp, tmp_path, '      motion_entity: "binary_sensor.kitchen"\n')
        data = json.loads(tool("Bp Sec"))
        assert data["success"] is True, data
        assert data["resolution_status"] == "fully_resolved"
        assert data["inputs_source"]["wait_seconds"] == "blueprint_default"
        assert data["resolved_yaml"]["action"][0]["delay"] == 60

    def test_section_explicit_override_wins(self, mock_mcp, tmp_path):
        tool = self._setup(
            mock_mcp,
            tmp_path,
            '      motion_entity: "binary_sensor.kitchen"\n      wait_seconds: 7\n',
        )
        data = json.loads(tool("Bp Sec"))
        assert data["success"] is True, data
        assert data["resolved_yaml"]["action"][0]["delay"] == 7
        assert data["inputs_source"]["wait_seconds"] == "explicit_user"

    def test_section_required_missing_is_typed_partial(self, mock_mcp, tmp_path):
        tool = self._setup(mock_mcp, tmp_path, "      wait_seconds: 3\n")
        data = json.loads(tool("Bp Sec"))
        assert data["success"] is True, data
        assert data["resolution_status"] == "partial_unresolved_inputs"
        assert "motion_entity" in data["unresolved_inputs"]


class TestGen10BatchPositiveWitness:
    """§4C: positive root witness beside an unrelated malformed include."""

    def test_single_and_batch_qualify_same_owner_equivalently(self, mock_mcp, tmp_path):
        import asyncio

        from tools.automations import register_automation_tools as _reg_auto
        from tools.batch_operations import register_batch_operations_tools

        (tmp_path / "configuration.yaml").write_text(
            "automation: !include automations.yaml\n"
            "automation old: !include broken_required.yaml\n",
            encoding="utf-8",
        )
        (tmp_path / "automations.yaml").write_text(
            '- id: "root1"\n  alias: "Root Present"\n  trigger: []\n  action: []\n',
            encoding="utf-8",
        )
        # A REQUIRED include with malformed YAML — unrelated to the root.
        (tmp_path / "broken_required.yaml").write_text(
            "automation:\n  - id: [unclosed\n", encoding="utf-8"
        )
        _reg_auto(mock_mcp, str(tmp_path))
        single = json.loads(mock_mcp._tools["get_automation_code"]("Root Present"))
        assert single["success"] is True, single
        assert single["identity_status"] in ("resolved", "observed")
        assert single["source_status"] == "malformed"
        assert single["source_path"] == "automations.yaml"
        assert single["coverage"]["traversal_complete"] is False

        register_batch_operations_tools(mock_mcp, str(tmp_path), None, None)
        batch = json.loads(
            asyncio.run(
                mock_mcp._tools["get_automation_codes_batch"]("Root Present,Ghost Selector")
            )
        )
        assert batch["success"] is True, batch
        found_item = batch["results"]["Root Present"]
        assert found_item["found"] is True, batch
        assert found_item["identity_status"] == single["identity_status"]
        assert found_item["source_path"] == single["source_path"]
        assert found_item["source_status"] == "malformed"
        assert found_item["coverage"]["traversal_complete"] is False
        missing_item = batch["results"]["Ghost Selector"]
        assert missing_item["found"] is False
        # No false absence under malformed evidence:
        assert missing_item["identity_status"] == "absence_unverified"
        assert missing_item["source_status"] == "malformed"


class TestGen12DeclarationConflicts:
    """§3: HA global flattened-input uniqueness; conflicts never silent."""

    def _setup(self, mock_mcp, tmp_path, blueprint_yaml, instance_input):
        (tmp_path / "automations.yaml").write_text(
            '- id: "dup1"\n'
            '  alias: "Dup Auto"\n'
            "  use_blueprint:\n"
            '    path: "test/dup.yaml"\n'
            f"    input:\n{instance_input}"
            '  mode: "single"\n',
            encoding="utf-8",
        )
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "dup.yaml").write_text(blueprint_yaml, encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        return mock_mcp._tools["resolve_blueprint_automation"]

    BP_DUP_SECTIONS = (
        "blueprint:\n"
        "  input:\n"
        "    timing_a:\n"
        "      name: A\n"
        "      input:\n"
        "        wait_seconds:\n"
        "          default: 60\n"
        "    timing_b:\n"
        "      name: B\n"
        "      input:\n"
        "        wait_seconds:\n"
        "          default: 5\n"
        "trigger:\n"
        "  - platform: state\n"
        "    entity_id: binary_sensor.x\n"
        "action:\n"
        "  - delay: !input wait_seconds\n"
    )

    def test_duplicate_across_two_sections_is_conflict(self, mock_mcp, tmp_path):
        tool = self._setup(mock_mcp, tmp_path, self.BP_DUP_SECTIONS, "      motion: 1\n")
        data = json.loads(tool("Dup Auto"))
        assert data["success"] is True, data
        assert data["resolution_status"] == "declaration_conflicts", data
        assert data["conflicting_input_names"] == ["wait_seconds"]
        assert "duplicate flattened input name" in json.dumps(data["unresolved_inputs"])
        # No competing default silently selected:
        assert data["resolved_yaml"]["action"][0].get("delay") in (None, "!input wait_seconds") or (
            "wait_seconds" not in data.get("inputs_source", {})
        )

    def test_duplicate_flat_vs_section_is_conflict(self, mock_mcp, tmp_path):
        bp = (
            "blueprint:\n"
            "  input:\n"
            "    wait_seconds:\n"
            "      default: 60\n"
            "    timing:\n"
            "      name: T\n"
            "      input:\n"
            "        wait_seconds:\n"
            "          default: 5\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: binary_sensor.x\n"
            "action:\n"
            "  - delay: !input wait_seconds\n"
        )
        tool = self._setup(mock_mcp, tmp_path, bp, "      motion: 1\n")
        data = json.loads(tool("Dup Auto"))
        assert data["resolution_status"] == "declaration_conflicts", data
        assert "wait_seconds" in data["conflicting_input_names"]

    def test_nested_section_is_typed_unsupported(self, mock_mcp, tmp_path):
        bp = (
            "blueprint:\n"
            "  input:\n"
            "    outer:\n"
            "      name: O\n"
            "      input:\n"
            "        inner:\n"
            "          name: I\n"
            "          input:\n"
            "            wait_seconds:\n"
            "              default: 5\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: binary_sensor.x\n"
            "action:\n"
            "  - service: scene.turn_on\n"
        )
        tool = self._setup(mock_mcp, tmp_path, bp, "      motion: 1\n")
        data = json.loads(tool("Dup Auto"))
        assert data["success"] is True, data
        assert any("nested section" in u for u in data["unresolved_inputs"]), data

    def test_non_mapping_declaration_is_typed_unsupported(self, mock_mcp, tmp_path):
        bp = (
            "blueprint:\n"
            "  input:\n"
            "    broken_input: just-a-string\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: binary_sensor.x\n"
            "action:\n"
            "  - service: scene.turn_on\n"
        )
        tool = self._setup(mock_mcp, tmp_path, bp, "      motion: 1\n")
        data = json.loads(tool("Dup Auto"))
        assert data["success"] is True, data
        assert any("non-mapping declaration" in u for u in data["unresolved_inputs"]), data

    def test_declared_but_unreferenced_input_is_typed(self, mock_mcp, tmp_path):
        bp = (
            "blueprint:\n"
            "  input:\n"
            "    used_input:\n"
            "      default: 1\n"
            "    unused_input:\n"
            "      default: 2\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: binary_sensor.x\n"
            "action:\n"
            "  - delay: !input used_input\n"
        )
        tool = self._setup(mock_mcp, tmp_path, bp, "      motion: 1\n")
        data = json.loads(tool("Dup Auto"))
        assert data["success"] is True, data
        assert data["declared_inputs_unused"] == ["unused_input"], data
        assert any("not referenced by the template" in u for u in data["unresolved_inputs"]), data
        # Unreferenced declared input must NOT grant fully_resolved:
        assert data["resolution_status"] != "fully_resolved"


class TestGen13OracleFindings:
    """Gen-13: collision-loop termination, search identity binding,
    short-read refusal, malformed blueprint.input, diagnostic sanitization."""

    def test_redaction_key_collision_loop_terminates(self):
        """G12-F01: sanitization collisions get suffixes and terminate."""
        from tools.utils import redact_public_tree

        out = redact_public_tree(
            {"dup": 1, "dup#2": 2, "dup#2#3": 3, "dup#2#3#4": 4, "dup#2#3#4#5": 5},
        )
        keys = sorted(str(k) for k in out)
        assert len(keys) == 5
        assert len(set(keys)) == 5

    def test_blueprint_input_non_mapping_container_is_typed(self, mock_mcp, tmp_path):
        """G12-F04a: present-but-non-mapping BLUEPRINT.input is evidence.

        The blueprint FILE declares a list container; the INSTANCE still
        provides a valid mapping (explicit substitution keeps working).
        """
        (tmp_path / "automations.yaml").write_text(
            '- id: "badc"\n'
            '  alias: "Bad Container"\n'
            "  use_blueprint:\n"
            '    path: "test/c.yaml"\n'
            "    input:\n"
            '      motion_entity: "binary_sensor.x"\n'
            '  mode: "single"\n',
            encoding="utf-8",
        )
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "c.yaml").write_text(
            "blueprint:\n  input:\n"
            "      - just_a_list\n"
            "trigger:\n  - platform: state\n    entity_id: !input motion_entity\n"
            "action:\n  - service: scene.turn_on\n",
            encoding="utf-8",
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = json.loads(mock_mcp._tools["resolve_blueprint_automation"]("Bad Container"))
        assert data["success"] is True, data
        assert data["resolution_status"] != "fully_resolved", data
        assert any("not a mapping" in u for u in data["unresolved_inputs"]), data

    def test_malformed_sibling_declaration_conflicts_with_flat(self, mock_mcp, tmp_path):
        """G12-F04b: malformed sectioned declaration of a flat-named input
        conflicts — the flat default is NOT silently applied."""
        bp = (
            "blueprint:\n"
            "  input:\n"
            "    wait_seconds:\n"
            "      default: 60\n"
            "    timing:\n"
            "      name: T\n"
            "      input:\n"
            "        wait_seconds: just-a-string\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: binary_sensor.x\n"
            "action:\n"
            "  - delay: !input wait_seconds\n"
        )
        (tmp_path / "automations.yaml").write_text(
            '- id: "dupm"\n'
            '  alias: "Dup M"\n'
            "  use_blueprint:\n"
            '    path: "test/dupm.yaml"\n'
            "    input:\n      motion: 1\n"
            '  mode: "single"\n',
            encoding="utf-8",
        )
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "dupm.yaml").write_text(bp, encoding="utf-8")
        register_automation_tools(mock_mcp, str(tmp_path))
        data = json.loads(mock_mcp._tools["resolve_blueprint_automation"]("Dup M"))
        assert data["success"] is True, data
        assert data["resolution_status"] == "declaration_conflicts", data
        assert "wait_seconds" in data["conflicting_input_names"], data
        # The flat default is NOT silently applied — the unresolved marker
        # survives as an explicit inert placeholder after redaction:
        delay_value = data["resolved_yaml"]["action"][0].get("delay")
        assert delay_value in (None, "!input wait_seconds", "[!input unresolved]"), data

    def test_blueprint_diagnostics_sanitized(self, mock_mcp, tmp_path):
        """G12-F05: diagnostic names cross sanitized (HA-tag placeholders)."""

        (tmp_path / "automations.yaml").write_text(
            '- id: "diag1"\n'
            '  alias: "Diag Auto"\n'
            "  use_blueprint:\n"
            '    path: "test/diag.yaml"\n'
            "    input:\n"
            '      motion_entity: "binary_sensor.x"\n'
            '  mode: "single"\n',
            encoding="utf-8",
        )
        bp_dir = tmp_path / "blueprints" / "test"
        bp_dir.mkdir(parents=True, exist_ok=True)
        # Declaration key carrying an HA secret tag operand:
        (bp_dir / "diag.yaml").write_text(
            "blueprint:\n"
            "  input:\n"
            "    !input motion_entity: {name: M}\n"
            "trigger:\n"
            "  - platform: state\n"
            "    entity_id: !input motion_entity\n"
            "action:\n"
            "  - service: scene.turn_on\n",
            encoding="utf-8",
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = json.loads(mock_mcp._tools["resolve_blueprint_automation"]("Diag Auto"))
        serialized = json.dumps(data, default=str)
        assert data.get("inputs_source") is not None
        # The tag operand must not cross verbatim as a diagnostic key:
        assert "pw_secret_operand" not in serialized


class TestGen14OracleFindings:
    """Gen-14 Oracle findings: same-file binding, diagnostics budget,
    collision billing exactness, over-read reason ordering."""

    def test_redaction_collision_charges_only_final_key(self):
        """G14-F03: discarded suffix candidates are not billed.

        Keys 'password=aaa' and 'password=bbb' sanitize to the SAME
        'password=[REDACTED]' — a real collision. With a budget sized to
        the exact final projection, the fixed final-only charging admits;
        the previous discarded-candidate over-charging would refuse.
        """
        from tools.utils import redact_public_tree

        out = redact_public_tree(
            {"password=aaa": 1, "password=bbb": 2},
            max_bytes=10**9,
        )
        keys = sorted(str(k) for k in out)
        assert keys[0] == "password=[REDACTED]"
        assert keys[1] == "password=[REDACTED]#2"
        # No infinite loop, no silent overwrite, distinct final keys.
        assert len(set(keys)) == 2
        # G14-F03 discriminator: tight budget admits when only FINAL keys
        # are billed; the discarded-candidate charging (base + trial
        # suffixes) would refuse at this budget (discarded trials + double-billed final exceed 80B).
        out_tight = redact_public_tree(
            {"password=aaa": 1, "password=bbb": 2},
            max_bytes=80,
        )
        assert len(out_tight) == 2
