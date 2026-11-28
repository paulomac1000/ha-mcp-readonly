"""Ownership and source-evidence classification for orphan audits.

The module separates observed references from registry ownership. A registry
entry without consumers is only a candidate until authoritative owner
lifecycle and complete source coverage support a stronger finding. No result
in this module authorizes deletion or remediation.
"""

from __future__ import annotations

import hashlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from typing import Any

MISSING_REFERENCE_CANDIDATE = "MISSING_REFERENCE_CANDIDATE"
REFERENCE_CANDIDATE = "REFERENCE_CANDIDATE"
DYNAMIC_REFERENCE_UNRESOLVED = "DYNAMIC_REFERENCE_UNRESOLVED"
REGISTRY_ORPHAN_CANDIDATE = "REGISTRY_ORPHAN_CANDIDATE"
REGISTRY_ORPHAN_EVIDENCED = "REGISTRY_ORPHAN_EVIDENCED"
INSUFFICIENT_COVERAGE = "INSUFFICIENT_COVERAGE"

_COMPLETE_SOURCE_STATUSES = frozenset({"SCANNED", "NOT_PRESENT"})
_NOT_LOADED_OWNER_STATES = frozenset(
    {
        "not_loaded",
        "setup_retry",
        "setup_error",
        "failed",
        "migration_error",
        "failed_unload",
        "setup_in_progress",
        "unload_in_progress",
    }
)


@dataclass(frozen=True, slots=True)
class OwnerIdentity:
    """Positive identity evidence linking a registry entity to its owner."""

    kind: str
    owner_id: str
    config_entry_id: str | None
    evidence: tuple[str, ...]


def source_coverage_complete(
    coverage: Mapping[str, str], dynamic_unresolved: Sequence[str]
) -> bool:
    """Return True only when every required source was actually checked."""
    if dynamic_unresolved:
        return False
    return all(status in _COMPLETE_SOURCE_STATUSES for status in coverage.values())


def resolve_owner_identity(
    entity: Mapping[str, Any],
    devices_by_id: Mapping[str, Mapping[str, Any]],
) -> OwnerIdentity:
    """Resolve positive owner identity without inferring runtime lifecycle."""
    config_entry_id = entity.get("config_entry_id")
    if isinstance(config_entry_id, str) and config_entry_id:
        return OwnerIdentity(
            kind="config_entry",
            owner_id=config_entry_id,
            config_entry_id=config_entry_id,
            evidence=("entity_registry.config_entry_id",),
        )

    device_id = entity.get("device_id")
    if isinstance(device_id, str):
        device = devices_by_id.get(device_id)
        if isinstance(device, Mapping):
            entries = device.get("config_entries")
            if isinstance(entries, list):
                valid = sorted({value for value in entries if isinstance(value, str) and value})
                if len(valid) == 1:
                    return OwnerIdentity(
                        kind="device_config_entry",
                        owner_id=valid[0],
                        config_entry_id=valid[0],
                        evidence=("entity_registry.device_id", "device_registry.config_entries"),
                    )

    platform = entity.get("platform")
    unique_id = entity.get("unique_id")
    if isinstance(platform, str) and platform and isinstance(unique_id, str) and unique_id:
        return OwnerIdentity(
            kind="integration_identity",
            owner_id=f"{platform}:{unique_id}",
            config_entry_id=None,
            evidence=("entity_registry.platform", "entity_registry.unique_id"),
        )

    return OwnerIdentity(
        kind="unattributed",
        owner_id="unattributed",
        config_entry_id=None,
        evidence=(),
    )


def classify_registry_entity(
    entity_id: str,
    entity: Mapping[str, Any],
    devices_by_id: Mapping[str, Mapping[str, Any]],
    referenced: set[str],
    dynamic_unresolved: Sequence[str],
    coverage: Mapping[str, str],
    entry_states: Mapping[str, str] | None,
) -> tuple[str, OwnerIdentity, list[str]]:
    """Classify one registry entity without granting deletion authority."""
    owner = resolve_owner_identity(entity, devices_by_id)
    if entity_id in referenced:
        return REFERENCE_CANDIDATE, owner, []
    if entity_id in dynamic_unresolved:
        return DYNAMIC_REFERENCE_UNRESOLVED, owner, []

    complete = source_coverage_complete(coverage, dynamic_unresolved)
    if not complete:
        return REGISTRY_ORPHAN_CANDIDATE, owner, ["INCOMPLETE_SOURCE_COVERAGE"]

    if owner.config_entry_id is None:
        return REGISTRY_ORPHAN_CANDIDATE, owner, ["OWNER_LIFECYCLE_NOT_AUTHORITATIVE"]
    if entry_states is None:
        return REGISTRY_ORPHAN_CANDIDATE, owner, ["CONFIG_ENTRY_API_UNAVAILABLE"]

    owner_state = entry_states.get(owner.config_entry_id)
    if owner_state is None:
        return REGISTRY_ORPHAN_EVIDENCED, owner, ["CONFIG_ENTRY_ABSENT_FROM_API"]
    if owner_state in _NOT_LOADED_OWNER_STATES:
        return REGISTRY_ORPHAN_EVIDENCED, owner, [f"CONFIG_ENTRY_STATE_{owner_state.upper()}"]
    return REGISTRY_ORPHAN_CANDIDATE, owner, [f"CONFIG_ENTRY_STATE_{owner_state.upper()}"]


def stable_finding_id(finding_class: str, subject: str, owner_id: str) -> str:
    """Build a finding identity scoped to subject and owner, not config path."""
    payload = f"{finding_class}\0{subject}\0{owner_id}".encode()
    return hashlib.sha256(payload).hexdigest()
