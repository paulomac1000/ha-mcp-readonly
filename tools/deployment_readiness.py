"""Joined deployment-readiness evidence for one automation or script owner.

The tool composes the evidence sources that already exist in this server into
the pure projection in :mod:`tools.readiness_projection`. It reads the entity
registry, the live states, the authoritative config-entry lifecycle and the
bounded execution traces, then reports one explicit gate per evidence link.
A gate that cannot be observed is ``UNKNOWN`` with a typed reason; absence is
never inferred from an unavailable source.

``READY`` additionally needs an attested source digest and complete log
evidence. A Home Assistant-side read cannot attest the deployed artifact, so
the source gate stays ``UNKNOWN`` unless the caller supplies a digest that
matches the runtime; the verdict then reports ``UNKNOWN`` instead of guessing.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

from tools.config_entry_lifecycle import fetch_entry_state_evidence
from tools.readiness_projection import (
    TRACE_AUTHORIZED,
    TRACE_UNAUTHORIZED,
    BaselineWindow,
    CoverageObservation,
    ErrorDeltaObservation,
    HelperObservation,
    OwnerObservation,
    SourceSyncObservation,
    TraceObservation,
    classify_baseline_error_delta,
    classify_behavior_observed,
    classify_helper_initialization,
    classify_observation_coverage,
    classify_owner_load,
    classify_source_sync,
    classify_trigger_active,
    project_readiness,
)
from tools.traces import collect_execution_evidence
from tools.utils import (
    _error_response,
    _success_response,
    load_registry_with_status,
    make_ha_request,
)

_DIGEST_RE = re.compile(r"^sha256:[0-9a-f]{64}$")
_ENTITY_KIND_RE = re.compile(r"^(automation|script)\.[A-Za-z0-9_-]{1,128}$")
_ITEM_ID_RE = re.compile(r"^[A-Za-z0-9_.-]{1,128}$")
_HOURS_MIN = 1
_HOURS_MAX = 168
_TRACE_RUNS = 5
_HELPERS_UNREQUESTED = "helper entities were not requested"

_DISABLED_STATES = frozenset({"unavailable", "unknown"})


def _invalid(message: str) -> str:
    """Return the standard invalid-arguments error envelope."""
    return _error_response({"code": "INVALID_ARGUMENTS", "message": message})


def _validate_item(automation_id: str) -> tuple[str, str] | None:
    """Return the canonical ``(domain, item_id)`` pair or None when invalid."""
    if not automation_id or not automation_id.strip():
        return None
    value = automation_id.strip()
    if _ENTITY_KIND_RE.match(value):
        domain, _, item_id = value.partition(".")
    elif _ITEM_ID_RE.match(value):
        domain, item_id = "automation", value
    else:
        return None
    if domain not in {"automation", "script"}:
        return None
    return domain, item_id


def _states_by_entity(
    states_response: Mapping[str, Any] | None,
) -> dict[str, dict[str, Any]] | None:
    """Index a states response by entity id, or None when it is unavailable."""
    if not isinstance(states_response, Mapping) or not states_response.get("success"):
        return None
    rows = states_response.get("data")
    if not isinstance(rows, list):
        return None
    indexed: dict[str, dict[str, Any]] = {}
    for row in rows:
        if isinstance(row, dict) and isinstance(row.get("entity_id"), str):
            indexed[row["entity_id"]] = row
    return indexed


def _registry_rows(config_path: str | None) -> tuple[list[dict[str, Any]], bool]:
    """Return entity-registry rows and whether the registry itself was readable."""
    if config_path is None:
        return [], False
    payload, readable = load_registry_with_status("core.entity_registry", config_path)
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = data.get("entities") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return [], False
    return [row for row in rows if isinstance(row, dict)], readable


def _owner_observation(
    entity_id: str,
    states: dict[str, dict[str, Any]] | None,
    registry_rows: list[dict[str, Any]],
    registry_readable: bool,
    entry_lifecycle_state: str | None,
) -> dict[str, Any]:
    """Classify the owner from registry rows and live state, or report the gap."""
    state_row = states.get(entity_id) if states is not None else None
    matched = next(
        (row for row in registry_rows if row.get("entity_id") == entity_id),
        None,
    )
    if matched is None and not registry_readable:
        return {
            "state": "UNKNOWN",
            "automation_id": entity_id,
            "entity_id": None,
            "disabled_by": None,
            "entity_state": state_row.get("state") if state_row else None,
            "entry_lifecycle_state": entry_lifecycle_state,
            "reason": "OWNER_REGISTRY_UNAVAILABLE",
        }
    classification = classify_owner_load(
        OwnerObservation(
            automation_id=entity_id,
            entity_id=matched.get("entity_id") if matched else None,
            unique_id=(matched.get("unique_id") if matched else None),
            disabled_by=(matched.get("disabled_by") if matched else None),
            entity_state=(state_row.get("state") if state_row else None),
            entry_lifecycle_state=entry_lifecycle_state,
        )
    )
    return classification


def _trace_observation(
    domain: str, item_id: str, hours: int, ha_url: str, ha_token: str
) -> tuple[TraceObservation, dict[str, Any]]:
    """Collect bounded traces and map the collector result to the projection."""
    now = datetime.now(UTC)
    window_start = now - timedelta(hours=hours)
    collected = collect_execution_evidence(
        domain,
        item_id,
        None,
        window_start,
        now,
        _TRACE_RUNS,
        ha_url,
        ha_token,
        no_runs_label=f"in the last {hours} hours",
    )
    meta: dict[str, Any] = {
        "status": "TRACE_UNAVAILABLE",
        "window_start_utc": window_start.isoformat(),
        "window_end_utc": now.isoformat(),
    }
    if not collected.get("success"):
        error_code = str(collected.get("error_code") or "TRACE_UNAVAILABLE")
        meta["status"] = error_code
        authorization = TRACE_UNAUTHORIZED if "AUTH" in error_code else "TRACE_UNAVAILABLE"
        return TraceObservation(authorization=authorization, post_boot_runs=()), meta
    response = collected.get("response") or {}
    runs = response.get("evidence") if isinstance(response, dict) else None
    run_rows = tuple(run for run in runs if isinstance(run, dict)) if isinstance(runs, list) else ()
    meta["status"] = "TRACE_COLLECTED"
    meta["retention"] = response.get("retention") if isinstance(response, dict) else None
    return TraceObservation(authorization=TRACE_AUTHORIZED, post_boot_runs=run_rows), meta


def _helpers_observation(
    helper_entities: str | None, states: dict[str, dict[str, Any]] | None
) -> tuple[list[HelperObservation] | None, dict[str, Any]]:
    """Collect the helper states the caller named, or report that none were named."""
    if helper_entities is None:
        return None, {"state": "NOT_REQUESTED", "reason": _HELPERS_UNREQUESTED}
    requested = [value.strip() for value in helper_entities.split(",") if value.strip()]
    if not requested:
        return None, {"state": "NOT_REQUESTED", "reason": _HELPERS_UNREQUESTED}
    if states is None:
        return None, {"state": "UNKNOWN", "reason": "HELPER_STATES_UNAVAILABLE"}
    observations = [
        HelperObservation(entity_id=helper, state=(states.get(helper) or {}).get("state"))
        for helper in requested
    ]
    return observations, {"state": "COLLECTED", "requested": requested}


def _do_get_deployment_readiness(
    automation_id: str,
    expected_source_digest: str | None,
    hours: int,
    baseline_hours: int,
    helper_entities: str | None,
    config_path: str | None,
    ha_url: str,
    ha_token: str,
) -> dict[str, Any]:
    """Build the joined readiness projection for one owner."""
    validated = _validate_item(automation_id)
    if validated is None:
        raise ValueError("invalid automation_id")
    domain, item_id = validated
    entity_id = f"{domain}.{item_id}"

    states = _states_by_entity(make_ha_request(ha_url, ha_token, "/api/states"))
    registry_rows, registry_readable = _registry_rows(config_path)
    entry_evidence = fetch_entry_state_evidence(ha_url, ha_token)
    entry_lifecycle_state: str | None = None
    if entry_evidence is not None:
        matched_entry = next(
            (
                row
                for row in entry_evidence.rows
                if isinstance(row.get("title"), str) and row.get("title") == item_id
            ),
            None,
        )
        if matched_entry is not None:
            entry_lifecycle_state = entry_evidence.states.get(str(matched_entry.get("entry_id")))

    owner = _owner_observation(
        entity_id, states, registry_rows, registry_readable, entry_lifecycle_state
    )
    helpers, helper_meta = _helpers_observation(helper_entities, states)
    trace, trace_meta = _trace_observation(domain, item_id, hours, ha_url, ha_token)

    source_sync = classify_source_sync(
        SourceSyncObservation(expected_digest=expected_source_digest, deployed_digest=None)
    )
    source_sync["reason"] = "SOURCE_DEPLOYED_DIGEST_UNATTESTED"
    error_delta = classify_baseline_error_delta(
        ErrorDeltaObservation(
            baseline=BaselineWindow(errors=None, coverage_status=None),
            post_boot=BaselineWindow(errors=None, coverage_status=None),
        )
    )
    error_delta["reason"] = "LOG_BASELINE_NOT_COLLECTED"
    coverage = classify_observation_coverage(
        CoverageObservation(
            log_coverage_status=None,
            trace_completeness=(
                "RETAINED_TRACES_ONLY"
                if trace_meta["status"] == "TRACE_COLLECTED"
                else "TRACE_UNAVAILABLE"
            ),
            missing_evidence=("log_evidence:NOT_COLLECTED",),
        )
    )
    projection = project_readiness(
        source_sync=source_sync,
        owner_load=owner,
        helper_initialization=classify_helper_initialization(helpers),
        trigger_active=classify_trigger_active(trace),
        behavior_observed=classify_behavior_observed(trace),
        error_delta=error_delta,
        observation=coverage,
    )
    projection.update(
        {
            "tool": "get_deployment_readiness",
            "owner": {"domain": domain, "item_id": item_id, "entity_id": entity_id},
            "requested_window": {
                "hours": hours,
                "baseline_hours": baseline_hours,
                "start_utc": trace_meta["window_start_utc"],
                "end_utc": trace_meta["window_end_utc"],
            },
            "trace_evidence": trace_meta,
            "helper_evidence": helper_meta,
            "entry_lifecycle": entry_lifecycle_state,
            "observed_at_utc": datetime.now(UTC).isoformat(),
            "evidence_scope": "HOME_ASSISTANT_READ_ONLY",
            "never_inferred": (
                "READY needs an attested source digest and complete log evidence; "
                "this tool reports UNKNOWN instead of guessing, and physical "
                "acknowledgement is never inferred from states, traces or logs."
            ),
        }
    )
    return projection


def register_deployment_readiness_tools(
    mcp: Any, config_path: str | None, ha_url: str, ha_token: str
) -> None:
    """Register the joined deployment-readiness tool on the MCP server.

    Args:
        mcp: MCP operation adapter exposing the ``tool`` decorator.
        config_path: Home Assistant configuration directory, or None.
        ha_url: Home Assistant base URL.
        ha_token: Home Assistant access token.
    """

    @mcp.tool()
    async def get_deployment_readiness(
        automation_id: str,
        expected_source_digest: str | None = None,
        hours: int = 24,
        baseline_hours: int = 24,
        helper_entities: str | None = None,
    ) -> str:
        """Report joined deployment readiness for one automation or script owner.

        Reads the entity registry, the live states, the authoritative
        config-entry lifecycle and bounded execution traces, then joins them
        into one explicit gate per evidence link. A gate that cannot be
        observed is UNKNOWN with a typed reason, and absence is never inferred
        from an unavailable source. READY additionally requires an attested
        source digest and complete log evidence, so this read-only Home
        Assistant surface reports UNKNOWN instead of guessing; physical
        acknowledgement is never inferred.

        Args:
            automation_id: Owner identifier, e.g. "lighting_morning" or
                "automation.lighting_morning"; scripts use "script.<id>".
            expected_source_digest: Optional attested deployed-source digest,
                "sha256:" followed by 64 lowercase hex characters.
            hours: Trace lookback window in hours (1-168, default 24).
            baseline_hours: Pre-deployment baseline window in hours (1-168,
                default 24); recorded for the log-evidence contract.
            helper_entities: Optional comma-separated helper entity ids whose
                initialization the owner depends on.

        Returns:
            JSON string with the verdict, every gate state, the owner and
            requested window, trace/helper/entry evidence and the never-inferred
            guarantees.
        """
        try:
            if not isinstance(automation_id, str) or not automation_id.strip():
                return _invalid("automation_id must be a non-empty identifier")
            if _validate_item(automation_id) is None:
                return _invalid("automation_id must be '<domain>.<item_id>' for automation/script")
            if not isinstance(hours, int) or not _HOURS_MIN <= hours <= _HOURS_MAX:
                return _invalid(f"hours must be between {_HOURS_MIN} and {_HOURS_MAX}")
            if (
                not isinstance(baseline_hours, int)
                or not _HOURS_MIN <= baseline_hours <= _HOURS_MAX
            ):
                return _invalid(f"baseline_hours must be between {_HOURS_MIN} and {_HOURS_MAX}")
            if expected_source_digest is not None and not _DIGEST_RE.match(expected_source_digest):
                return _invalid(
                    "expected_source_digest must be 'sha256:' followed by 64 lowercase hex characters"
                )
            result = _do_get_deployment_readiness(
                automation_id,
                expected_source_digest,
                hours,
                baseline_hours,
                helper_entities,
                config_path,
                ha_url,
                ha_token,
            )
            return _success_response(result)
        except Exception as exc:  # noqa: BLE001 - tool boundary must return an envelope
            return _error_response(
                {"code": "INTERNAL_ERROR", "message": str(exc), "retryable": False}
            )
