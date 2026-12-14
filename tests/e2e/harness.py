"""Pure E2E harness helpers.

Importing this module must not read deployment configuration: every function
that talks to the live server receives its ``_call`` callable as a parameter,
so unit tests can exercise the harness with synthetic responders.
"""

from __future__ import annotations

import time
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


def _listing(_call: CallFn, name: str, list_key: str) -> tuple[list[dict[str, Any]], str | None]:
    """Read one listing, separating valid emptiness from a failed call.

    Returns:
        ``(items, None)`` for a successful (possibly empty) listing, or
        ``((), reason)`` when the call itself failed.
    """
    try:
        payload = _call(name)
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
    bounded by ``_TRACE_DISCOVERY_BUDGET``.

    Args:
        _call: Callable that performs one authenticated tool call.

    Returns:
        ``{"trace_domain", "trace_item_id"}`` for the qualified owner, or None
        when this environment genuinely exposes no trace-bearing owner.

    Raises:
        AssertionError: when a candidate read or a listing fails for a
            non-absence reason.
    """
    if _TRACE_CACHE:
        if _TRACE_CACHE.get("error"):
            raise AssertionError(_TRACE_CACHE["error"])
        owner = _TRACE_CACHE.get("owner")
        return dict(owner) if isinstance(owner, dict) else None

    candidates: list[tuple[str, str]] = []
    listing_failures: list[str] = []
    for name, key in (("list_automations", "automations"), ("list_scripts", "scripts")):
        items, failure = _listing(_call, name, key)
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
        raise AssertionError(
            "trace discovery could not list owners: " + "; ".join(listing_failures)
        )

    if not candidates:
        _TRACE_CACHE.clear()
        _TRACE_CACHE["owner"] = None
        return None

    hard_failures: list[str] = []
    deadline = time.monotonic() + deadline_s
    for index, (domain, item_id) in enumerate(candidates):
        if time.monotonic() >= deadline:
            message = (
                "trace discovery deadline exhausted with unchecked candidates: "
                f"{len(candidates) - index} owners unchecked of {len(candidates)} "
                f"total, deadline {deadline_s}s"
            )
            _TRACE_CACHE.clear()
            _TRACE_CACHE["error"] = message
            raise TraceDiscoveryIncomplete(message)
            _TRACE_CACHE.clear()
            _TRACE_CACHE["error"] = message
            raise TraceDiscoveryIncomplete(message)
        try:
            data = _call(
                "get_automation_execution_evidence",
                domain=domain,
                item_id=item_id,
                hours=168,
                limit=1,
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
        _TRACE_CACHE["owner"] = state
        return dict(state)
    if hard_failures:
        message = "trace discovery failed for every candidate: " + "; ".join(hard_failures[:5])
        _TRACE_CACHE.clear()
        _TRACE_CACHE["error"] = message
        raise AssertionError(message)
    _TRACE_CACHE.clear()
    _TRACE_CACHE["owner"] = None
    return None
