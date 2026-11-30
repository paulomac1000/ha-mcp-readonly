"""
Config Entry Lifecycle Analysis

Provides lifecycle classification for Home Assistant config entries:
- ConfigEntryLifecycle frozen dataclass (state, reason, api_state, disabled_by)
- fetch_entry_states(ha_url, ha_token) -> entry_id to API state mapping
- classify_entry_lifecycle(entry, api_states, entity_count) -> ConfigEntryLifecycle
- classify_domain_lifecycle(lifecycles) -> domain-level state/reason/per_entry summary
"""

import logging
from collections.abc import Mapping
from dataclasses import asdict, dataclass
from typing import Any, Protocol

from tools.utils import make_ha_request

_logger = logging.getLogger(__name__)

TOOLS_VERSION = "1.0.0"

# Normalized lifecycle states for a single config entry.
ACTIVE = "ACTIVE"
LOADED_INERT = "LOADED_INERT"
CONFIGURED_NOT_LOADED = "CONFIGURED_NOT_LOADED"
UNKNOWN = "UNKNOWN"

# Domain-level aggregate state when entries disagree.
PARTIAL = "PARTIAL"

# Only REST API state meaning the entry is actually loaded.
LOADED_API_STATE = "loaded"

# REST API states meaning the entry is configured but not loaded.
_NOT_LOADED_API_STATES = frozenset(
    {
        "setup_retry",
        "setup_error",
        "failed",
        "not_loaded",
        "migration_error",
        "failed_unload",
        "setup_in_progress",
        "unload_in_progress",
    }
)


@dataclass(frozen=True)
class ConfigEntryLifecycle:
    """Lifecycle classification of a single Home Assistant config entry.

    Attributes:
        state: Normalized lifecycle state (ACTIVE, LOADED_INERT, CONFIGURED_NOT_LOADED, UNKNOWN).
        reason: Human-readable explanation for the classification.
        api_state: Raw state reported by the config entry REST API, or None when unknown.
        disabled_by: Raw disabled_by value from the entry, or None when enabled.
    """

    state: str
    reason: str
    api_state: str | None
    disabled_by: str | None


@dataclass(frozen=True, slots=True)
class ConfigEntryStateEvidence:
    """Authoritative config-entry API evidence from one response.

    Attributes:
        states: Entry ID to API state for rows usable for lifecycle evidence.
        rows: Usable API rows with stable IDs, preserving response metadata.
        complete: Whether every row of the response was usable.
        disabled_owner_ids: Entry IDs explicitly disabled by this response.
        known_owner_ids: Entry IDs for which this response reports enabled or
            disabled status. A row without ``disabled_by`` stays unknown.
    """

    states: Mapping[str, str]
    rows: tuple[Mapping[str, Any], ...]
    complete: bool
    disabled_owner_ids: frozenset[str]
    known_owner_ids: frozenset[str]


class HARequestFn(Protocol):
    def __call__(
        self, ha_url: str | None, ha_token: str | None, endpoint: str, *, timeout: int = 10
    ) -> dict[str, Any]: ...


def _entry_state_evidence_from_result(
    result: dict[str, Any],
) -> ConfigEntryStateEvidence | None:
    """Parse one config-entry API response into bounded evidence."""
    if not result.get("success") or not isinstance(result.get("data"), list):
        return None
    states: dict[str, str] = {}
    rows: list[Mapping[str, Any]] = []
    disabled_owner_ids: set[str] = set()
    known_owner_ids: set[str] = set()
    seen_ids: set[str] = set()
    conflicted_ids: set[str] = set()
    complete = True

    def invalidate(entry_id: str) -> None:
        conflicted_ids.add(entry_id)
        states.pop(entry_id, None)
        rows[:] = [row for row in rows if row.get("entry_id") != entry_id]
        disabled_owner_ids.discard(entry_id)
        known_owner_ids.discard(entry_id)

    for entry in result["data"]:
        if not isinstance(entry, dict):
            complete = False
            continue
        entry_id = entry.get("entry_id")
        if not isinstance(entry_id, str) or not entry_id.strip():
            complete = False
            continue
        canonical_id = entry_id.strip()
        if canonical_id in conflicted_ids or entry_id in seen_ids:
            invalidate(canonical_id)
            complete = False
            continue
        if entry_id != canonical_id:
            # A padded ID is never evidence. It only proves that its canonical
            # counterpart is ambiguous in this response, in either row order.
            if canonical_id in seen_ids:
                invalidate(canonical_id)
            else:
                conflicted_ids.add(canonical_id)
            complete = False
            continue
        seen_ids.add(entry_id)

        disabled_by = entry.get("disabled_by")
        has_usable_disable_field = "disabled_by" in entry and (
            disabled_by is None or (isinstance(disabled_by, str) and disabled_by)
        )
        if has_usable_disable_field:
            known_owner_ids.add(entry_id)
            if disabled_by:
                disabled_owner_ids.add(entry_id)

        state = entry.get("state")
        if not isinstance(state, str) or not state or state != state.strip():
            complete = False
            continue

        states[entry_id] = state
        rows.append(entry)
    return ConfigEntryStateEvidence(
        states=states,
        rows=tuple(rows),
        complete=complete,
        disabled_owner_ids=frozenset(disabled_owner_ids),
        known_owner_ids=frozenset(known_owner_ids),
    )


def fetch_entry_state_evidence(
    ha_url: str | None, ha_token: str | None, *, request_fn: HARequestFn | None = None
) -> ConfigEntryStateEvidence | None:
    """Fetch config-entry states, API metadata, and response completeness.

    Args:
        ha_url: Home Assistant base URL, or None when unconfigured.
        ha_token: Long-lived access token, or None when unconfigured.

    Returns:
        Evidence from one authoritative config-entry response, or None when the
        API is unreachable. Rows are excluded when their identity or state is
        ambiguous; the completeness flag records that gap.
    """
    result = (request_fn or make_ha_request)(
        ha_url, ha_token, "/api/config/config_entries/entry", timeout=30
    )
    return _entry_state_evidence_from_result(result)


def fetch_entry_state_report(
    ha_url: str | None, ha_token: str | None, *, request_fn: HARequestFn | None = None
) -> tuple[dict[str, str], bool] | None:
    """Fetch per-entry states and whether every row of the response was usable.

    Args:
        ha_url: Home Assistant base URL, or None when unconfigured.
        ha_token: Long-lived access token, or None when unconfigured.

    Returns:
        The mapping of entry_id to API state and whether the response was
        complete, or None when the API is unreachable. A row that is not an
        object, or that carries no entry id or state, makes the report
        incomplete: the entries it would have listed are then unknown.
    """
    evidence = fetch_entry_state_evidence(ha_url, ha_token, request_fn=request_fn)
    if evidence is None:
        return None
    return dict(evidence.states), evidence.complete


def fetch_entry_states(
    ha_url: str | None, ha_token: str | None, *, request_fn: HARequestFn | None = None
) -> dict[str, str] | None:
    """Fetch real per-entry states from the Home Assistant config entry API.

    ``GET /api/config/config_entries/entry`` is the only source of true entry
    states; ``.storage/core.config_entries`` carries no ``state`` field at all.

    Args:
        ha_url: Home Assistant base URL, or None when unconfigured.
        ha_token: Long-lived access token, or None when unconfigured.

    Returns:
        Mapping of entry_id to API state, or None when the API is unreachable
        so callers can distinguish "no state available" from a real state.
    """
    report = fetch_entry_state_report(ha_url, ha_token, request_fn=request_fn)
    return None if report is None else report[0]


def classify_entry_lifecycle(
    entry: dict[str, Any],
    api_states: dict[str, str] | None,
    entity_count: int | None,
) -> ConfigEntryLifecycle:
    """Classify the lifecycle of a single config entry from its API state.

    Args:
        entry: Config entry record with entry_id and an optional disabled_by value.
        api_states: Mapping of entry_id to API state, or None when the API is unavailable.
        entity_count: Number of entities provided by the entry, or None when
            the caller intentionally skipped registry lookup.

    Returns:
        A frozen ConfigEntryLifecycle describing the entry's lifecycle.
    """
    disabled_by = entry.get("disabled_by")
    entry_id = entry.get("entry_id")
    api_state = api_states.get(entry_id) if api_states is not None and entry_id else None

    if disabled_by:
        return ConfigEntryLifecycle(
            state=CONFIGURED_NOT_LOADED,
            reason=f"Disabled by {disabled_by}",
            api_state=api_state,
            disabled_by=disabled_by,
        )

    if api_states is None:
        return ConfigEntryLifecycle(
            state=UNKNOWN,
            reason="Config entry API is unavailable",
            api_state=None,
            disabled_by=None,
        )

    if not entry_id:
        return ConfigEntryLifecycle(
            state=UNKNOWN,
            reason="Entry has no entry_id",
            api_state=None,
            disabled_by=None,
        )

    if api_state is None:
        return ConfigEntryLifecycle(
            state=UNKNOWN,
            reason=f"Entry {entry_id} is not reported by the config entry API",
            api_state=None,
            disabled_by=None,
        )

    if api_state == LOADED_API_STATE:
        if entity_count is None:
            return ConfigEntryLifecycle(
                state=UNKNOWN,
                reason="Entry is loaded but its entity count was not observed",
                api_state=api_state,
                disabled_by=None,
            )
        if entity_count == 0:
            return ConfigEntryLifecycle(
                state=LOADED_INERT,
                reason="Entry is loaded but provides no entities",
                api_state=api_state,
                disabled_by=None,
            )
        return ConfigEntryLifecycle(
            state=ACTIVE,
            reason=f"Entry is loaded and provides {entity_count} entities",
            api_state=api_state,
            disabled_by=None,
        )

    if api_state in _NOT_LOADED_API_STATES:
        return ConfigEntryLifecycle(
            state=CONFIGURED_NOT_LOADED,
            reason=f"Entry state is {api_state}; configured but not loaded",
            api_state=api_state,
            disabled_by=None,
        )

    return ConfigEntryLifecycle(
        state=UNKNOWN,
        reason=f"Unrecognized config entry state: {api_state}",
        api_state=api_state,
        disabled_by=None,
    )


def classify_domain_lifecycle(lifecycles: dict[str, ConfigEntryLifecycle]) -> dict[str, Any]:
    """Aggregate per-entry lifecycles into a domain-level summary.

    Args:
        lifecycles: Mapping of entry_id to its ConfigEntryLifecycle classification.

    Returns:
        Dict with state, reason, and per_entry details. State is PARTIAL when
        entries disagree and UNKNOWN when there are no entries.
    """
    per_entry = {entry_id: asdict(lifecycle) for entry_id, lifecycle in lifecycles.items()}

    if not lifecycles:
        return {
            "state": UNKNOWN,
            "reason": "No config entries for this domain",
            "per_entry": per_entry,
        }

    states = {lifecycle.state for lifecycle in lifecycles.values()}

    if len(states) == 1:
        state = states.pop()
        reason = f"All {len(lifecycles)} entries are {state}"
    else:
        state = PARTIAL
        reason = f"Entries disagree: {', '.join(sorted(states))}"

    return {"state": state, "reason": reason, "per_entry": per_entry}
