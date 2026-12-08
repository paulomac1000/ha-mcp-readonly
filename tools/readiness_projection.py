"""Pure, zero-I/O decision tables for the joined deployment-readiness projection.

The projection joins evidence that other modules have already qualified into one
explicit state per gate. Every function takes observations as data and performs
no input or output, so the contract is tested without Home Assistant, the
filesystem or the network.

Contract invariants:

- Every gate returns one explicit state; a missing evidence link is
  ``STATE_UNKNOWN`` and is never green.
- A stale checkout whose attested digest differs from the loaded configuration
  is ``RUNTIME_STALE`` and its verdict is never ``VERDICT_READY``.
- No absence inference: missing traces yield ``TRIGGER_NOT_EVIDENCED``,
  ``NO_POST_BOOT_EXECUTION_EVIDENCE`` or ``STATE_UNKNOWN``, never a claim that
  no trigger exists or that no behavior occurred.
- ``PHYSICAL_ACK_UNKNOWN`` is a constant by contract and is never inferred,
  even when every other gate is green.
- Unrelated failed owners stay independently visible without changing the
  affected owner's verdict.
"""

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

from tools.config_entry_lifecycle import CONFIGURED_NOT_LOADED

CONTRACT_VERSION = 1

SOURCE_SYNCED = "SOURCE_SYNCED"
RUNTIME_STALE = "RUNTIME_STALE"
STATE_UNKNOWN = "UNKNOWN"

OWNER_LOADED = "OWNER_LOADED"
ENTITY_DISABLED = "ENTITY_DISABLED"
ENTITY_MISSING = "ENTITY_MISSING"
CONFIG_PRESENT_NOT_LOADED = "CONFIG_PRESENT_NOT_LOADED"

HELPERS_OK = "OK"

TRACE_AUTHORIZED = "TRACE_AUTHORIZED"
TRACE_UNAUTHORIZED = "TRACE_UNAUTHORIZED"
TRACE_UNAVAILABLE = "TRACE_UNAVAILABLE"
TRIGGER_ACTIVE = "TRIGGER_ACTIVE"
TRIGGER_NOT_EVIDENCED = "TRIGGER_NOT_EVIDENCED"

BEHAVIOR_OBSERVED = "BEHAVIOR_OBSERVED"
NO_POST_BOOT_EXECUTION_EVIDENCE = "NO_POST_BOOT_EXECUTION_EVIDENCE"

ERROR_DELTA_UNCHANGED = "UNCHANGED"
ERROR_DELTA_NEW_SIGNATURE = "NEW_SIGNATURE_OBSERVED"
ERROR_DELTA_INCREASED = "INCREASED"
ERROR_DELTA_DECREASED = "DECREASED"

OBSERVATION_COMPLETE = "OBSERVATION_COMPLETE"
OBSERVATION_PARTIAL = "OBSERVATION_PARTIAL"

PHYSICAL_ACK_UNKNOWN = "PHYSICAL_ACK_UNKNOWN"

VERDICT_READY = "READY"
VERDICT_NOT_READY = "NOT_READY"
VERDICT_RUNTIME_STALE = "RUNTIME_STALE"
VERDICT_UNKNOWN = "UNKNOWN"

# Coverage values that count as complete. Any other value keeps the observation
# partial, so a value this module does not know is never reported as complete.
_COMPLETE_LOG_COVERAGE = frozenset({"REQUESTED_WINDOW_VERIFIED"})
_COMPLETE_TRACE_COVERAGE = frozenset({"WINDOW_TRACE_VERIFIED"})

# A helper whose state is one of these is not observably initialized.
_UNINITIALIZED_HELPER_STATES = frozenset({"unknown", "unavailable"})
_HELPERS_UNCOLLECTED = "helper states could not be collected"

_FINISHED_EXECUTION = "finished"
_PHYSICAL_ACK_REASON = (
    "Physical acknowledgement is never inferred from Home Assistant states, traces or logs."
)

REPAIRS_CLEAR_OWNER_SCOPE = "REPAIRS_CLEAR_OWNER_SCOPE"
REPAIRS_ATTRIBUTION_INCOMPLETE = "REPAIRS_ATTRIBUTION_INCOMPLETE"
REPAIRS_NOT_PROVIDED = "REPAIRS_NOT_PROVIDED"

# Gate states that are positive evidence the owner cannot run as deployed.
_NOT_READY_STATES_BY_GATE: Mapping[str, frozenset[str]] = {
    "owner": frozenset({ENTITY_DISABLED, ENTITY_MISSING, CONFIG_PRESENT_NOT_LOADED}),
    "error_delta": frozenset({ERROR_DELTA_INCREASED, ERROR_DELTA_NEW_SIGNATURE}),
}

# The only states that permit a positive verdict. Anything not listed here --
# including an unknown value, a missing gate or malformed evidence -- keeps the
# verdict undetermined, so a new state can never make readiness greener.
_POSITIVE_STATES_BY_GATE: Mapping[str, frozenset[str]] = {
    "source_sync": frozenset({SOURCE_SYNCED}),
    "owner": frozenset({OWNER_LOADED}),
    "helpers": frozenset({HELPERS_OK}),
    "trigger": frozenset({TRIGGER_ACTIVE}),
    "behavior": frozenset({BEHAVIOR_OBSERVED}),
    "error_delta": frozenset({ERROR_DELTA_UNCHANGED, ERROR_DELTA_DECREASED}),
    "observation": frozenset({OBSERVATION_COMPLETE}),
    "repairs": frozenset({REPAIRS_CLEAR_OWNER_SCOPE}),
}


@dataclass(frozen=True, slots=True)
class SourceSyncObservation:
    """The attested source digest next to the digest loaded at runtime.

    Attributes:
        expected_digest: Digest the caller attested for the deployed source,
            or None when the caller supplied none.
        deployed_digest: Digest of the configuration the running instance
            loaded, or None when it could not be derived.
    """

    expected_digest: str | None
    deployed_digest: str | None


@dataclass(frozen=True, slots=True)
class OwnerObservation:
    """What the registries and the state machine report about the owner.

    Attributes:
        automation_id: Identifier the caller used to name the owner.
        entity_id: Entity id of the owner's registry row, or None when the
            row has none.
        unique_id: Unique id of the owner's registry row, or None when the
            row has none.
        disabled_by: Who disabled the entity, or None when it is enabled.
        entity_state: Current state of the entity, or None when it could not
            be observed.
        entry_lifecycle_state: Lifecycle state of the owning config entry as
            ``tools.config_entry_lifecycle`` reports it.
    """

    automation_id: str
    entity_id: str | None
    unique_id: str | None
    disabled_by: str | None
    entity_state: str | None
    entry_lifecycle_state: str | None


@dataclass(frozen=True, slots=True)
class HelperObservation:
    """The current state of one helper entity the owner depends on.

    Attributes:
        entity_id: Entity id of the helper.
        state: Current state of the helper, or None when it could not be
            observed.
    """

    entity_id: str
    state: str | None


@dataclass(frozen=True, slots=True)
class TraceObservation:
    """Authorized trace evidence for the owner after the current boot.

    Attributes:
        authorization: One of ``TRACE_AUTHORIZED``, ``TRACE_UNAUTHORIZED`` or
            ``TRACE_UNAVAILABLE``.
        runs_in_window: Trace runs of the owner that started inside the
            requested window, in the ``tools.traces`` response shape.
    """

    authorization: str
    runs_in_window: tuple[dict[str, Any], ...]


@dataclass(frozen=True, slots=True)
class BaselineWindow:
    """Severity counts of one bounded log window.

    Attributes:
        errors: Number of ERROR lines in the window, or None when the window
            was not covered.
        coverage_status: Coverage status of the window as
            ``tools.log_evidence`` reports it, or None when unknown.
        signatures: Normalized signature identities mapped to their counts,
            or None when the collection did not return comparable signatures.
        signatures_complete: Whether every collected signature survived the
            bounded output, so no identity was silently dropped.
    """

    errors: int | None
    coverage_status: str | None
    signatures: Mapping[str, int] | None = None
    signatures_complete: bool = False


@dataclass(frozen=True, slots=True)
class ErrorDeltaObservation:
    """The pre-deployment baseline window next to the post-boot window.

    Attributes:
        baseline: Window before the deployment.
        post_boot: Window since the current boot.
    """

    baseline: BaselineWindow
    post_boot: BaselineWindow


@dataclass(frozen=True, slots=True)
class CoverageObservation:
    """How completely the evidence sources were observed.

    Attributes:
        log_coverage_status: Coverage status of the log evidence as
            ``tools.log_evidence`` reports it.
        trace_completeness: Completeness of the trace evidence, or None when
            traces were not available.
        missing_evidence: Evidence links that are known to be missing.
    """

    log_coverage_status: str | None
    trace_completeness: str | None
    missing_evidence: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class UnrelatedOwnerFinding:
    """A failed owner that is not the one under assessment.

    Attributes:
        entity_id: Entity id of the unrelated owner.
        entity_state: Current state of that entity, or None when it could not
            be observed.
        reason: Why the owner is reported.
    """

    entity_id: str
    entity_state: str | None
    reason: str


def classify_source_sync(observation: SourceSyncObservation) -> dict[str, Any]:
    """Classify whether the loaded configuration matches the attested source.

    Args:
        observation: The attested digest and the digest loaded at runtime.

    Returns:
        The gate state with both digests. A missing digest is
        ``STATE_UNKNOWN``: an attested digest is never guessed.
    """
    expected = observation.expected_digest
    deployed = observation.deployed_digest
    if expected is None or deployed is None:
        state = STATE_UNKNOWN
    elif expected == deployed:
        state = SOURCE_SYNCED
    else:
        state = RUNTIME_STALE
    return {"state": state, "expected_digest": expected, "deployed_digest": deployed}


def classify_owner_load(observation: OwnerObservation) -> dict[str, Any]:
    """Classify whether the owner is loaded and able to run.

    A disabled entity wins over its state, an absent registry row is
    ``ENTITY_MISSING``, and an unobservable state is ``STATE_UNKNOWN``. An
    entity that is off, unavailable or owned by an entry that is not loaded is
    configuration that is present but not loaded.

    Args:
        observation: The owner's registry row, state and entry lifecycle.

    Returns:
        The gate state with the evidence that drove it.
    """
    if observation.disabled_by:
        state = ENTITY_DISABLED
    elif observation.entity_id is None and observation.unique_id is None:
        state = ENTITY_MISSING
    elif observation.entity_state is None:
        state = STATE_UNKNOWN
    elif observation.entry_lifecycle_state == CONFIGURED_NOT_LOADED:
        state = CONFIG_PRESENT_NOT_LOADED
    elif (
        isinstance(observation.entity_id, str)
        and observation.entity_id.startswith("script.")
        and observation.entity_state in {"off", "on"}
    ):
        # An idle script is off by design; it is loaded, not misconfigured.
        state = OWNER_LOADED
    elif observation.entity_state == "on":
        state = OWNER_LOADED
    else:
        state = CONFIG_PRESENT_NOT_LOADED
    return {
        "state": state,
        "automation_id": observation.automation_id,
        "entity_id": observation.entity_id,
        "disabled_by": observation.disabled_by,
        "entity_state": observation.entity_state,
        "entry_lifecycle_state": observation.entry_lifecycle_state,
    }


def classify_helper_initialization(
    helpers: Sequence[HelperObservation] | None,
) -> dict[str, Any]:
    """Classify whether every helper the owner depends on is initialized.

    Args:
        helpers: The helpers' current states, or None when they could not be
            collected.

    Returns:
        ``HELPERS_OK`` only when each helper is observably initialized; a
        failed collection or any uninitialized helper is ``STATE_UNKNOWN``.
    """
    if helpers is None:
        return {"state": STATE_UNKNOWN, "helpers": [], "reason": _HELPERS_UNCOLLECTED}
    rows: list[dict[str, Any]] = []
    for helper in helpers:
        initialized = helper.state is not None and helper.state not in _UNINITIALIZED_HELPER_STATES
        rows.append({"entity_id": helper.entity_id, "initialized": initialized})
    state = HELPERS_OK if all(row["initialized"] for row in rows) else STATE_UNKNOWN
    return {"state": state, "helpers": rows}


def classify_trigger_active(trace: TraceObservation) -> dict[str, Any]:
    """Classify whether the owner triggered after the current boot.

    Args:
        trace: The trace evidence and its authorization.

    Returns:
        ``STATE_UNKNOWN`` (``TRIGGER_REGISTRATION_UNPROVEN``) when runs exist:
        retained traces prove execution but never that the caller's expected
        trigger is registered, so the registration stays unproven until such
        evidence is supplied. Without authorization the state is
        ``STATE_UNKNOWN``; an authorized but empty trace is
        ``TRIGGER_NOT_EVIDENCED``, which is not a claim that no trigger exists.
    """
    accepted = [run for run in trace.runs_in_window if run.get("not_triggered") is not True]
    if trace.authorization != TRACE_AUTHORIZED:
        state = STATE_UNKNOWN
        reason = "TRACE_UNAUTHORIZED"
    elif accepted:
        # A retained run proves the owner executed, but never that the
        # expected trigger is registered: without caller-declared trigger
        # evidence the registration stays unproven (typed UNKNOWN).
        state = STATE_UNKNOWN
        reason = "TRIGGER_REGISTRATION_UNPROVEN"
    else:
        state = TRIGGER_NOT_EVIDENCED
        reason = None
    return {
        "state": state,
        "reason": reason,
        "trace_authorization": trace.authorization,
        "runs_in_window_count": len(accepted),
    }


def classify_behavior_observed(trace: TraceObservation) -> dict[str, Any]:
    """Classify whether the owner ran to the end after the current boot.

    Args:
        trace: The trace evidence and its authorization.

    Returns:
        ``STATE_UNKNOWN`` (``SCRIPT_FINISHED_EFFECT_UNPROVEN``) when a run in
        the requested window finished: completion never proves the expected
        action ran or the result state changed, so the effect stays unverified
        until such evidence is supplied. Without authorization the state is
        ``STATE_UNKNOWN``; an authorized but empty trace is
        ``NO_POST_BOOT_EXECUTION_EVIDENCE``; runs that exist but none finished
        also leave the state ``STATE_UNKNOWN``; a run whose only record is
        ``not_triggered`` counts the same as an empty trace.
    """
    accepted = [run for run in trace.runs_in_window if run.get("not_triggered") is not True]
    finished = sum(1 for run in accepted if run.get("script_execution") == _FINISHED_EXECUTION)
    if trace.authorization != TRACE_AUTHORIZED:
        state = STATE_UNKNOWN
        reason = "TRACE_UNAUTHORIZED"
    elif not accepted:
        state = NO_POST_BOOT_EXECUTION_EVIDENCE
        reason = None
    elif finished:
        # A finished script proves execution finished, never that the
        # expected action ran or the result state changed; without
        # expected-action evidence the behavior stays unverified.
        state = STATE_UNKNOWN
        reason = "SCRIPT_FINISHED_EFFECT_UNPROVEN"
    else:
        state = STATE_UNKNOWN
        reason = "NO_FINISHED_RUN"
    return {
        "state": state,
        "reason": reason,
        "trace_authorization": trace.authorization,
        "finished_runs_in_window": finished,
    }


def classify_baseline_error_delta(observation: ErrorDeltaObservation) -> dict[str, Any]:
    """Compare post-boot ERROR counts with the pre-deployment baseline.

    Args:
        observation: The baseline window and the post-boot window.

    Returns:
        ``ERROR_DELTA_UNCHANGED``, ``ERROR_DELTA_INCREASED`` or
        ``ERROR_DELTA_DECREASED`` with the signed difference. Windows that are
        not covered, or whose coverage statuses differ, are not comparable and
        give ``STATE_UNKNOWN`` with no delta.
    """
    baseline = observation.baseline
    post_boot = observation.post_boot
    if baseline.errors is None or post_boot.errors is None:
        return {"state": STATE_UNKNOWN, "delta": None}
    if baseline.coverage_status is None or baseline.coverage_status != post_boot.coverage_status:
        return {"state": STATE_UNKNOWN, "delta": None}
    delta = post_boot.errors - baseline.errors
    signature_comparison = _compare_signatures(baseline, post_boot)
    if delta > 0:
        state = ERROR_DELTA_INCREASED
    elif signature_comparison.get("new_signatures"):
        # A raw count that did not grow can still hide a brand-new failure
        # signature, so equal counts are never enough on their own.
        state = ERROR_DELTA_NEW_SIGNATURE
    elif delta == 0:
        state = ERROR_DELTA_UNCHANGED
    else:
        state = ERROR_DELTA_DECREASED
    return {
        "state": state,
        "delta": delta,
        "baseline_errors": baseline.errors,
        "post_errors": post_boot.errors,
        "coverage_status": baseline.coverage_status,
        **signature_comparison,
    }


def _compare_signatures(baseline: BaselineWindow, post_boot: BaselineWindow) -> dict[str, Any]:
    """Compare normalized signature identities beside the raw counts.

    A comparison is only claimed when both windows returned a comparable,
    non-truncated signature map. Otherwise the result is counts-only and says so.
    """
    if (
        baseline.signatures is None
        or post_boot.signatures is None
        or not baseline.signatures_complete
        or not post_boot.signatures_complete
    ):
        return {"signature_basis": "COUNTS_ONLY"}
    new_signatures = sorted(key for key in post_boot.signatures if key not in baseline.signatures)
    disappeared = sorted(key for key in baseline.signatures if key not in post_boot.signatures)
    changed = sorted(
        key
        for key, count in post_boot.signatures.items()
        if key in baseline.signatures and baseline.signatures[key] != count
    )
    return {
        "signature_basis": "COMPARABLE",
        "new_signatures": new_signatures[:20],
        "disappeared_signatures": disappeared[:20],
        "changed_signatures": changed[:20],
    }


def classify_observation_coverage(coverage: CoverageObservation) -> dict[str, Any]:
    """Classify how completely the evidence sources were observed.

    Args:
        coverage: The log and trace coverage and the evidence links that are
            known to be missing.

    Returns:
        ``OBSERVATION_COMPLETE`` only when every source is complete and no
        evidence link is missing; otherwise ``OBSERVATION_PARTIAL`` with the
        missing links and a reason for each incomplete source.
    """
    reasons: list[str] = list(coverage.missing_evidence)
    log_complete = coverage.log_coverage_status in _COMPLETE_LOG_COVERAGE
    if not log_complete:
        reasons.append(f"log_coverage:{coverage.log_coverage_status or 'NONE'}")
    trace_complete = coverage.trace_completeness in _COMPLETE_TRACE_COVERAGE
    if not trace_complete:
        reasons.append(f"trace_completeness:{coverage.trace_completeness or 'NONE'}")
    complete = log_complete and trace_complete and not coverage.missing_evidence
    return {
        "state": OBSERVATION_COMPLETE if complete else OBSERVATION_PARTIAL,
        "missing_evidence": reasons,
    }


def _gate_has_positive_evidence(
    gate: str, value: Mapping[str, Any], positive: frozenset[str]
) -> bool:
    """Require qualifying evidence, not just a green-looking gate label.

    A counts-only error delta can only support readiness when the post window
    authoritatively observed zero errors; otherwise the signature comparison
    was incomplete and the gate stays undetermined.
    """
    if value.get("state") not in positive:
        return False
    if gate != "error_delta":
        return True
    basis = value.get("signature_basis")
    if basis == "COMPARABLE":
        return True
    return basis == "COUNTS_ONLY" and value.get("post_errors") == 0


def project_readiness(
    source_sync: Mapping[str, Any],
    owner_load: Mapping[str, Any],
    helper_initialization: Mapping[str, Any],
    trigger_active: Mapping[str, Any],
    behavior_observed: Mapping[str, Any],
    error_delta: Mapping[str, Any],
    observation: Mapping[str, Any],
    repairs: Mapping[str, Any] | None = None,
    unrelated_findings: Sequence[UnrelatedOwnerFinding] = (),
) -> dict[str, Any]:
    """Join the gate states into one verdict.

    A stale runtime decides the verdict on its own, because every other gate
    then describes the wrong runtime. Positive evidence that the owner cannot
    run gives ``VERDICT_NOT_READY``; any gate left undetermined gives
    ``VERDICT_UNKNOWN``. Only ``VERDICT_READY`` requires every gate to be
    green, and the physical acknowledgement stays unknown in every case.

    Args:
        source_sync: Result of :func:`classify_source_sync`.
        owner_load: Result of :func:`classify_owner_load`.
        helper_initialization: Result of :func:`classify_helper_initialization`.
        trigger_active: Result of :func:`classify_trigger_active`.
        behavior_observed: Result of :func:`classify_behavior_observed`.
        error_delta: Result of :func:`classify_baseline_error_delta`.
        observation: Result of :func:`classify_observation_coverage`.
        unrelated_findings: Failed owners other than the one under assessment.

    Returns:
        A JSON-serializable projection with the verdict, every gate state, the
        gates that block readiness and the unrelated findings.
    """
    states = {
        "source_sync": dict(source_sync),
        "owner": dict(owner_load),
        "helpers": dict(helper_initialization),
        "trigger": dict(trigger_active),
        "behavior": dict(behavior_observed),
        "error_delta": dict(error_delta),
        "observation": dict(observation),
        "repairs": (
            dict(repairs)
            if repairs is not None
            else {"state": STATE_UNKNOWN, "reason": REPAIRS_NOT_PROVIDED}
        ),
    }
    for gate, value in states.items():
        if not isinstance(value.get("state"), str):
            states[gate] = {
                **value,
                "state": STATE_UNKNOWN,
                "reason": "MALFORMED_GATE_STATE",
            }
    not_ready_gates = [
        gate
        for gate, blocking in _NOT_READY_STATES_BY_GATE.items()
        if states[gate].get("state") in blocking
    ]
    unknown_gates = [
        gate
        for gate, positive in _POSITIVE_STATES_BY_GATE.items()
        if not _gate_has_positive_evidence(gate, states[gate], positive)
        and gate not in not_ready_gates
    ]
    if states["source_sync"]["state"] == RUNTIME_STALE:
        verdict = VERDICT_RUNTIME_STALE
    elif not_ready_gates:
        verdict = VERDICT_NOT_READY
    elif unknown_gates:
        verdict = VERDICT_UNKNOWN
    else:
        verdict = VERDICT_READY
    return {
        "contract_version": CONTRACT_VERSION,
        "verdict": verdict,
        "states": states,
        "not_ready_gates": not_ready_gates,
        "unknown_gates": unknown_gates,
        "physical_ack": {"state": PHYSICAL_ACK_UNKNOWN, "reason": _PHYSICAL_ACK_REASON},
        "unrelated_owner_findings": [
            {
                "entity_id": finding.entity_id,
                "entity_state": finding.entity_state,
                "reason": finding.reason,
            }
            for finding in unrelated_findings
        ],
    }
