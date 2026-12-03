"""
History Analysis Tools (P1 - Important).

Provides tools for analyzing entity history:
- get_entity_state_history_summary(entity_id, hours_back)
- get_recent_state_changes(minutes, domains)
"""

import hashlib
import json
import logging
import re
from collections import Counter, defaultdict
from datetime import UTC, datetime, timedelta
from typing import Any
from urllib.parse import urlencode

from tools.history_cursor import (
    CursorError,
    HistoryCursorRequest,
    cursor_request,
    decode_cursor,
    history_sort_key,
    issue_cursor,
)
from tools.utils import (
    _build_history_url,
    _error_response,
    _success_response,
    load_registry_with_status,
    make_ha_request,
    sanitize_response_data,
)

_logger = logging.getLogger(__name__)

TOOLS_VERSION = "1.0.0"

# Entity ids are interpolated into an authenticated /api/states/<id> path, so
# only Home Assistant's lowercase domain.object_id shape may be fetched live.
_LIVE_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")

# =============================================================================
# CONFIG
# =============================================================================

MAX_HISTORY_HOURS: int = 168
MAX_RECENT_MINUTES: int = 60
MAX_RETURNED_CHANGES: int = 50
MAX_CURSOR_ENTITIES: int = 25
MAX_EXACT_WINDOW_MINUTES: int = 1440
MAX_HISTORY_EVENTS: int = 5000
MAX_HISTORY_PAGE_BYTES: int = 2097152
MAX_BREAKDOWN_STATES: int = 32
RAPID_CYCLING_SECONDS: int = 60
RAPID_CYCLING_COUNT: int = 3


# =============================================================================
# HELPERS
# =============================================================================


def _parse_timestamp(ts_str: str) -> datetime | None:
    """Parse ISO timestamp to a ``datetime`` object."""
    if not ts_str:
        return None
    try:
        parsed = datetime.fromisoformat(ts_str.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo is not None else None
    except ValueError:
        return None


def _calculate_duration(start: datetime, end: datetime) -> float:
    """Calculate duration in minutes."""
    return (end - start).total_seconds() / 60


# =============================================================================
# EXTRACTED LOGIC
# =============================================================================


def _do_get_entity_state_history_summary(
    entity_id: str,
    hours_back: int,
    ha_url: str,
    ha_token: str,
    group_by: str | None = None,
    detail_level: str = "full",
    compact: bool = False,
) -> str:
    """Summarize entity state history instead of returning raw rows.

    Args:
        entity_id: Entity identifier.
        hours_back: Number of hours to analyze (capped to 168).
        ha_url: Home Assistant API URL.
        ha_token: Authorization token.
        group_by: Optional aggregation — ``"hour"`` or ``"day"`` to return
            grouped statistics instead of raw change entries.
        detail_level: "summary" (minimal_response=True, fewer attributes) or
            "full" (default, full attribute data).
        compact: If True, force minimal_response=True to reduce API payload
            (same effect as detail_level="summary"). Default False.
    """
    if detail_level not in ("summary", "full"):
        return _error_response(
            f"Invalid detail_level '{detail_level}'. Must be 'summary' or 'full'."
        )

    hours_back = min(max(int(hours_back), 1), MAX_HISTORY_HOURS)

    end_time = datetime.now(UTC)
    start_time = end_time - timedelta(hours=hours_back)

    url = _build_history_url(
        start_time, entity_id=entity_id, minimal=(detail_level == "summary" or compact)
    )
    result = make_ha_request(ha_url, ha_token, url)

    if not result["success"]:
        return _error_response(f"Failed to fetch history: {result.get('error')}")

    history_data = result["data"]
    if not history_data or not history_data[0]:
        return _success_response(
            {
                "entity_id": entity_id,
                "period_hours": hours_back,
                "state_changes": 0,
                "message": "No history found for this period",
                "recorder_coverage": {
                    "source": "HA_RECORDER_HISTORY_API",
                    "status": "UNVERIFIED",
                    "reason": "Missing recorder rows do not prove absence of events",
                    "requested_start_utc": start_time.isoformat(),
                    "requested_end_utc": end_time.isoformat(),
                    "observed_rows": 0,
                    "duplicate_rows": 0,
                    "observed_start_utc": None,
                    "observed_end_utc": None,
                    "reason_code": "NO_SAMPLES_IN_WINDOW",
                    "entity_registration": "UNVERIFIED",
                    "unknown_unavailable_retained": True,
                },
            }
        )

    changes = history_data[0]

    # Recorder rows are not guaranteed to be ordered or unique. Normalize once
    # before calculating continuity, durations, or observed window bounds.
    parsed_rows: list[tuple[datetime, dict[str, Any]]] = []
    invalid_timestamp_count = 0
    duplicate_rows = 0
    seen_rows: set[tuple[str, Any]] = set()
    for state in changes:
        current_time = _parse_timestamp(state.get("last_changed"))
        if current_time is None:
            invalid_timestamp_count += 1
            continue
        key = (current_time.isoformat(), state.get("state"))
        if key in seen_rows:
            duplicate_rows += 1
            continue
        seen_rows.add(key)
        parsed_rows.append((current_time, state))
    parsed_rows.sort(key=lambda row: row[0])
    changes = [state for _, state in parsed_rows]

    states_stats = defaultdict(lambda: {"count": 0, "total_duration_min": 0.0})  # type: ignore[var-annotated]
    anomalies = []  # type: ignore[var-annotated]
    processed_changes = []

    last_change_time = None
    missing_state_rows = 0
    current_state_duration = 0.0
    rapid_changes = 0

    for i, state in enumerate(changes):
        state_val = state.get("state")
        if not isinstance(state_val, str) or not state_val:
            missing_state_rows += 1
            last_change_time = None
            continue
        # Unavailable/unknown are observed states, not noise to drop.
        current_time = _parse_timestamp(state.get("last_changed"))
        if not current_time:
            continue

        if i < len(changes) - 1:
            next_time = _parse_timestamp(changes[i + 1].get("last_changed"))
        else:
            next_time = end_time
        # The Recorder may prepend a state from before the requested window.
        interval_start = max(current_time, start_time)
        interval_end = min(next_time, end_time) if next_time else interval_start
        duration = max(0.0, _calculate_duration(interval_start, interval_end))
        if i == len(changes) - 1:
            current_state_duration = round(duration, 1)

        states_stats[state_val]["count"] += 1
        states_stats[state_val]["total_duration_min"] += duration

        if (
            last_change_time
            and (current_time - last_change_time).total_seconds() < RAPID_CYCLING_SECONDS
        ):
            rapid_changes += 1
        else:
            rapid_changes = 0

        if rapid_changes >= RAPID_CYCLING_COUNT and "Rapid cycling" not in str(anomalies):
            anomalies.append(f"Rapid cycling detected around {current_time.strftime('%H:%M')}")

        last_change_time = current_time

        processed_changes.append(
            {
                "state": state_val,
                "changed": state.get("last_changed"),
                "duration_min": round(duration, 1),
            }
        )

    # Cap numeric-sensor state cardinality, reporting any omitted labels.
    # Failure states must remain visible even when numerical values flood the bounded result.
    sorted_states = sorted(
        states_stats.items(),
        key=lambda item: (
            0 if item[0] in ("unavailable", "unknown") else 1,
            -item[1]["count"],
            str(item[0]),
        ),
    )
    omitted_states = max(0, len(sorted_states) - MAX_BREAKDOWN_STATES)
    final_stats = {}
    for state, stats in sorted_states[:MAX_BREAKDOWN_STATES]:
        avg = stats["total_duration_min"] / max(stats["count"], 1)
        final_stats[state] = {
            "count": stats["count"],
            "total_duration_min": round(stats["total_duration_min"], 1),
            "avg_duration_min": round(avg, 1),
            "percentage": round((stats["total_duration_min"] / (hours_back * 60)) * 100, 1),
        }

    grouped: dict[str, dict[str, float | int]] | None = None
    grouped_utc: dict[str, dict[str, float | int]] | None = None
    if group_by in ("hour", "day") and processed_changes:
        source_buckets: dict[str, list[float]] = {}
        utc_buckets: dict[str, list[float]] = {}
        key_format = "%Y-%m-%dT%H:00" if group_by == "hour" else "%Y-%m-%d"
        utc_key_format = f"{key_format}Z" if group_by == "hour" else key_format
        for ch in processed_changes:
            ts = _parse_timestamp(ch["changed"])
            if not ts:
                continue
            state_val = ch["state"]
            try:
                numeric_val = float(state_val)
            except (ValueError, TypeError):
                continue
            source_buckets.setdefault(ts.strftime(key_format), []).append(numeric_val)
            utc_key = ts.astimezone(UTC).strftime(utc_key_format)
            utc_buckets.setdefault(utc_key, []).append(numeric_val)

        grouped = _summarize_buckets(source_buckets)
        grouped_utc = _summarize_buckets(utc_buckets)

    response_data: dict[str, Any] = {
        "entity_id": entity_id,
        "period_hours": hours_back,
        "total_changes": len(processed_changes),
        "states_breakdown": final_stats,
        "anomalies": anomalies,
        "recorder_coverage": {
            "source": "HA_RECORDER_HISTORY_API",
            "status": "UNVERIFIED",
            "reason": "Recorder rows do not prove full event-bus or window coverage",
            "requested_start_utc": start_time.isoformat(),
            "requested_end_utc": end_time.isoformat(),
            "observed_rows": len(changes),
            "duplicate_rows": duplicate_rows,
            "invalid_timestamps": invalid_timestamp_count,
            "missing_state_rows": missing_state_rows,
            "observed_start_utc": parsed_rows[0][0].isoformat() if parsed_rows else None,
            "observed_end_utc": parsed_rows[-1][0].isoformat() if parsed_rows else None,
            "unknown_unavailable_retained": True,
            "state_breakdown_truncated": omitted_states > 0,
            "omitted_state_labels": omitted_states,
        },
        "current_state_duration_min": current_state_duration,
    }
    if grouped is not None:
        response_data["grouped_by"] = group_by
        response_data["grouped"] = grouped
        response_data["grouped_utc"] = grouped_utc
    else:
        response_data["last_5_changes"] = processed_changes[-5:]

    return _success_response(response_data)


def _summarize_buckets(buckets: dict[str, list[float]]) -> dict[str, dict[str, float | int]]:
    """Report numeric statistics for each time bucket."""
    return {
        bucket: {
            "count": len(values),
            "min": round(min(values), 3),
            "max": round(max(values), 3),
            "avg": round(sum(values) / len(values), 3),
        }
        for bucket, values in sorted(buckets.items())
    }


def _entity_registry_view(
    config_path: str | None,
) -> tuple[str, set[str] | None]:
    """Report whether the entity registry can be trusted for existence claims.

    Args:
        config_path: Home Assistant configuration directory, or ``None`` when
            no configuration directory is configured.

    Returns:
        ``("NOT_VERIFIED", None)`` without a configuration path,
        ``("COMPLETE", entity_ids)`` for a present, readable registry whose
        rows all carry a clean identity, and ``("REGISTRY_UNAVAILABLE", None)``
        for an absent, unreadable or malformed source. Only a registry that is
        present can prove that an entity exists or not.
    """
    if config_path is None:
        return "NOT_VERIFIED", None
    payload, _readable = load_registry_with_status(
        "core.entity_registry", config_path, use_cache=False
    )
    if not getattr(payload, "present", True) or not getattr(payload, "readable", True):
        return "REGISTRY_UNAVAILABLE", None
    data = payload.get("data")
    rows = data.get("entities") if isinstance(data, dict) else None
    if not isinstance(rows, list) or not all(
        isinstance(row, dict)
        and isinstance(row.get("entity_id"), str)
        and bool(row["entity_id"])
        and row["entity_id"] == row["entity_id"].strip()
        for row in rows
    ):
        return "REGISTRY_UNAVAILABLE", None
    return "COMPLETE", {row["entity_id"] for row in rows}


def _correlate_current_states(
    ha_url: str,
    ha_token: str,
    entity_ids: tuple[str, ...],
    last_observed: dict[str, str],
    baseline_states: dict[str, str],
    end_time: datetime,
    registry_entities: set[str] | None,
) -> tuple[list[dict[str, Any]], bool, int]:
    """Fetch bounded current state for the resolved selection.

    Args:
        ha_url: Home Assistant HTTP base URL.
        ha_token: Home Assistant access token.
        entity_ids: Resolved entity selection, already bounded.
        last_observed: Last in-window state per entity from the timeline.
        baseline_states: Last pre-window state per entity. An entity that did
            not change inside the window has only this as its historical
            comparison.
        end_time: Requested UTC window end.
        registry_entities: Entity ids the registry knows, or ``None`` when the
            registry cannot be trusted.

    Returns:
        One observation per entity, whether every entity was observed, and the
        number of backend calls made.
    """
    observations: list[dict[str, Any]] = []
    all_observed = True
    backend_calls = 0

    def registry_view(entity_id: str) -> str | None:
        if registry_entities is None:
            return None
        return "EXISTS_IN_REGISTRY" if entity_id in registry_entities else "NOT_IN_REGISTRY"

    for entity_id in entity_ids:
        if not _LIVE_ENTITY_ID.fullmatch(entity_id):
            # The id is interpolated into the state path; an id outside the
            # Home Assistant shape is never fetched live.
            all_observed = False
            observations.append(
                {
                    "entity_id": entity_id,
                    "observation": "INVALID_ENTITY_ID",
                    "state": None,
                    "relation_to_window": None,
                    "registry": registry_view(entity_id),
                }
            )
            continue
        backend_calls += 1
        result = make_ha_request(ha_url, ha_token, f"/api/states/{entity_id}")
        payload = result.get("data")
        if not result.get("success"):
            all_observed = False
            observations.append(
                {
                    "entity_id": entity_id,
                    "observation": "CURRENT_STATE_UNAVAILABLE",
                    "state": None,
                    "relation_to_window": None,
                    "registry": registry_view(entity_id),
                    "error_code": result.get("error_code"),
                }
            )
            continue
        if not isinstance(payload, dict):
            # A successful response that is not a state object is malformed
            # evidence, not an observation of absence.
            all_observed = False
            observations.append(
                {
                    "entity_id": entity_id,
                    "observation": "CURRENT_STATE_UNAVAILABLE",
                    "state": None,
                    "relation_to_window": None,
                    "registry": registry_view(entity_id),
                    "reason": "MALFORMED_STATE_ROW",
                }
            )
            continue
        row = payload
        state_value = row.get("state")
        if row.get("entity_id") != entity_id or not isinstance(state_value, str):
            # A malformed or misbound payload is not an observation of this
            # entity and cannot stand in for its absence or presence.
            all_observed = False
            observations.append(
                {
                    "entity_id": entity_id,
                    "observation": "CURRENT_STATE_UNAVAILABLE",
                    "state": None,
                    "relation_to_window": None,
                    "registry": registry_view(entity_id),
                    "reason": "MALFORMED_STATE_ROW",
                }
            )
            continue
        raw_last_changed = row.get("last_changed")
        last_changed = (
            _parse_timestamp(raw_last_changed) if isinstance(raw_last_changed, str) else None
        )
        if last_changed is None:
            # Provenance requires a real, timezone-aware instant; without one
            # the observation cannot be placed relative to the window.
            all_observed = False
            observations.append(
                {
                    "entity_id": entity_id,
                    "observation": "CURRENT_STATE_UNAVAILABLE",
                    "state": None,
                    "relation_to_window": None,
                    "registry": registry_view(entity_id),
                    "reason": "MALFORMED_STATE_ROW",
                }
            )
            continue
        last_seen = last_observed.get(entity_id)
        baseline_seen = baseline_states.get(entity_id)
        if state_value in {"unavailable", "unknown"}:
            relation = "CURRENTLY_UNAVAILABLE"
        elif last_seen is not None and state_value == last_seen:
            relation = "MATCHES_LAST_OBSERVED_IN_WINDOW"
        elif last_seen is None and baseline_seen is not None and state_value == baseline_seen:
            # No in-window change exists, so the pre-window baseline is the
            # historical state the live state still matches.
            relation = "MATCHES_BASELINE_BEFORE_WINDOW"
        elif last_changed is not None and last_changed.astimezone(UTC) > end_time:
            relation = "CHANGED_AFTER_WINDOW"
        elif last_seen is not None or baseline_seen is not None:
            relation = "DIFFERS_FROM_LAST_OBSERVED"
        else:
            # Without any historical state a difference cannot be claimed.
            relation = "NO_HISTORICAL_STATE"
        observations.append(
            {
                "entity_id": entity_id,
                "observation": "OBSERVED",
                "state": state_value,
                "last_changed": row.get("last_changed"),
                "last_updated": row.get("last_updated"),
                "last_reported": row.get("last_reported"),
                "relation_to_window": relation,
                "registry": registry_view(entity_id),
            }
        )
    return observations, all_observed, backend_calls


MAX_TRACE_ITEMS = 5
TRACE_RUNS_PER_ITEM = 3
MAX_TRACE_ITEM_ID_CHARS = 128
MAX_CAUSAL_TIMELINE_ENTRIES = 40
MAX_CAUSAL_TRACE_ENTRIES = 10
MAX_TRACE_PROJECTION_BYTES = 32768
MAX_LOGBOOK_JOIN_ENTITIES = 10
MAX_LOGBOOK_CONTEXT_QUERIES = 5
MAX_CONTEXT_ID_CHARS = 128


def _bounded_context_key(value: Any) -> str | None:
    """Return a structural identifier only when it is bounded and printable.

    Context and run identifiers are echoed into the response, so a value with
    control characters or one that exceeds the identifier bound is treated as
    malformed rather than carried through; the row itself survives.

    Args:
        value: The raw identifier field from an upstream payload.

    Returns:
        The identifier when admissible, otherwise ``None``.
    """
    if not isinstance(value, str) or not value or len(value) > MAX_CONTEXT_ID_CHARS:
        return None
    if any(character.isspace() or ord(character) < 32 for character in value):
        return None
    return value


_TRACE_DOMAINS = ("automation", "script")


def _parse_trace_items(
    value: str | None,
) -> tuple[tuple[str, str], ...] | tuple[str, str] | None:
    """Parse the optional exact trace selection into canonical items.

    A configured identifier is an exact, case-sensitive configuration id, not
    an entity slug, so only its length and shape are bounded here; the same
    identifier is accepted by the standalone trace tool. Failures are typed and
    never echo the supplied value back into the response.

    Args:
        value: Comma-separated ``<automation|script>.<item_id>`` pairs, or
            ``None`` when the caller did not request execution traces.

    Returns:
        ``None`` when traces were not requested, the de-duplicated canonical
        items, or a ``(code, message)`` pair when the value is not admissible.
    """
    if value is None:
        return None
    if not isinstance(value, str):
        return ("INVALID_TRACE_ITEM", "trace_items must be a comma-separated list")
    items: list[tuple[str, str]] = []
    seen: set[tuple[str, str]] = set()
    for position, raw in enumerate(value.split(","), start=1):
        candidate = raw.strip()
        if not candidate:
            continue
        domain, separator, item_id = candidate.partition(".")
        if (
            not separator
            or domain not in _TRACE_DOMAINS
            or not item_id
            or item_id != item_id.strip()
            or len(item_id) > MAX_TRACE_ITEM_ID_CHARS
            or any(character.isspace() or ord(character) < 32 for character in item_id)
        ):
            return (
                "INVALID_TRACE_ITEM",
                (
                    f"trace item at position {position} is not a bounded "
                    "'<automation|script>.<item_id>' pair"
                ),
            )
        if (domain, item_id) in seen:
            continue
        seen.add((domain, item_id))
        items.append((domain, item_id))
    if not items:
        return ("INVALID_TRACE_ITEM", "trace_items was provided without any exact item")
    if len(items) > MAX_TRACE_ITEMS:
        return (
            "TRACE_ITEMS_TOO_MANY",
            f"trace_items is limited to {MAX_TRACE_ITEMS} exact items per request",
        )
    return tuple(items)


def _join_automation_traces(
    items: tuple[tuple[str, str], ...],
    ha_url: str,
    ha_token: str,
    start_time: datetime,
    end_time: datetime,
) -> tuple[list[dict[str, Any]], bool, int]:
    """Join exact execution traces for the requested items and window.

    The shared trace collector is invoked with the timeline's exact UTC
    window, never with an approximate lookback, so a historical Recorder
    window is never correlated with a trace from a different interval. Each
    item is collected at most once and the per-item result stays bounded to
    run identities and the shared evidence digest.

    Args:
        items: Canonical ``(domain, item_id)`` pairs, already bounded.
        ha_url: Home Assistant base URL.
        ha_token: Home Assistant access token.
        start_time: Inclusive lower bound of the timeline window.
        end_time: Inclusive upper bound of the timeline window.

    Returns:
        Per-item trace results, whether every item was collected, and the
        number of backend sessions opened.
    """
    from tools.traces import collect_execution_evidence

    results: list[dict[str, Any]] = []
    complete = True
    calls = 0
    for domain, item_id in items:
        calls += 1
        collected = collect_execution_evidence(
            domain,
            item_id,
            None,
            start_time,
            end_time,
            TRACE_RUNS_PER_ITEM,
            ha_url,
            ha_token,
            no_runs_label="in the requested window",
            strict_window=True,
        )
        if not collected.get("success"):
            complete = False
            results.append(
                {
                    "domain": domain,
                    "item_id": item_id,
                    "status": (
                        "TRACE_NOT_RETAINED"
                        if collected.get("error_code") == "TRACE_NOT_RETAINED"
                        else "TRACE_UNAVAILABLE"
                    ),
                    "reason": collected.get("error_code"),
                }
            )
            continue
        response = collected["response"]
        evidence = response.get("evidence")
        runs = evidence if isinstance(evidence, list) else []
        retention = response.get("retention")
        retention_view = retention if isinstance(retention, dict) else {}
        omitted = retention_view.get("omitted_runs")
        skipped = retention_view.get("skipped_unavailable_runs")
        omitted_count = omitted if isinstance(omitted, int) else 0
        skipped_count = skipped if isinstance(skipped, int) else 0
        partial = not runs or omitted_count > 0 or skipped_count > 0
        if partial:
            complete = False
        results.append(
            {
                "domain": domain,
                "item_id": item_id,
                "status": (
                    "TRACE_COLLECTED"
                    if runs and not partial
                    else "TRACE_PARTIAL"
                    if runs
                    else "TRACE_NOT_RETAINED"
                ),
                "requested_utc_window": response.get("requested_utc_window"),
                "run_ids": [
                    run.get("run_id") for run in runs if isinstance(run.get("run_id"), str)
                ],
                "run_windows": [
                    {
                        "run_id": run.get("run_id"),
                        "started_utc": (run.get("timestamp") or {}).get("start"),
                        "finished_utc": (run.get("timestamp") or {}).get("finish"),
                        "context_id": _bounded_context_key((run.get("context") or {}).get("id")),
                        "context_parent_id": _bounded_context_key(
                            (run.get("context") or {}).get("parent_id")
                        ),
                        "trigger": run.get("trigger"),
                        "script_execution": run.get("script_execution"),
                        "not_triggered": run.get("not_triggered") is True,
                    }
                    for run in runs
                    if isinstance(run.get("run_id"), str)
                ],
                "omitted_runs": omitted_count,
                "skipped_unavailable_runs": skipped_count,
                "evidence_digest": response.get("evidence_digest"),
            }
        )
    return results, complete, calls


def _join_logbook_evidence(
    live_entities: tuple[str, ...],
    trace_context_ids: tuple[str, ...],
    ha_url: str,
    ha_token: str,
    start_time: datetime,
    end_time: datetime,
) -> tuple[list[dict[str, Any]], bool, int, dict[str, int]]:
    """Join bounded Logbook evidence for the resolved entities and window.

    The shared entity-scoped Logbook collector is invoked at most once with the
    timeline's exact UTC window and up to ``MAX_LOGBOOK_JOIN_ENTITIES`` exact
    entity identifiers, so a wider selection is truncated and named rather
    than silently widened or dropped. Only structural fields already projected
    by the collector are used here; the humanified message text stays inside
    the collector's own redaction contract and is not re-projected by this
    module beyond what the collector returned. Because the History API does
    not expose producer context ids, each joined trace context id is then
    qualified through one bounded context-scoped Logbook query; the ids come
    from the joined trace runs, never from the caller.

    Args:
        live_entities: Resolved exact entity identifiers for this window.
        ha_url: Home Assistant base URL.
        ha_token: Home Assistant access token.
        start_time: Inclusive lower bound of the timeline window.
        end_time: Inclusive upper bound of the timeline window.

    Returns:
        The Logbook join results, whether every join was complete, the number
        of collector sessions opened, and per-context attempt statistics.
    """
    from tools.invocation import remaining_budget_seconds
    from tools.logbook_evidence import (
        collect_logbook_context_events,
        collect_logbook_entity_events,
    )

    if not live_entities:
        return (
            [
                {
                    "status": "NOT_QUERIED",
                    "reason": "NO_RESOLVED_ENTITIES",
                    "entries": [],
                    "excluded_entries": 0,
                }
            ],
            True,
            0,
            {
                "eligible": 0,
                "attempted": 0,
                "succeeded": 0,
                "failed": 0,
                "skipped_due_to_budget": 0,
            },
        )
    selected = sorted(live_entities)[:MAX_LOGBOOK_JOIN_ENTITIES]
    truncated_count = len(live_entities) - len(selected)
    collected = collect_logbook_entity_events(
        ha_url,
        ha_token,
        start_time.isoformat(),
        end_time.isoformat(),
        selected,
    )
    if not collected.get("success"):
        return (
            [
                {
                    "status": (
                        "LOGBOOK_NOT_RETAINED"
                        if collected.get("error_code") == "LOGBOOK_NOT_RETAINED"
                        else "LOGBOOK_UNAVAILABLE"
                    ),
                    "reason": collected.get("error_code"),
                    "entries": [],
                    "excluded_entries": 0,
                    "entities_truncated": truncated_count,
                }
            ],
            False,
            1,
            {
                "eligible": 0,
                "attempted": 0,
                "succeeded": 0,
                "failed": 0,
                "skipped_due_to_budget": 0,
            },
        )
    evidence = collected.get("evidence")
    evidence_view = evidence if isinstance(evidence, dict) else {}
    entries = evidence_view.get("entries")
    entry_rows = entries if isinstance(entries, list) else []
    excluded = evidence_view.get("excluded_entries")
    excluded_count = excluded if isinstance(excluded, int) else 0
    rejected = evidence_view.get("rejected_rows")
    rejected_count = rejected if isinstance(rejected, int) else 0
    per_entity_digests: dict[str, str] = {}
    for entry in entry_rows:
        if not isinstance(entry, dict):
            continue
        entity_id = entry.get("entity_id")
        if not isinstance(entity_id, str):
            continue
        payload = json.dumps(entry, sort_keys=True, separators=(",", ":"))
        digest = hashlib.sha256(payload.encode("utf-8")).hexdigest()
        previous = per_entity_digests.get(entity_id)
        per_entity_digests[entity_id] = (
            digest
            if previous is None
            else hashlib.sha256((previous + digest).encode("utf-8")).hexdigest()
        )
    join_complete = rejected_count == 0 and truncated_count == 0
    results: list[dict[str, Any]] = [
        {
            "status": "LOGBOOK_COLLECTED" if join_complete else "LOGBOOK_PARTIAL",
            "provenance": "ENTITY_SCOPED_QUERY",
            "entity_scope": selected,
            "entries": entry_rows,
            "excluded_entries": excluded_count,
            "rejected_rows": rejected_count,
            "entities_truncated": truncated_count,
            "per_entity_content_digests": per_entity_digests,
            "content_digest": hashlib.sha256(
                json.dumps(entry_rows, sort_keys=True, separators=(",", ":")).encode("utf-8")
            ).hexdigest(),
            "coverage": evidence_view.get("coverage"),
        }
    ]
    complete = join_complete
    calls = 1
    attempted = 0
    succeeded = 0
    failed = 0
    skipped_budget = 0
    requested = len(trace_context_ids)
    eligible = min(requested, MAX_LOGBOOK_CONTEXT_QUERIES)
    omitted_by_limit = requested - eligible
    for context_id in trace_context_ids[:MAX_LOGBOOK_CONTEXT_QUERIES]:
        budget = remaining_budget_seconds()
        if budget is not None and budget <= 0:
            skipped_budget += 1
            complete = False
            results.append(
                {
                    "status": "LOGBOOK_SKIPPED_BUDGET",
                    "provenance": "CONTEXT_SCOPED_QUERY",
                    "context_id": context_id,
                    "reason": "INVOCATION_BUDGET_EXHAUSTED",
                    "entries": [],
                    "excluded_entries": 0,
                }
            )
            continue
        attempted += 1
        calls += 1
        context_collected = collect_logbook_context_events(
            ha_url,
            ha_token,
            start_time.isoformat(),
            end_time.isoformat(),
            context_id,
            list(selected),
        )
        if not context_collected.get("success"):
            failed += 1
            complete = False
            results.append(
                {
                    "status": "LOGBOOK_UNAVAILABLE",
                    "provenance": "CONTEXT_SCOPED_QUERY",
                    "context_id": context_id,
                    "reason": context_collected.get("error_code"),
                    "entries": [],
                    "excluded_entries": 0,
                }
            )
            continue
        succeeded += 1
        context_evidence = context_collected.get("evidence")
        context_view = context_evidence if isinstance(context_evidence, dict) else {}
        context_entries = context_view.get("entries")
        context_rows = context_entries if isinstance(context_entries, list) else []
        context_excluded = context_view.get("excluded_entries")
        context_excluded_count = context_excluded if isinstance(context_excluded, int) else 0
        membership_label = context_view.get("context_membership")
        if not context_rows or membership_label not in {
            "CONFIRMED_BY_UPSTREAM_CONTEXT_ID",
            "PARTIAL_UPSTREAM_CONTEXT_ECHO",
            "QUALIFIED_BY_REQUEST_SCOPE",
        }:
            complete = False
        results.append(
            {
                "status": "LOGBOOK_COLLECTED" if context_rows else "LOGBOOK_PARTIAL",
                "provenance": "CONTEXT_SCOPED_QUERY",
                "context_id": context_id,
                "membership": membership_label or "NO_ENTRIES",
                "entries": context_rows,
                "excluded_entries": context_excluded_count,
                "content_digest": hashlib.sha256(
                    json.dumps(context_rows, sort_keys=True, separators=(",", ":")).encode("utf-8")
                ).hexdigest(),
            }
        )
    if omitted_by_limit:
        # A limit that drops contexts leaves the join partial; each retained
        # query keeps its own status so the drop is visible, never implied.
        complete = False
        for result in results:
            if (
                result.get("provenance") == "CONTEXT_SCOPED_QUERY"
                and result.get("status") == "LOGBOOK_COLLECTED"
            ):
                result["status"] = "LOGBOOK_PARTIAL"
    stats = {
        "requested": requested,
        "eligible": eligible,
        "omitted_by_limit": omitted_by_limit,
        "attempted": attempted,
        "succeeded": succeeded,
        "failed": failed,
        "skipped_due_to_budget": skipped_budget,
    }
    return results, complete, calls, stats


def _build_causal_timeline(
    trace_results: list[dict[str, Any]],
    changes_list: list[dict[str, Any]],
    logbook_results: list[dict[str, Any]] | None = None,
) -> dict[str, Any]:
    """Project trace runs, Logbook evidence and state changes chronologically.

    Identity links are promoted only on a shared producer context: a Recorder
    row or a Logbook entry whose ``context_id`` equals a joined run's context
    id is confirmed as produced inside the same execution context. That proves
    a shared producer context, never full causation, so the section-level
    ``links_are_causal`` stays false and a conflicting item or run identity on
    either side demotes the link back to unknown. Everything else keeps its
    explicit unproven adjacency, and physical acknowledgement is never
    inferred from Home Assistant state or retained messages.

    Args:
        trace_results: Per-item results produced by the trace join.
        changes_list: Bound Recorder rows for the same exact window.
        logbook_results: The single Logbook join result, when collected.

    Returns:
        The bounded causal projection with typed and provenance-qualified
        links.
    """
    trace_entries: list[dict[str, Any]] = []
    context_index: dict[str, dict[str, Any] | str] = {}
    run_identities_by_context: dict[str, list[dict[str, Any]]] = {}
    for position, result in enumerate(trace_results):
        if result.get("status") not in {"TRACE_COLLECTED", "TRACE_PARTIAL"}:
            trace_entries.append(
                {
                    "kind": "TRACE_ITEM",
                    "domain": result.get("domain"),
                    "item_id": result.get("item_id"),
                    "at_utc": None,
                    "causality": "UNKNOWN_LINK",
                    "missing_link_reason": result.get("status"),
                    "evidence_ref": f"automation_traces[{position}]",
                }
            )
            continue
        for run in result.get("run_windows", []):
            trace_entries.append(
                {
                    "kind": "TRACE_RUN",
                    "domain": result.get("domain"),
                    "item_id": result.get("item_id"),
                    "run_id": run.get("run_id"),
                    "context_id": run.get("context_id"),
                    "at_utc": run.get("started_utc"),
                    "causality": "TRACE_RECORDED",
                    "missing_link_reason": None,
                    "evidence_ref": f"automation_traces[{position}]",
                }
            )
            run_context = run.get("context_id")
            if isinstance(run_context, str) and run_context:
                run_context_key = run_context.upper()
            else:
                run_context_key = None
            if run_context_key:
                identity = {
                    "trace_ref": f"automation_traces[{position}]",
                    "item_id": result.get("item_id"),
                    "run_id": run.get("run_id"),
                }
                previous = context_index.get(run_context_key)
                run_identities_by_context.setdefault(run_context_key, []).append(identity)
                if previous is None:
                    context_index[run_context_key] = identity
                elif isinstance(previous, str) or (
                    previous.get("item_id") != identity.get("item_id")
                    or previous.get("run_id") != identity.get("run_id")
                ):
                    # One context id claimed by disagreeing run identities is
                    # ambiguous: no correlation path may pick the first one.
                    context_index[run_context_key] = "AMBIGUOUS_CONTEXT_RUN"
    logbook_results = logbook_results or []
    context_query_index: dict[tuple[str, str], list[tuple[int, int]]] = {}
    conflicting_query_keys: set[tuple[str, str]] = set()
    ambiguous_query_keys: dict[tuple[str, str], str] = {}
    logbook_entries: list[dict[str, Any]] = []
    if logbook_results:
        for section_index, result in enumerate(logbook_results):
            if result.get("status") not in {"LOGBOOK_COLLECTED", "LOGBOOK_PARTIAL"}:
                # A failed join is already reported through event_classes and
                # the logbook_evidence section; it contributes no timeline row.
                continue
            is_context_query = result.get("provenance") == "CONTEXT_SCOPED_QUERY"
            # Context-scoped queries filter by context server-side, so a
            # retained state observation is qualified by the request scope even
            # when the humanified row does not echo the context id; batch
            # labels never widen an individual row beyond that scope.
            qualified_scope = is_context_query and result.get("membership") in {
                "CONFIRMED_BY_UPSTREAM_CONTEXT_ID",
                "PARTIAL_UPSTREAM_CONTEXT_ECHO",
                "QUALIFIED_BY_REQUEST_SCOPE",
            }
            for entry_index, entry in enumerate(result.get("entries", [])):
                if not isinstance(entry, dict):
                    continue
                entry_context = entry.get("context_id")
                entry_when = entry.get("when")
                # One shared identity gate: a row rejected as conflicting by
                # the direct path is excluded from every other correlation
                # path, including the context-query fallback.
                indexed_identity = (
                    context_index.get(entry_context.upper())
                    if isinstance(entry_context, str)
                    else None
                )
                identity_dict = indexed_identity if isinstance(indexed_identity, dict) else None
                ambiguity_reason: str | None = None
                if identity_dict is not None:
                    identity_conflict = _identity_conflict(entry, identity_dict)
                elif entry_context is None:
                    # No echoed context: the row may only qualify when the
                    # queried context resolves to exactly one joined run. A
                    # context claimed by disagreeing runs, or with no joined
                    # run at all, keeps request-scope membership but never a
                    # run-specific causal link.
                    queried_context = result.get("context_id")
                    queried_key = (
                        queried_context.upper() if isinstance(queried_context, str) else None
                    )
                    run_candidates = (
                        run_identities_by_context.get(queried_key, []) if queried_key else []
                    )
                    identity_conflict = any(_identity_conflict(entry, v) for v in run_candidates)
                    ambiguity_reason = _query_attribution_ambiguity(
                        queried_key,
                        context_index.get(queried_key) if queried_key else None,
                        bool(run_candidates),
                    )
                else:
                    identity_conflict = False
                identity_ambiguous = (
                    ambiguity_reason is not None or indexed_identity == "AMBIGUOUS_CONTEXT_RUN"
                )
                entry_entity = entry.get("entity_id")
                eligible_for_index = (
                    qualified_scope
                    and isinstance(entry_entity, str)
                    and isinstance(entry_when, str)
                    and entry.get("record_kind") == "STATE_OBSERVATION"
                    and not identity_conflict
                    and not identity_ambiguous
                )
                if (
                    qualified_scope
                    and isinstance(entry_entity, str)
                    and isinstance(entry_when, str)
                ):
                    key = (entry_entity, entry_when)
                    if identity_conflict:
                        conflicting_query_keys.add(key)
                    elif identity_ambiguous:
                        ambiguous_query_keys[key] = ambiguity_reason or "AMBIGUOUS_CONTEXT_RUN"
                    elif eligible_for_index:
                        context_query_index.setdefault(key, []).append((section_index, entry_index))
                direct_confirmed = identity_dict is not None and not identity_conflict
                if is_context_query:
                    evidence_ref = f"logbook_evidence[{section_index}].entries[{entry_index}]"
                else:
                    evidence_ref = f"logbook_evidence[{section_index}].entries[{entry_index}]"
                logbook_entries.append(
                    {
                        "kind": "LOGBOOK_ENTRY",
                        "entity_id": entry.get("entity_id"),
                        "domain": entry.get("domain"),
                        "item_id": entry.get("item_id"),
                        "run_id": entry.get("run_id"),
                        "context_id": entry_context if isinstance(entry_context, str) else None,
                        "at_utc": entry_when,
                        "causality": (
                            "CONFIRMED_BY_UPSTREAM_CONTEXT_ID"
                            if direct_confirmed
                            else (
                                "QUALIFIED_CONTEXT_QUERY_SCOPE"
                                if is_context_query
                                else "UNPROVEN_TEMPORAL_ADJACENCY"
                            )
                        ),
                        "missing_link_reason": (
                            None
                            if direct_confirmed
                            else (
                                "CONTEXT_IDENTITY_CONFLICT"
                                if identity_conflict
                                else (
                                    (ambiguity_reason or "AMBIGUOUS_CONTEXT_RUN")
                                    if identity_ambiguous
                                    else (
                                        "NO_ECHOED_CONTEXT_ID"
                                        if is_context_query
                                        else "NO_SHARED_PRODUCER_KEY"
                                    )
                                )
                            )
                        ),
                        "evidence_ref": evidence_ref,
                        "_link": (
                            "SHARED"
                            if direct_confirmed
                            else ("QUERY" if is_context_query else None)
                        ),
                    }
                )
    positive_links = 0
    shared_state: list[dict[str, Any]] = []
    query_state: list[dict[str, Any]] = []
    adjacency_state: list[dict[str, Any]] = []
    for index, change in enumerate(changes_list):
        change_context = change.get("context_id")
        matched = (
            context_index.get(change_context.upper()) if isinstance(change_context, str) else None
        )
        matched_identity = matched if isinstance(matched, dict) else None
        shared_confirmed = matched_identity is not None and not _identity_conflict(
            change, matched_identity
        )
        link_ref: str | None = None
        link_class: str | None = None
        missing_reason: str | None = None
        if shared_confirmed and matched_identity is not None:
            link_ref = f"{matched_identity['trace_ref']}+changes[{index}]"
            link_class = "SHARED"
            positive_links += 1
        else:
            row_entity = change.get("entity_id")
            row_stamp = change.get("utc_timestamp")
            row_key = (
                (row_entity, row_stamp)
                if isinstance(row_entity, str) and isinstance(row_stamp, str)
                else None
            )
            candidates = context_query_index.get(row_key, []) if row_key is not None else []
            identity_blocked = row_key is not None and row_key in conflicting_query_keys
            attribution_ambiguity = (
                ambiguous_query_keys.get(row_key) if row_key is not None else None
            )
            row_context = change_context if isinstance(change_context, str) else None
            section_context = (
                logbook_results[candidates[0][0]].get("context_id")
                if len(candidates) == 1
                else None
            )
            conflict = (
                row_context is not None
                and len(candidates) == 1
                and section_context is not None
                and row_context != section_context
            )
            if attribution_ambiguity is not None:
                missing_reason = attribution_ambiguity
            elif len(candidates) == 1 and not conflict and not identity_blocked:
                section_i, entry_i = candidates[0]
                entry = logbook_results[section_i].get("entries", [])[entry_i]
                entry_state = entry.get("state") if isinstance(entry, dict) else None
                row_state = change.get("to_state")
                if entry.get("record_kind") != "STATE_OBSERVATION":
                    missing_reason = "EVENT_RECORD_NOT_STATE_OBSERVATION"
                elif entry_state is None or row_state is None:
                    missing_reason = "OBSERVATION_STATE_UNAVAILABLE"
                elif entry.get("state_truncated") is True:
                    missing_reason = "OBSERVATION_STATE_UNQUALIFIED"
                elif entry_state != row_state:
                    missing_reason = "OBSERVATION_STATE_MISMATCH"
                else:
                    link_ref = f"logbook_evidence[{section_i}].entries[{entry_i}]+changes[{index}]"
                    link_class = "QUERY"
                    positive_links += 1
            elif len(candidates) > 1:
                missing_reason = "AMBIGUOUS_CONTEXT_QUERY_MATCH"
            elif identity_blocked and not missing_reason:
                missing_reason = "CONTEXT_IDENTITY_CONFLICT"
            elif conflict:
                missing_reason = "CONTEXT_IDENTITY_CONFLICT"
        row = {
            "kind": "STATE_CHANGE",
            "entity_id": change.get("entity_id"),
            "context_id": change_context if isinstance(change_context, str) else None,
            "at_utc": change.get("utc_timestamp"),
            "causality": (
                "CONFIRMED_BY_SHARED_CONTEXT_ID"
                if link_class == "SHARED"
                else (
                    "CONFIRMED_BY_LOGBOOK_CONTEXT_QUERY"
                    if link_class == "QUERY"
                    else "UNPROVEN_TEMPORAL_ADJACENCY"
                )
            ),
            "missing_link_reason": (
                None if link_class else (missing_reason or "NO_SHARED_PRODUCER_KEY")
            ),
            "evidence_ref": link_ref or f"changes[{index}]",
        }
        if link_class == "SHARED":
            shared_state.append(row)
        elif link_class == "QUERY":
            query_state.append(row)
        else:
            adjacency_state.append(row)
    markers = [entry for entry in trace_entries if entry["kind"] != "TRACE_RUN"][
        :MAX_CAUSAL_TRACE_ENTRIES
    ]
    runs = [entry for entry in trace_entries if entry["kind"] == "TRACE_RUN"][
        : max(0, MAX_CAUSAL_TRACE_ENTRIES - len(markers))
    ]
    trace_budget = markers + runs
    remaining = max(0, MAX_CAUSAL_TIMELINE_ENTRIES - len(trace_budget))
    shared_pool: list[dict[str, Any]] = []
    query_pool: list[dict[str, Any]] = []
    adjacency_pool: list[dict[str, Any]] = []
    for entry in logbook_entries:
        link = entry.pop("_link", None)
        if link == "SHARED":
            shared_pool.append(entry)
        elif link == "QUERY":
            query_pool.append(entry)
        else:
            adjacency_pool.append(entry)
    confirmed_shared = shared_state + shared_pool
    confirmed_query = query_state + query_pool
    adjacency_entries = adjacency_state + adjacency_pool
    shared_kept = confirmed_shared[:remaining]
    query_kept = confirmed_query[: max(0, remaining - len(shared_kept))]
    adjacency_kept = adjacency_entries[: max(0, remaining - len(shared_kept) - len(query_kept))]
    entries = trace_budget + shared_kept + query_kept + adjacency_kept
    entries.sort(key=lambda entry: (entry["at_utc"] is None, entry["at_utc"] or ""))
    bounded = entries
    projected = (
        len(trace_entries)
        + len(logbook_entries)
        + len(shared_state)
        + len(query_state)
        + len(adjacency_state)
    )
    return {
        "schema": "ha-causal-timeline/v1",
        "status": "NOT_REQUESTED"
        if not trace_results
        else (
            "PARTIAL"
            if any(result.get("status") != "TRACE_COLLECTED" for result in trace_results)
            else "TRACE_JOINED"
        ),
        "links_are_causal": False,
        "positive_link_class": "SHARED_PRODUCER_CONTEXT_ID",
        "positive_links": positive_links,
        "note": (
            "CONFIRMED_BY_SHARED_CONTEXT_ID rows carry a producer context id the "
            "backend actually returned; CONFIRMED_BY_LOGBOOK_CONTEXT_QUERY rows "
            "are entities observed inside a qualified context-scoped Logbook "
            "query for a joined run. Both prove a shared execution context, not "
            "full causation. Remaining rows are ordered by time only and no "
            "adjacency is reported as causation"
        ),
        "physical_ack": "PHYSICAL_ACK_UNKNOWN",
        "physical_ack_reason": "HA_STATE_AND_RETAINED_MESSAGES_ARE_NOT_DEVICE_ACKNOWLEDGEMENTS",
        "entries": bounded,
        "omitted_entries": max(0, projected - len(bounded)),
    }


def _identity_conflict(row: dict[str, Any], run_identity: dict[str, Any]) -> bool:
    """Return whether structural ids contradict the matched run identity.

    A shared context id stops being evidence when the row repeats an item or
    run identifier that contradicts the matched trace run, so such rows are
    demoted to unknown links instead of promoted.

    Args:
        row: A Logbook entry or Recorder row carrying optional identity fields.
        run_identity: The matched run's ``item_id`` and ``run_id``.

    Returns:
        ``True`` when a repeated identifier conflicts with the run identity.
    """
    row_item = row.get("item_id")
    run_item = run_identity.get("item_id")
    if isinstance(row_item, str) and row_item and isinstance(run_item, str) and run_item:
        if row_item != run_item:
            return True
    row_run = row.get("run_id")
    run_run = run_identity.get("run_id")
    if isinstance(row_run, str) and row_run and isinstance(run_run, str) and run_run:
        if row_run != run_run:
            return True
    return False


def _query_attribution_ambiguity(
    queried_key: str | None,
    indexed_identity: dict[str, Any] | str | None,
    has_run_candidates: bool,
) -> str | None:
    """Return why a request-scoped row has no unique run attribution.

    Request-scope membership stays qualified, but a run-specific causal link
    requires exactly one joined run for the queried context. A missing query
    context, a context claimed by disagreeing runs, and a context with no
    joined run are all unattributable and keep the link unknown.

    Args:
        queried_key: Case-normalized context id the Logbook query used.
        indexed_identity: The context index value for that context, if any.
        has_run_candidates: Whether any joined run carries that context.

    Returns:
        ``AMBIGUOUS_CONTEXT_RUN`` or ``UNKNOWN_RUN`` when no unique run
        attribution is possible, otherwise ``None``.
    """
    if queried_key is None:
        return "UNKNOWN_RUN"
    if indexed_identity == "AMBIGUOUS_CONTEXT_RUN":
        return "AMBIGUOUS_CONTEXT_RUN"
    if not has_run_candidates:
        return "UNKNOWN_RUN"
    return None


def _runtime_generation_evidence() -> dict[str, Any]:
    """Report why Recorder and boot generations are unknown on this surface.

    The Recorder history API exposes no generation identity, and the boot
    identity is owned by the canonical log evidence contract rather than by
    this REST surface. Naming the authoritative owner instead of inventing an
    identifier keeps the record honest.

    Returns:
        Typed unknown generation evidence with the authoritative sources.
    """
    return {
        "recorder_generation": {
            "status": "UNKNOWN",
            "reason": "HA_RECORDER_HISTORY_API_EXPOSES_NO_GENERATION_IDENTITY",
            "authoritative_source": "Home Assistant Recorder internal storage metadata",
        },
        "ha_boot_generation": {
            "status": "UNKNOWN",
            "reason": "BOOT_IDENTITY_NOT_EXPOSED_BY_THE_RECORDER_HISTORY_API",
            "authoritative_source": "tools.log_evidence ha_start_generation (get_ha_log_evidence)",
        },
        "config_generation": {
            "status": "UNKNOWN",
            "reason": "CONFIGURATION_RELOAD_GENERATION_NOT_EXPOSED_BY_THE_HISTORY_API",
            "authoritative_source": "tools.config_entry_lifecycle loaded configuration evidence",
        },
        "observation_revision": {
            "status": "DIGEST_ONLY",
            "reason": "EVIDENCE_CONTENT_DIGEST_IS_NOT_A_RUNTIME_GENERATION",
        },
    }


def _do_get_recent_state_changes(
    minutes: int,
    domains: str | None,
    ha_url: str,
    ha_token: str,
    entity_ids: str | None = None,
    start_utc: str | None = None,
    end_utc: str | None = None,
    limit: int = MAX_RETURNED_CHANGES,
    cursor: str | None = None,
    config_path: str | None = None,
    trace_items: str | None = None,
    if_none_match: str | None = None,
) -> str:
    """Retrieve a bounded, cursor-qualified state-change timeline.

    A continuation cursor freezes the exact entity/domain selection and UTC
    window. Rows are normalized and deterministically ordered before slicing,
    so equal timestamps cannot create gaps or duplicates between pages. Fresh
    requests also correlate current state and entity-registry existence for
    the resolved selection; Recorder retention is derived from the earliest
    sample the backend returned. Requested execution traces are joined through
    the shared trace collector with this exact window, entity-scoped Logbook
    evidence is joined once through the shared Logbook collector, and the
    resulting causal projection promotes only shared producer context ids,
    never temporal adjacency. Recorder and boot generations remain explicit
    unknowns unless a supported source proves them. ``if_none_match`` carries
    a previous Recorder evidence digest: on an exact match the response stays
    a compact unchanged marker and the live, trace and Logbook reads are
    skipped.
    """
    minutes = min(max(int(minutes), 1), MAX_RECENT_MINUTES)
    limit = min(max(int(limit), 1), 200)
    parsed_traces = _parse_trace_items(trace_items)
    if parsed_traces is not None and len(parsed_traces) == 2 and isinstance(parsed_traces[0], str):
        code, message = parsed_traces
        return _error_response({"code": code, "message": message, "retryable": False})
    if cursor is not None and if_none_match is not None:
        return _error_response(
            {
                "code": "INVALID_ARGUMENTS",
                "message": "if_none_match cannot be combined with a continuation cursor",
                "retryable": False,
            }
        )
    normalized_match: str | None = None
    if if_none_match is not None:
        candidate = if_none_match.strip()
        if candidate.startswith("sha256:"):
            candidate = candidate[len("sha256:") :]
        if (
            len(candidate) == 64
            and all(character in "0123456789abcdef" for character in candidate.lower())
            and candidate == candidate.lower()
        ):
            normalized_match = candidate
        else:
            return _error_response(
                {
                    "code": "INVALID_IF_NONE_MATCH",
                    "message": "if_none_match must be a 64-character lowercase hex digest",
                    "retryable": False,
                }
            )
    secret = hashlib.sha256(ha_token.encode("utf-8")).hexdigest()
    source_fingerprint = hashlib.sha256((ha_url + "\0" + ha_token).encode("utf-8")).hexdigest()

    frozen_request: HistoryCursorRequest | None = None
    cursor_offset = 0
    if cursor is not None:
        try:
            frozen_request, cursor_offset = cursor_request(cursor, secret)
        except CursorError as exc:
            return _error_response({"code": exc.code, "message": str(exc), "retryable": False})
        if entity_ids is not None:
            supplied_entities = tuple(
                sorted({value.strip() for value in entity_ids.split(",") if value.strip()})
            )
            if supplied_entities != frozen_request.entity_ids:
                return _error_response(
                    {
                        "code": "MISMATCH",
                        "message": "cursor entity selection mismatch",
                        "retryable": False,
                    }
                )
        if domains is not None:
            supplied_domains = tuple(
                sorted({value.strip().lower() for value in domains.split(",") if value.strip()})
            )
            if supplied_domains != frozen_request.domains:
                return _error_response(
                    {
                        "code": "MISMATCH",
                        "message": "cursor domain selection mismatch",
                        "retryable": False,
                    }
                )
        if start_utc is not None:
            supplied_start = _parse_timestamp(start_utc)
            if supplied_start is None or supplied_start.astimezone(UTC) != frozen_request.start_utc:
                return _error_response(
                    {
                        "code": "MISMATCH",
                        "message": "cursor start window mismatch",
                        "retryable": False,
                    }
                )
        if end_utc is not None:
            supplied_end = _parse_timestamp(end_utc)
            if supplied_end is None or supplied_end.astimezone(UTC) != frozen_request.end_utc:
                return _error_response(
                    {
                        "code": "MISMATCH",
                        "message": "cursor end window mismatch",
                        "retryable": False,
                    }
                )
        entity_ids = ",".join(frozen_request.entity_ids) or None
        domains = ",".join(frozen_request.domains) or None
        start_time = frozen_request.start_utc
        end_time = frozen_request.end_utc
    elif start_utc is not None or end_utc is not None:
        requested_start = _parse_timestamp(start_utc or "")
        requested_end = _parse_timestamp(end_utc or "") if end_utc else datetime.now(UTC)
        if requested_start is None or requested_end is None:
            return _error_response("start_utc and end_utc must be timezone-aware ISO timestamps")
        if requested_end < requested_start:
            return _error_response("end_utc must be >= start_utc")
        start_time = requested_start.astimezone(UTC)
        end_time = requested_end.astimezone(UTC)
    else:
        end_time = datetime.now(UTC)
        start_time = end_time - timedelta(minutes=minutes)

    period_minutes = round((end_time - start_time).total_seconds() / 60, 3)
    if period_minutes > MAX_EXACT_WINDOW_MINUTES:
        return _error_response(
            f"History window exceeds the {MAX_EXACT_WINDOW_MINUTES}-minute backend bound"
        )

    selected_entities = (
        tuple(sorted({value.strip() for value in entity_ids.split(",") if value.strip()}))
        if entity_ids
        else ()
    )
    if len(selected_entities) > MAX_CURSOR_ENTITIES:
        return _error_response(
            f"History entity selection exceeds the {MAX_CURSOR_ENTITIES}-entity backend bound"
        )
    domain_list = (
        tuple(sorted({value.strip().lower() for value in domains.split(",") if value.strip()}))
        if domains
        else ()
    )

    url = _build_history_url(start_time, entity_id=entity_ids, minimal=True)
    url += f"&{urlencode({'end_time': end_time.isoformat()})}"
    result = make_ha_request(ha_url, ha_token, url)
    if not result["success"]:
        return _error_response(f"Failed to fetch history: {result.get('error')}")

    history_data = result["data"]
    if not isinstance(history_data, list):
        return _error_response("Malformed Home Assistant history response")
    source_row_count = sum(len(rows) for rows in history_data if isinstance(rows, list))
    if source_row_count > MAX_HISTORY_EVENTS:
        return _error_response(
            f"History response exceeds the {MAX_HISTORY_EVENTS}-event processing bound"
        )

    changes_list: list[dict[str, Any]] = []
    entity_counts: Counter[str] = Counter()
    observed_entities: set[str] = set()
    row_kinds: Counter[str] = Counter()
    original_index = 0
    earliest_sample_utc: datetime | None = None
    earliest_by_entity: dict[str, datetime] = {}
    baseline_states: dict[str, str] = {}
    baseline_keys: dict[str, tuple[datetime, int, int]] = {}
    # Per-entity last in-window state, tracked during chronological
    # reconstruction by (UTC timestamp, group index, source index) so equal
    # timestamps follow source order and split groups cannot overwrite newer
    # rows with older ones; the descending display sort is presentation only.
    last_observed: dict[str, str] = {}
    last_seen_keys: dict[str, tuple[datetime, int, int]] = {}
    for group_index, entity_history in enumerate(history_data):
        if not isinstance(entity_history, list) or not entity_history:
            continue
        entity_id = entity_history[0].get("entity_id")
        if not isinstance(entity_id, str):
            row_kinds["malformed"] += 1
            continue
        if domain_list and entity_id.split(".", 1)[0] not in domain_list:
            continue
        if selected_entities and entity_id not in selected_entities:
            continue
        observed_entities.add(entity_id)

        parsed_rows: list[tuple[datetime, int, dict[str, Any]]] = []
        for source_index, state in enumerate(entity_history):
            if not isinstance(state, dict):
                row_kinds["malformed"] += 1
                continue
            raw_timestamp = state.get("last_changed")
            ts = _parse_timestamp(raw_timestamp) if isinstance(raw_timestamp, str) else None
            if ts is None or not isinstance(state.get("state"), str):
                row_kinds["malformed"] += 1
                continue
            ts = ts.astimezone(UTC)
            if earliest_sample_utc is None or ts < earliest_sample_utc:
                earliest_sample_utc = ts
            entity_earliest = earliest_by_entity.get(entity_id)
            if entity_earliest is None or ts < entity_earliest:
                earliest_by_entity[entity_id] = ts
            parsed_rows.append((ts, source_index, state))
        parsed_rows.sort(key=lambda item: (item[0], item[1]))

        prev_state: str | None = None
        previous_identity: tuple[str, str, str | None] | None = None
        for ts, source_index, state in parsed_rows:
            to_state = state["state"]
            if ts < start_time:
                baseline_key = (ts, group_index, source_index)
                previous_baseline = baseline_keys.get(entity_id)
                if previous_baseline is None or baseline_key > previous_baseline:
                    baseline_keys[entity_id] = baseline_key
                    baseline_states[entity_id] = to_state
                prev_state = to_state
                previous_identity = (entity_id, ts.isoformat(), to_state)
                row_kinds["baseline"] += 1
                continue
            if ts > end_time:
                continue
            # (UTC timestamp, group index, source index) decides which row is
            # the entity's last in-window state, so split groups and equal
            # timestamps cannot let an older row overwrite a newer one.
            seen_key = (ts, group_index, source_index)
            previous_key = last_seen_keys.get(entity_id)
            if previous_key is None or seen_key > previous_key:
                last_seen_keys[entity_id] = seen_key
                last_observed[entity_id] = to_state
            identity = (entity_id, ts.isoformat(), to_state)
            row_context = state.get("context")
            row_context_id = _bounded_context_key(
                row_context.get("id") if isinstance(row_context, dict) else None
            )
            if row_context is not None and row_context_id is None:
                row_kinds["malformed_context"] += 1
            row_kind = (
                "duplicate"
                if identity == previous_identity
                else ("baseline" if prev_state is None else "transition")
            )
            projected_row = {
                "timestamp": state.get("last_changed"),
                "utc_timestamp": ts.isoformat(),
                "source_timestamp": state.get("last_changed"),
                "entity_id": entity_id,
                "to_state": to_state,
                "from_state": prev_state,
                "user_id": state.get("context", {}).get("user_id"),
                "row_kind": row_kind,
                "original_index": original_index,
            }
            if row_context_id is not None:
                # Emit the producer context key only when the backend actually
                # returned one, so the cursor digest input for context-less
                # upstream rows stays byte-identical to earlier revisions.
                projected_row["context_id"] = row_context_id
            changes_list.append(projected_row)
            original_index += 1
            entity_counts[entity_id] += 1
            row_kinds[row_kind] += 1
            prev_state = to_state
            previous_identity = identity

    changes_list.sort(key=history_sort_key)
    for sequence, change in enumerate(changes_list):
        change["sequence"] = sequence
        change.pop("original_index", None)

    # The summary's last observed change is the newest per-entity winner; ties
    # on the timestamp keep the ascending entity-id order of the old display
    # sort instead of depending on group arrival order.
    latest_change: tuple[datetime, str, str, str] | None = None
    if last_seen_keys:
        latest_ts = max(key[0] for key in last_seen_keys.values())
        winner_entity = min(entity for entity, key in last_seen_keys.items() if key[0] == latest_ts)
        latest_change = (
            latest_ts,
            winner_entity,
            latest_ts.isoformat(),
            last_observed[winner_entity],
        )

    covered = sorted(item["utc_timestamp"] for item in changes_list)
    digest_selection = sorted(selected_entities) if selected_entities else sorted(observed_entities)
    evidence = json.dumps(
        {
            "entity_ids": digest_selection,
            "domains": list(domain_list),
            "requested": [start_time.isoformat(), end_time.isoformat()],
            "earliest_by_entity": {
                entity_id: sample.isoformat()
                for entity_id, sample in sorted(earliest_by_entity.items())
            },
            "changes": changes_list,
        },
        sort_keys=True,
        separators=(",", ":"),
    )
    evidence_digest = hashlib.sha256(evidence.encode("utf-8")).hexdigest()
    evidence_generation = int(evidence_digest[:16], 16)
    if normalized_match is not None and normalized_match == evidence_digest:
        return _success_response(
            {
                "unchanged": True,
                "scope": "RECORDER_UNCHANGED",
                "evidence_digest": "sha256:" + evidence_digest,
                "reason": "REQUESTED_RECORDER_WINDOW_MATCHED_IF_NONE_MATCH",
                "rechecked_sources": ["RECORDER"],
                "unrechecked_sources": ["CURRENT_STATE", "TRACES", "LOGBOOK"],
                "joined_verdict": "JOINED_UNVERIFIED",
            }
        )
    request_entities = selected_entities or tuple(sorted(observed_entities))
    if len(request_entities) > MAX_CURSOR_ENTITIES:
        return _error_response(
            f"Resolved history selection exceeds the {MAX_CURSOR_ENTITIES}-entity backend bound"
        )
    # Live lookups follow the domain filter even when an explicit entity
    # selection conflicts with it; the frozen cursor request is unchanged.
    live_entities = tuple(
        entity_id
        for entity_id in request_entities
        if not domain_list or entity_id.split(".", 1)[0] in domain_list
    )

    if cursor is not None:
        # Continuation pages only re-slice the frozen timeline; live reads
        # would make pages non-comparable.
        registry_status = "NOT_QUERIED"
        registry_entities = None
        current_state: dict[str, Any] = {
            "status": "NOT_QUERIED",
            "reason": "CONTINUATION_PAGE",
            "observed_at_utc": None,
            "entities": [],
        }
        current_state_calls = 0
    else:
        registry_status, registry_entities = _entity_registry_view(config_path)
        if not live_entities:
            current_state = {
                "status": "NOT_QUERIED",
                "reason": (
                    "NO_RESOLVED_ENTITIES" if not request_entities else "EXCLUDED_BY_DOMAIN_FILTER"
                ),
                "observed_at_utc": None,
                "entities": [],
            }
            current_state_calls = 0
        else:
            observations, all_observed, current_state_calls = _correlate_current_states(
                ha_url,
                ha_token,
                live_entities,
                last_observed,
                baseline_states,
                end_time,
                registry_entities,
            )
            current_state = {
                "status": "COMPLETE" if all_observed else "PARTIAL",
                "observed_at_utc": datetime.now(UTC).isoformat(),
                "entities": observations,
            }

    request = HistoryCursorRequest(
        entity_ids=request_entities,
        domains=domain_list,
        start_utc=start_time,
        end_utc=end_time,
    )

    if cursor is not None:
        try:
            cursor_offset = decode_cursor(
                cursor,
                request,
                source_fingerprint,
                evidence_generation,
                secret,
            )
        except CursorError as exc:
            return _error_response({"code": exc.code, "message": str(exc), "retryable": False})

    page = changes_list[cursor_offset : cursor_offset + limit]
    while (
        page
        and len(json.dumps(page, separators=(",", ":")).encode("utf-8")) > MAX_HISTORY_PAGE_BYTES
    ):
        page.pop()
    if not page and cursor_offset < len(changes_list):
        return _error_response("A single history row exceeds the response byte budget")
    next_offset = cursor_offset + len(page)
    truncated = next_offset < len(changes_list)
    next_cursor = (
        issue_cursor(request, source_fingerprint, evidence_generation, next_offset, secret)
        if truncated
        else None
    )
    # Recorder retention must hold for every in-scope entity: a global
    # earliest sample can hide one entity's missing history behind another
    # entity's baseline, and entities the domain filter excluded are not part
    # of this timeline.
    retention_coverage = "UNKNOWN_NO_SAMPLES"
    retention_support = "NONE"
    baseline_available = False
    if live_entities and earliest_by_entity:
        samples = [earliest_by_entity.get(entity_id) for entity_id in live_entities]
        if all(sample is not None and sample <= start_time for sample in samples):
            retention_coverage = "COVERS_REQUESTED_WINDOW"
            retention_support = "BASELINE_ONLY"
        else:
            retention_coverage = "PARTIAL"
            retention_support = "PARTIAL_WINDOW"
        baseline_available = all(sample is not None and sample <= start_time for sample in samples)
    # A baseline sample at or before the requested start proves availability,
    # not continuity: purge gaps, restarts, Recorder exclusions and partial
    # writes inside the window are invisible to this surface.
    retention_qualification = {
        "baseline_available": baseline_available,
        "earliest_observed_sample_utc": (
            earliest_sample_utc.isoformat() if earliest_sample_utc else None
        ),
        "retention_support": retention_support,
        "observed_interval": {
            "start_utc": covered[0] if covered else None,
            "end_utc": covered[-1] if covered else None,
        },
        "continuity": "NOT_ESTABLISHED",
        "continuity_reason": ("THE_HISTORY_API_REPORTS_SAMPLES_NOT_A_CONTINUOUS_RECORDING_CLAIM"),
        "truncation": ("ROW_LIMIT_REACHED" if len(changes_list) >= MAX_HISTORY_EVENTS else "NONE"),
    }

    from tools.invocation import remaining_budget_seconds

    # The invocation budget gates the WebSocket joins before any of them is
    # dispatched: once the kernel deadline is spent, no further backend
    # commands are opened.
    remaining_budget = remaining_budget_seconds()
    if remaining_budget is not None and remaining_budget <= 0:
        return _error_response(
            {
                "code": "DEADLINE_EXCEEDED",
                "message": "invocation budget exhausted before trace and Logbook joins",
                "retryable": False,
            }
        )
    if parsed_traces is not None and cursor is None:
        trace_results, traces_complete, trace_calls = _join_automation_traces(
            parsed_traces, ha_url, ha_token, start_time, end_time
        )
        automation_trace_status = "COLLECTED" if traces_complete else "PARTIAL"
    else:
        trace_results = []
        trace_calls = 0
        automation_trace_status = "NOT_QUERIED" if parsed_traces is not None else "NOT_REQUESTED"
    remaining_budget = remaining_budget_seconds()
    trace_context_ids: tuple[str, ...] = ()
    if cursor is None:
        seen_contexts: set[str] = set()
        context_list: list[str] = []
        for item in trace_results:
            for run in item.get("run_windows", []):
                run_context = run.get("context_id")
                if (
                    isinstance(run_context, str)
                    and run_context
                    and run_context not in seen_contexts
                ):
                    seen_contexts.add(run_context)
                    context_list.append(run_context)
        trace_context_ids = tuple(context_list)
        (
            logbook_results,
            logbook_complete,
            logbook_calls,
            logbook_context_stats,
        ) = _join_logbook_evidence(
            live_entities, trace_context_ids, ha_url, ha_token, start_time, end_time
        )
        statuses = {str(result.get("status")) for result in logbook_results}
        if statuses <= {"LOGBOOK_COLLECTED", "NOT_QUERIED"}:
            logbook_status = (
                "LOGBOOK_COLLECTED" if "LOGBOOK_COLLECTED" in statuses else "NOT_QUERIED"
            )
        elif statuses & {"LOGBOOK_COLLECTED", "LOGBOOK_PARTIAL"}:
            logbook_status = "LOGBOOK_PARTIAL"
        elif "LOGBOOK_SKIPPED_BUDGET" in statuses:
            logbook_status = "LOGBOOK_SKIPPED_BUDGET"
        else:
            logbook_status = "LOGBOOK_UNAVAILABLE"
    else:
        logbook_results = []
        logbook_calls = 0
        logbook_context_stats = {}
        logbook_status = "NOT_QUERIED"

    def _projection_bytes() -> int:
        # Measure exactly the sanitized subtree as the response envelope ships
        # it: same sanitizer, same indentation, same non-ASCII policy. A compact
        # count under-reports the bytes that actually leave the process.
        sanitized = sanitize_response_data(trace_results)
        return len(
            json.dumps({"automation_traces": sanitized}, indent=2, ensure_ascii=False).encode(
                "utf-8"
            )
        )

    trace_projection_truncated = False
    trace_projection_bytes = _projection_bytes()
    if trace_projection_bytes > MAX_TRACE_PROJECTION_BYTES:
        # Belt and braces: identifiers are already bounded upstream, so the
        # projection can only exceed this budget if the shape changes. Shed
        # optional detail in stages and name the truncation instead of
        # shipping bytes.
        trace_projection_truncated = True
        for item in trace_results:
            item["run_windows"] = item.get("run_windows", [])[:1]
            item["run_ids"] = item.get("run_ids", [])[:1]
        if _projection_bytes() > MAX_TRACE_PROJECTION_BYTES:
            for item in trace_results:
                item.pop("requested_utc_window", None)
                item.pop("evidence_digest", None)
        if _projection_bytes() > MAX_TRACE_PROJECTION_BYTES:
            for item in trace_results:
                item.pop("run_windows", None)
        trace_projection_bytes = _projection_bytes()
        if trace_projection_bytes > MAX_TRACE_PROJECTION_BYTES:
            # Shipping an over-budget projection would silently break the
            # response contract, so the request fails closed instead.
            return _error_response(
                {
                    "code": "TRACE_PROJECTION_OVERSIZED",
                    "message": "trace projection exceeds the response budget",
                    "retryable": False,
                }
            )
    causal_timeline = _build_causal_timeline(trace_results, page, logbook_results)
    generation = _runtime_generation_evidence()

    joined_evidence: dict[str, Any]
    if cursor is None:
        joined_digest_payload: dict[str, Any] = {
            "recorder": evidence_digest,
            "selection": {
                "entities": sorted(request_entities),
                "domains": list(domain_list),
                "window": [start_time.isoformat(), end_time.isoformat()],
            },
            "traces": [
                item.get("evidence_digest")
                for item in trace_results
                if isinstance(item.get("evidence_digest"), str)
            ],
            "logbook": [
                {
                    "digest": result.get("content_digest"),
                    "status": result.get("status"),
                    "provenance": result.get("provenance"),
                    "membership": result.get("membership"),
                }
                for result in logbook_results
            ],
            "trace_items": [
                {
                    "domain": item.get("domain"),
                    "item_id": item.get("item_id"),
                    "status": item.get("status"),
                    "evidence_digest": item.get("evidence_digest"),
                }
                for item in trace_results
            ],
            "logbook_context_queries": dict(logbook_context_stats),
            "budget_gate": "CHECKED_BEFORE_WS_JOINS",
            "current_state": {
                "status": current_state.get("status"),
                "registry_status": registry_status,
                "observations": [
                    {
                        "entity_id": observation.get("entity_id"),
                        "observation": observation.get("observation"),
                        "state": observation.get("state"),
                        "relation_to_window": observation.get("relation_to_window"),
                        "registry": observation.get("registry"),
                    }
                    for observation in current_state.get("entities", [])
                    if isinstance(observation, dict)
                ],
            },
        }
        joined_digest = hashlib.sha256(
            json.dumps(joined_digest_payload, sort_keys=True, separators=(",", ":")).encode("utf-8")
        ).hexdigest()
        joined_evidence = {
            "digest": "sha256:" + joined_digest,
            "scope": ["RECORDER", "CURRENT_STATE", "TRACES", "LOGBOOK"],
            "note": (
                "Change in any joined source moves this digest; the Recorder-only "
                "evidence_digest stays cursor-compatible"
            ),
        }
    else:
        joined_evidence = {
            "digest": None,
            "scope": ["RECORDER"],
            "reason": "CONTINUATION_RECORDER_ONLY",
            "note": (
                "Continuation pages re-slice the frozen Recorder timeline; live "
                "state, traces and Logbook are not re-read, so this is not a "
                "joined UNCHANGED proof"
            ),
        }

    response = {
        "period_minutes": period_minutes,
        "total_changes": len(changes_list),
        "most_active_entities": [
            {"entity_id": entity, "changes": count}
            for entity, count in entity_counts.most_common(5)
        ],
        "changes": page,
        "requested_utc_window": {
            "start_utc": start_time.isoformat(),
            "end_utc": end_time.isoformat(),
            "source": "HA_RECORDER_HISTORY_API",
        },
        "covered_utc_window": {
            "start_utc": covered[0] if covered else None,
            "end_utc": covered[-1] if covered else None,
            "observed_rows": len(changes_list),
            "completeness": "NO_SAMPLES_IN_WINDOW" if not changes_list else "PARTIAL",
            "retention_coverage": retention_coverage,
            "earliest_sample_utc": earliest_sample_utc.isoformat() if earliest_sample_utc else None,
            "recorder_generation": "UNKNOWN",
            "ha_boot_generation": "UNKNOWN",
            "current_state_status": current_state["status"],
            "last_observed_state": latest_change[3] if latest_change else None,
            "last_observed_state_utc": latest_change[2] if latest_change else None,
            "registry_status": registry_status,
        },
        "retention": retention_qualification,
        "runtime_generation": generation,
        "current_state": current_state,
        "recorder_qualification": {
            "row_kinds": dict(row_kinds),
            "backend_calls": {
                "rest_requests": 1 + current_state_calls,
                "collector_invocations": trace_calls + logbook_calls,
                "trace_invocations": trace_calls,
                "logbook_invocations": logbook_calls,
            },
            "resource_accounting": {
                "rest_requests": 1 + current_state_calls,
                "ws_collector_invocations": trace_calls + logbook_calls,
                "ws_backend_commands": "COLLECTOR_OWNED",
                "ws_backend_commands_reason": (
                    "SESSION_AND_COMMAND_COUNTS_ARE_OWNED_BY_THE_SHARED_COLLECTORS"
                ),
                "logbook_context_queries": logbook_context_stats,
                "invocation_budget_gate": "CHECKED_BEFORE_WS_JOINS",
                "remaining_budget_seconds": (
                    round(remaining_budget, 3) if remaining_budget is not None else None
                ),
                "aggregate_deadline": (
                    "INVOCATION_KERNEL_BUDGET_CHECKED"
                    if remaining_budget is not None
                    else "NOT_ENFORCED_NO_KERNEL_DEADLINE"
                ),
                "aggregate_deadline_reason": (
                    "WS_COLLECTOR_SESSIONS_KEEP_THEIR_OWN_BOUNDED_SESSION_DEADLINES"
                ),
            },
            "bounds": {
                "max_entities": MAX_CURSOR_ENTITIES,
                "max_window_minutes": MAX_EXACT_WINDOW_MINUTES,
                "max_events": MAX_HISTORY_EVENTS,
                "max_page_bytes": MAX_HISTORY_PAGE_BYTES,
                "max_trace_items": MAX_TRACE_ITEMS,
                "trace_runs_per_item": TRACE_RUNS_PER_ITEM,
                "max_causal_entries": MAX_CAUSAL_TIMELINE_ENTRIES,
                "max_logbook_join_entities": MAX_LOGBOOK_JOIN_ENTITIES,
                "backend_event_limit": "POST_FETCH_FAIL_CLOSED",
                "query_scope": "ONE_BOUND_RECORDER_QUERY_PER_PAGE_PLUS_PER_ITEM_WEBSOCKET_SESSION",
            },
            "pagination_semantics": "CLIENT_SIDE_SLICE_OF_BOUND_QUERY",
        },
        "event_classes": {
            "state_transitions": "OBSERVED" if changes_list else "NO_SAMPLES_IN_WINDOW",
            "transient_events": "EVENT_BUS_NOT_PERSISTED",
            "automation_trace": automation_trace_status,
            "logbook": logbook_status,
        },
        "automation_traces": trace_results,
        "logbook_evidence": logbook_results,
        "trace_projection": {
            "bytes": trace_projection_bytes,
            "max_bytes": MAX_TRACE_PROJECTION_BYTES,
            "truncated": trace_projection_truncated,
        },
        "causal_timeline": causal_timeline,
        "joined_evidence": joined_evidence,
        "continuation": {
            "truncated": truncated,
            "limit": limit,
            "offset": cursor_offset,
            "next_cursor": next_cursor,
        },
        "evidence_digest": "sha256:" + evidence_digest,
        "evidence_generation": "sha256:" + evidence_digest,
    }

    if truncated:
        response["note"] = f"Showing {len(page)} of {len(changes_list)} changes"

    return _success_response(response)


def register_history_tools(mcp, ha_url: str, ha_token: str, config_path: str | None = None) -> None:  # type: ignore[no-untyped-def]
    """Register history analysis tools on the MCP server."""

    @mcp.tool()
    async def get_entity_state_history_summary(
        entity_id: str,
        hours_back: int = 24,
        group_by: str | None = None,
        detail_level: str = "full",
        compact: bool = False,
    ) -> str:
        """[READ] Summarize entity state history instead of returning raw rows.

        Args:
            entity_id: Entity identifier (e.g., ``switch.test``).
            hours_back: Number of hours to analyze (capped to 168).
            group_by: Optional aggregation level — ``"hour"`` or ``"day"``.
                When set, returns grouped statistics (count, min, max, avg)
                instead of raw change entries (default: None).
            detail_level: "summary" (minimal_response, fewer attributes) or
                "full" (default, complete attribute data).
            compact: If True, force minimal_response=True to reduce API payload
                (same effect as detail_level="summary"). Default False.

        Returns:
            JSON string with summary fields:
            - state_changes: number of changes
            - states_breakdown: {state: {count, total_duration, avg_duration}}
            - anomalies: detected anomalies (e.g., rapid cycling)
            - grouped: when group_by is set, time-bucketed statistics
            - last_5_changes: tail of the processed changes (when group_by is None)
        """
        try:
            return _do_get_entity_state_history_summary(
                entity_id, hours_back, ha_url, ha_token, group_by, detail_level, compact
            )
        except Exception as e:
            return _error_response(str(e))

    @mcp.tool()
    async def get_recent_state_changes(
        minutes: int = 10,
        domains: str | None = None,
        entity_ids: str | None = None,
        start_utc: str | None = None,
        end_utc: str | None = None,
        limit: int = MAX_RETURNED_CHANGES,
        cursor: str | None = None,
        trace_items: str | None = None,
        if_none_match: str | None = None,
    ) -> str:
        """Retrieve a bounded state-change timeline with coverage and causal joins.

        Args:
            minutes: Relative window length in minutes (capped to 60).
            domains: Optional domain filter (comma-separated, e.g. "switch,climate").
            entity_ids: Optional comma-separated exact entity selector.
            start_utc: Optional timezone-aware ISO start for an exact UTC window.
            end_utc: Optional timezone-aware ISO end; defaults to now when omitted.
            limit: Maximum returned events (1-200, default 50).
            cursor: Opaque continuation from the previous exact-window page.
            trace_items: Optional comma-separated ``<automation|script>.<item_id>``
                pairs (max 5) whose execution traces are joined with this exact
                window through the shared trace collector.
            if_none_match: Optional previous Recorder evidence digest; when it
                matches exactly, a compact unchanged marker is returned and the
                live-state, trace and Logbook reads are skipped (cannot be
                combined with ``cursor``).

        Returns:
            JSON string with total_changes, bounded changes, requested/covered
            UTC windows, Recorder completeness, event-class capability status,
            continuation metadata, a Recorder-only evidence digest and a joined
            evidence digest covering Recorder, current state, traces and
            Logbook. Fresh requests also carry a ``current_state`` section with
            per-entity live state, its relation to the window and registry
            existence, an entity-scoped ``logbook_evidence`` join, and a
            ``causal_timeline`` that promotes only shared producer context ids
            (a shared context proves a shared execution context, never full
            causation), while Recorder retention stays a baseline-availability
            qualification and unresolved generations stay explicit unknowns.
        """
        try:
            # The Recorder, live-state, trace and Logbook reads are blocking
            # HTTP and WebSocket calls. This module is registered in the
            # kernel's blocking-coroutine set, so the kernel runs the whole
            # call in its bounded worker pool: the event loop stays responsive
            # and the invocation's permits are retained until the work really
            # exits.
            return _do_get_recent_state_changes(
                minutes,
                domains,
                ha_url,
                ha_token,
                entity_ids=entity_ids,
                start_utc=start_utc,
                end_utc=end_utc,
                limit=limit,
                cursor=cursor,
                config_path=config_path,
                trace_items=trace_items,
                if_none_match=if_none_match,
            )
        except Exception as e:
            return _error_response(str(e))
