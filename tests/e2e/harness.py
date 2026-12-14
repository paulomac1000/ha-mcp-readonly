"""Pure E2E harness helpers.

Importing this module must not read deployment configuration: every function
that talks to the live server receives its ``_call`` callable as a parameter,
so unit tests can exercise the harness with synthetic responders.
"""

from __future__ import annotations

import time
from collections.abc import Mapping
from typing import Any

CallFn = Any

_TRACE_DISCOVERY_DEADLINE_S = 120.0
_TRACE_CACHE: dict[str, Any] = {}

ABSENCE_ERROR_CODES = {"TRACE_NOT_RETAINED"}


class TraceDiscoveryIncomplete(AssertionError):
    """Budget exhaustion left candidates unchecked: absence is not proven."""


def is_identifier(value: object) -> bool:
    """Return whether a value is an identifier-shaped automation reference."""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        return False
    return all(character.isalnum() or character in "_.-" for character in value)


def tool_result_ok(tool_name: str, payload: object) -> tuple[bool, str]:
    """Validate the complete REST tool envelope, not just the transport layer.

    The adapter returns HTTP 200 with ``success: true`` even when the nested
    operation failed (for example ``TRACE_MALFORMED``), so positive-path
    acceptance must inspect the nested ``result`` as well.

    Returns:
        ``(ok, reason)``. ``reason`` names the tool and carries a bounded,
        sanitized detail; full Home Assistant payloads are never included.
    """
    if not isinstance(payload, dict):
        return False, f"{tool_name}: response is not a JSON object"
    if payload.get("success") is not True:
        error = payload.get("error")
        if isinstance(error, dict):
            detail = str(error.get("code", "UNKNOWN"))[:60]
        else:
            detail = str(error)[:60] if error else "no error detail"
        return False, f"{tool_name}: envelope success=False ({detail})"
    result = payload.get("result")
    if not isinstance(result, dict):
        return False, (f"{tool_name}: nested result missing or malformed ({type(result).__name__})")
    if result.get("success") is not True:
        error = result.get("error")
        if isinstance(error, dict):
            detail = f"{error.get('code', 'UNKNOWN')}: {str(error.get('message', ''))[:120]}"
        else:
            detail = str(error)[:120] if error else "no error detail"
        return False, f"{tool_name}: operation failed ({detail})"
    return True, ""


def _missing_required_arguments(tool: dict, params: dict | None) -> list[str]:
    """Return required argument names that no driver supplies."""
    schema = tool.get("parameters") or {}
    required = schema.get("required") if isinstance(schema, dict) else None
    if not isinstance(required, list):
        return []
    provided = params if isinstance(params, dict) else {}
    return [str(name) for name in required if provided.get(name) in (None, "")]


def _listing(
    _call: CallFn, name: str, list_key: str, **extra: Any
) -> tuple[list[dict[str, Any]], str | None]:
    """Read one listing, separating valid emptiness from a failed call.

    Returns:
        ``(items, None)`` for a successful (possibly empty) listing, or
        ``((), reason)`` when the call itself failed.
    """
    try:
        payload = _call(name, **extra)
    except Exception as exc:
        return [], f"{name} failed: {type(exc).__name__}"
    if not isinstance(payload, dict) or payload.get("success") is not True:
        error = payload.get("error") if isinstance(payload, dict) else None
        reason = error.get("code", "UNKNOWN") if isinstance(error, dict) else "malformed listing"
        return [], f"{name} failed: {reason}"
    items = payload.get(list_key)
    if items is None:
        return [], f"{name} response is missing '{list_key}'"
    if not isinstance(items, list):
        return [], f"{name} response '{list_key}' is not a list"
    return [item for item in items if isinstance(item, dict)], None


def reset_trace_cache() -> None:
    """Clear the qualified trace-fixture cache (unit-test isolation)."""
    _TRACE_CACHE.clear()


_HISTORY_ENV_CACHE: dict[str, str | None] = {}


def reset_history_environment_cache() -> None:
    """Clear the qualified history environment contract (unit-test isolation)."""
    _HISTORY_ENV_CACHE.clear()


def qualify_history_environment_contract(ha_url: str, ha_token: str) -> str | None:
    """Independently qualify the deployment's history filter contract.

    Performs two bounded direct Home Assistant REST reads (never through the
    product tool, never logging tokens or raw bodies): an unfiltered history
    read that must fail with HTTP 400 and a body naming ``filter_entity_id``,
    and a filtered history read that must succeed. When both hold, the
    bounded upstream reason is returned as the qualified environment
    capability evidence; otherwise ``None`` means the restriction cause is
    not established and must not be claimed.

    Args:
        ha_url: Home Assistant base URL.
        ha_token: Home Assistant access token.

    Returns:
        The bounded upstream reason naming the missing filter, or None.
    """
    if "reason" in _HISTORY_ENV_CACHE:
        return _HISTORY_ENV_CACHE["reason"]
    reason: str | None = None
    if ha_url and ha_token:
        import requests

        headers = {"Authorization": f"Bearer {ha_token}"}
        try:
            unfiltered = requests.get(
                f"{ha_url.rstrip('/')}/api/history/period/2026-01-01T00:00:00.000Z",
                headers=headers,
                timeout=30,
            )
            filtered_ok = (
                requests.get(
                    f"{ha_url.rstrip('/')}/api/history/period/2026-01-01T00:00:00.000Z"
                    "?filter_entity_id=sun.sun",
                    headers=headers,
                    timeout=30,
                ).status_code
                == 200
            )
        except requests.RequestException:
            unfiltered = None
            filtered_ok = False
        if unfiltered is not None and unfiltered.status_code == 400 and filtered_ok:
            try:
                message = str(unfiltered.json().get("message", ""))
            except ValueError:
                message = ""
            if "filter_entity_id" in message:
                reason = message.strip()[:120]
    _HISTORY_ENV_CACHE["reason"] = reason
    return reason


def _filtered_probe_is_structurally_valid(data: object, entity: str) -> bool:
    """Check that a filtered probe returned the real public history contract.

    A bare ``success=True`` envelope is not sufficient: the probe must carry
    the Recorder-sourced window, consistent totals, a change list whose every
    entry belongs to the requested entity, and coherent emptiness semantics.
    """
    if not isinstance(data, dict) or data.get("success") is not True:
        return False
    for field in ("changes", "total_changes", "period_minutes", "requested_utc_window"):
        if field not in data:
            return False
    changes = data["changes"]
    if not isinstance(changes, list) or not isinstance(data["total_changes"], int):
        return False
    if data["total_changes"] < len(changes):
        return False
    window = data["requested_utc_window"]
    if not isinstance(window, dict) or window.get("source") != "HA_RECORDER_HISTORY_API":
        return False
    for change in changes:
        if not isinstance(change, dict) or change.get("entity_id") != entity:
            return False
    if data["total_changes"] == 0:
        return changes == []
    return bool(changes)


def classify_unfiltered_history_rejection(
    data: Mapping[str, Any],
    probe_call: CallFn,
    entity: str | None,
    upstream_reason: str | None = None,
) -> tuple[bool, str]:
    """Distinguish the recorded missing-filter history restriction from any
    unrelated failure.

    A differential probe alone cannot establish causation: an unrelated 400
    followed by a successful filtered read would also pass it. The recorded
    restriction is therefore confirmed only when ALL of the following hold:

    1. The unfiltered invocation failed with the recorded history-400 shape.
    2. Qualified environment capability evidence (``upstream_reason`` from
       :func:`qualify_history_environment_contract`) names the missing
       ``filter_entity_id`` as the upstream cause.
    3. A bounded filtered probe with otherwise identical parameters returned
       a structurally valid Recorder operation result for the requested
       entity.

    Authentication failures, transport errors, timeouts, malformed
    responses, any other failure shape, and any missing evidence leg are
    never classified as the recorded condition.

    Args:
        data: Parsed operation response of the failed unfiltered invocation.
        probe_call: Callable that performs the bounded filtered probe with
            otherwise identical parameters.
        entity: A state-confirmed entity id used for the probe, or None.
        upstream_reason: Qualified upstream reason naming the missing filter,
            or None when the cause has not been established.

    Returns:
        ``(True, reason)`` when the recorded restriction is confirmed,
        ``(False, explanation)`` when the failure must remain a failure.
    """
    detail = str(data.get("error", ""))
    if "Failed to fetch history" not in detail or "400" not in detail:
        return False, (f"failure shape is not the recorded history 400 rejection: {detail[:160]}")
    if not upstream_reason or "filter_entity_id" not in upstream_reason:
        return False, (
            "upstream cause not established: no qualified environment evidence "
            "names the missing filter_entity_id restriction"
        )
    if not entity:
        return False, "no state-confirmed entity available to run the distinguishing probe"
    probe = probe_call("get_recent_state_changes", entity_ids=entity, minutes=10)
    if not _filtered_probe_is_structurally_valid(probe, entity):
        return False, (
            "filtered probe did not return a structurally valid Recorder "
            "operation result for the requested entity"
        )
    return True, (
        "unfiltered history rejected with 400; the deployment's history API "
        f"names '{upstream_reason}' and the identical filtered request "
        "returned a structurally valid Recorder result (missing-filter "
        "restriction confirmed)"
    )


def discover_trace_owner(
    _call: CallFn, *, deadline_s: float = _TRACE_DISCOVERY_DEADLINE_S
) -> dict | None:
    """Resolve an owner with retained execution traces, using real identifiers.

    The qualified fixture is cached for the process so repeated calls reuse the
    same evidence identity. Failure semantics: only a successful read without
    retained traces (``TRACE_NOT_RETAINED`` or an explicitly empty evidence
    list) means the candidate is not a fixture; malformed responses, unknown
    error codes, authorization failures and transport errors fail the discovery
    loudly instead of being reported as "no fixture". Candidate enumeration is
    bounded by one wall-clock discovery deadline that starts before the owner
    listings and covers both listings and every evidence read; remaining
    time is checked before each listing and each read, and is passed to the
    transport wrapper as ``_budget_s`` so a request cannot outlive the
    applicable budget. The harness stops initiating reads once the budget is
    exhausted.

    Args:
        _call: Callable that performs one authenticated tool call.
        deadline_s: Wall-clock budget shared by listings and evidence reads.

    Returns:
        ``{"trace_domain", "trace_item_id"}`` for the qualified owner, or None
        when this environment genuinely exposes no trace-bearing owner.

    Raises:
        AssertionError: when a candidate read or a listing fails for a
            non-absence reason.
        TraceDiscoveryIncomplete: when the discovery budget is exhausted with
            candidates still unchecked (never reported as absence).
    """
    if _TRACE_CACHE:
        kind = _TRACE_CACHE.get("kind")
        if kind == "found":
            return dict(_TRACE_CACHE["owner"])
        if kind == "absent":
            return None
        if kind == "incomplete":
            raise TraceDiscoveryIncomplete(str(_TRACE_CACHE["message"]))
        raise AssertionError(str(_TRACE_CACHE["message"]))

    discovery_deadline = time.monotonic() + deadline_s
    candidates: list[tuple[str, str]] = []
    listing_failures: list[str] = []
    for name, key in (("list_automations", "automations"), ("list_scripts", "scripts")):
        listing_remaining = discovery_deadline - time.monotonic()
        if listing_remaining <= 0:
            message = (
                "trace discovery deadline exhausted before owner listing "
                f"{name} (deadline {deadline_s}s)"
            )
            _TRACE_CACHE.clear()
            _TRACE_CACHE.update({"kind": "incomplete", "message": message})
            raise TraceDiscoveryIncomplete(message)
        items, failure = _listing(_call, name, key, _budget_s=round(listing_remaining, 3))
        if failure:
            listing_failures.append(failure)
            continue
        for item in items:
            item_id = item.get("id") or item.get("script_id")
            if is_identifier(item_id):
                candidates.append(
                    ("automation" if name == "list_automations" else "script", str(item_id))
                )
    if listing_failures:
        # A failed listing is a real discovery failure even when another
        # listing supplied candidates; it must not be reported as absence.
        message = "trace discovery could not list owners: " + "; ".join(listing_failures)
        _TRACE_CACHE.clear()
        _TRACE_CACHE.update({"kind": "failed", "message": message})
        raise AssertionError(message)

    if not candidates:
        _TRACE_CACHE.clear()
        _TRACE_CACHE.update({"kind": "absent"})
        return None

    hard_failures: list[str] = []
    for index, (domain, item_id) in enumerate(candidates):
        remaining = discovery_deadline - time.monotonic()
        if remaining <= 0:
            message = (
                "trace discovery deadline exhausted with unchecked candidates: "
                f"{len(candidates) - index} owners unchecked of {len(candidates)} "
                f"total, deadline {deadline_s}s, remaining budget 0.000s"
            )
            _TRACE_CACHE.clear()
            _TRACE_CACHE.update({"kind": "incomplete", "message": message})
            raise TraceDiscoveryIncomplete(message)
        try:
            data = _call(
                "get_automation_execution_evidence",
                domain=domain,
                item_id=item_id,
                hours=168,
                limit=1,
                _budget_s=round(remaining, 3),
            )
        except Exception as exc:
            hard_failures.append(f"{domain}:{item_id}: transport={type(exc).__name__}")
            continue
        if not isinstance(data, dict) or data.get("success") is not True:
            error = data.get("error") if isinstance(data, dict) else None
            code = error.get("code", "UNKNOWN") if isinstance(error, dict) else "malformed"
            if code in ABSENCE_ERROR_CODES:
                continue
            hard_failures.append(f"{domain}:{item_id}: {code}")
            continue
        evidence = data.get("evidence")
        if not isinstance(evidence, list) or not all(isinstance(item, dict) for item in evidence):
            hard_failures.append(f"{domain}:{item_id}: malformed evidence shape")
            continue
        if not evidence:
            continue
        state = {"trace_domain": domain, "trace_item_id": item_id}
        _TRACE_CACHE.clear()
        _TRACE_CACHE.update({"kind": "found", "owner": state})
        return dict(state)
    if hard_failures:
        message = "trace discovery failed for every candidate: " + "; ".join(hard_failures[:5])
        _TRACE_CACHE.clear()
        _TRACE_CACHE.update({"kind": "failed", "message": message})
        raise AssertionError(message)
    _TRACE_CACHE.clear()
    _TRACE_CACHE.update({"kind": "absent"})
    return None
