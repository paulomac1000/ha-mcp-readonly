"""
Failing regressions for issue #106 automation-owner resolution defects.

Each test reproduces one confirmed defect class on the pre-fix base and pins
the target contract:

R1  Package-only automation missed by root-only lookup (code lookup).
R2  Registry entity_id diverges from slugged YAML id/alias (usage identity).
R3  Duplicate alias silently resolved to the first match (conflict reporting).
R4  Malformed automations.yaml reported as absence (typed source outcome).
R5  Single and batch lookups disagree for the same owner (batch consistency).
R6  Unavailable history fabricates run_count=0 / is_working=False (evidence).
R7  Unreadable automations.yaml reported as absence (typed unreadable outcome).

Synthetic fixtures only: generic entity ids and area names, no production
identities, no network access.
"""

import asyncio
import json
import os
from unittest.mock import patch

import pytest

from tools.automations import register_automation_tools
from tools.batch_operations import register_batch_operations_tools

# Root automations.yaml intentionally does NOT contain the package-defined
# automation used by the package regression tests.
ROOT_AUTOMATIONS_YAML = """\
- id: "7001"
  alias: "Evening Lights"
  description: "First duplicate alias holder"
  mode: "single"
  trigger:
    - platform: state
      entity_id: "binary_sensor.living_room_motion"
      to: "on"
  action:
    - service: "light.turn_on"
      target:
        entity_id: "light.living_room"

- id: "7002"
  alias: "Evening Lights"
  description: "Second duplicate alias holder"
  mode: "single"
  trigger:
    - platform: state
      entity_id: "binary_sensor.office_motion"
      to: "on"
  action:
    - service: "light.turn_on"
      target:
        entity_id: "light.office"
"""

PACKAGE_CONFIGURATION_YAML = """\
homeassistant:
  packages:
    pump_safety:
      automation:
        - id: "pump_failsafe_watchdog"
          alias: "Pump Failsafe Watchdog"
          description: "Package-defined failsafe watchdog"
          mode: "single"
          trigger:
            - platform: state
              entity_id: "binary_sensor.pump_area_leak"
              to: "on"
          action:
            - service: "switch.turn_off"
              target:
                entity_id: "switch.pump_area_valve"
"""

MALFORMED_AUTOMATIONS_YAML = """\
- id: "9001"
  alias: "Broken Automation"
  trigger:
    - platform: state
      entity_id: "binary_sensor.broken"
   to: "on"
"""

REGISTRY_ENTRY_NUMERIC_ID = {
    "entity_id": "automation.pump_area_watchdog",
    "unique_id": "9001",
    "platform": "automation",
    "name": "Kitchen Pump Watchdog",
    "original_name": "Kitchen Pump Watchdog",
    "disabled_by": None,
    "hidden_by": None,
    "area_id": "pump_area",
}

REGISTRY_ENTRY_FOR_HISTORY = {
    "entity_id": "automation.garage_door_alert",
    "unique_id": "8001",
    "platform": "automation",
    "name": "Garage Door Alert",
    "original_name": "Garage Door Alert",
    "disabled_by": None,
    "hidden_by": None,
    "area_id": "garage",
}

NUMERIC_ID_AUTOMATION_YAML = """\
- id: "9001"
  alias: "Kitchen Pump Watchdog"
  description: "Numeric YAML id diverging from registry entity_id"
  mode: "single"
  trigger:
    - platform: state
      entity_id: "binary_sensor.pump_area_leak"
      to: "on"
  action:
    - service: "switch.turn_off"
      target:
        entity_id: "switch.pump_area_valve"
"""

HISTORY_AUTOMATION_YAML = """\
- id: "8001"
  alias: "Garage Door Alert"
  description: "Automation used for history availability semantics"
  mode: "single"
  trigger:
    - platform: state
      entity_id: "binary_sensor.garage_door"
      to: "on"
  action:
    - service: "notify.persistent_notification"
      data:
        message: "Garage door opened"
"""

GARAGE_AUTOMATION_STATE = {
    "entity_id": "automation.garage_door_alert",
    "state": "on",
    "attributes": {
        "last_triggered": "2025-01-01T12:00:00+00:00",
        "friendly_name": "Garage Door Alert",
    },
}

GARAGE_HISTORY_ONE_RUN = [
    [
        {
            "entity_id": "automation.garage_door_alert",
            "state": "off",
            "last_changed": "2025-01-01T10:00:00+00:00",
        },
        {
            "entity_id": "automation.garage_door_alert",
            "state": "on",
            "last_changed": "2025-01-01T11:00:00+00:00",
        },
        {
            "entity_id": "automation.garage_door_alert",
            "state": "off",
            "last_changed": "2025-01-01T12:00:00+00:00",
        },
    ]
]


def _write_registry(config_dir, entry: dict) -> None:
    """Write a minimal synthetic entity registry containing one entry."""
    storage_dir = config_dir / ".storage"
    storage_dir.mkdir(parents=True, exist_ok=True)
    (storage_dir / "core.entity_registry").write_text(
        json.dumps({"data": {"entities": [entry]}}), encoding="utf-8"
    )


@pytest.fixture
def package_config(tmp_path):
    """Config with a package-defined automation absent from the root file."""
    (tmp_path / "automations.yaml").write_text("- []\n", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(PACKAGE_CONFIGURATION_YAML, encoding="utf-8")
    return str(tmp_path)


@pytest.fixture
def duplicate_config(tmp_path):
    """Config with two root automations sharing one alias."""
    (tmp_path / "automations.yaml").write_text(ROOT_AUTOMATIONS_YAML, encoding="utf-8")
    return str(tmp_path)


@pytest.fixture
def malformed_config(tmp_path):
    """Config with a syntactically invalid automations.yaml."""
    (tmp_path / "automations.yaml").write_text(MALFORMED_AUTOMATIONS_YAML, encoding="utf-8")
    return str(tmp_path)


@pytest.fixture
def numeric_id_config(tmp_path):
    """Config where the YAML id differs from the registry entity_id."""
    (tmp_path / "automations.yaml").write_text(NUMERIC_ID_AUTOMATION_YAML, encoding="utf-8")
    _write_registry(tmp_path, REGISTRY_ENTRY_NUMERIC_ID)
    return str(tmp_path)


@pytest.fixture
def history_config(tmp_path):
    """Config whose registry entity is resolvable but history may fail."""
    (tmp_path / "automations.yaml").write_text(HISTORY_AUTOMATION_YAML, encoding="utf-8")
    _write_registry(tmp_path, REGISTRY_ENTRY_FOR_HISTORY)
    return str(tmp_path)


class TestPackageOwnerResolution:
    """R1/R5: package-defined automations must resolve like root ones."""

    def test_package_only_automation_resolved_by_code_lookup(self, mock_mcp, package_config):
        """A package-only automation is returned by get_automation_code."""
        register_automation_tools(mock_mcp, package_config)
        tool = mock_mcp._tools["get_automation_code"]
        data = json.loads(tool("Pump Failsafe Watchdog"))

        assert data["success"] is True, data
        assert data["automation_id"] == "pump_failsafe_watchdog"
        assert data.get("source_type") == "package"

    def test_single_and_batch_agree_on_package_owner(self, mock_mcp, package_config):
        """Batch code lookup resolves the same package owner as single lookup."""
        register_batch_operations_tools(mock_mcp, package_config, None, None)
        tool = mock_mcp._tools["get_automation_codes_batch"]
        data = json.loads(asyncio.run(tool("Pump Failsafe Watchdog")))

        assert data["success"] is True, data
        result = data["results"]["Pump Failsafe Watchdog"]
        assert result["found"] is True
        assert result["automation_id"] == "pump_failsafe_watchdog"


class TestRegistryIdentityJoin:
    """R2: registry entity_id is authoritative over slugged YAML identity."""

    def test_numeric_yaml_id_resolves_registry_entity_not_slug(
        self, mock_mcp, numeric_id_config, ha_url, ha_token
    ):
        """Usage stats must join the registry unique_id instead of slugging."""
        pump_state = {
            "entity_id": "automation.pump_area_watchdog",
            "state": "on",
            "attributes": {
                "last_triggered": "2025-01-01T12:00:00+00:00",
                "friendly_name": "Kitchen Pump Watchdog",
            },
        }
        history_series = [
            [
                {
                    "entity_id": "automation.pump_area_watchdog",
                    "state": "off",
                    "last_changed": "2025-01-01T10:00:00+00:00",
                },
                {
                    "entity_id": "automation.pump_area_watchdog",
                    "state": "on",
                    "last_changed": "2025-01-01T11:00:00+00:00",
                },
            ]
        ]

        def side_effect(ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs):
            if endpoint == "/api/states":
                return {"success": True, "data": [pump_state]}
            if endpoint == "/api/states/automation.pump_area_watchdog":
                return {"success": True, "data": pump_state}
            if endpoint.startswith("/api/history/period/"):
                return {"success": True, "data": history_series}
            return {"success": False, "error": f"Unexpected endpoint {endpoint}"}

        register_automation_tools(mock_mcp, numeric_id_config, ha_url, ha_token)
        with patch("tools.automations.make_ha_request", side_effect=side_effect):
            tool = mock_mcp._tools["get_automation_usage_stats"]
            data = json.loads(tool("Kitchen Pump Watchdog", hours_back=24))

        assert data["success"] is True, data
        assert data["automation"]["entity_id"] == "automation.pump_area_watchdog"
        assert data["stats"]["run_count"] == 1


class TestAmbiguousIdentity:
    """R3: duplicate aliases must be reported, never first-match resolved."""

    def test_duplicate_alias_reports_conflict_not_first_match(self, mock_mcp, duplicate_config):
        """Two qualifying records yield an explicit identity conflict."""
        register_automation_tools(mock_mcp, duplicate_config)
        tool = mock_mcp._tools["get_automation_code"]
        data = json.loads(tool("Evening Lights"))

        serialized = json.dumps(data).lower()
        assert "7001" in serialized and "7002" in serialized, data
        assert "conflict" in serialized or "ambiguous" in serialized, data


class TestTypedSourceOutcomes:
    """R4/R7: malformed and unreadable sources are not silent absence."""

    def test_malformed_automations_yaml_is_not_reported_as_absence(
        self, mock_mcp, malformed_config
    ):
        """Malformed YAML yields a typed source outcome, not 'not found'."""
        register_automation_tools(mock_mcp, malformed_config)

        list_data = json.loads(mock_mcp._tools["list_automations"]())
        assert list_data["success"] is False, list_data
        assert "malformed" in json.dumps(list_data).lower(), list_data

        code_data = json.loads(mock_mcp._tools["get_automation_code"]("Broken Automation"))
        assert code_data["success"] is False, code_data
        assert "not found" not in code_data.get("error", "").lower(), code_data

    @pytest.mark.skipif(
        os.name != "posix" or hasattr(os, "geteuid") and os.geteuid() == 0,
        reason="requires posix permissions and a non-root user",
    )
    def test_unreadable_automations_yaml_typed_outcome(self, mock_mcp, tmp_path):
        """An unreadable automations.yaml yields a typed unreadable outcome."""
        automations = tmp_path / "automations.yaml"
        automations.write_text("- id: '1'\n  alias: 'Any'\n", encoding="utf-8")
        automations.chmod(0o000)

        try:
            register_automation_tools(mock_mcp, str(tmp_path))
            data = json.loads(mock_mcp._tools["get_automation_code"]("Any"))
        finally:
            automations.chmod(0o644)

        serialized = json.dumps(data).lower()
        assert data["success"] is False, data
        assert "unreadable" in serialized or "inaccessible" in serialized, data
        assert "not found" not in data.get("error", "").lower(), data


class TestHistoryEvidenceIntegrity:
    """R6: an unavailable history dependency must not fabricate zero usage."""

    def test_history_unavailable_does_not_fabricate_zero_usage(
        self, mock_mcp, history_config, ha_url, ha_token
    ):
        """History failure surfaces as typed unavailable evidence, not run_count=0."""

        def side_effect(ha_url_, ha_token_, endpoint, method="GET", data=None, **kwargs):
            if endpoint == "/api/states":
                return {"success": True, "data": [GARAGE_AUTOMATION_STATE]}
            if endpoint == "/api/states/automation.garage_door_alert":
                return {"success": True, "data": GARAGE_AUTOMATION_STATE}
            if endpoint.startswith("/api/history/period/"):
                return {"success": False, "error": "recorder unavailable"}
            return {"success": False, "error": f"Unexpected endpoint {endpoint}"}

        register_automation_tools(mock_mcp, history_config, ha_url, ha_token)
        with patch("tools.automations.make_ha_request", side_effect=side_effect):
            tool = mock_mcp._tools["get_automation_usage_stats"]
            data = json.loads(tool("Garage Door Alert", hours_back=24))

        assert data["success"] is True, data
        stats = data["stats"]
        assert stats.get("history_status") == "unavailable", stats
        assert stats.get("run_count") is None, stats
        assert stats.get("is_working") is None, stats


class TestIncludeAndProvenance:
    """Cases 3/5/7/10/11: include chains, registry-only owners, exact selectors."""

    def test_nested_include_automation_resolved(self, mock_mcp, tmp_path):
        """An automation reached through automation: !include resolves with provenance."""
        (tmp_path / "automations.yaml").write_text("- []\n", encoding="utf-8")
        (tmp_path / "configuration.yaml").write_text(
            "automation: !include automations_extra.yaml\n", encoding="utf-8"
        )
        (tmp_path / "automations_extra.yaml").write_text(
            '- id: "hallway_night_light"\n'
            '  alias: "Hallway Night Light"\n'
            "  trigger:\n"
            "    - platform: state\n"
            '      entity_id: "binary_sensor.hallway_motion"\n'
            '      to: "on"\n'
            "  action:\n"
            '    - service: "light.turn_on"\n'
            "      target:\n"
            '        entity_id: "light.hallway"\n',
            encoding="utf-8",
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = json.loads(mock_mcp._tools["get_automation_code"]("Hallway Night Light"))
        assert data["success"] is True, data
        assert data["automation_id"] == "hallway_night_light"
        assert data["source_type"] == "automation_key"
        assert data["source_path"] == "automations_extra.yaml"

    def test_entity_id_selector_resolves_yaml_owner(self, mock_mcp, numeric_id_config):
        """The registry entity_id selector resolves the YAML owner without slugging."""
        register_automation_tools(mock_mcp, numeric_id_config)
        data = json.loads(mock_mcp._tools["get_automation_code"]("automation.pump_area_watchdog"))
        assert data["success"] is True, data
        assert data["automation_id"] == "9001"

    def test_unregistered_entity_id_selector_is_not_resolved(self, mock_mcp, numeric_id_config):
        """An entity id absent from the registry is not silently mapped to a YAML id."""
        register_automation_tools(mock_mcp, numeric_id_config)
        data = json.loads(mock_mcp._tools["get_automation_code"]("automation.9001"))
        assert data["success"] is False, data

    def test_registry_only_owner_is_typed(self, mock_mcp, tmp_path):
        """A runtime owner without local source yields a typed registry-only result."""
        (tmp_path / "automations.yaml").write_text("- []\n", encoding="utf-8")
        _write_registry(tmp_path, REGISTRY_ENTRY_NUMERIC_ID)
        register_automation_tools(mock_mcp, str(tmp_path))
        tool = mock_mcp._tools["get_automation_entity_id"]
        data = json.loads(asyncio.run(tool("Kitchen Pump Watchdog")))
        assert data["success"] is True, data
        assert data["entity_id"] == "automation.pump_area_watchdog"
        assert data["source_type"] == "registry_only"

    def test_similar_alias_is_not_fuzzy_matched(self, mock_mcp, duplicate_config):
        """A near-miss alias must not resolve to any candidate."""
        register_automation_tools(mock_mcp, duplicate_config)
        data = json.loads(mock_mcp._tools["get_automation_code"]("Evening Light"))
        assert data["success"] is False
        assert "not found" in data["error"].lower()

    def test_duplicate_yaml_id_conflicts(self, mock_mcp, tmp_path):
        """Two YAML records with the same id conflict instead of first-match."""
        (tmp_path / "automations.yaml").write_text(
            '- id: "8001"\n'
            '  alias: "Garage Door Alert"\n'
            '- id: "8001"\n'
            '  alias: "Garage Door Alert Two"\n',
            encoding="utf-8",
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = json.loads(mock_mcp._tools["get_automation_code"]("8001"))
        assert data["success"] is False
        assert data.get("identity_conflict") is True
        serialized = json.dumps(data)
        assert "Garage Door Alert" in serialized
        assert "Garage Door Alert Two" in serialized


class TestTraversalContainment:
    """Cases 13/14/15: explicit coverage outcomes for escapes and gaps."""

    def test_root_symlink_escape_is_unsupported(self, mock_mcp, tmp_path):
        """A root automations.yaml symlink escaping the config root is typed, not silent."""
        if os.name != "posix":
            pytest.skip("requires posix symlinks")
        outside = tmp_path / "outside.yaml"
        outside.write_text('- id: "1"\n  alias: "Outside"\n', encoding="utf-8")
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "automations.yaml").symlink_to(outside)
        register_automation_tools(mock_mcp, str(config_dir))
        data = json.loads(mock_mcp._tools["list_automations"]())
        assert data["success"] is False, data
        assert data.get("source_status") == "unsupported", data

    def test_packages_list_form_is_unsupported_not_silent(self, tmp_path):
        """An unsupported packages include form marks traversal incomplete."""
        from tools.automation_sources import load_automation_catalog

        (tmp_path / "configuration.yaml").write_text(
            "homeassistant:\n  packages: !include_dir_list packages_dir\n",
            encoding="utf-8",
        )
        catalog = load_automation_catalog(str(tmp_path))
        assert catalog["status"] == "unsupported"
        assert catalog["coverage"]["traversal_complete"] is False
        assert any(
            entry["reason"] == "unsupported_packages_include_form"
            for entry in catalog["unsupported"]
        )

    def test_double_prefixed_entity_id_rejected(self, tmp_path):
        """A double-prefixed entity id selector is invalid, never resolved."""
        from tools.automation_sources import (
            load_automation_catalog,
            resolve_automation_owner,
        )

        catalog = load_automation_catalog(str(tmp_path))
        result = resolve_automation_owner("automation.automation.x", catalog, [])
        assert result["identity_status"] == "invalid_identifier"


class TestMixedBatch:
    """Case 18: batch mixing resolvable and unresolvable identifiers."""

    def test_mixed_batch_reports_per_item_outcomes(self, mock_mcp, package_config):
        register_batch_operations_tools(mock_mcp, package_config, None, None)
        tool = mock_mcp._tools["get_automation_codes_batch"]
        data = json.loads(asyncio.run(tool("Pump Failsafe Watchdog, Ghost Automation")))
        assert data["success"] is True, data
        found = data["results"]["Pump Failsafe Watchdog"]
        missing = data["results"]["Ghost Automation"]
        assert found["found"] is True
        assert found["source_type"] == "package"
        assert missing["found"] is False
        assert data["found_count"] == 1
        assert data["error_count"] == 1
