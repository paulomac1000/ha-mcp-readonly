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

import hashlib
import json
import re
from collections.abc import Mapping, Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

from tools.config_entry_lifecycle import classify_entry_lifecycle, fetch_entry_state_evidence
from tools.log_evidence import parse_trusted_timezone
from tools.logs import _do_analyze_log_errors, _owner_component_attribution
from tools.readiness_projection import (
    REPAIRS_ATTRIBUTION_INCOMPLETE,
    REPAIRS_CLEAR_OWNER_SCOPE,
    TRACE_AUTHORIZED,
    TRACE_UNAUTHORIZED,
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
from tools.repairs_evidence import collect_repairs_evidence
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
    elif "." in value:
        return None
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
    payload, readable = load_registry_with_status(
        "core.entity_registry", config_path, use_cache=False
    )
    data = payload.get("data") if isinstance(payload, dict) else None
    rows = data.get("entities") if isinstance(data, dict) else None
    if not isinstance(rows, list):
        return [], False
    return [row for row in rows if isinstance(row, dict)], readable


def _match_owner_row(
    domain: str, item_id: str, entity_id: str, registry_rows: list[dict[str, Any]]
) -> dict[str, Any] | None:
    """Return the registry row for the owner, matching entity or unique id.

    Exact entity ids win over alias (unique_id) matches regardless of row
    order, so a coincidental alias in an earlier row cannot steal the owner.
    """
    for row in registry_rows:
        if row.get("entity_id") == entity_id:
            return row
    for row in registry_rows:
        row_entity = row.get("entity_id")
        row_unique = row.get("unique_id")
        row_domain = row_entity.partition(".")[0] if isinstance(row_entity, str) else None
        if row_domain != domain:
            continue
        if isinstance(row_unique, str) and row_unique == item_id:
            return row
        if isinstance(row_unique, str) and f"{domain}.{row_unique}" == entity_id:
            return row
    return None


def _owner_observation(
    entity_id: str,
    states: dict[str, dict[str, Any]] | None,
    registry_rows: list[dict[str, Any]],
    registry_readable: bool,
    entry_lifecycle_state: str | None,
) -> dict[str, Any]:
    """Classify the owner from registry rows and live state, or report the gap."""
    state_row = states.get(entity_id) if states is not None else None
    matched = _match_owner_row(
        entity_id.partition(".")[0], entity_id.partition(".")[2], entity_id, registry_rows
    )
    registry_entity = matched.get("entity_id") if matched is not None else None
    registry_unique = matched.get("unique_id") if matched is not None else None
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
    if matched is None and state_row is None:
        # A readable entity registry cannot prove that an automation or script
        # does not exist: Home Assistant only adds a row when the owner carries
        # a unique id. Absence stays unknown.
        return {
            "state": "UNKNOWN",
            "automation_id": entity_id,
            "entity_id": None,
            "disabled_by": None,
            "entity_state": None,
            "entry_lifecycle_state": entry_lifecycle_state,
            "reason": "OWNER_NOT_OBSERVED",
        }
    if matched is None and state_row is not None:
        # Home Assistant only adds an entity to the registry when it carries a
        # unique id; a live owner without a registry row is still loaded.
        registry_entity = entity_id
    classification = classify_owner_load(
        OwnerObservation(
            automation_id=entity_id,
            entity_id=registry_entity if isinstance(registry_entity, str) else None,
            unique_id=(registry_unique if isinstance(registry_unique, str) else None),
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
        strict_window=True,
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
        return TraceObservation(authorization=authorization, runs_in_window=()), meta
    response = collected.get("response") or {}
    runs = response.get("evidence") if isinstance(response, dict) else None
    run_rows = tuple(run for run in runs if isinstance(run, dict)) if isinstance(runs, list) else ()
    meta["status"] = "TRACE_COLLECTED"
    meta["retention"] = response.get("retention") if isinstance(response, dict) else None
    meta["evidence_digest"] = (
        response.get("evidence_digest") if isinstance(response, dict) else None
    )
    meta["run_ids"] = [run.get("run_id") for run in run_rows if isinstance(run.get("run_id"), str)][
        :5
    ]
    return TraceObservation(authorization=TRACE_AUTHORIZED, runs_in_window=run_rows), meta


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


def _repairs_observation(ha_url: str, ha_token: str, owner_domain: str) -> dict[str, Any]:
    """Collect Repairs evidence and classify it against the owner domain."""
    collected = collect_repairs_evidence(ha_url, ha_token)
    if not collected.get("success"):
        return {
            "status": "REPAIRS_UNAVAILABLE",
            "reason": collected.get("error_code"),
            "coverage": "ACTIVE_NON_HIDDEN_ISSUES_ONLY",
        }
    evidence = collected.get("evidence") or {}
    issues = [issue for issue in evidence.get("issues", []) if isinstance(issue, dict)]
    classified = [
        {
            **issue,
            "attribution": ("OWNER_DOMAIN" if issue.get("domain") == owner_domain else "UNRELATED"),
        }
        for issue in issues[:10]
    ]
    owner_count = sum(1 for issue in issues if issue.get("domain") == owner_domain)
    return {
        "status": evidence.get("status"),
        "coverage": evidence.get("coverage"),
        "evidence_digest": evidence.get("evidence_digest"),
        "issues": classified,
        "total_issues": len(issues),
        "owner_domain_issues": owner_count,
        "unrelated_issues": len(issues) - owner_count,
        "empty_active_list_is_not_a_clean_claim": True,
    }


def _log_observation(
    config_path: str | None,
    ha_url: str,
    ha_token: str,
    hours: int,
    baseline_hours: int,
    source_timezone: str | None,
    owner_domain: str,
    anchor_utc: datetime | None = None,
) -> tuple[BaselineWindow, BaselineWindow, dict[str, Any]]:
    """Read bounded baseline/post log windows through the canonical log tools."""
    unavailable = BaselineWindow(errors=None, coverage_status=None)
    meta: dict[str, Any] = {
        "status": "LOG_EVIDENCE_UNAVAILABLE",
        "source": "current+previous",
        "owner_domain": owner_domain,
        "window_basis": ("DEPLOYMENT_ANCHOR" if anchor_utc is not None else "ROLLING_LOOKBACK"),
        "anchor_utc": anchor_utc.isoformat() if anchor_utc is not None else None,
    }
    if source_timezone is None:
        meta["status"] = "LOG_TIME_BASIS_NOT_PROVIDED"
        meta["reason"] = "SOURCE_TIMEZONE_REQUIRED"
        return unavailable, unavailable, meta
    zone = parse_trusted_timezone(source_timezone)
    if zone is None:
        meta["status"] = "LOG_TIME_BASIS_INVALID"
        meta["reason"] = "SOURCE_TIMEZONE_INVALID"
        return unavailable, unavailable, meta

    now = datetime.now(UTC)
    if anchor_utc is not None:
        # The baseline ends just before the deployment boundary and the post
        # window starts exactly at it, so a boundary record is counted once.
        post_start_utc = anchor_utc
        post_end_utc = now
        base_end_utc = anchor_utc - timedelta(seconds=1)
        base_start_utc = base_end_utc - timedelta(hours=baseline_hours)
        meta["window_basis"] = "DEPLOYMENT_ANCHOR"
        meta["anchor_utc"] = anchor_utc.isoformat()
    else:
        post_end_utc = now
        post_start_utc = now - timedelta(hours=hours)
        base_end_utc = post_start_utc
        base_start_utc = base_end_utc - timedelta(hours=baseline_hours)
        meta["window_basis"] = "ROLLING_LOOKBACK"
        meta["anchor_utc"] = None
    post_end = post_end_utc.astimezone(zone)
    post_start = post_start_utc.astimezone(zone)
    base_end = base_end_utc.astimezone(zone)
    base_start = base_start_utc.astimezone(zone)

    def _run(source: str, start: datetime, end: datetime) -> dict[str, Any]:
        return _do_analyze_log_errors(
            log_source=source,
            config_path=config_path or "",
            ha_url=ha_url,
            ha_token=ha_token,
            since_source_time=start.strftime("%Y-%m-%d %H:%M:%S"),
            until_source_time=end.strftime("%Y-%m-%d %H:%M:%S"),
            source_timezone=source_timezone,
            owner_component=owner_domain,
        )

    post = _run("current", post_start, post_end)
    # Prefer a baseline window inside the same current source: the previous
    # rotated file is PARTIAL by contract and cannot be compared as a verified
    # window. Fall back to it only to report the typed gap.
    baseline = _run("current", base_start, base_end)
    baseline_source = "current"
    if not isinstance(post, dict) or not post.get("success"):
        meta["status"] = "POST_LOG_UNAVAILABLE"
        meta["reason"] = (post or {}).get("error") if isinstance(post, dict) else None
        return unavailable, unavailable, meta
    time_basis = post.get("time_basis")
    owner_receipt = post.get("owner_receipt")
    raw_counts = post.get("raw_level_counts")
    received_meta = {
        "post_coverage": post.get("coverage_status"),
        "clock_confidence": (
            time_basis.get("clock_confidence") if isinstance(time_basis, dict) else None
        ),
        "boot_generation": post.get("ha_start_generation"),
        "owner_attribution": (
            owner_receipt.get("attribution") if isinstance(owner_receipt, dict) else None
        ),
        "post_raw_errors": (raw_counts.get("ERROR") if isinstance(raw_counts, dict) else None),
        "owner_counts": (
            owner_receipt.get("owner_raw_level_counts") if isinstance(owner_receipt, dict) else None
        ),
        "requested_window_status": (
            (post.get("requested_utc_window") or {}).get("status")
            if isinstance(post.get("requested_utc_window"), dict)
            else None
        ),
        "global_critical": (
            owner_receipt.get("global_critical_startup_errors_present")
            if isinstance(owner_receipt, dict)
            else None
        ),
        "components_with_errors": post.get("components_with_errors") or [],
    }
    meta.update(received_meta)
    meta["post_window"] = [post_start.isoformat(), post_end.isoformat()]
    meta["post_evidence_digest"] = post.get("evidence_digest")
    post_signatures = post.get("grouped_signatures")
    meta["post_signatures"] = (
        [
            {"pattern": item.get("pattern"), "count": item.get("count")}
            for item in post_signatures[:10]
            if isinstance(item, dict)
        ]
        if isinstance(post_signatures, list)
        else []
    )
    if not isinstance(baseline, dict) or not baseline.get("success"):
        fallback = _run("previous", base_start, base_end)
        if isinstance(fallback, dict) and fallback.get("success"):
            baseline = fallback
            baseline_source = "previous"
            meta["baseline_source"] = "previous"
        else:
            meta["status"] = "LOG_BASELINE_UNAVAILABLE"
            meta["reason"] = (fallback or {}).get("error") if isinstance(fallback, dict) else None
            return unavailable, unavailable, meta

    baseline_coverage = baseline.get("coverage_status")
    meta["baseline_coverage"] = baseline_coverage
    meta.setdefault("baseline_source", baseline_source)
    attribution_meta = received_meta["owner_attribution"]
    attribution_class = (
        attribution_meta.get("class") if isinstance(attribution_meta, dict) else None
    )
    baseline_receipt = baseline.get("owner_receipt")
    baseline_attribution = (
        baseline_receipt.get("attribution") if isinstance(baseline_receipt, dict) else None
    )
    baseline_attribution_class = (
        baseline_attribution.get("class") if isinstance(baseline_attribution, dict) else None
    )
    baseline_owner_counts = (
        baseline_receipt.get("owner_raw_level_counts")
        if isinstance(baseline_receipt, dict)
        else None
    )
    meta["baseline_attribution"] = baseline_attribution
    baseline_requested = baseline.get("requested_utc_window")
    meta["baseline_requested_window_status"] = (
        baseline_requested.get("status") if isinstance(baseline_requested, dict) else None
    )
    trusted = received_meta["clock_confidence"] == "CALLER_TRUSTED_OFFSET"
    covered = {
        str(received_meta["post_coverage"]),
        str(baseline_coverage),
    } <= {"SOURCE_SNAPSHOT_ONLY"}
    if attribution_class != "EXACT_COMPONENT" or baseline_attribution_class != "EXACT_COMPONENT":
        meta["status"] = "LOG_OWNER_ATTRIBUTION_NOT_EXACT"
        return unavailable, unavailable, meta
    if (
        received_meta.get("requested_window_status") != "VERIFIED"
        or meta.get("baseline_requested_window_status") != "VERIFIED"
    ):
        meta["status"] = "LOG_WINDOW_UNVERIFIED"
        return unavailable, unavailable, meta
    if str(baseline_coverage) not in {"SOURCE_SNAPSHOT_ONLY"}:
        meta["status"] = "LOG_BASELINE_WINDOW_UNCOVERED"
        return unavailable, unavailable, meta
    if not trusted or not covered:
        meta["status"] = "LOG_WINDOW_UNVERIFIED"
        return unavailable, unavailable, meta

    post_owner_counts = received_meta.get("owner_counts")
    post_errors_raw = (
        post_owner_counts.get("ERROR") if isinstance(post_owner_counts, dict) else None
    )
    post_errors = post_errors_raw if isinstance(post_errors_raw, int) else None
    baseline_errors_raw = (
        baseline_owner_counts.get("ERROR") if isinstance(baseline_owner_counts, dict) else None
    )
    baseline_errors = baseline_errors_raw if isinstance(baseline_errors_raw, int) else None
    post_coverage = (
        received_meta["post_coverage"] if isinstance(received_meta["post_coverage"], str) else None
    )
    baseline_coverage_str = baseline_coverage if isinstance(baseline_coverage, str) else None
    meta["post_window"] = [post_start.isoformat(), post_end.isoformat()]
    meta["baseline_window"] = [base_start.isoformat(), base_end.isoformat()]
    meta["post_evidence_digest"] = post.get("evidence_digest")
    meta["baseline_evidence_digest"] = baseline.get("evidence_digest")
    post_signatures = post.get("grouped_signatures")
    baseline_signatures = baseline.get("grouped_signatures")
    exact_components = (
        attribution_meta.get("exact_components") if isinstance(attribution_meta, Mapping) else None
    )
    components = (
        [item for item in exact_components if isinstance(item, str)]
        if isinstance(exact_components, list)
        else None
    )
    baseline_components = (
        baseline_attribution.get("exact_components")
        if isinstance(baseline_attribution, dict)
        else None
    )
    baseline_components_list = (
        [item for item in baseline_components if isinstance(item, str)]
        if isinstance(baseline_components, list)
        else None
    )
    meta["post_signatures"] = _signature_counts(post_signatures, 10)
    meta["baseline_signatures"] = _signature_counts(baseline_signatures, 10)
    meta["status"] = "LOG_WINDOWS_COMPARED"
    return (
        BaselineWindow(
            errors=baseline_errors,
            coverage_status=baseline_coverage_str,
            signatures=_signature_map(baseline_signatures, baseline_components_list),
            signatures_complete=(
                _signatures_complete(baseline, baseline_signatures)
                and baseline_components_list is not None
                and len(baseline_components_list) < 5
            ),
        ),
        BaselineWindow(
            errors=post_errors,
            coverage_status=post_coverage,
            signatures=_signature_map(post_signatures, components),
            signatures_complete=(
                _signatures_complete(post, post_signatures)
                and components is not None
                and len(components) < 5
            ),
        ),
        meta,
    )


_HELPER_STATE_CLASSES = {
    "on": "ACTIVE",
    "off": "INACTIVE",
    "unavailable": "UNAVAILABLE",
    "unknown": "UNKNOWN",
}


def _helper_state_class(state: object) -> str:
    """Classify a helper state without disclosing its raw value.

    Helper entities can be free-text helpers, so the joined evidence records a
    bounded classification and the identity instead of the state text.
    """
    if not isinstance(state, str):
        return "OTHER"
    return _HELPER_STATE_CLASSES.get(state.lower(), "OTHER")


def _signature_counts(signatures: object, limit: int) -> list[dict[str, object]]:
    """Project bounded signature counts from one log receipt."""
    if not isinstance(signatures, list):
        return []
    return [
        {"pattern": item.get("pattern"), "count": item.get("count")}
        for item in signatures[:limit]
        if isinstance(item, dict)
    ]


def _signature_map(
    signatures: object, exact_components: Sequence[str] | None = None
) -> dict[str, int] | None:
    """Reduce a signature list to a normalized owner-scoped identity map.

    The identity keeps component and severity, because two owners can emit the
    same normalized message and must not overwrite each other. When owner
    components are supplied, only that owner's ERROR signatures are compared.
    """
    if not isinstance(signatures, list):
        return None
    mapped: dict[str, int] = {}
    for item in signatures:
        if not isinstance(item, dict):
            return None
        pattern = item.get("pattern")
        count = item.get("count")
        component = item.get("component")
        severity = item.get("severity")
        if not isinstance(pattern, str) or not isinstance(count, int):
            return None
        if exact_components is not None:
            if component not in exact_components or severity != "ERROR":
                continue
        mapped[f"{component}|{severity}|{pattern}"] = count
    return mapped


def _signatures_complete(receipt: Mapping[str, Any], signatures: object) -> bool:
    """Report whether the bounded receipt kept every collected signature."""
    omitted = receipt.get("grouped_signatures_omitted")
    if isinstance(omitted, int) and omitted > 0:
        return False
    return isinstance(signatures, list)


def _repairs_gate(repairs: Mapping[str, Any]) -> dict[str, Any]:
    """Reduce collected Repairs evidence to one readiness gate.

    Repairs issues carry an integration domain, not an automation identity, so
    an owner-domain issue is attribution-incomplete rather than proof that the
    named owner failed. Only the absence of owner-domain issues is positive.
    """
    status = str(repairs.get("status"))
    if status not in {"REPAIRS_COLLECTED", "REPAIRS_EMPTY_ACTIVE"}:
        return {"state": "UNKNOWN", "reason": f"REPAIRS_{status}"}
    if repairs.get("coverage") != "ACTIVE_NON_HIDDEN_ISSUES_ONLY":
        return {"state": "UNKNOWN", "reason": "REPAIRS_COVERAGE_UNVERIFIED"}
    owner_issues = repairs.get("owner_domain_issues")
    total_issues = repairs.get("total_issues")
    if (
        not isinstance(owner_issues, int)
        or isinstance(owner_issues, bool)
        or owner_issues < 0
        or not isinstance(total_issues, int)
        or isinstance(total_issues, bool)
        or total_issues < owner_issues
    ):
        return {"state": "UNKNOWN", "reason": "REPAIRS_COUNTS_INCONSISTENT"}
    if owner_issues > 0:
        return {
            "state": REPAIRS_ATTRIBUTION_INCOMPLETE,
            "reason": "DOMAIN_LEVEL_REPAIR_NOT_OWNER_SPECIFIC",
            "owner_domain_issues": owner_issues,
        }
    return {
        "state": REPAIRS_CLEAR_OWNER_SCOPE,
        "reason": "NO_OWNER_DOMAIN_ACTIVE_ISSUES",
        "total_issues": total_issues,
        "empty_active_list_is_not_a_clean_claim": True,
    }


def _do_get_deployment_readiness(
    automation_id: str,
    expected_source_digest: str | None,
    hours: int,
    baseline_hours: int,
    helper_entities: str | None,
    source_timezone: str | None,
    config_path: str | None,
    ha_url: str,
    ha_token: str,
    deployment_observed_at_utc: str | None = None,
) -> dict[str, Any]:
    """Build the joined readiness projection for one owner."""
    anchor_utc: datetime | None = None
    if deployment_observed_at_utc is not None:
        try:
            parsed_anchor = datetime.fromisoformat(
                deployment_observed_at_utc.replace("Z", "+00:00")
            )
        except ValueError:
            return {
                "success": False,
                "code": "INVALID_ARGUMENT",
                "error": "deployment_observed_at_utc must be ISO-8601 with a UTC offset",
            }
        if parsed_anchor.tzinfo is None:
            return {
                "success": False,
                "code": "INVALID_ARGUMENT",
                "error": "deployment_observed_at_utc must include a UTC offset",
            }
        anchor_utc = parsed_anchor.astimezone(UTC)
    validated = _validate_item(automation_id)
    if validated is None:
        raise ValueError("invalid automation_id")
    domain, item_id = validated
    entity_id = f"{domain}.{item_id}"

    states = _states_by_entity(make_ha_request(ha_url, ha_token, "/api/states"))
    registry_rows, registry_readable = _registry_rows(config_path)
    matched_row = _match_owner_row(domain, item_id, entity_id, registry_rows)
    resolved_row_entity = matched_row.get("entity_id") if matched_row is not None else None
    resolved_entity_id = resolved_row_entity if isinstance(resolved_row_entity, str) else entity_id
    config_item_id = item_id
    if matched_row is not None and isinstance(matched_row.get("unique_id"), str):
        # UI-created automations keep the configuration id in unique_id while
        # the entity object id is separate; traces follow the configuration id.
        config_item_id = matched_row["unique_id"]
    # Collect trace evidence before the auxiliary lifecycle request: a stalled
    # config-entry endpoint must not consume the shared deadline first.
    trace, trace_meta = _trace_observation(domain, config_item_id, hours, ha_url, ha_token)
    entry_evidence = fetch_entry_state_evidence(ha_url, ha_token)
    entry_lifecycle_state: str | None = None
    if entry_evidence is not None and matched_row is not None:
        owner_entry_id = matched_row.get("config_entry_id")
        if isinstance(owner_entry_id, str) and owner_entry_id:
            entry_view = {**matched_row, "entry_id": owner_entry_id}
            owner_api_state = entry_evidence.states.get(owner_entry_id)
            owner_api_states = (
                {owner_entry_id: owner_api_state} if isinstance(owner_api_state, str) else {}
            )
            entry_lifecycle_state = classify_entry_lifecycle(
                entry_view, owner_api_states, None
            ).state

    owner = _owner_observation(
        resolved_entity_id, states, registry_rows, registry_readable, entry_lifecycle_state
    )
    owner_entry_id = matched_row.get("config_entry_id") if matched_row is not None else None
    if (
        isinstance(owner_entry_id, str)
        and entry_evidence is not None
        and owner_entry_id in entry_evidence.disabled_owner_ids
    ):
        owner["state"] = "ENTITY_DISABLED"
        owner["disabled_by"] = "config_entry"
        owner["reason"] = "CONFIG_ENTRY_DISABLED"
    if owner.get("state") == "ENTITY_MISSING" and matched_row is not None:
        owner["state"] = "UNKNOWN"
        owner["reason"] = "OWNER_ROW_WITHOUT_ENTITY_OR_STATE"
    helpers, helper_meta = _helpers_observation(helper_entities, states)

    repairs = _repairs_observation(ha_url, ha_token, domain)
    baseline_window, post_window, log_meta = _log_observation(
        config_path,
        ha_url,
        ha_token,
        hours,
        baseline_hours,
        source_timezone,
        domain,
        anchor_utc,
    )
    source_sync = classify_source_sync(
        SourceSyncObservation(expected_digest=expected_source_digest, deployed_digest=None)
    )
    source_sync["reason"] = "SOURCE_DEPLOYED_DIGEST_UNATTESTED"
    error_delta = classify_baseline_error_delta(
        ErrorDeltaObservation(baseline=baseline_window, post_boot=post_window)
    )
    if error_delta["state"] == "UNKNOWN":
        error_delta["reason"] = str(log_meta.get("status"))
    missing_evidence: list[str] = []
    log_coverage = (
        "REQUESTED_WINDOW_VERIFIED"
        if log_meta.get("status") == "LOG_WINDOWS_COMPARED"
        else log_meta.get("post_coverage")
    )
    if log_meta.get("status") != "LOG_WINDOWS_COMPARED":
        missing_evidence.append(f"log_evidence:{log_meta.get('status')}")
    coverage = classify_observation_coverage(
        CoverageObservation(
            log_coverage_status=log_coverage,
            trace_completeness=(
                "RETAINED_TRACES_ONLY"
                if trace_meta["status"] == "TRACE_COLLECTED"
                else "TRACE_UNAVAILABLE"
            ),
            missing_evidence=tuple(missing_evidence),
        )
    )
    unrelated: list[UnrelatedOwnerFinding] = []
    for component in log_meta.get("components_with_errors", [])[:5]:
        if not isinstance(component, dict) or not isinstance(component.get("component"), str):
            continue
        component_name = component["component"]
        if _owner_component_attribution(component_name, domain) == "EXACT":
            continue
        unrelated.append(
            UnrelatedOwnerFinding(
                entity_id=component_name,
                entity_state=None,
                reason="GLOBAL_LOG_ERRORS_OBSERVED",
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
        repairs=_repairs_gate(repairs),
        unrelated_findings=unrelated,
    )
    material = {
        "owner": {"domain": domain, "item_id": item_id, "entity_id": resolved_entity_id},
        "requested_window": {"hours": hours, "baseline_hours": baseline_hours},
        "source_attestation": source_sync.get("state"),
        "owner_gate": owner.get("state"),
        "helpers": projection["states"]["helpers"]["state"],
        "trigger": projection["states"]["trigger"]["state"],
        "behavior": projection["states"]["behavior"]["state"],
        "error_delta": projection["states"]["error_delta"]["state"],
        "observation": projection["states"]["observation"]["state"],
        "trace_status": trace_meta.get("status"),
        "log_status": log_meta.get("status"),
        "log_coverage": log_meta.get("post_coverage"),
        "log_owner_attribution": log_meta.get("owner_attribution"),
        "repairs_status": repairs.get("status"),
        "repairs_digest": repairs.get("evidence_digest"),
        "generation": log_meta.get("boot_generation"),
        "expected_source_digest": expected_source_digest,
        "owner_ids": {"config_item_id": config_item_id, "entity_id": resolved_entity_id},
        "log_windows": {
            "post": log_meta.get("post_window"),
            "baseline": log_meta.get("baseline_window"),
            "window_basis": log_meta.get("window_basis"),
            "anchor_utc": log_meta.get("anchor_utc"),
        },
        "trace_run_ids": trace_meta.get("run_ids"),
        "trace_evidence_digest": trace_meta.get("evidence_digest"),
        "log_evidence_digests": {
            "post": log_meta.get("post_evidence_digest"),
            "baseline": log_meta.get("baseline_evidence_digest"),
        },
        "log_signatures": log_meta.get("post_signatures"),
        "helper_identities": [
            [helper.entity_id, _helper_state_class(helper.state)] for helper in (helpers or [])
        ],
        "repairs_issues": [
            [issue.get("issue_id"), issue.get("domain")]
            for issue in repairs.get("issues", [])[:10]
            if isinstance(issue, dict)
        ],
        "unrelated_components": [finding.entity_id for finding in unrelated],
    }
    digest = hashlib.sha256(
        json.dumps(material, sort_keys=True, separators=(",", ":")).encode("utf-8")
    ).hexdigest()
    projection.update(
        {
            "evidence_digest": "sha256:" + digest,
            "joined_evidence": material,
            "tool": "get_deployment_readiness",
            "owner": {
                "domain": domain,
                "item_id": item_id,
                "config_item_id": config_item_id,
                "entity_id": resolved_entity_id,
            },
            "requested_window": {
                "hours": hours,
                "baseline_hours": baseline_hours,
                "start_utc": trace_meta["window_start_utc"],
                "end_utc": trace_meta["window_end_utc"],
            },
            "trace_evidence": trace_meta,
            "helper_evidence": helper_meta,
            "repairs_evidence": repairs,
            "log_evidence": log_meta,
            "entry_lifecycle": entry_lifecycle_state,
            "observed_at_utc": datetime.now(UTC).isoformat(),
            "source_attestation": {
                "expected_digest": expected_source_digest,
                "deployed_digest": None,
                "state": "UNATTESTED_RUNTIME_BINDING",
                "reason": (
                    "A Home Assistant-side read cannot bind the deployed artifact; "
                    "READY stays undetermined until trusted runtime evidence supplies it."
                ),
            },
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
        source_timezone: str | None = None,
        deployment_observed_at_utc: str | None = None,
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
            source_timezone: Optional trusted source timezone (IANA name or
                +HH:MM offset) required for verified log-window comparison.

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
            if helper_entities is not None and not isinstance(helper_entities, str):
                return _invalid("helper_entities must be a comma-separated string")
            if not isinstance(hours, int) or not _HOURS_MIN <= hours <= _HOURS_MAX:
                return _invalid(f"hours must be between {_HOURS_MIN} and {_HOURS_MAX}")
            if (
                not isinstance(baseline_hours, int)
                or not _HOURS_MIN <= baseline_hours <= _HOURS_MAX
            ):
                return _invalid(f"baseline_hours must be between {_HOURS_MIN} and {_HOURS_MAX}")
            if expected_source_digest is not None and (
                not isinstance(expected_source_digest, str)
                or not _DIGEST_RE.match(expected_source_digest)
            ):
                return _invalid(
                    "expected_source_digest must be 'sha256:' followed by 64 lowercase hex characters"
                )
            # The operation registry runs this coroutine in its bounded
            # worker pool and holds the permit until the worker finishes, so
            # the blocking collectors must not be nested in another thread.
            result = _do_get_deployment_readiness(
                automation_id,
                expected_source_digest,
                hours,
                baseline_hours,
                helper_entities,
                source_timezone,
                config_path,
                ha_url,
                ha_token,
                deployment_observed_at_utc,
            )
            return _success_response(result)
        except Exception as exc:  # noqa: BLE001 - tool boundary must return an envelope
            return _error_response(
                {"code": "INTERNAL_ERROR", "message": str(exc), "retryable": False}
            )
