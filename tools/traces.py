"""Authorized execution-evidence reader for automation and script traces.

Exposes ``get_automation_execution_evidence``, a read-only capability that
talks exclusively to the official authenticated Home Assistant WebSocket
trace API (``trace/list`` and ``trace/get``) plus ``get_config`` for
instance identity. An administrator long-lived access token is required;
non-administrative authority fails closed with ``TRACE_UNAUTHORIZED``.

The response is a bounded projection, not a copy: the raw trace, the
automation/script configuration, blueprint inputs, changed-variable values
and free-form error text are never returned. Payload shapes follow the
Home Assistant ``components/trace`` contract (verified against 2026.9.1):
``trace/list`` accepts ``item_id``, summary timestamps are
``{"start": ..., "finish": ...}`` objects whose values Home Assistant's JSON
encoder renders as ISO 8601 strings, and an automation's ``trigger`` is a
description string.
"""

from __future__ import annotations

import hashlib
import json
import logging
import time
import unicodedata
from datetime import UTC, datetime, timedelta
from typing import Any

from tools.invocation import current_deadline_monotonic
from tools.redaction import sanitize_response_data
from tools.utils import _error_response, _success_response
from tools.ws_transport import (
    HaWebSocketSession,
    TransportLimits,
    WebSocketAuthError,
    WebSocketDeadlineError,
    WebSocketOversizedError,
    WebSocketRemoteError,
    WebSocketTransportError,
)

_logger = logging.getLogger(__name__)

TRACE_DOMAINS = frozenset({"automation", "script"})
MIN_HOURS = 1
MAX_HOURS = 168
DEFAULT_HOURS = 24
MIN_LIMIT = 1
MAX_LIMIT = 20
DEFAULT_LIMIT = 5
MAX_TRACE_LIST_ENTRIES = 500
MAX_RUN_ID_CHARS = 128
MAX_CHANGED_VARIABLE_ENTRIES = 10
MAX_ACTIONS = 20
MAX_ERRORS = 10
MAX_TRIGGER_CHARS = 1024
MAX_VARIABLE_NAME_CHARS = 128
SESSION_DEADLINE_S = 20.0
COMMAND_TIMEOUT_S = 10.0
# Binds the hashed evidence payload to one projection layout so a consumer can
# tell whether two digests are even comparable.
EVIDENCE_IDENTITY_SCHEMA = "ha-trace-evidence/v1"


class _TraceFailure(Exception):
    """A classified trace-collection failure awaiting serialization."""

    def __init__(self, code: str, message: str, suggestion: str | None = None) -> None:
        super().__init__(message)
        self.code = code
        self.message = message
        self.suggestion = suggestion


def _now_utc() -> datetime:
    """Return the current UTC instant; isolated for deterministic tests."""
    return datetime.now(UTC)


def _open_session(ha_url: str, ha_token: str) -> HaWebSocketSession:
    """Open one bounded authenticated WebSocket session.

    Args:
        ha_url: Home Assistant base URL.
        ha_token: Administrator long-lived access token.

    Returns:
        The authenticated session.
    """
    deadline = current_deadline_monotonic()
    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
    session_deadline = (
        SESSION_DEADLINE_S if remaining is None else min(SESSION_DEADLINE_S, remaining)
    )
    return HaWebSocketSession.connect(
        ha_url,
        ha_token,
        limits=TransportLimits(
            command_timeout_s=COMMAND_TIMEOUT_S,
            session_deadline_s=session_deadline,
        ),
        deadline_monotonic=deadline,
    )


def _error(code: str, message: str, retryable: bool = False, suggestion: str | None = None) -> str:
    """Serialize a structured, machine-classifiable failure."""
    payload: dict[str, Any] = {"code": code, "message": message, "retryable": retryable}
    if suggestion:
        payload["suggestion"] = suggestion
    return _error_response(payload)


def _classify_transport_error(exc: WebSocketTransportError) -> str:
    """Map a typed transport failure onto the trace error taxonomy."""
    if isinstance(exc, WebSocketAuthError):
        return "TRACE_UNAUTHORIZED"
    if isinstance(exc, WebSocketDeadlineError):
        return "DEADLINE_EXCEEDED"
    if isinstance(exc, WebSocketRemoteError):
        if exc.remote_code == "unauthorized":
            return "TRACE_UNAUTHORIZED"
        return "TRACE_UNAVAILABLE"
    if isinstance(exc, WebSocketOversizedError):
        return "TRACE_OVERSIZED"
    return "TRACE_UNAVAILABLE"


def _transport_failure(exc: WebSocketTransportError) -> _TraceFailure:
    """Classify a transport failure that ended the whole collection."""
    code = _classify_transport_error(exc)
    return _TraceFailure(
        code,
        "Home Assistant rejected the trace request",
        suggestion=(
            "verify the token belongs to an administrator user"
            if code == "TRACE_UNAUTHORIZED"
            else "verify Home Assistant connectivity and retry"
        ),
    )


def _parse_start(value: Any) -> datetime | None:
    """Parse the official ``timestamp.start`` value, or return None when it is not one.

    Home Assistant's JSON encoder renders the ``datetime`` inside a trace
    timestamp object with ``isoformat()``, so the official wire shape is a
    timezone-aware ISO 8601 string. Numbers, naive strings and missing values
    are not that shape and are never guessed into an instant.

    Args:
        value: The ``start`` (or ``finish``) field of a trace timestamp object.

    Returns:
        The instant normalized to UTC, or None.
    """
    if isinstance(value, bool) or not isinstance(value, str) or not value:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
        if parsed.tzinfo is None or parsed.utcoffset() is None:
            return None
        return parsed.astimezone(UTC)
    except (ValueError, OverflowError):
        return None


def _validate_common(
    domain: Any, item_id: Any, run_id: Any, limit: Any
) -> tuple[str, str, str | None, int] | str:
    """Validate the identity and bound fields shared by every trace collection path.

    Args:
        domain: Requested trace domain.
        item_id: Requested exact configuration identifier.
        run_id: Optional exact run identifier.
        limit: Requested maximum number of runs.

    Returns:
        Tuple of canonical (domain, item_id, run_id, limit) on success, or a
        serialized error string.
    """
    if not isinstance(domain, str) or domain not in TRACE_DOMAINS:
        return _error(
            "INVALID_ARGUMENTS",
            "domain must be 'automation' or 'script'",
            suggestion="use domain='automation' or domain='script'",
        )
    if not isinstance(item_id, str) or not item_id.strip():
        return _error("INVALID_ARGUMENTS", "item_id must be a non-empty string")
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        return _error("INVALID_ARGUMENTS", "run_id must be a non-empty string when provided")
    if isinstance(limit, bool) or not isinstance(limit, int) or not MIN_LIMIT <= limit <= MAX_LIMIT:
        return _error(
            "INVALID_ARGUMENTS",
            f"limit must be an integer between {MIN_LIMIT} and {MAX_LIMIT}",
        )
    return (
        str(domain),
        item_id.strip(),
        run_id.strip() if isinstance(run_id, str) else None,
        int(limit),
    )


def _validate(
    domain: Any, item_id: Any, run_id: Any, hours: Any, limit: Any
) -> tuple[str, str, str | None, int, int] | str:
    """Validate inputs at the boundary and return canonical values or an error.

    Args:
        domain: Requested trace domain.
        item_id: Requested exact configuration identifier.
        run_id: Optional exact run identifier.
        hours: Requested lookback window in hours.
        limit: Requested maximum number of runs.

    Returns:
        Tuple of canonical (domain, item_id, run_id, hours, limit) on success,
        or a serialized error string.
    """
    if not isinstance(domain, str) or domain not in TRACE_DOMAINS:
        return _error(
            "INVALID_ARGUMENTS",
            "domain must be 'automation' or 'script'",
            suggestion="use domain='automation' or domain='script'",
        )
    if not isinstance(item_id, str) or not item_id.strip():
        return _error("INVALID_ARGUMENTS", "item_id must be a non-empty string")
    if run_id is not None and (not isinstance(run_id, str) or not run_id.strip()):
        return _error("INVALID_ARGUMENTS", "run_id must be a non-empty string when provided")
    if isinstance(hours, bool) or not isinstance(hours, int) or not MIN_HOURS <= hours <= MAX_HOURS:
        return _error(
            "INVALID_ARGUMENTS",
            f"hours must be an integer between {MIN_HOURS} and {MAX_HOURS}",
        )
    common = _validate_common(domain, item_id, run_id, limit)
    if isinstance(common, str):
        return common
    canonical_domain, canonical_item_id, canonical_run_id, canonical_limit = common
    return canonical_domain, canonical_item_id, canonical_run_id, int(hours), canonical_limit


def _bounded_identity(value: str) -> bool:
    """Report whether a backend identifier fits the bounded response contract.

    Args:
        value: A run identifier returned by ``trace/list`` or ``trace/get``.

    Returns:
        True for a non-empty identifier without control characters that fits
        ``MAX_RUN_ID_CHARS``; identifiers are never truncated, because a
        shortened identifier names nothing.
    """
    return (
        bool(value)
        and len(value) <= MAX_RUN_ID_CHARS
        and value == value.strip()
        and not any(
            character.isspace() or unicodedata.category(character) == "Cc" for character in value
        )
    )


def _bounded_trigger(trigger: Any) -> Any:
    """Bound the official trigger description string and never echo a structured payload.

    Args:
        trigger: The ``trigger`` field of a trace payload.

    Returns:
        The unchanged description when it is a short string, a marked
        truncation for a long string, None when absent, and a content-free
        marker for any other shape.
    """
    if trigger is None:
        return None
    if isinstance(trigger, str):
        if len(trigger) <= MAX_TRIGGER_CHARS:
            return trigger
        return {"summary": trigger[:MAX_TRIGGER_CHARS], "truncated": True}
    return {"summary": "<non-string trigger descriptor omitted>", "truncated": True}


def _text_field(detail: dict[str, Any], key: str) -> str | None:
    """Return a string field of a trace payload, or None when it is absent."""
    value = detail.get(key)
    if value is not None and not isinstance(value, str):
        raise _TraceFailure("TRACE_MALFORMED", f"trace/get returned a non-string {key!r}")
    return value


def _summarize_trace_nodes(detail: dict[str, Any], evidence: dict[str, Any]) -> None:
    """Extract bounded changed-variable, action, and error summaries.

    Each class of evidence keeps its own limit: reaching one quota never stops
    the scan for the other classes. Variable values are never copied, so only
    names reach the client, and an error is reported by its node only because
    Home Assistant serializes the exception message, never its type.

    Args:
        detail: The ``trace/get`` result payload.
        evidence: The projection dict mutated in place with bounded summaries.
    """
    trace_nodes = detail.get("trace")
    nodes: dict[str, Any] = trace_nodes if isinstance(trace_nodes, dict) else {}

    changed: list[dict[str, Any]] = []
    errors: list[dict[str, Any]] = []
    actions: list[str] = []
    variables_truncated = False
    actions_truncated = False
    error_count = 0
    for node in sorted(nodes, key=str):
        if isinstance(node, str) and node.startswith("action/"):
            if len(actions) < MAX_ACTIONS:
                actions.append(node)
            else:
                actions_truncated = True
        entries = nodes[node]
        if not isinstance(entries, list):
            continue
        for entry in entries:
            if not isinstance(entry, dict):
                continue
            error = entry.get("error")
            if error is not None:
                error_count += 1
                if len(errors) < MAX_ERRORS:
                    errors.append({"node": node})
            variables = entry.get("changed_variables")
            if not isinstance(variables, dict):
                continue
            for name in sorted(variables, key=str):
                if len(changed) >= MAX_CHANGED_VARIABLE_ENTRIES:
                    variables_truncated = True
                    break
                item: dict[str, Any] = {
                    "node": node,
                    "variable": str(name)[:MAX_VARIABLE_NAME_CHARS],
                }
                if len(str(name)) > MAX_VARIABLE_NAME_CHARS:
                    item["name_truncated"] = True
                changed.append(item)
    if variables_truncated and changed:
        changed[-1]["truncated"] = True

    evidence["changed_variables"] = changed
    evidence["variables_truncated"] = variables_truncated
    evidence["actions"] = actions
    evidence["actions_truncated"] = actions_truncated
    evidence["errors"] = errors
    evidence["errors_truncated"] = error_count > MAX_ERRORS


def _project_evidence(domain: str, item_id: str, detail: dict[str, Any]) -> dict[str, Any]:
    """Build the value-free per-run projection from one ``trace/get`` result.

    Args:
        domain: Canonical trace domain.
        item_id: Exact configuration identifier.
        detail: The ``trace/get`` result payload.

    Returns:
        A bounded projection without raw trace, config, variable values, or
        error text.

    Raises:
        _TraceFailure: The payload does not have the official shape.
    """
    timestamp = detail.get("timestamp")
    if not isinstance(timestamp, dict):
        raise _TraceFailure("TRACE_MALFORMED", "returned an unexpected timestamp shape")
    start = _parse_start(timestamp.get("start"))
    finish_value = timestamp.get("finish")
    if start is None or (finish_value is not None and _parse_start(finish_value) is None):
        raise _TraceFailure("TRACE_MALFORMED", "returned an unexpected timestamp shape")
    finish = _parse_start(finish_value)
    context = detail.get("context")
    context_ids: dict[str, Any] = (
        {
            "id": context.get("id"),
            "parent_id": context.get("parent_id"),
            "user_id": context.get("user_id"),
        }
        if isinstance(context, dict)
        else {"id": None, "parent_id": None, "user_id": None}
    )
    projected_run_id = _text_field(detail, "run_id")
    if projected_run_id is not None and not _bounded_identity(projected_run_id):
        raise _TraceFailure("TRACE_MALFORMED", "returned a malformed run_id")
    evidence: dict[str, Any] = {
        "domain": domain,
        "item_id": item_id,
        "run_id": projected_run_id,
        "state": _text_field(detail, "state"),
        "script_execution": _text_field(detail, "script_execution"),
        "last_step": _text_field(detail, "last_step"),
        "timestamp": {
            "start": start.isoformat(),
            "finish": finish.isoformat() if finish is not None else None,
        },
        "context": context_ids,
        "not_triggered": detail.get("not_triggered") is True,
        "trigger": _bounded_trigger(detail.get("trigger")),
        "run_error": detail.get("error") is not None,
    }
    _summarize_trace_nodes(detail, evidence)
    return evidence


def _matching_summaries(trace_list: Any, domain: str, item_id: str) -> list[dict[str, Any]]:
    """Validate ``trace/list`` entries and keep the ones that name the requested item."""
    if not isinstance(trace_list, list):
        raise _TraceFailure("TRACE_MALFORMED", "trace/list returned an unexpected shape")
    if len(trace_list) > MAX_TRACE_LIST_ENTRIES:
        raise _TraceFailure(
            "TRACE_OVERSIZED",
            f"trace/list exceeds the {MAX_TRACE_LIST_ENTRIES}-entry bound",
        )
    matching: list[dict[str, Any]] = []
    for entry in trace_list:
        if not isinstance(entry, dict):
            raise _TraceFailure("TRACE_MALFORMED", "trace/list entry is not an object")
        entry_run_id = entry.get("run_id")
        entry_item_id = entry.get("item_id")
        entry_domain = entry.get("domain")
        if not isinstance(entry_run_id, str) or not entry_run_id:
            raise _TraceFailure("TRACE_MALFORMED", "trace/list entry lacks a run_id")
        if not _bounded_identity(entry_run_id):
            # Trace identifiers are echoed into the bounded response, so an
            # oversized or control-bearing value is malformed evidence rather
            # than something to carry through.
            raise _TraceFailure("TRACE_MALFORMED", "trace/list entry has a malformed run_id")
        if not isinstance(entry_item_id, str) or not isinstance(entry_domain, str):
            raise _TraceFailure("TRACE_MALFORMED", "trace/list entry lacks identity fields")
        if entry_item_id != item_id or entry_domain != domain:
            continue
        matching.append(entry)
    return matching


def _select_runs(
    matching: list[dict[str, Any]],
    run_id: str | None,
    domain: str,
    item_id: str,
    limit: int,
    window_start: datetime,
    now: datetime,
    no_runs_label: str = "in the requested window",
) -> tuple[list[tuple[dict[str, Any], bool]], int]:
    """Select the runs to read.

    An explicit run identifier is honored regardless of the window. The recent
    mode accepts only runs that started inside ``[window_start, now]``, where
    ``now`` is the instant the response reports as the end of the requested
    window, so no returned run is newer than the window it is reported against.

    Args:
        matching: Summaries that name the requested item.
        run_id: The explicit run identifier when one was requested.
        domain: Canonical trace domain.
        item_id: Exact configuration identifier.
        limit: Maximum number of runs to return.
        window_start: Lower bound of the requested window.
        now: Upper bound of the requested window.

    Returns:
        Each selected summary paired with whether it lies inside the requested
        window, plus the number of matching runs that lie inside the window.

    Raises:
        _TraceFailure: Nothing is retained, or a summary has no official
            start timestamp.
    """

    def starts_in_window(entry: dict[str, Any]) -> datetime | None:
        timestamp = entry.get("timestamp")
        parsed = _parse_start(timestamp.get("start")) if isinstance(timestamp, dict) else None
        return parsed if parsed is not None and window_start <= parsed <= now else None

    if run_id is not None:
        selected = [
            (entry, starts_in_window(entry) is not None)
            for entry in matching
            if entry["run_id"] == run_id
        ]
        if not selected:
            raise _TraceFailure(
                "TRACE_NOT_RETAINED",
                f"run {run_id!r} is not retained for {domain}.{item_id}",
                suggestion="omit run_id to list recently retained runs",
            )
        return selected, sum(1 for entry in matching if starts_in_window(entry) is not None)

    ordered: list[tuple[datetime, str, dict[str, Any]]] = []
    for entry in matching:
        timestamp = entry.get("timestamp")
        parsed = _parse_start(timestamp.get("start")) if isinstance(timestamp, dict) else None
        if parsed is None:
            raise _TraceFailure(
                "TRACE_MALFORMED", "trace/list entry has no official start timestamp"
            )
        if window_start <= parsed <= now:
            ordered.append((parsed, str(entry["run_id"]), entry))
    ordered.sort(key=lambda item: (item[0], item[1]), reverse=True)
    selected = [(entry, True) for _ts, _rid, entry in ordered[:limit]]
    if not selected:
        raise _TraceFailure(
            "TRACE_NOT_RETAINED",
            f"no {domain} runs for {item_id!r} are retained {no_runs_label}",
            suggestion=(
                "traces are retained only for recent executions; widen "
                "the window or trigger the automation once"
            ),
        )
    return selected, len(ordered)


def _read_details(
    session: HaWebSocketSession,
    domain: str,
    item_id: str,
    run_id: str | None,
    selected: list[tuple[dict[str, Any], bool]],
) -> tuple[list[dict[str, Any]], int, int]:
    """Read and project every selected run inside the still-open session.

    Args:
        session: The authenticated session; it stays open for every request.
        domain: Canonical trace domain.
        item_id: Exact configuration identifier.
        run_id: The explicit run identifier when one was requested.
        selected: Summaries chosen by :func:`_select_runs`, each paired with
            whether it lies inside the requested window.

    Returns:
        The evidence items, the number of runs that could not be read, and the
        number of returned runs that lie inside the requested window.

    Raises:
        _TraceFailure: An explicit run failed, or no selected run could be read.
    """
    evidence_items: list[dict[str, Any]] = []
    skipped = 0
    returned_in_window = 0
    first_failure: str | None = None
    for entry, in_window in selected:
        run_id_value = str(entry["run_id"])
        identity_conflict = False
        try:
            detail_raw = session.request(
                "trace/get", {"domain": domain, "item_id": item_id, "run_id": run_id_value}
            )
            if not isinstance(detail_raw, dict):
                raise _TraceFailure("TRACE_MALFORMED", "returned an unexpected shape")
            if (
                detail_raw.get("domain") != domain
                or detail_raw.get("item_id") != item_id
                or detail_raw.get("run_id") != run_id_value
            ):
                identity_conflict = True
                raise _TraceFailure("TRACE_MALFORMED", "returned an unexpected shape")
            evidence_items.append(_project_evidence(domain, item_id, detail_raw))
        except WebSocketTransportError as exc:
            failure = _transport_failure(exc)
            failure.message = f"trace/get for run {run_id_value!r} failed"
        except _TraceFailure as exc:
            failure = exc
            failure.message = f"trace/get for run {run_id_value!r} {failure.message}"
        else:
            returned_in_window += int(in_window)
            continue
        if run_id is not None or identity_conflict or failure.code == "DEADLINE_EXCEEDED":
            raise failure
        skipped += 1
        if first_failure is None:
            first_failure = failure.code
    if not evidence_items and first_failure is not None:
        raise _TraceFailure(
            first_failure,
            "no selected trace could be retrieved",
            suggestion=(
                "verify the token belongs to an administrator user"
                if first_failure == "TRACE_UNAUTHORIZED"
                else "verify Home Assistant connectivity and retry"
            ),
        )
    return evidence_items, skipped, returned_in_window


def _build_response(
    *,
    domain: str,
    item_id: str,
    run_id: str | None,
    hours: int | None,
    now: datetime,
    window_start: datetime,
    ha_version: str,
    runs_in_window: int,
    returned_in_window: int,
    evidence_items: list[dict[str, Any]],
    skipped: int,
) -> dict[str, Any]:
    """Assemble the public response and the stable evidence identity.

    The response carries the credential-sanitized projection, and the digest
    covers exactly that projection: two reads that differ only in text the
    sanitizer removes are one piece of evidence to the client and share one
    ``evidence_digest``. Request-time metadata (the requested window and the
    retention counts that depend on it) is reported but kept out of the digest.
    """
    sanitized_evidence = sanitize_response_data(evidence_items)
    observed_windows = [
        evidence["timestamp"]["start"]
        for evidence in sanitized_evidence
        if evidence["timestamp"]["start"]
    ]
    requested_windows: dict[str, Any] = {
        "start_utc": window_start.isoformat(),
        "end_utc": now.isoformat(),
    }
    if hours is not None:
        requested_windows["hours"] = hours
    response: dict[str, Any] = {
        "source": {
            "kind": "HA_WEBSOCKET_TRACE_API",
            "endpoints": ["get_config", "trace/list", "trace/get"],
        },
        "authority": {
            "required_scope": "administrator",
            "credential_authenticated": True,
            "note": (
                "requires an administrator long-lived access token; "
                "non-administrative authority fails closed"
            ),
        },
        "domain": domain,
        "item_id": item_id,
        "selected_run_ids": [evidence["run_id"] for evidence in sanitized_evidence],
        "requested_utc_window": requested_windows,
        "covered_utc_window": {
            "start_utc": min(observed_windows) if observed_windows else None,
            "end_utc": max(observed_windows) if observed_windows else None,
            "observed_runs": len(sanitized_evidence),
            "completeness": "RETAINED_TRACES_ONLY",
        },
        "ha_version": ha_version,
        "retention": {
            "source": "HA_TRACE_STORAGE",
            "completeness": "RETAINED_TRACES_ONLY",
            "matching_runs_in_window": runs_in_window,
            "omitted_runs": max(0, runs_in_window - returned_in_window),
            "skipped_unavailable_runs": skipped,
        },
        "evidence": sanitized_evidence,
    }
    if run_id is not None:
        response["run_id"] = run_id
    identity: dict[str, Any] = {
        "schema": EVIDENCE_IDENTITY_SCHEMA,
        "domain": domain,
        "item_id": item_id,
        "ha_version": ha_version,
        "evidence": sanitized_evidence,
    }
    response["evidence_digest"] = (
        "sha256:"
        + hashlib.sha256(
            json.dumps(identity, sort_keys=True, separators=(",", ":"), ensure_ascii=False).encode(
                "utf-8"
            )
        ).hexdigest()
    )
    return response


def collect_execution_evidence(
    domain: str,
    item_id: str,
    run_id: str | None,
    window_start: datetime,
    window_end: datetime,
    limit: int,
    ha_url: str,
    ha_token: str,
    no_runs_label: str = "in the requested window",
    strict_window: bool = False,
) -> dict[str, Any]:
    """Collect bounded execution evidence for one exact UTC window.

    Shared implementation owner for the public ``hours``-based tool and the
    history causal timeline. Arguments are canonical: the caller has already
    validated the identity fields and the bound, and both bounds are
    timezone-aware. One WebSocket session stays open from authentication
    through the last ``trace/get`` and is closed on every terminal path.

    Args:
        domain: Trace domain, 'automation' or 'script'.
        item_id: Exact configuration identifier.
        run_id: Optional exact run identifier.
        window_start: Inclusive lower bound of the requested window.
        window_end: Inclusive upper bound of the requested window.
        limit: Maximum number of selected runs, already bounded.
        ha_url: Home Assistant base URL.
        ha_token: Administrator long-lived access token.
        no_runs_label: Wording appended to the classified no-runs message.
        strict_window: Reject a run whose projected start falls outside the
            exact window. The public hours tool leaves this off to keep its
            historical behaviour; the timeline requires it so a summary and
            its detail cannot disagree about the interval.

    Returns:
        ``{"success": True, "response": response}`` with the value-free
        projection, or ``{"success": False, "error_code", "message",
        "suggestion"}`` for a classified failure.
    """
    session: HaWebSocketSession | None = None
    try:
        session = _open_session(ha_url, ha_token)
        config_result = session.request("get_config")
        if (
            not isinstance(config_result, dict)
            or not isinstance(config_result.get("version"), str)
            or not config_result["version"]
        ):
            raise _TraceFailure("TRACE_MALFORMED", "get_config returned an unexpected shape")
        # Home Assistant scopes trace/list to one item; a domain-wide list would let
        # unrelated automations push the response past the entry bound.
        trace_list = session.request("trace/list", {"domain": domain, "item_id": item_id})
        matching = _matching_summaries(trace_list, domain, item_id)
        selected, runs_in_window = _select_runs(
            matching, run_id, domain, item_id, limit, window_start, window_end, no_runs_label
        )
        evidence_items, skipped, returned_in_window = _read_details(
            session, domain, item_id, run_id, selected
        )
        if strict_window:
            for evidence in evidence_items:
                projected = evidence.get("timestamp")
                start = (
                    _parse_start(projected.get("start")) if isinstance(projected, dict) else None
                )
                if start is None or not window_start <= start <= window_end:
                    raise _TraceFailure(
                        "TRACE_WINDOW_MISMATCH",
                        "trace detail start contradicts the requested window",
                    )
        return {
            "success": True,
            "response": _build_response(
                domain=domain,
                item_id=item_id,
                run_id=run_id,
                hours=None,
                now=window_end,
                window_start=window_start,
                ha_version=str(config_result["version"]),
                runs_in_window=runs_in_window,
                returned_in_window=returned_in_window,
                evidence_items=evidence_items,
                skipped=skipped,
            ),
        }
    except WebSocketTransportError as exc:
        failure = _transport_failure(exc)
        return {
            "success": False,
            "error_code": failure.code,
            "message": failure.message,
            "suggestion": failure.suggestion,
        }
    except _TraceFailure as failure:
        return {
            "success": False,
            "error_code": failure.code,
            "message": failure.message,
            "suggestion": failure.suggestion,
        }
    except Exception as exc:
        _logger.warning("trace evidence collection failed: %s", type(exc).__name__)
        return {
            "success": False,
            "error_code": "TRACE_UNAVAILABLE",
            "message": f"trace collection failed: {type(exc).__name__}",
            "suggestion": None,
        }
    finally:
        if session is not None:
            session.close()


def _do_get_automation_execution_evidence(
    domain: str,
    item_id: str,
    run_id: str | None,
    hours: int,
    limit: int,
    ha_url: str,
    ha_token: str,
) -> str:
    """Collect bounded execution evidence for one automation or script item.

    Args:
        domain: Trace domain, 'automation' or 'script'.
        item_id: Exact configuration identifier.
        run_id: Optional exact run identifier; omitted selects recent runs.
        hours: Lookback window in hours (1-168).
        limit: Maximum number of selected runs (1-20).
        ha_url: Home Assistant base URL.
        ha_token: Administrator long-lived access token.

    Returns:
        JSON string with a success flag, the value-free projection, and a
        stable evidence digest, or a structured classified error.
    """
    if not ha_url or not ha_token:
        return _error(
            "CONFIG_ERROR",
            "HA_URL and HA_TOKEN must be configured",
            suggestion="configure an administrator long-lived access token",
        )
    validated = _validate(domain, item_id, run_id, hours, limit)
    if isinstance(validated, str):
        return validated
    domain, item_id, run_id, hours, limit = validated

    now = _now_utc()
    window_start = now - timedelta(hours=hours)
    collected = collect_execution_evidence(
        domain,
        item_id,
        run_id,
        window_start,
        now,
        limit,
        ha_url,
        ha_token,
        no_runs_label=f"in the last {hours} hours",
    )
    if not collected.get("success"):
        return _error(
            str(collected.get("error_code")),
            str(collected.get("message")),
            suggestion=collected.get("suggestion"),
        )
    response = collected["response"]
    response["requested_utc_window"]["hours"] = hours
    return _success_response(response)


def register_traces_tools(mcp: Any, ha_url: str, ha_token: str) -> None:
    """Register the trace evidence tool on the MCP server.

    Args:
        mcp: MCP operation adapter exposing the ``tool`` decorator.
        ha_url: Home Assistant base URL.
        ha_token: Home Assistant access token.
    """

    @mcp.tool()
    def get_automation_execution_evidence(
        domain: str,
        item_id: str,
        run_id: str | None = None,
        hours: int = DEFAULT_HOURS,
        limit: int = DEFAULT_LIMIT,
    ) -> str:
        """[READ] Retrieve bounded execution evidence for an automation or script.

        Uses only the official authenticated Home Assistant WebSocket trace
        API. Requires an administrator long-lived access token; lower
        authority fails closed. Returns a small redacted projection per
        retained run (state, timestamps, context IDs, trigger description,
        changed-variable names, action nodes, and the nodes where an error was
        recorded) plus a stable evidence digest. The raw trace,
        automation/script configuration, changed-variable values, and error text
        are never returned. The digest covers the returned evidence for one item
        on one Home Assistant version; it ignores the request time and the
        request kind, so an explicit read and a recent read of the same run agree.

        The callback is synchronous on purpose: the operation registry runs
        it on the bounded worker path, so WebSocket round trips never block
        the server event loop.

        Args:
            domain: Trace domain, 'automation' or 'script'.
            item_id: Exact configuration identifier of the automation or script.
            run_id: Optional exact run identifier; omit to select the most
                recent retained runs inside the requested window.
            hours: Lookback window in hours (1-168, default 24).
            limit: Maximum number of runs returned (1-20, default 5).

        Returns:
            JSON string with a success flag, requested and covered UTC
            windows, HA version, retention and completeness, per-run
            evidence, and a stable evidence digest. Missing traces fail
            with TRACE_NOT_RETAINED or TRACE_UNAVAILABLE, never as proof
            that no event happened.
        """
        try:
            return _do_get_automation_execution_evidence(
                domain, item_id, run_id, hours, limit, ha_url, ha_token
            )
        except Exception as e:
            return _error_response(str(e))
