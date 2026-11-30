"""Tests for owner/source evidence classification."""

from tools.orphan_evidence import (
    REFERENCE_CANDIDATE,
    REGISTRY_ORPHAN_CANDIDATE,
    REGISTRY_ORPHAN_EVIDENCED,
    RuntimeEvidence,
    classify_registry_entity,
    resolve_owner_identity,
    source_coverage_complete,
    stable_finding_id,
)

COVERAGE = {
    "configuration_yaml": "SCANNED",
    "automations_yaml": "NOT_PRESENT",
    "scripts_yaml": "NOT_PRESENT",
    "scenes_yaml": "NOT_PRESENT",
    "packages": "NOT_PRESENT",
    "templates": "NOT_PRESENT",
    "dashboards_ui": "SCANNED",
    "blueprint_instances": "NOT_PRESENT",
}

NO_ENTITIES_IN_RUNTIME = RuntimeEvidence(states={}, defined_ids={})


def classify(
    entity,
    entry_states=None,
    runtime=None,
    referenced=frozenset(),
    entry_states_complete=True,
    **kwargs,
):
    """Classify one unreferenced registry entity under the given evidence."""
    return classify_registry_entity(
        entity["entity_id"],
        entity,
        {},
        set(referenced),
        [],
        COVERAGE,
        entry_states,
        runtime,
        entry_states_complete,
        **kwargs,
    )


def test_referenced_entity_is_not_an_orphan_candidate():
    entity = {"entity_id": "sun.sun", "config_entry_id": "entry_sun"}

    finding, _owner, _reasons = classify(
        entity, {"entry_sun": "loaded"}, NO_ENTITIES_IN_RUNTIME, referenced={"sun.sun"}
    )

    assert finding == REFERENCE_CANDIDATE


def test_missing_config_entry_alone_is_not_evidence():
    # An owner missing from the API list, with the runtime unavailable to confirm
    # it, is not proof: the absence could still be contradicted by a live entity.
    entity = {"entity_id": "sensor.stale", "config_entry_id": "entry_removed"}

    finding, _owner, reasons = classify(entity, {}, RuntimeEvidence(states=None, defined_ids={}))

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["RUNTIME_STATE_UNAVAILABLE"]


def test_missing_config_entry_confirmed_by_runtime_absence_is_evidenced():
    entity = {"entity_id": "sensor.stale", "config_entry_id": "entry_removed"}

    finding, owner, reasons = classify(entity, {}, NO_ENTITIES_IN_RUNTIME)

    assert finding == REGISTRY_ORPHAN_EVIDENCED
    assert owner.config_entry_id == "entry_removed"
    assert reasons == ["OWNER_CONFIG_ENTRY_ABSENT"]


def test_missing_config_entry_contradicted_by_live_entity_stays_candidate():
    entity = {"entity_id": "sensor.stale", "config_entry_id": "entry_removed"}
    runtime = RuntimeEvidence(
        states={"sensor.stale": {"state": "unavailable", "attributes": {}}},
        defined_ids={},
    )

    finding, _owner, reasons = classify(entity, {}, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["RUNTIME_ENTITY_PRESENT"]


def test_owner_without_loaded_runtime_is_evidenced():
    entity = {"entity_id": "sensor.dormant", "config_entry_id": "entry_dormant"}

    for state in ("not_loaded", "setup_error", "failed", "migration_error"):
        finding, _owner, reasons = classify(entity, {"entry_dormant": state})
        assert finding == REGISTRY_ORPHAN_EVIDENCED
        assert reasons == [f"OWNER_CONFIG_ENTRY_{state.upper()}"], state


def test_loaded_owner_keeps_unreferenced_entity_as_candidate():
    entity = {"entity_id": "sensor.live", "config_entry_id": "entry_loaded"}

    finding, _owner, reasons = classify(entity, {"entry_loaded": "loaded"})

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["RUNTIME_STATE_UNAVAILABLE", "OWNER_CONFIG_ENTRY_LOADED"]


def test_transitional_owner_states_remain_candidates():
    entity = {"entity_id": "sensor.retrying", "config_entry_id": "entry_retry"}

    for state in ("setup_retry", "setup_in_progress", "unload_in_progress"):
        finding, _owner, reasons = classify(entity, {"entry_retry": state})
        assert finding == REGISTRY_ORPHAN_CANDIDATE
        assert reasons == ["RUNTIME_STATE_UNAVAILABLE", f"OWNER_CONFIG_ENTRY_{state.upper()}"]


def test_unavailable_owner_api_never_promotes_candidate():
    entity = {"entity_id": "sensor.unknown", "config_entry_id": "entry_unknown"}

    finding, _owner, reasons = classify(entity, None, NO_ENTITIES_IN_RUNTIME)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["CONFIG_ENTRY_API_UNAVAILABLE"]


def test_entity_the_runtime_marks_restored_is_evidenced_with_a_loaded_owner():
    entity = {"entity_id": "sensor.zombie", "config_entry_id": "entry_loaded"}
    runtime = RuntimeEvidence(
        states={
            "sensor.zombie": {"state": "unavailable", "attributes": {"restored": True}},
            "sensor.healthy": {"state": "on", "attributes": {"restored": False}},
        },
        defined_ids={},
    )

    finding, _owner, reasons = classify(entity, {"entry_loaded": "loaded"}, runtime)

    assert finding == REGISTRY_ORPHAN_EVIDENCED
    assert reasons == ["ENTITY_RESTORED_BY_RUNTIME"]

    healthy = {"entity_id": "sensor.healthy", "config_entry_id": "entry_loaded"}
    finding, _owner, reasons = classify(healthy, {"entry_loaded": "loaded"}, runtime)
    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["RUNTIME_ENTITY_PRESENT", "OWNER_CONFIG_ENTRY_LOADED"]


def test_defined_automation_is_not_a_registry_orphan():
    entity = {"entity_id": "automation.evening", "platform": "automation", "unique_id": "auto1"}
    runtime = RuntimeEvidence(states={}, defined_ids={"automation": frozenset({"auto1"})})

    finding, _owner, reasons = classify(entity, None, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["SOURCE_DEFINITION_PRESENT"]


def test_automation_without_definition_or_runtime_is_evidenced():
    entity = {"entity_id": "automation.ghost", "platform": "automation", "unique_id": "ghost"}
    runtime = RuntimeEvidence(states={}, defined_ids={"automation": frozenset({"auto1"})})

    finding, _owner, reasons = classify(entity, None, runtime)

    assert finding == REGISTRY_ORPHAN_EVIDENCED
    assert reasons == ["AUTOMATION_SOURCE_DEFINITION_ABSENT"]


def test_automation_created_in_the_ui_is_backed_by_runtime_not_by_yaml():
    entity = {"entity_id": "automation.ui_made", "platform": "automation", "unique_id": "ui_made"}
    runtime = RuntimeEvidence(
        states={"automation.ui_made": {"state": "on", "attributes": {}}},
        defined_ids={"automation": frozenset({"auto1"})},
    )

    finding, _owner, reasons = classify(entity, None, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["RUNTIME_ENTITY_PRESENT"]


def test_missing_definition_needs_runtime_confirmation():
    entity = {"entity_id": "automation.ghost", "platform": "automation", "unique_id": "ghost"}
    runtime = RuntimeEvidence(states=None, defined_ids={"automation": frozenset()})

    finding, _owner, reasons = classify(entity, None, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["RUNTIME_STATE_UNAVAILABLE"]


def test_entity_without_owner_identity_is_a_candidate():
    entity = {"entity_id": "sensor.legacy"}

    finding, _owner, reasons = classify(entity, None, NO_ENTITIES_IN_RUNTIME)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["OWNER_IDENTITY_UNATTRIBUTED"]


def test_incomplete_source_coverage_blocks_every_stronger_class():
    entity = {"entity_id": "sensor.stale", "config_entry_id": "entry_removed"}
    partial = {**COVERAGE, "packages": "PARTIAL"}

    finding, _owner, reasons = classify_registry_entity(
        "sensor.stale", entity, {}, set(), [], partial, {}, NO_ENTITIES_IN_RUNTIME
    )

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["INCOMPLETE_SOURCE_COVERAGE"]


def test_dynamic_reference_blocks_complete_coverage():
    assert source_coverage_complete(COVERAGE, ["sensor.runtime"]) is False
    assert source_coverage_complete(COVERAGE, []) is True


def test_unresolved_dynamic_source_blocks_complete_coverage():
    # The audit reports an unresolved dynamic-reference source class when a
    # template computes its entity id; that class blocks every stronger verdict.
    assert source_coverage_complete({**COVERAGE, "dynamic_references": "UNRESOLVED"}, []) is False
    assert source_coverage_complete({**COVERAGE, "dynamic_references": "SCANNED"}, []) is True


def test_finding_identity_is_scoped_to_owner_not_config_path():
    first = stable_finding_id(REGISTRY_ORPHAN_EVIDENCED, "sensor.shared", "entry_a")
    second = stable_finding_id(REGISTRY_ORPHAN_EVIDENCED, "sensor.shared", "entry_b")

    assert first != second
    assert first == stable_finding_id(REGISTRY_ORPHAN_EVIDENCED, "sensor.shared", "entry_a")


def test_disabled_entity_is_never_evidenced():
    # A disabled entity has no state object by design, so its absence from the
    # runtime and from the scanned definitions says nothing about its owner.
    entity = {
        "entity_id": "automation.paused",
        "platform": "automation",
        "unique_id": "paused",
        "disabled_by": "user",
    }
    runtime = RuntimeEvidence(states={}, defined_ids={"automation": frozenset({"auto1"})})

    finding, _owner, reasons = classify(entity, None, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["ENTITY_DISABLED"]


def test_entity_of_a_disabled_config_entry_is_never_evidenced():
    entity = {"entity_id": "sensor.dormant", "config_entry_id": "entry_off"}
    runtime = RuntimeEvidence(
        states={}, defined_ids={}, disabled_owner_ids=frozenset({"entry_off"})
    )

    finding, _owner, reasons = classify(entity, {"entry_off": "not_loaded"}, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["OWNER_CONFIG_ENTRY_DISABLED"]


def test_disabled_owner_overrides_restored_evidence():
    entity = {"entity_id": "sensor.dormant", "config_entry_id": "entry_off"}
    runtime = RuntimeEvidence(
        states={"sensor.dormant": {"state": "unavailable", "attributes": {"restored": True}}},
        defined_ids={},
        disabled_owner_ids=frozenset({"entry_off"}),
    )

    finding, _owner, reasons = classify(entity, {"entry_off": "not_loaded"}, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["OWNER_CONFIG_ENTRY_DISABLED"]


def test_failed_unload_does_not_prove_the_owner_is_absent():
    # Unloading failed, so the owner was never shown to have stopped.
    entity = {"entity_id": "sensor.stuck", "config_entry_id": "entry_stuck"}

    finding, _owner, reasons = classify(
        entity, {"entry_stuck": "failed_unload"}, NO_ENTITIES_IN_RUNTIME
    )

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["OWNER_CONFIG_ENTRY_FAILED_UNLOAD"]


def test_live_entity_blocks_promotion_under_a_not_loaded_owner():
    entity = {"entity_id": "sensor.alive", "config_entry_id": "entry_off"}
    runtime = RuntimeEvidence(
        states={"sensor.alive": {"state": "on", "attributes": {}}}, defined_ids={}
    )

    finding, _owner, reasons = classify(entity, {"entry_off": "not_loaded"}, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["OWNER_CONFIG_ENTRY_NOT_LOADED", "RUNTIME_ENTITY_PRESENT"]


def test_source_definition_blocks_promotion_under_an_absent_owner():
    entity = {
        "entity_id": "automation.defined",
        "platform": "automation",
        "unique_id": "auto1",
        "config_entry_id": "entry_off",
    }
    runtime = RuntimeEvidence(states={}, defined_ids={"automation": frozenset({"auto1"})})

    for owner_state in ("not_loaded", "failed"):
        finding, _owner, reasons = classify(entity, {"entry_off": owner_state}, runtime)

        assert finding == REGISTRY_ORPHAN_CANDIDATE
        assert reasons == [
            f"OWNER_CONFIG_ENTRY_{owner_state.upper()}",
            "SOURCE_DEFINITION_PRESENT",
        ]


def test_transitional_owner_blocks_restored_evidence():
    entity = {"entity_id": "sensor.zombie", "config_entry_id": "entry_retry"}
    runtime = RuntimeEvidence(
        states={"sensor.zombie": {"state": "unavailable", "attributes": {"restored": True}}},
        defined_ids={},
    )

    finding, _owner, reasons = classify(entity, {"entry_retry": "setup_retry"}, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["ENTITY_RESTORED_BY_RUNTIME", "OWNER_CONFIG_ENTRY_SETUP_RETRY"]


def test_degraded_states_read_cannot_confirm_absence():
    degraded = RuntimeEvidence(states={}, defined_ids={}, states_complete=False)
    stale = {"entity_id": "sensor.stale", "config_entry_id": "entry_removed"}

    finding, _owner, reasons = classify(stale, {}, degraded)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["RUNTIME_STATE_UNAVAILABLE"]

    # An explicit owner state does not depend on the runtime.
    dormant = {"entity_id": "sensor.dormant", "config_entry_id": "entry_off"}
    finding, _owner, reasons = classify(dormant, {"entry_off": "not_loaded"}, degraded)
    assert finding == REGISTRY_ORPHAN_EVIDENCED
    assert reasons == ["OWNER_CONFIG_ENTRY_NOT_LOADED"]


def test_degraded_config_entry_read_cannot_confirm_an_absent_owner():
    entity = {"entity_id": "sensor.stale", "config_entry_id": "entry_removed"}

    finding, _owner, reasons = classify(
        entity, {}, NO_ENTITIES_IN_RUNTIME, entry_states_complete=False
    )

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["CONFIG_ENTRY_API_DEGRADED"]


def test_unknown_disabled_status_blocks_not_loaded_evidence():
    entity = {"entity_id": "sensor.dormant", "config_entry_id": "entry_off"}
    runtime = RuntimeEvidence(states={}, defined_ids={}, disabled_owners_known=False)

    finding, _owner, reasons = classify(entity, {"entry_off": "not_loaded"}, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["OWNER_DISABLED_STATUS_UNKNOWN"]

    # A failed setup is not a disabled owner, whatever the registry says.
    finding, _owner, reasons = classify(entity, {"entry_off": "setup_error"}, runtime)
    assert finding == REGISTRY_ORPHAN_EVIDENCED
    assert reasons == ["OWNER_CONFIG_ENTRY_SETUP_ERROR"]


def test_restored_entity_with_unknown_disabled_owner_stays_candidate():
    entity = {"entity_id": "sensor.dormant", "config_entry_id": "entry_off"}
    runtime = RuntimeEvidence(
        states={"sensor.dormant": {"attributes": {"restored": True}}},
        defined_ids={},
        disabled_owners_known=False,
    )

    finding, _owner, reasons = classify(entity, {"entry_off": "not_loaded"}, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["ENTITY_RESTORED_BY_RUNTIME", "OWNER_DISABLED_STATUS_UNKNOWN"]


def test_restored_entity_with_unavailable_owner_api_stays_candidate():
    entity = {"entity_id": "sensor.zombie", "config_entry_id": "entry_unknown"}
    runtime = RuntimeEvidence(
        states={"sensor.zombie": {"attributes": {"restored": True}}},
        defined_ids={},
    )

    finding, _owner, reasons = classify(entity, None, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["ENTITY_RESTORED_BY_RUNTIME", "CONFIG_ENTRY_API_UNAVAILABLE"]


def test_restored_entity_omitted_from_degraded_owner_read_stays_candidate():
    entity = {"entity_id": "sensor.zombie", "config_entry_id": "entry_unknown"}
    runtime = RuntimeEvidence(
        states={"sensor.zombie": {"attributes": {"restored": True}}},
        defined_ids={},
    )

    finding, _owner, reasons = classify(entity, {}, runtime, entry_states_complete=False)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["ENTITY_RESTORED_BY_RUNTIME", "CONFIG_ENTRY_API_DEGRADED"]


def test_unknown_state_id_blocks_positive_owner_evidence():
    entity = {"entity_id": "sensor.unknown", "config_entry_id": "entry_failed"}
    runtime = RuntimeEvidence(
        states={},
        defined_ids={},
        states_complete=False,
        unknown_state_ids=frozenset({"sensor.unknown"}),
    )

    finding, _owner, reasons = classify(entity, {"entry_failed": "setup_error"}, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["OWNER_CONFIG_ENTRY_SETUP_ERROR", "RUNTIME_STATE_ID_UNKNOWN"]


def test_restored_entity_with_conflicting_owner_rows_stays_candidate():
    entity = {"entity_id": "sensor.zombie", "config_entry_id": "entry_unknown"}
    runtime = RuntimeEvidence(
        states={"sensor.zombie": {"attributes": {"restored": True}}},
        defined_ids={},
    )

    finding, _owner, reasons = classify(
        entity,
        {"entry_unknown": "not_loaded"},
        runtime,
        entry_states_complete=False,
    )

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["ENTITY_RESTORED_BY_RUNTIME", "CONFIG_ENTRY_API_DEGRADED"]


def test_restored_entity_with_unknown_owner_state_stays_candidate():
    entity = {"entity_id": "sensor.zombie", "config_entry_id": "entry_unknown"}
    runtime = RuntimeEvidence(
        states={"sensor.zombie": {"attributes": {"restored": True}}},
        defined_ids={},
    )

    finding, _owner, reasons = classify(entity, {"entry_unknown": "new_state"}, runtime)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["ENTITY_RESTORED_BY_RUNTIME", "OWNER_CONFIG_ENTRY_STATE_UNKNOWN"]


def test_malformed_direct_owner_link_does_not_fall_back_to_a_device():
    entity = {
        "entity_id": "sensor.padded",
        "config_entry_id": " entry_a ",
        "device_id": "device_shared",
    }
    devices = {"device_shared": {"config_entries": ["entry_b"]}}

    owner = resolve_owner_identity(entity, devices)

    assert owner.kind == "unattributed"
    assert owner.config_entry_id is None


def test_unavailable_device_registry_blocks_device_owned_promotion():
    entity = {
        "entity_id": "light.office",
        "device_id": "device_shared",
        "platform": "light",
        "unique_id": "office",
    }
    runtime = RuntimeEvidence(
        states={"light.office": {"attributes": {"restored": True}}},
        defined_ids={},
    )

    finding, _owner, reasons = classify(entity, None, runtime, devices_available=False)

    assert finding == REGISTRY_ORPHAN_CANDIDATE
    assert reasons == ["DEVICE_REGISTRY_UNAVAILABLE"]


def test_device_owned_entity_still_classifies_with_an_available_registry():
    entity = {
        "entity_id": "light.office",
        "device_id": "device_shared",
        "platform": "light",
        "unique_id": "office",
    }
    runtime = RuntimeEvidence(
        states={"light.office": {"attributes": {"restored": True}}},
        defined_ids={},
    )

    finding, _owner, _reasons = classify(entity, None, runtime, devices_available=True)

    assert finding == REGISTRY_ORPHAN_EVIDENCED


def test_wrong_typed_direct_owner_link_does_not_fall_back_to_a_device():
    entity = {
        "entity_id": "sensor.wrong_type",
        "config_entry_id": 123,
        "device_id": "device_shared",
    }
    devices = {"device_shared": {"config_entries": ["entry_b"]}}

    owner = resolve_owner_identity(entity, devices)

    assert owner.kind == "unattributed"
    assert owner.config_entry_id is None


def test_padded_entity_owner_link_is_unattributed():
    entity = {"entity_id": "sensor.padded", "config_entry_id": " entry_a "}
    devices = {"device_shared": {"config_entries": [" entry_a "]}}

    owner = resolve_owner_identity(entity, devices)

    assert owner.kind == "unattributed"
    assert owner.config_entry_id is None


def test_device_owner_requires_every_config_entry_to_be_usable():
    entity = {"entity_id": "sensor.shared", "device_id": "device_shared"}
    devices = {
        "device_shared": {"config_entries": ["entry_a", None]},
    }

    owner = resolve_owner_identity(entity, devices)

    assert owner.kind == "unattributed"
    assert owner.config_entry_id is None


def test_device_owner_accepts_a_valid_singleton_config_entry():
    entity = {"entity_id": "sensor.shared", "device_id": "device_shared"}
    devices = {
        "device_shared": {"config_entries": ["entry_a"]},
    }

    owner = resolve_owner_identity(entity, devices)

    assert owner.kind == "device_config_entry"
    assert owner.config_entry_id == "entry_a"
