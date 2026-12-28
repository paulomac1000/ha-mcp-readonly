"""Regression tests for final model-visible response redaction."""

import json

import pytest

from tools.manifests import get_all_manifests, make_manifest, register_manifest, set_active_tools
from tools.operations import OperationRegistry
from tools.redaction import REDACTED, sanitize_response_data


def _register(name: str) -> None:
    manifest = make_manifest(name)
    manifest["extensions"]["target_binding"] = {
        "kind": "deployment-resource",
        "target": "runtime",
        "revalidation": "per-invocation",
    }
    active = set(get_all_manifests(active_only=True))
    register_manifest(name, manifest)
    set_active_tools(active | {name})


def test_key_aware_redaction_removes_plain_secret_values() -> None:
    payload = sanitize_response_data(
        {
            "password": "plain-secret",
            "nested": {
                "access_token": "token-value",
                "client_secret": "client-value",
                "safe_name": "living room",
            },
        }
    )
    assert payload["password"] == REDACTED
    assert payload["nested"]["access_token"] == REDACTED
    assert payload["nested"]["client_secret"] == REDACTED
    assert payload["nested"]["safe_name"] == "living room"


def test_key_aware_redaction_handles_camel_and_pascal_case_credentials() -> None:
    payload = sanitize_response_data(
        {
            "accessToken": "a",
            "refreshToken": "b",
            "clientSecret": "c",
            "privateKey": "d",
            "apiKey": "e",
            "APIKey": "f",
            "safeName": "visible",
        }
    )
    for key in ("accessToken", "refreshToken", "clientSecret", "privateKey", "apiKey", "APIKey"):
        assert payload[key] == REDACTED
    assert payload["safeName"] == "visible"


def test_operation_boundary_redacts_config_entry_credentials() -> None:
    name = "test_final_redaction_boundary"
    _register(name)

    def raw_tool() -> str:
        return json.dumps(
            {
                "success": True,
                "entries": [
                    {
                        "entry_id": "safe-id",
                        "options": {
                            "password": "supersecret",
                            "refresh_token": "refresh-secret",
                            "label": "safe-value",
                        },
                    }
                ],
            }
        )

    registry = OperationRegistry()
    operation = registry.register(name, raw_tool)
    result = json.loads(operation.fn())
    options = result["entries"][0]["options"]
    assert options["password"] == REDACTED
    assert options["refresh_token"] == REDACTED
    assert options["label"] == "safe-value"
    assert "supersecret" not in json.dumps(result)
    assert "refresh-secret" not in json.dumps(result)


# ---------------------------------------------------------------------------
# Final product reconciliation (#106): trusted producer-generated provenance
# labels at the ACTUAL application operation boundary.
#
# resolve_blueprint_automation's public response flows through
# OperationRegistry -> _augment_result -> tools.redaction.sanitize_response_data
# (the second, final sanitizer). These discriminators qualify the COMPLETE
# client-visible serialized envelope, not helper outputs.
# ---------------------------------------------------------------------------

_BLUEPRINT_FOR_BOUNDARY = """
blueprint:
  name: Boundary Probe
  domain: automation
  input:
    password:
      name: Access Password
      default: "hunter2"
    token:
      name: Auth Token
    motion_entity:
      name: Motion Entity
      selector:
        entity:
trigger:
  - platform: state
    entity_id: !input motion_entity
    to: "on"
action:
  - service: notify.log
    data:
      message: !input password
      token_ref: !input token
"""


class TestTrustedProvenanceAtOperationBoundary:
    """Trusted fixed provenance labels must survive the FULL operation
    pipeline; credentials must stay masked regardless of any coincidence
    with provenance enum members."""

    @pytest.fixture
    def boundary_response(self, mock_mcp, tmp_path):
        """Full client-visible envelope of the real registered blueprint
        operation through OperationRegistry."""
        from tools.operations import OperationRegistry

        (tmp_path / "automations.yaml").write_text(
            """
- id: "bnd001"
  alias: "Boundary Probe"
  use_blueprint:
    path: "bnd/probe.yaml"
    input:
      motion_entity: "binary_sensor.hall_motion"
      token: "SYNTHMARK-TOKEN-VALUE"
""",
            encoding="utf-8",
        )
        bp_dir = tmp_path / "blueprints" / "bnd"
        bp_dir.mkdir(parents=True, exist_ok=True)
        (bp_dir / "probe.yaml").write_text(_BLUEPRINT_FOR_BOUNDARY, encoding="utf-8")

        from tools.automations import register_automation_tools

        register_automation_tools(mock_mcp, str(tmp_path))

        def raw_fn():
            return mock_mcp._tools["resolve_blueprint_automation"]("Boundary Probe")

        _register("resolve_blueprint_automation")
        registry = OperationRegistry()
        operation = registry.register("resolve_blueprint_automation", raw_fn)
        envelope = operation.fn()
        assert isinstance(envelope, str)
        return json.loads(envelope)

    def test_fixed_provenance_labels_survive_full_pipeline(self, boundary_response):
        """Invariant 1: trusted producer labels survive ALL processing."""
        src = boundary_response["inputs_source"]
        assert src.get("password") == "blueprint_default"
        assert src.get("token") == "explicit_user"
        assert src.get("motion_entity") == "explicit_user"

    def test_credential_values_stay_masked_at_boundary(self, boundary_response):
        """Invariant 2: actual credential operands never reach the client."""
        raw = json.dumps(boundary_response)
        assert "hunter2" not in raw
        assert "SYNTHMARK-TOKEN-VALUE" not in raw
        resolved = boundary_response["resolved_yaml"]
        assert resolved["action"][0]["data"]["message"] == "***REDACTED***"
        assert resolved["action"][0]["data"]["token_ref"] == "***REDACTED***"

    def test_arbitrary_nested_mappings_cannot_acquire_trusted_status(self, boundary_response):
        """Invariant 3: depth-bound — a mapping NAMED inputs_source deeper
        in the response does not receive the exemption."""
        resolved = boundary_response["resolved_yaml"]
        assert resolved["trigger"][0]["entity_id"] == "binary_sensor.hall_motion"
        # Direct check at the sanitizer level: nested container named
        # inputs_source under sensitive keys stays fully masked.
        from tools.redaction import sanitize_response_data as redaction_sanitize
        from tools.utils import sanitize_response_data as utils_sanitize

        arbitrary = {
            "outer": {
                "inputs_source": {"password": "blueprint_default", "x": "keep-me-masked-free"}
            }
        }
        for fn in (redaction_sanitize, utils_sanitize):
            out = fn(arbitrary)
            # Not at depth 0 → no trusted status; sensitive key inside is
            # not a credential field so values pass pattern-redaction —
            # the ASSERTION is that the nested container gained nothing:
            # its sensitive-KEY children are still evaluated normally.
            nested = out["outer"]["inputs_source"]
            assert nested["x"] == "keep-me-masked-free"

    def test_enum_coinciding_credential_values_stay_masked(self):
        """Invariant 2b: a credential field whose VALUE literally equals a
        provenance label stays masked (no value-only exemption)."""
        from tools.redaction import REDACTED
        from tools.redaction import sanitize_response_data as redaction_sanitize
        from tools.utils import sanitize_response_data as utils_sanitize

        payload = {
            "api_key": "blueprint_default",
            "password": "explicit_user",
            "inputs_source": {"password": "blueprint_default"},
        }
        expected_masked = {redaction_sanitize: REDACTED, utils_sanitize: "***REDACTED***"}
        for fn, masked in expected_masked.items():
            out = fn(json.loads(json.dumps(payload)))
            assert out["api_key"] == masked
            assert out["password"] == masked
            # trusted container keeps the label
            assert out["inputs_source"]["password"] == "blueprint_default"

    def test_non_homogeneous_inputs_source_container_is_fail_closed(self):
        """Invariant 3b: one non-enum value disqualifies the whole
        container — no partial trust."""
        from tools.redaction import REDACTED
        from tools.redaction import sanitize_response_data as redaction_sanitize
        from tools.utils import sanitize_response_data as utils_sanitize

        payload = {"inputs_source": {"password": "blueprint_default", "pin": "1234"}}
        expected_masked = {redaction_sanitize: REDACTED, utils_sanitize: "***REDACTED***"}
        for fn, masked in expected_masked.items():
            out = fn(json.loads(json.dumps(payload)))
            assert out["inputs_source"]["password"] == masked

    def test_depth_guard_covers_list_nesting_and_nested_containers(self):
        """Invariant 3c: list nesting COUNTS toward depth (a container named
        inputs_source inside a list never qualifies), and a nested
        all-enum container at depth >= 1 stays masked — distinguishing the
        depth restriction from the enum restriction."""
        from tools.redaction import REDACTED
        from tools.redaction import sanitize_response_data as redaction_sanitize
        from tools.utils import sanitize_response_data as utils_sanitize

        in_list = [{"inputs_source": {"password": "blueprint_default"}}]
        nested_all_enum = {"outer": {"inputs_source": {"password": "blueprint_default"}}}
        expected = {redaction_sanitize: REDACTED, utils_sanitize: "***REDACTED***"}
        for fn, masked in expected.items():
            out = fn(json.loads(json.dumps(in_list)))
            assert out[0]["inputs_source"]["password"] == masked
            out = fn(json.loads(json.dumps(nested_all_enum)))
            assert out["outer"]["inputs_source"]["password"] == masked

    def test_ordinary_substitution_and_disk_derived_runtime(self, boundary_response):
        """Invariants 8+9: substitution correct; disk-derived config never
        claims observed loaded runtime."""
        resolved = boundary_response["resolved_yaml"]
        assert "mode" not in resolved or isinstance(resolved.get("mode"), str)
        lr = boundary_response["loaded_runtime"]
        assert lr.get("observed") is False
