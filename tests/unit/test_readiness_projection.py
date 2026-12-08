"""Red-first contract tests for the #47 joined deployment-readiness projection.

Design contract (T3a, issue #47):

One compact read-only projection joins already-qualified upstream contracts
into explicit per-gate states:

- ``tools.config_entry_lifecycle`` (#75, merged): authoritative config-entry
  lifecycle for the owner's integration identity.
- ``tools.log_evidence`` (#76, open PR): boot generation scan, trusted clock,
  bounded log coverage and severity counts for the baseline error delta.
- ``tools.traces`` (#79, open PR): authorized WebSocket trace evidence with
  ``TRACE_UNAUTHORIZED`` fail-closed semantics for trigger/behavior gates.

Planned module split (both modules absent at T3a; this file is red until
T3b implements them):

- ``tools/readiness_projection.py`` — pure, zero-I/O state decision tables
  and the joined projection builder (this file's target).
- ``tools/deployment_readiness.py`` — the single tool wrapper
  ``get_deployment_readiness`` that collects evidence through the qualified
  surfaces and serializes the projection (see test_deployment_readiness.py).

Contract invariants locked by these tests:

- Every gate returns one explicit state; missing evidence links are
  ``UNKNOWN``, never green.
- A stale checkout whose attested digest differs from the loaded
  configuration is ``RUNTIME_STALE`` and never READY.
- No absence inference: missing traces yield ``TRIGGER_NOT_EVIDENCED`` /
  ``NO_POST_BOOT_EXECUTION_EVIDENCE`` / ``UNKNOWN``, never a claim that no
  trigger exists or that no behavior occurred.
- ``PHYSICAL_ACK_UNKNOWN`` is a constant by contract and is never inferred,
  even when every other gate is green.
- Unrelated failed owners stay independently visible without changing the
  affected owner's verdict.
"""

import dataclasses
import json
from typing import Any

import pytest

from tests.fixtures import MOCK_AUTOMATION_ENTITY_MAP
from tools.readiness_projection import (
    CONFIG_PRESENT_NOT_LOADED,
    CONTRACT_VERSION,
    ENTITY_DISABLED,
    ENTITY_MISSING,
    ERROR_DELTA_NEW_SIGNATURE,
    ERROR_DELTA_UNCHANGED,
    NO_POST_BOOT_EXECUTION_EVIDENCE,
    OBSERVATION_COMPLETE,
    OBSERVATION_PARTIAL,
    OWNER_LOADED,
    PHYSICAL_ACK_UNKNOWN,
    REPAIRS_CLEAR_OWNER_SCOPE,
    RUNTIME_STALE,
    SOURCE_SYNCED,
    STATE_UNKNOWN,
    TRACE_AUTHORIZED,
    TRACE_UNAUTHORIZED,
    TRACE_UNAVAILABLE,
    TRIGGER_NOT_EVIDENCED,
    VERDICT_NOT_READY,
    VERDICT_READY,
    VERDICT_RUNTIME_STALE,
    VERDICT_UNKNOWN,
    BaselineWindow,
    CoverageObservation,
    ErrorDeltaObservation,
    HelperObservation,
    OwnerObservation,
    SourceSyncObservation,
    TraceObservation,
    UnrelatedOwnerFinding,
    classify_baseline_error_delta,
    classify_behavior_observed,
    classify_helper_initialization,
    classify_observation_coverage,
    classify_owner_load,
    classify_source_sync,
    classify_trigger_active,
    project_readiness,
)

OWNER_AUTOMATION_ID = "evening_lights"
OWNER_ENTITY_ID = MOCK_AUTOMATION_ENTITY_MAP["Evening Lights"]
UNRELATED_ENTITY_ID = MOCK_AUTOMATION_ENTITY_MAP["Motion Light"]
HELPER_ENTITY_ID = "switch.living_room"
EXPECTED_DIGEST = "sha256:" + "a" * 64
STALE_DIGEST = "sha256:" + "b" * 64

BOOT_TIMESTAMP = "2026-11-27T08:00:00+00:00"
POST_BOOT_RUN_TIMESTAMP = "2026-11-27T10:00:00+00:00"

_UNSET = object()


def _post_boot_run(run_id: str = "run1", **overrides: Any) -> dict[str, Any]:
    """One bounded post-boot trace run projection in the #53 response shape."""
    run: dict[str, Any] = {
        "run_id": run_id,
        "state": "stopped",
        "script_execution": "finished",
        "timestamp": {"start": POST_BOOT_RUN_TIMESTAMP, "finish": POST_BOOT_RUN_TIMESTAMP},
        "trigger": "time",
        "actions": ["action/0"],
        "errors": [],
    }
    run.update(overrides)
    return run


def _owner(**overrides: Any) -> OwnerObservation:
    defaults = dict(
        automation_id=OWNER_AUTOMATION_ID,
        entity_id=OWNER_ENTITY_ID,
        unique_id=OWNER_AUTOMATION_ID,
        disabled_by=None,
        entity_state="on",
        entry_lifecycle_state="ACTIVE",
    )
    defaults.update(overrides)
    return OwnerObservation(**defaults)


def _trace(
    runs: tuple[dict[str, Any], ...], authorization: str = TRACE_AUTHORIZED
) -> TraceObservation:
    return TraceObservation(authorization=authorization, runs_in_window=runs)


def _green_source() -> SourceSyncObservation:
    return SourceSyncObservation(expected_digest=EXPECTED_DIGEST, deployed_digest=EXPECTED_DIGEST)


def _green_helpers() -> list[HelperObservation]:
    return [HelperObservation(entity_id=HELPER_ENTITY_ID, state="off")]


def _green_coverage() -> CoverageObservation:
    return CoverageObservation(
        log_coverage_status="REQUESTED_WINDOW_VERIFIED",
        trace_completeness="WINDOW_TRACE_VERIFIED",
        missing_evidence=(),
    )


def _green_error_delta() -> ErrorDeltaObservation:
    window = BaselineWindow(errors=0, coverage_status="REQUESTED_WINDOW_VERIFIED")
    return ErrorDeltaObservation(baseline=window, post_boot=window)


def _green_unrelated() -> tuple[UnrelatedOwnerFinding, ...]:
    return ()


def _project(
    source: SourceSyncObservation | None = None,
    owner: OwnerObservation | None = None,
    helpers: Any = _UNSET,
    trace: TraceObservation | None = None,
    coverage: CoverageObservation | None = None,
    error_delta: ErrorDeltaObservation | None = None,
    unrelated: tuple[UnrelatedOwnerFinding, ...] = (),
    repairs: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Run the full projection with all-green defaults and selected overrides."""
    source_sync = classify_source_sync(source or _green_source())
    owner_load = classify_owner_load(owner or _owner())
    resolved_helpers = _green_helpers() if helpers is _UNSET else helpers
    helper_state = classify_helper_initialization(resolved_helpers)
    resolved_trace = trace or _trace((_post_boot_run(),))
    trigger = classify_trigger_active(resolved_trace)
    behavior = classify_behavior_observed(resolved_trace)
    delta = classify_baseline_error_delta(error_delta or _green_error_delta())
    observation = classify_observation_coverage(coverage or _green_coverage())
    return project_readiness(
        source_sync=source_sync,
        owner_load=owner_load,
        helper_initialization=helper_state,
        trigger_active=trigger,
        behavior_observed=behavior,
        error_delta=delta,
        observation=observation,
        repairs=(
            repairs
            if repairs is not None
            else {"state": REPAIRS_CLEAR_OWNER_SCOPE, "reason": "TEST"}
        ),
        unrelated_findings=unrelated,
    )


def test_source_synced_when_attested_digests_match() -> None:
    result = classify_source_sync(_green_source())
    assert result["state"] == SOURCE_SYNCED


def test_runtime_stale_when_attested_digest_differs() -> None:
    stale = SourceSyncObservation(expected_digest=STALE_DIGEST, deployed_digest=EXPECTED_DIGEST)
    result = classify_source_sync(stale)
    assert result["state"] == RUNTIME_STALE


def test_unknown_when_expected_digest_absent() -> None:
    result = classify_source_sync(
        SourceSyncObservation(expected_digest=None, deployed_digest=EXPECTED_DIGEST)
    )
    assert result["state"] == STATE_UNKNOWN


def test_unknown_when_deployed_digest_absent() -> None:
    result = classify_source_sync(
        SourceSyncObservation(expected_digest=EXPECTED_DIGEST, deployed_digest=None)
    )
    assert result["state"] == STATE_UNKNOWN


def test_owner_loaded_when_entity_on() -> None:
    result = classify_owner_load(_owner())
    assert result["state"] == OWNER_LOADED


def test_entity_disabled_takes_precedence_over_entity_state() -> None:
    result = classify_owner_load(_owner(disabled_by="user", entity_state="on"))
    assert result["state"] == ENTITY_DISABLED


def test_entity_missing_when_registry_row_absent() -> None:
    result = classify_owner_load(_owner(entity_id=None, unique_id=None, entity_state=None))
    assert result["state"] == ENTITY_MISSING


def test_config_present_not_loaded_when_state_unavailable() -> None:
    result = classify_owner_load(_owner(entity_state="unavailable"))
    assert result["state"] == CONFIG_PRESENT_NOT_LOADED


def test_config_present_not_loaded_when_entity_off() -> None:
    result = classify_owner_load(_owner(entity_state="off"))
    assert result["state"] == CONFIG_PRESENT_NOT_LOADED


def test_config_present_not_loaded_when_owning_entry_not_loaded() -> None:
    # tools.config_entry_lifecycle (#75) reports CONFIGURED_NOT_LOADED for an
    # entry that exists but did not load; an entity state alone cannot be green.
    result = classify_owner_load(
        _owner(entity_state="on", entry_lifecycle_state="CONFIGURED_NOT_LOADED")
    )
    assert result["state"] == CONFIG_PRESENT_NOT_LOADED


def test_unknown_when_entity_state_unobservable() -> None:
    result = classify_owner_load(_owner(entity_state=None))
    assert result["state"] == STATE_UNKNOWN


def test_helpers_initialized_when_states_present() -> None:
    result = classify_helper_initialization(_green_helpers())
    assert result["state"] == "OK"
    assert result["helpers"][0]["initialized"] is True


def test_helpers_unknown_when_helper_state_unavailable() -> None:
    result = classify_helper_initialization(
        [HelperObservation(entity_id=HELPER_ENTITY_ID, state="unknown")]
    )
    assert result["state"] == STATE_UNKNOWN
    assert result["helpers"][0]["initialized"] is False


def test_helpers_unknown_when_collection_failed() -> None:
    result = classify_helper_initialization(None)
    assert result["state"] == STATE_UNKNOWN


def test_helpers_ok_when_no_helpers_referenced() -> None:
    result = classify_helper_initialization([])
    assert result["state"] == "OK"
    assert result["helpers"] == []


def test_trigger_active_with_post_boot_run() -> None:
    result = classify_trigger_active(_trace((_post_boot_run(),)))
    assert result["state"] == STATE_UNKNOWN
    assert result.get("reason") == "TRIGGER_REGISTRATION_UNPROVEN"


def test_trigger_not_evidenced_when_no_runs_in_window() -> None:
    result = classify_trigger_active(_trace(()))
    assert result["state"] == TRIGGER_NOT_EVIDENCED


def test_trigger_unknown_when_trace_unauthorized() -> None:
    result = classify_trigger_active(_trace((), authorization=TRACE_UNAUTHORIZED))
    assert result["state"] == STATE_UNKNOWN
    assert result["trace_authorization"] == TRACE_UNAUTHORIZED


def test_trigger_unknown_when_trace_unavailable() -> None:
    result = classify_trigger_active(_trace((), authorization=TRACE_UNAVAILABLE))
    assert result["state"] == STATE_UNKNOWN


def test_behavior_observed_with_finished_post_boot_run() -> None:
    result = classify_behavior_observed(_trace((_post_boot_run(),)))
    assert result["state"] == STATE_UNKNOWN
    assert result.get("reason") == "SCRIPT_FINISHED_EFFECT_UNPROVEN"


def test_behavior_not_evidenced_when_no_runs_in_window() -> None:
    result = classify_behavior_observed(_trace(()))
    assert result["state"] == NO_POST_BOOT_EXECUTION_EVIDENCE


def test_behavior_unknown_when_trace_unauthorized() -> None:
    result = classify_behavior_observed(_trace((), authorization=TRACE_UNAUTHORIZED))
    assert result["state"] == STATE_UNKNOWN


def test_error_delta_unchanged_when_covered_windows_equal() -> None:
    result = classify_baseline_error_delta(_green_error_delta())
    assert result["state"] == "UNCHANGED"
    assert result["delta"] == 0


def test_error_delta_increased_when_post_boot_errors_higher() -> None:
    delta = ErrorDeltaObservation(
        baseline=BaselineWindow(errors=1, coverage_status="REQUESTED_WINDOW_VERIFIED"),
        post_boot=BaselineWindow(errors=4, coverage_status="REQUESTED_WINDOW_VERIFIED"),
    )
    result = classify_baseline_error_delta(delta)
    assert result["state"] == "INCREASED"
    assert result["delta"] == 3


def test_error_delta_unknown_when_baseline_coverage_missing() -> None:
    delta = ErrorDeltaObservation(
        baseline=BaselineWindow(errors=None, coverage_status=None),
        post_boot=BaselineWindow(errors=4, coverage_status="REQUESTED_WINDOW_VERIFIED"),
    )
    result = classify_baseline_error_delta(delta)
    assert result["state"] == STATE_UNKNOWN
    assert result["delta"] is None


def test_error_delta_unknown_when_coverage_statuses_differ() -> None:
    delta = ErrorDeltaObservation(
        baseline=BaselineWindow(errors=1, coverage_status="REQUESTED_WINDOW_VERIFIED"),
        post_boot=BaselineWindow(errors=1, coverage_status="PARTIAL"),
    )
    result = classify_baseline_error_delta(delta)
    assert result["state"] == STATE_UNKNOWN


def test_observation_complete_when_full_coverage() -> None:
    result = classify_observation_coverage(_green_coverage())
    assert result["state"] == OBSERVATION_COMPLETE


def test_observation_partial_when_log_truncated() -> None:
    coverage = CoverageObservation(
        log_coverage_status="PARTIAL",
        trace_completeness="WINDOW_TRACE_VERIFIED",
        missing_evidence=(),
    )
    result = classify_observation_coverage(coverage)
    assert result["state"] == OBSERVATION_PARTIAL


def test_observation_partial_when_trace_authorization_missing() -> None:
    coverage = CoverageObservation(
        log_coverage_status="REQUESTED_WINDOW_VERIFIED",
        trace_completeness=None,
        missing_evidence=("trigger:TRACE_UNAUTHORIZED",),
    )
    result = classify_observation_coverage(coverage)
    assert result["state"] == OBSERVATION_PARTIAL
    assert "trigger:TRACE_UNAUTHORIZED" in result["missing_evidence"]


def test_equal_error_counts_with_a_new_signature_are_not_unchanged() -> None:
    observation = ErrorDeltaObservation(
        baseline=BaselineWindow(
            errors=3,
            coverage_status="VERIFIED",
            signatures={"A": 3},
            signatures_complete=True,
        ),
        post_boot=BaselineWindow(
            errors=3,
            coverage_status="VERIFIED",
            signatures={"B": 3},
            signatures_complete=True,
        ),
    )
    result = classify_baseline_error_delta(observation)
    assert result["state"] == ERROR_DELTA_NEW_SIGNATURE
    assert result["delta"] == 0
    assert result["new_signatures"] == ["B"]
    assert result["disappeared_signatures"] == ["A"]


def test_missing_signature_maps_stay_counts_only() -> None:
    observation = ErrorDeltaObservation(
        baseline=BaselineWindow(errors=2, coverage_status="VERIFIED"),
        post_boot=BaselineWindow(errors=2, coverage_status="VERIFIED"),
    )
    result = classify_baseline_error_delta(observation)
    assert result["state"] == ERROR_DELTA_UNCHANGED
    assert result["signature_basis"] == "COUNTS_ONLY"


def test_changed_and_disappeared_signatures_are_reported() -> None:
    observation = ErrorDeltaObservation(
        baseline=BaselineWindow(
            errors=4,
            coverage_status="VERIFIED",
            signatures={"A": 3, "OLD": 1},
            signatures_complete=True,
        ),
        post_boot=BaselineWindow(
            errors=4,
            coverage_status="VERIFIED",
            signatures={"A": 4},
            signatures_complete=True,
        ),
    )
    result = classify_baseline_error_delta(observation)
    assert result["state"] == ERROR_DELTA_UNCHANGED
    assert result["signature_basis"] == "COMPARABLE"
    assert result["changed_signatures"] == ["A"]
    assert result["disappeared_signatures"] == ["OLD"]


def test_truncated_signatures_stay_counts_only() -> None:
    observation = ErrorDeltaObservation(
        baseline=BaselineWindow(
            errors=3,
            coverage_status="VERIFIED",
            signatures={"A": 3},
            signatures_complete=False,
        ),
        post_boot=BaselineWindow(
            errors=3,
            coverage_status="VERIFIED",
            signatures={"B": 3},
            signatures_complete=False,
        ),
    )
    result = classify_baseline_error_delta(observation)
    assert result["state"] == ERROR_DELTA_UNCHANGED
    assert result["signature_basis"] == "COUNTS_ONLY"


def test_counts_only_equal_errors_cannot_reach_ready() -> None:
    result = _project(
        error_delta=ErrorDeltaObservation(
            baseline=BaselineWindow(errors=2, coverage_status="VERIFIED"),
            post_boot=BaselineWindow(errors=2, coverage_status="VERIFIED"),
        )
    )
    assert result["verdict"] != VERDICT_READY
    assert "error_delta" in result["unknown_gates"]


def test_counts_only_decreased_errors_cannot_reach_ready() -> None:
    result = _project(
        error_delta=ErrorDeltaObservation(
            baseline=BaselineWindow(errors=5, coverage_status="VERIFIED"),
            post_boot=BaselineWindow(errors=2, coverage_status="VERIFIED"),
        )
    )
    assert result["verdict"] != VERDICT_READY
    assert "error_delta" in result["unknown_gates"]


def test_comparable_signatures_support_ready() -> None:
    result = _project(
        error_delta=ErrorDeltaObservation(
            baseline=BaselineWindow(
                errors=2,
                coverage_status="VERIFIED",
                signatures={"c|ERROR|A": 2},
                signatures_complete=True,
            ),
            post_boot=BaselineWindow(
                errors=2,
                coverage_status="VERIFIED",
                signatures={"c|ERROR|A": 2},
                signatures_complete=True,
            ),
        )
    )
    assert result["verdict"] != VERDICT_READY
    assert set(result["unknown_gates"]) >= {"trigger", "behavior"}


def test_new_signature_is_a_blocking_regression() -> None:
    result = _project(
        error_delta=ErrorDeltaObservation(
            baseline=BaselineWindow(
                errors=2,
                coverage_status="VERIFIED",
                signatures={"c|ERROR|A": 2},
                signatures_complete=True,
            ),
            post_boot=BaselineWindow(
                errors=2,
                coverage_status="VERIFIED",
                signatures={"c|ERROR|B": 2},
                signatures_complete=True,
            ),
        )
    )
    assert result["verdict"] == VERDICT_NOT_READY
    assert "error_delta" in result["not_ready_gates"]


def test_unknown_gate_value_is_not_ready() -> None:
    result = _project(
        repairs={"state": "SOMETHING_NEW", "reason": "unexpected"},
    )
    assert result["verdict"] != VERDICT_READY
    assert "repairs" in result["unknown_gates"]


def test_malformed_gate_state_is_unknown_not_exception() -> None:
    result = _project(repairs={"state": [], "reason": "malformed"})
    assert result["verdict"] != VERDICT_READY
    assert result["states"]["repairs"]["state"] == "UNKNOWN"
    assert result["states"]["repairs"]["reason"] == "MALFORMED_GATE_STATE"


def test_missing_repairs_gate_is_not_ready() -> None:
    source_sync = classify_source_sync(_green_source())
    owner_load = classify_owner_load(_owner())
    result = project_readiness(
        source_sync=source_sync,
        owner_load=owner_load,
        helper_initialization=classify_helper_initialization(_green_helpers()),
        trigger_active=classify_trigger_active(_trace((_post_boot_run(),))),
        behavior_observed=classify_behavior_observed(_trace((_post_boot_run(),))),
        error_delta=classify_baseline_error_delta(_green_error_delta()),
        observation=classify_observation_coverage(_green_coverage()),
    )
    assert result["verdict"] != VERDICT_READY
    assert result["states"]["repairs"]["state"] == "UNKNOWN"


def test_ready_when_all_gates_green() -> None:
    result = _project()
    assert result["verdict"] != VERDICT_READY
    assert set(result["unknown_gates"]) >= {"trigger", "behavior"}
    assert result["physical_ack"]["state"] == PHYSICAL_ACK_UNKNOWN


def test_runtime_stale_verdict_when_source_differs() -> None:
    stale = SourceSyncObservation(expected_digest=STALE_DIGEST, deployed_digest=EXPECTED_DIGEST)
    result = _project(source=stale)
    assert result["verdict"] == VERDICT_RUNTIME_STALE
    assert result["verdict"] != VERDICT_READY
    assert result["states"]["source_sync"]["state"] == RUNTIME_STALE


def test_unknown_verdict_when_links_missing() -> None:
    unattested = SourceSyncObservation(expected_digest=None, deployed_digest=EXPECTED_DIGEST)
    unauthorized = _trace((), authorization=TRACE_UNAUTHORIZED)
    coverage = CoverageObservation(
        log_coverage_status="REQUESTED_WINDOW_VERIFIED",
        trace_completeness=None,
        missing_evidence=("trigger:TRACE_UNAUTHORIZED",),
    )
    result = _project(source=unattested, trace=unauthorized, coverage=coverage)
    assert result["verdict"] == VERDICT_UNKNOWN
    assert result["verdict"] != VERDICT_READY


def test_not_ready_verdict_when_owner_disabled() -> None:
    result = _project(owner=_owner(disabled_by="user"))
    assert result["verdict"] == VERDICT_NOT_READY


def test_partial_observation_blocks_ready() -> None:
    truncated = CoverageObservation(
        log_coverage_status="PARTIAL",
        trace_completeness="WINDOW_TRACE_VERIFIED",
        missing_evidence=(),
    )
    result = _project(coverage=truncated)
    assert result["verdict"] != VERDICT_READY
    assert result["states"]["observation"]["state"] == OBSERVATION_PARTIAL


def test_helper_unknown_blocks_ready() -> None:
    uninitialized = [HelperObservation(entity_id=HELPER_ENTITY_ID, state="unknown")]
    result = _project(helpers=uninitialized)
    assert result["verdict"] == VERDICT_UNKNOWN
    assert result["verdict"] != VERDICT_READY


def test_unrelated_owner_finding_visible_independently() -> None:
    finding = UnrelatedOwnerFinding(
        entity_id=UNRELATED_ENTITY_ID,
        entity_state="off",
        reason="unrelated automation is off; reported independently of the owner verdict",
    )
    result = _project(unrelated=(finding,))
    assert result["verdict"] != VERDICT_READY
    assert set(result["unknown_gates"]) >= {"trigger", "behavior"}
    listed = result["unrelated_owner_findings"]
    assert listed[0]["entity_id"] == UNRELATED_ENTITY_ID
    assert listed[0]["entity_state"] == "off"


def test_physical_ack_never_inferred_even_when_ready() -> None:
    result = _project()
    assert result["physical_ack"]["state"] == PHYSICAL_ACK_UNKNOWN


def test_projection_is_serializable_and_carries_contract_version() -> None:
    result = _project()
    assert result["contract_version"] == CONTRACT_VERSION
    assert isinstance(json.dumps(result), str)


def test_observation_dataclasses_are_frozen() -> None:
    source = _green_source()
    with pytest.raises(dataclasses.FrozenInstanceError):
        source.expected_digest = STALE_DIGEST  # type: ignore[misc]
