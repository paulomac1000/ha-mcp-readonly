"""Tests for owner/source evidence classification."""

from tools.orphan_evidence import (
    REFERENCE_CANDIDATE,
    REGISTRY_ORPHAN_CANDIDATE,
    REGISTRY_ORPHAN_EVIDENCED,
    classify_registry_entity,
    source_coverage_complete,
    stable_finding_id,
)

COVERAGE = {
    "automations_yaml": "NOT_PRESENT",
    "scripts_yaml": "NOT_PRESENT",
    "scenes_yaml": "NOT_PRESENT",
    "packages": "NOT_PRESENT",
    "templates": "NOT_PRESENT",
    "dashboards_ui": "SCANNED",
    "blueprint_instances": "NOT_PRESENT",
}


def test_referenced_entity_is_not_an_orphan_candidate():
    entity = {"entity_id": "sun.sun", "config_entry_id": "entry_sun"}

    finding, _owner, _reasons = classify_registry_entity(
        "sun.sun", entity, {}, {"sun.sun"}, [], COVERAGE, {"entry_sun": "loaded"}
    )

    assert finding == REFERENCE_CANDIDATE


def test_missing_config_entry_with_complete_coverage_is_evidenced():
    entity = {"entity_id": "sensor.stale", "config_entry_id": "entry_removed"}

    finding, owner, reasons = classify_registry_entity(
        "sensor.stale", entity, {}, set(), [], COVERAGE, {}
    )

    assert finding == REGISTRY_ORPHAN_EVIDENCED
    assert owner.config_entry_id == "entry_removed"
    assert reasons == ["CONFIG_ENTRY_ABSENT_FROM_API"]


def test_loaded_owner_keeps_unreferenced_entity_as_candidate():
    entity = {"entity_id": "sensor.live", "config_entry_id": "entry_loaded"}

    finding, _owner, reasons = classify_registry_entity(
        "sensor.live", entity, {}, set(), [], COVERAGE, {"entry_loaded": "loaded"}
    )

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["CONFIG_ENTRY_STATE_LOADED"]


def test_unavailable_owner_api_never_promotes_candidate():
    entity = {"entity_id": "sensor.unknown", "config_entry_id": "entry_unknown"}

    finding, _owner, reasons = classify_registry_entity(
        "sensor.unknown", entity, {}, set(), [], COVERAGE, None
    )

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["CONFIG_ENTRY_API_UNAVAILABLE"]


def test_dynamic_reference_blocks_complete_coverage():
    assert source_coverage_complete(COVERAGE, ["sensor.runtime"]) is False
    assert source_coverage_complete(COVERAGE, []) is True


def test_finding_identity_is_scoped_to_owner_not_config_path():
    first = stable_finding_id(REGISTRY_ORPHAN_EVIDENCED, "sensor.shared", "entry_a")
    second = stable_finding_id(REGISTRY_ORPHAN_EVIDENCED, "sensor.shared", "entry_b")

    assert first != second
    assert first == stable_finding_id(REGISTRY_ORPHAN_EVIDENCED, "sensor.shared", "entry_a")
