"""
Discriminating regressions for the automation owner-resolution invariants.

These cases reproduce defects reported by the generation-3 independent review
(G3-F01..G3-F15) and by CodeRabbit review threads on PR #143. They assert the
PUBLIC behaviour of the registered MCP operations, so they stay valid
regardless of the internal design. Each test names the finding it reproduces.

Synthetic fixtures only: generic names, no production identities, no network.
"""

import asyncio
import json
import os
from unittest.mock import patch

import pytest

from tools.automations import register_automation_tools
from tools.batch_operations import register_batch_operations_tools

AUTO = (
    '- id: "{id}"\n'
    '  alias: "{alias}"\n'
    "  trigger:\n"
    "    - platform: state\n"
    '      entity_id: "binary_sensor.{id}_motion"\n'
    '      to: "on"\n'
    "  action:\n"
    '    - service: "light.turn_on"\n'
    "      target:\n"
    '        entity_id: "light.{id}"\n'
)


def _auto(identifier, alias):
    """One automation as a list document (``- id: ..``)."""
    return AUTO.format(id=identifier, alias=alias)


def _auto_map(identifier, alias):
    """One automation as a root mapping document (no leading list marker)."""
    lines = _auto(identifier, alias).splitlines()
    body = [lines[0][2:]] + [line[2:] if line.startswith("  ") else line for line in lines[1:]]
    return "\n".join(body) + "\n"


def _write(tmp_path, files):
    """Write ``{relative_path: text}`` below the config root."""
    for rel, text in files.items():
        target = tmp_path / rel
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text, encoding="utf-8")


def _registry(entries):
    return json.dumps({"data": {"entities": entries}})


def _call(mock_mcp, name, *args, **kwargs):
    tool = mock_mcp._tools[name]
    result = tool(*args, **kwargs)
    if hasattr(result, "__await__"):
        result = asyncio.run(result)
    return json.loads(result)


def _batch(mock_mcp, config, ids):
    register_batch_operations_tools(mock_mcp, config, None, None)
    return _call(mock_mcp, "get_automation_codes_batch", ids)


def _usage(mock_mcp, config, identifier, states, ha_url="http://test-ha", ha_token="t", **kw):
    """Register usage stats with a scripted HA: every request returns ``states``."""

    def side_effect(url, token, endpoint, method="GET", data=None, **_):
        if endpoint == "/api/states":
            return {"success": True, "data": states}
        for state in states:
            if endpoint == f"/api/states/{state['entity_id']}":
                return {"success": True, "data": state}
        if endpoint.startswith("/api/logbook/"):
            return {"success": True, "data": []}
        return {"success": False, "error": "not found"}

    register_automation_tools(mock_mcp, config, ha_url, ha_token)
    with patch("tools.automations.make_ha_request", side_effect=side_effect):
        return _call(mock_mcp, "get_automation_usage_stats", identifier, **kw)


# ---------------------------------------------------------------------------
# A. Home Assistant source layouts (G3-F02, G3-F03, G3-F05, G3-F12, G3-F14)
# ---------------------------------------------------------------------------


class TestSourceLayouts:
    def test_a1_single_inline_automation_mapping_is_one_record(self, mock_mcp, tmp_path):
        """MM7I8KGs: ``automation: {id: ..}`` is ONE automation, not its field values."""
        _write(
            tmp_path,
            {
                "configuration.yaml": (
                    "automation:\n"
                    '  id: "hall"\n'
                    '  alias: "Hall Light"\n'
                    "  trigger:\n"
                    "    platform: state\n"
                    '    entity_id: "binary_sensor.hall_motion"\n'
                    "  action:\n"
                    '    service: "light.turn_on"\n'
                    "    target:\n"
                    '      entity_id: "light.hall"\n'
                )
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        listed = _call(mock_mcp, "list_automations")
        assert listed["success"] is True, listed
        assert [a["alias"] for a in listed["automations"]] == ["Hall Light"]
        code = _call(mock_mcp, "get_automation_code", "Hall Light")
        assert code["success"] is True, code
        assert code["automation_id"] == "hall"

    def test_a2_include_tag_inside_automation_list_is_resolved(self, mock_mcp, tmp_path):
        """MM7I8KGr / G3-F02: ``- !include x.yaml`` inside a list is followed."""
        _write(
            tmp_path,
            {
                "configuration.yaml": "automation: !include index.yaml\n",
                "index.yaml": "- !include hallway.yaml\n",
                "hallway.yaml": _auto_map("hallway", "Hallway Motion"),
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        code = _call(mock_mcp, "get_automation_code", "Hallway Motion")
        assert code["success"] is True, code
        assert code["source_path"] == "hallway.yaml", code

    def test_a3_per_key_package_include(self, mock_mcp, tmp_path):
        """G3-F02: ``packages: heating: !include heating.yaml`` is documented HA."""
        _write(
            tmp_path,
            {
                "configuration.yaml": (
                    "homeassistant:\n  packages:\n    heating: !include heating.yaml\n"
                ),
                "heating.yaml": "automation:\n" + _auto("h1", "Heating Pump"),
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        code = _call(mock_mcp, "get_automation_code", "Heating Pump")
        assert code["success"] is True, code
        assert code["package"] == "heating", code
        assert code["source_path"] == "heating.yaml", code

    def test_a4_parent_homeassistant_include(self, mock_mcp, tmp_path):
        """G3-F02: ``homeassistant: !include x.yaml`` keeps the packages subtree reachable."""
        _write(
            tmp_path,
            {
                "configuration.yaml": "homeassistant: !include homeassistant.yaml\n",
                "homeassistant.yaml": (
                    'packages:\n  pump:\n    automation:\n      - id: "p1"\n'
                    '        alias: "Pump One"\n'
                ),
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        code = _call(mock_mcp, "get_automation_code", "Pump One")
        assert code["success"] is True, code
        assert code["package"] == "pump", code

    def test_a5_include_target_is_relative_to_containing_file(self, mock_mcp, tmp_path):
        """MM7I8KGt / G3-F02: nested include resolves against its own file's directory."""
        _write(
            tmp_path,
            {
                "configuration.yaml": (
                    "homeassistant:\n  packages: !include packages/index.yaml\n"
                ),
                "packages/index.yaml": "pump:\n  automation: !include pump.yaml\n",
                "packages/pump.yaml": _auto("pu1", "Relative Pump"),
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        code = _call(mock_mcp, "get_automation_code", "Relative Pump")
        assert code["success"] is True, code
        assert code["source_path"] == os.path.join("packages", "pump.yaml"), code

    def test_a6_package_covered_file_is_not_read_again_as_root(self, mock_mcp, tmp_path):
        """MM7I8KGw: a file included by a package must not duplicate via the root fallback."""
        _write(
            tmp_path,
            {
                "configuration.yaml": (
                    "homeassistant:\n  packages:\n    p:\n"
                    "      automation: !include automations.yaml\n"
                ),
                "automations.yaml": _auto("only_one", "Only One"),
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        code = _call(mock_mcp, "get_automation_code", "Only One")
        assert code["success"] is True, code
        assert not code.get("identity_conflict"), code

    def test_a7_hidden_config_root_is_not_treated_as_restricted(self, mock_mcp, tmp_path):
        """MM7I8wFr: ``~/.homeassistant`` is the standard HA root and must work."""
        root = tmp_path / ".homeassistant"
        _write(
            root,
            {
                "configuration.yaml": "automation: !include automations.yaml\n",
                "automations.yaml": _auto("h1", "Hidden Root Auto"),
            },
        )
        register_automation_tools(mock_mcp, str(root))
        listed = _call(mock_mcp, "list_automations")
        assert listed["success"] is True, listed
        assert [a["alias"] for a in listed["automations"]] == ["Hidden Root Auto"]

    def test_a8_hidden_entry_skipped_exactly_like_ha(self, mock_mcp, tmp_path):
        """MM7I9vwZ: the HA loader skips dotfiles in directory scans, so
        skipping hidden entries is COMPLETE coverage (never loadable)."""
        _write(
            tmp_path,
            {
                "configuration.yaml": "automation: !include_dir_list autos\n",
                "autos/.hidden.yaml": 'id: "hd1"\nalias: "Hidden Auto"\n',
                "autos/visible.yaml": 'id: "v1"\nalias: "Visible Auto"\n',
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        code = _call(mock_mcp, "get_automation_code", "Visible Auto")
        assert code["success"] is True, code
        listed = _call(mock_mcp, "list_automations")
        assert listed["success"] is True, listed
        assert listed["total_count"] == 1, listed
        assert listed["coverage"]["traversal_complete"] is True, listed

    def test_a9_entry_budget_counts_every_visited_entry(self, mock_mcp, tmp_path):
        """MM7I9vwW / G3-F05: empty directories must not escape the entry budget."""
        files = {"configuration.yaml": "automation: !include_dir_list autos\n"}
        for i in range(300):
            files[f"autos/d{i:03d}/README.txt"] = "not yaml\n"
        _write(tmp_path, files)
        register_automation_tools(mock_mcp, str(tmp_path))
        from tools.automation_sources import load_automation_catalog

        catalog = load_automation_catalog(str(tmp_path))
        assert catalog["coverage"]["traversal_complete"] is False, catalog["coverage"]
        assert any("max_dir_entries" in hit for hit in catalog["coverage"]["limits_hit"])

    def test_a10_final_admissible_file_is_collected(self, mock_mcp, tmp_path):
        """MM7I8wFz / G3-F14: the last file inside the file budget is kept."""
        files = {"configuration.yaml": "automation: !include_dir_list autos\n"}
        for i in range(63):
            files[f"autos/f{i:02d}.yaml"] = f'id: "f{i:02d}"\nalias: "File {i:02d}"\n'
        _write(tmp_path, files)
        register_automation_tools(mock_mcp, str(tmp_path))
        listed = _call(mock_mcp, "list_automations")
        assert listed["success"] is True, listed
        assert listed["total_count"] == 63, listed
        assert listed["coverage"]["traversal_complete"] is True, listed


# ---------------------------------------------------------------------------
# B. Identity qualification is invariant under the selector (G3-F06)
# ---------------------------------------------------------------------------


class TestIdentityCardinality:
    _AMBIGUOUS_REGISTRY = _registry(
        [
            {
                "entity_id": "automation.alpha",
                "unique_id": "9001",
                "name": "Original",
                "original_name": "Original",
            },
            {
                "entity_id": "automation.beta",
                "unique_id": "9001",
                "name": "Renamed",
                "original_name": "Renamed",
            },
        ]
    )

    def test_b1_registry_alias_with_ambiguous_binding_conflicts(self, mock_mcp, tmp_path):
        """MM7I9vwb / G3-F06: alias selector must agree with the YAML-id selector."""
        _write(
            tmp_path,
            {
                "automations.yaml": '- id: "9001"\n  alias: "Original"\n',
                ".storage/core.entity_registry": self._AMBIGUOUS_REGISTRY,
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        for selector in ("9001", "Original", "Renamed", "automation.alpha"):
            data = _call(mock_mcp, "get_automation_code", selector)
            assert data["success"] is False, (selector, data)
            assert data.get("identity_conflict") is True, (selector, data)

    def test_b2_duplicate_entity_id_rows_conflict(self, mock_mcp, tmp_path):
        """G3-F06: two registry rows sharing an entity_id are a conflict."""
        _write(
            tmp_path,
            {
                "automations.yaml": '- id: "s1"\n  alias: "Shared Entity"\n',
                ".storage/core.entity_registry": _registry(
                    [
                        {
                            "entity_id": "automation.shared",
                            "unique_id": "s1",
                            "name": "Shared Entity",
                        },
                        {"entity_id": "automation.shared", "unique_id": "s2", "name": "Other"},
                    ]
                ),
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = _call(mock_mcp, "get_automation_code", "automation.shared")
        assert data["success"] is False, data
        assert data.get("identity_conflict") is True, data


# ---------------------------------------------------------------------------
# C. Runtime identity and the HTTP identifier boundary (G3-F07, G3-F09, F)
# ---------------------------------------------------------------------------


class TestRuntimeIdentityBoundary:
    @pytest.mark.parametrize(
        "bad_id",
        [
            "automation..x",
            "automation.x/y",
            "automation.x?entity=y",
            "automation.x#frag",
            "automation.MixedCase",
            "automation._leading",
            "automation.trailing_",
            "automation.a b",
            "automation.a%2Fb",
            "automation.automation.x",
            "automation." + "a" * 300,
            "automation.a\tb",
            "automation.a\x00b",
        ],
    )
    def test_c1_malformed_entity_id_never_dispatches(self, mock_mcp, tmp_path, bad_id):
        """G3-F07: an invalid identifier is rejected BEFORE any authenticated request."""
        register_automation_tools(mock_mcp, str(tmp_path), "http://test-ha", "t")
        with patch("tools.automations.make_ha_request") as request:
            data = _call(mock_mcp, "get_automation_usage_stats", bad_id)
        request.assert_not_called()
        assert data["success"] is False, data
        assert "entity" in data["error"].lower() and "invalid" in data["error"].lower(), data

    def test_c2_unobserved_unregistered_entity_is_not_a_success(self, mock_mcp, tmp_path):
        """MM7I9vwe / G3-F09: a failed lookup with no registry evidence is not success."""
        data = _usage(mock_mcp, str(tmp_path), "automation.does_not_exist", [])
        assert data["success"] is False, data
        assert "runtime" in json.dumps(data).lower(), data

    def test_c3_runtime_only_automation_has_usage_by_exact_name(self, mock_mcp, tmp_path):
        """MM7I8wGE: UI-created automation with no local source is an observed runtime owner."""
        states = [
            {
                "entity_id": "automation.ui_made",
                "state": "on",
                "attributes": {"friendly_name": "UI Made Auto"},
            }
        ]
        data = _usage(mock_mcp, str(tmp_path), "UI Made Auto", states)
        assert data["success"] is True, data
        assert data["automation"]["entity_id"] == "automation.ui_made", data
        # Observed at runtime only: no source availability may be claimed.
        assert data["automation"]["source_type"] is None, data
        assert data["runtime"]["authority"] == "state_engine", data

    def test_c3b_ambiguous_runtime_name_is_not_resolved(self, mock_mcp, tmp_path):
        """Two runtime automations with the same friendly name are a conflict."""
        states = [
            {
                "entity_id": "automation.first",
                "state": "on",
                "attributes": {"friendly_name": "Twin"},
            },
            {
                "entity_id": "automation.second",
                "state": "on",
                "attributes": {"friendly_name": "Twin"},
            },
        ]
        data = _usage(mock_mcp, str(tmp_path), "Twin", states)
        assert data["success"] is False, data
        assert data.get("identity_conflict") is True, data

    def test_c4_logbook_window_is_bounded_by_explicit_end_time(self, mock_mcp, tmp_path):
        """MM7I9vwh: HA caps the logbook window at one day unless end_time is sent."""
        seen = []
        state = {
            "entity_id": "automation.win",
            "state": "on",
            "attributes": {"friendly_name": "Window Auto"},
        }

        def side_effect(url, token, endpoint, method="GET", data=None, **_):
            seen.append(endpoint)
            if endpoint == "/api/states":
                return {"success": True, "data": [state]}
            if endpoint == "/api/states/automation.win":
                return {"success": True, "data": state}
            if endpoint.startswith("/api/logbook/"):
                return {"success": True, "data": []}
            return {"success": False, "error": "not found"}

        _write(tmp_path, {"automations.yaml": _auto("win", "Window Auto")})
        register_automation_tools(mock_mcp, str(tmp_path), "http://test-ha", "t")
        with patch("tools.automations.make_ha_request", side_effect=side_effect):
            data = _call(
                mock_mcp,
                "get_automation_usage_stats",
                "Window Auto",
                hours_back=72,
                detail_level="full",
            )
        assert data["success"] is True, data
        logbook = [endpoint for endpoint in seen if endpoint.startswith("/api/logbook/")]
        assert logbook and "end_time=" in logbook[0], seen

    def test_c5_registry_owner_is_preserved_when_state_unavailable(self, mock_mcp, tmp_path):
        """G3-F07/F: registry-established identity survives a failed state observation."""
        _write(
            tmp_path,
            {
                "automations.yaml": _auto("g1", "Garage Alert"),
                ".storage/core.entity_registry": _registry(
                    [
                        {
                            "entity_id": "automation.renamed_garage",
                            "unique_id": "g1",
                            "name": "Garage Renamed",
                        }
                    ]
                ),
            },
        )
        impostor = {
            "entity_id": "automation.impostor",
            "state": "on",
            "attributes": {"friendly_name": "Garage Alert"},
        }
        data = _usage(mock_mcp, str(tmp_path), "Garage Alert", [impostor])
        assert data["success"] is True, data
        assert data["automation"]["entity_id"] == "automation.renamed_garage", data
        assert data["stats"]["states_status"] == "unavailable", data
        assert data["stats"]["is_enabled"] is None, data


# ---------------------------------------------------------------------------
# D. Redaction happens before serialization (G3-F08)
# ---------------------------------------------------------------------------

# ``private_key``, ``credentials.access_key``, ``secret_pin`` and
# ``session_cookie`` are NOT matched by the text-pattern sanitizer, so they
# prove redaction must happen on the structure BEFORE yaml serialization.
SENTINELS = (
    "SENTINEL_PW_9f3",
    "SENTINEL_TOK_5c2",
    "SENTINEL_PK_4e7",
    "SENTINEL_AK_7b2",
    "SENTINEL_PIN_1c8",
    "SENTINEL_COOKIE_6d3",
)
SECRET_YAML = (
    '- id: "sec1"\n'
    '  alias: "Secret Bearing"\n'
    '  password: "SENTINEL_PW_9f3"\n'
    '  token: "SENTINEL_TOK_5c2"\n'
    '  private_key: "SENTINEL_PK_4e7"\n'
    "  credentials:\n"
    '    access_key: "SENTINEL_AK_7b2"\n'
    '  secret_pin: "SENTINEL_PIN_1c8"\n'
    '  session_cookie: "SENTINEL_COOKIE_6d3"\n'
    "  trigger:\n"
    "    - platform: state\n"
    '      entity_id: "binary_sensor.sec1_motion"\n'
    "  action:\n"
    '    - service: "notify.mobile"\n'
    "      data:\n"
    '        message: "!secret alarm_pin"\n'
)


class TestRedactionBeforeSerialization:
    def test_d1_code_output_has_no_credential_values(self, mock_mcp, tmp_path):
        _write(tmp_path, {"automations.yaml": SECRET_YAML})
        register_automation_tools(mock_mcp, str(tmp_path))
        output = mock_mcp._tools["get_automation_code"]("Secret Bearing")
        for sentinel in SENTINELS:
            assert sentinel not in output, sentinel
        data = json.loads(output)
        assert data["success"] is True, data
        # The HA secret tag stays an inert placeholder; it is never resolved.
        assert "!secret alarm_pin" in output

    def test_d2_batch_output_has_no_credential_values(self, mock_mcp, tmp_path):
        _write(tmp_path, {"automations.yaml": SECRET_YAML})
        register_batch_operations_tools(mock_mcp, str(tmp_path), None, None)
        output = asyncio.run(mock_mcp._tools["get_automation_codes_batch"]("Secret Bearing"))
        for sentinel in SENTINELS:
            assert sentinel not in output, sentinel

    def test_d3_location_text_has_no_credential_values(self, mock_mcp, tmp_path):
        _write(tmp_path, {"automations.yaml": SECRET_YAML})
        register_automation_tools(mock_mcp, str(tmp_path))
        output = mock_mcp._tools["get_automation_file_location"]("Secret Bearing")
        for sentinel in SENTINELS:
            assert sentinel not in output, sentinel
        assert json.loads(output)["success"] is True


# ---------------------------------------------------------------------------
# E. Location binds to the exact resolved record (G3-F11)
# ---------------------------------------------------------------------------


class TestExactLocationBinding:
    def test_e1_record_without_trailing_newline_is_complete(self, mock_mcp, tmp_path):
        """MM7I8wGB: the last line must be included when the file lacks a final newline."""
        text = '- id: "a"\n  alias: "No Newline"\n  action:\n    - service: "light.turn_on"\n      target:\n        entity_id: "light.hall"'
        _write(tmp_path, {"automations.yaml": text})
        register_automation_tools(mock_mcp, str(tmp_path))
        data = _call(mock_mcp, "get_automation_file_location", "No Newline")
        assert data["success"] is True, data
        assert data["line_end"] == text.count("\n") + 1, data
        assert "light.hall" in data["surrounding_yaml"], data

    def test_e2_root_mapping_record_is_locatable(self, mock_mcp, tmp_path):
        """MM7I9vwc: include_dir_list files holding one automation mapping are locatable."""
        _write(
            tmp_path,
            {
                "configuration.yaml": "automation: !include_dir_list autos\n",
                "autos/door.yaml": (
                    'id: "dd1"\nalias: "Named Door"\naction:\n  - service: "light.turn_on"\n'
                ),
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = _call(mock_mcp, "get_automation_file_location", "Named Door")
        assert data["success"] is True, data
        assert data["file_path"] == os.path.join("autos", "door.yaml"), data

    def test_e3_labeled_section_record_is_locatable(self, mock_mcp, tmp_path):
        """MM7I9vwd: labeled ``automation <label>:`` sections are locatable."""
        _write(
            tmp_path,
            {
                "configuration.yaml": (
                    'automation manual:\n  - id: "m1"\n    alias: "Manual One"\n'
                    '    action:\n      - service: "light.turn_on"\n'
                )
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = _call(mock_mcp, "get_automation_file_location", "Manual One")
        assert data["success"] is True, data

    def test_e4_sibling_records_sharing_an_id_get_their_own_span(self, mock_mcp, tmp_path):
        """MM7I8wF- / G3-F11: location must follow the resolved record, not the first id."""
        _write(
            tmp_path,
            {
                "automations.yaml": (
                    '- id: "8001"\n  alias: "Alpha Watchdog"\n  description: "alpha"\n'
                    '- id: "8001"\n  alias: "Beta Watchdog"\n  description: "beta"\n'
                )
            },
        )
        register_automation_tools(mock_mcp, str(tmp_path))
        data = _call(mock_mcp, "get_automation_file_location", "Beta Watchdog")
        assert data["success"] is True, data
        assert "Beta Watchdog" in data["surrounding_yaml"], data
        assert "Alpha Watchdog" not in data["surrounding_yaml"], data


# ---------------------------------------------------------------------------
# F. Coverage is qualified identically by every consumer (G3-F01)
# ---------------------------------------------------------------------------


class TestCoverageIsCentral:
    @pytest.fixture
    def incomplete_config(self, tmp_path):
        """A readable root file plus a required include that is missing."""
        _write(
            tmp_path,
            {
                "automations.yaml": _auto("root1", "Root Present"),
                "configuration.yaml": "automation: !include missing_extra.yaml\n",
            },
        )
        return str(tmp_path)

    def test_f1_positive_exact_evidence_survives_the_gap(self, mock_mcp, incomplete_config):
        """Invariant 4: unrelated source gaps do not erase an exact positive observation."""
        register_automation_tools(mock_mcp, incomplete_config)
        code = _call(mock_mcp, "get_automation_code", "Root Present")
        assert code["success"] is True, code
        assert code["coverage"]["traversal_complete"] is False, code
        assert "missing_extra.yaml" in code["coverage"]["required_missing"], code

    def test_f2_absence_is_never_definitive_under_incomplete_coverage(
        self, mock_mcp, incomplete_config, ha_url, ha_token
    ):
        """Invariant 3: no consumer may report a plain not-found for an undiscovered source."""
        register_automation_tools(mock_mcp, incomplete_config, ha_url, ha_token)

        def no_runtime(url, token, endpoint, method="GET", data=None, **_):
            if endpoint == "/api/states":
                return {"success": True, "data": []}
            return {"success": False, "error": "not found"}

        outcomes = {
            "code": _call(mock_mcp, "get_automation_code", "Ghost Automation"),
            "entity_id": _call(mock_mcp, "get_automation_entity_id", "Ghost Automation"),
            "location": _call(mock_mcp, "get_automation_file_location", "Ghost Automation"),
            "blueprint": _call(mock_mcp, "resolve_blueprint_automation", "Ghost Automation"),
        }
        with patch("tools.automations.make_ha_request", side_effect=no_runtime):
            outcomes["usage"] = _call(mock_mcp, "get_automation_usage_stats", "Ghost Automation")
        outcomes["batch"] = _batch(mock_mcp, incomplete_config, "Ghost Automation")

        batch_item = outcomes["batch"]["results"]["Ghost Automation"]
        outcomes["batch_item"] = batch_item
        for name, data in outcomes.items():
            if name == "batch":
                # The batch envelope reports operation success; the per-item
                # outcome carries the qualified negative (G3-F01/F11).
                assert batch_item["found"] is False, batch_item
                assert (
                    batch_item.get("source_status") == "partial"
                    or "partial" in str(batch_item.get("error", "")).lower()
                ), batch_item
                continue
            is_negative = not data.get("success", False)
            assert is_negative, (name, data)
            qualified = data.get("source_status") == "partial" or (
                isinstance(data.get("error"), str) and "partial" in data["error"].lower()
            )
            assert qualified, (name, data)

    def test_f3_discovery_inventory_carries_coverage(self, mock_mcp, incomplete_config):
        """Inventory (list) and package-aware search report the typed gap."""
        from tools.automations import _do_search_automations

        register_automation_tools(mock_mcp, incomplete_config)
        listed = _call(mock_mcp, "list_automations")
        assert listed["success"] is False and listed.get("source_status") == "partial", listed
        search = _do_search_automations(search_term="Root", config_path=incomplete_config)
        assert search["coverage"]["traversal_complete"] is False, search


class TestTriggerEvidenceQualification:
    """Logbook trigger evidence requires attribution and a valid window (G4-F08)."""

    def test_only_attributed_in_window_events_count(self, mock_mcp, tmp_path):
        from datetime import UTC, datetime, timedelta

        state = {
            "entity_id": "automation.win",
            "state": "on",
            "attributes": {"friendly_name": "Window Auto"},
        }
        now = datetime.now(UTC)
        valid_when = (now - timedelta(hours=1)).isoformat()

        def side_effect(url, token, endpoint, method="GET", data=None, **_):
            if endpoint == "/api/states":
                return {"success": True, "data": [state]}
            if endpoint == "/api/states/automation.win":
                return {"success": True, "data": state}
            if endpoint.startswith("/api/logbook/"):
                return {
                    "success": True,
                    "data": [
                        {
                            "domain": "automation",
                            "entity_id": "automation.win",
                            "message": "triggered",
                            "when": valid_when,
                        },
                        {
                            "domain": "automation",
                            "entity_id": "automation.win",
                            "message": "triggered",
                            "when": "not-a-time",
                        },
                        {
                            "domain": "automation",
                            "entity_id": "automation.win",
                            "message": "triggered",
                            "when": (now - timedelta(hours=100)).isoformat(),
                        },
                        {
                            "domain": "automation",
                            "entity_id": "automation.win",
                            "message": "triggered",
                            "when": (now + timedelta(hours=2)).isoformat(),
                        },
                        {
                            "domain": "automation",
                            "entity_id": "automation.win",
                            "message": "triggered",
                            "when": datetime.now().isoformat(),
                        },
                        {"domain": "automation", "message": "triggered", "when": valid_when},
                        {
                            "domain": "automation",
                            "entity_id": "automation.other",
                            "message": "triggered",
                            "when": valid_when,
                        },
                    ],
                }
            return {"success": False, "error": "not found"}

        _write(tmp_path, {"automations.yaml": _auto("win", "Window Auto")})
        register_automation_tools(mock_mcp, str(tmp_path), "http://test-ha", "t")
        with patch("tools.automations.make_ha_request", side_effect=side_effect):
            data = _call(
                mock_mcp,
                "get_automation_usage_stats",
                "Window Auto",
                hours_back=72,
                detail_level="full",
            )
        assert data["success"] is True, data
        assert data["stats"]["run_count"] == 1
        assert data["stats"]["run_count_basis"] == "logbook_triggered_entries"


class TestDependencyFullInventory:
    """Dependency existence uses the full validated inventory (G4-F07)."""

    def test_available_non_automation_dependency_is_not_missing(self, mock_mcp, tmp_path):
        auto_yaml = (
            "- id: 'dep'\n"
            "  alias: 'Dep Auto'\n"
            "  trigger:\n"
            "    - platform: state\n"
            "      entity_id: binary_sensor.motion\n"
            "  action:\n"
            "    - service: light.turn_on\n"
            "      target:\n"
            "        entity_id: light.office\n"
            "    - service: notify.persist\n"
            "      data:\n"
            "        entity_id: sensor.really_absent\n"
        )
        auto_state = {
            "entity_id": "automation.dep",
            "state": "on",
            "attributes": {"friendly_name": "Dep Auto"},
        }
        light_state = {"entity_id": "light.office", "state": "on", "attributes": {}}
        motion_state = {"entity_id": "binary_sensor.motion", "state": "off", "attributes": {}}

        def side_effect(url, token, endpoint, method="GET", data=None, **_):
            if endpoint == "/api/states":
                return {"success": True, "data": [auto_state, light_state, motion_state]}
            if endpoint == "/api/states/automation.dep":
                return {"success": True, "data": auto_state}
            return {"success": False, "error": "not found"}

        _write(tmp_path, {"automations.yaml": auto_yaml})
        register_automation_tools(mock_mcp, str(tmp_path), "http://test-ha", "t")
        with patch("tools.automations.make_ha_request", side_effect=side_effect):
            data = _call(
                mock_mcp,
                "get_automation_usage_stats",
                "Dep Auto",
                detail_level="summary",
            )
        assert data["success"] is True, data
        # G4-F07 semantics: light.office exists in the FULL validated state
        # inventory, so it must not be reported missing; sensor.really_absent
        # genuinely is. (The extractor also collects service names such as
        # light.turn_on, which are out of scope for this assertion.)
        assert "light.office" not in data["missing_entities"], data
        assert "sensor.really_absent" in data["missing_entities"], data
        assert data["missing_entities_evidence"] == "states_available"
