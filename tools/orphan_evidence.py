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

# Platforms whose objects are defined in configuration sources. For them the
# backing owner can be checked against the scanned definitions.
SOURCE_DEFINED_PLATFORMS = frozenset({"automation", "script"})

# Authoritative config-entry states under which the owner is configured but
# nothing is loaded behind it. Transitional states (setup_retry,
# setup_in_progress, unload_in_progress) are deliberately absent: the owner is
# still arriving, so its absence at one observation instant proves nothing.
# failed_unload is absent for the same reason in reverse: unloading failed, so
# the owner was never shown to have stopped. This is narrower than the lifecycle
# set in ``config_entry_lifecycle``, which reports every non-loaded state as
# CONFIGURED_NOT_LOADED.
_OWNER_ABSENT_API_STATES = frozenset(
    {
        "not_loaded",
        "setup_error",
        "failed",
        "migration_error",
    }
)

# Observations that contradict owner-absence evidence. A finding that carries
# one of them stays a candidate even when positive evidence was also observed.
_PROMOTION_BLOCKING_REASONS = frozenset(
    {
        "RUNTIME_ENTITY_PRESENT",
        "RUNTIME_STATE_ID_UNKNOWN",
        "SOURCE_DEFINITION_PRESENT",
        "CONFIG_ENTRY_API_UNAVAILABLE",
        "CONFIG_ENTRY_API_DEGRADED",
        "OWNER_DISABLED_STATUS_UNKNOWN",
        "OWNER_CONFIG_ENTRY_STATE_UNKNOWN",
        "OWNER_CONFIG_ENTRY_FAILED_UNLOAD",
        "OWNER_CONFIG_ENTRY_SETUP_RETRY",
        "OWNER_CONFIG_ENTRY_SETUP_IN_PROGRESS",
        "OWNER_CONFIG_ENTRY_UNLOAD_IN_PROGRESS",
    }
)


@dataclass(frozen=True, slots=True)
class OwnerIdentity:
    """Positive identity evidence linking a registry entity to its owner."""

    kind: str
    owner_id: str
    config_entry_id: str | None
    evidence: tuple[str, ...]


@dataclass(frozen=True, slots=True)
class RuntimeEvidence:
    """Authoritative runtime observations used as owner evidence.

    Attributes:
        states: State objects by ``entity_id``. ``None`` when the states API
            could not be read; an absent key means nothing unless
            ``states_complete`` is set.
        defined_ids: Definition ids found in the scanned sources, keyed by
            platform. A platform is present only when its sources were scanned.
        disabled_owner_ids: Config entry ids recorded as disabled. A disabled
            owner still exists, so nothing observed about it is evidence.
        disabled_owners_known: Whether the registry that records disabled
            config entries could be read. Used when per-owner status is absent.
        disabled_owner_ids_known: Owner ids with a usable enabled-or-disabled
            registry record. When set, it takes precedence over the global flag.
        states_complete: Whether every row of the states response was usable.
            Rows that had to be discarded may have held the entity.
        unknown_state_ids: Entity ids whose rows were malformed or conflicting.
            These ids cannot support absence or restored-state evidence.
    """

    states: Mapping[str, Mapping[str, Any]] | None
    defined_ids: Mapping[str, frozenset[str]]
    disabled_owner_ids: frozenset[str] = frozenset()
    disabled_owners_known: bool = True
    disabled_owner_ids_known: frozenset[str] | None = None
    states_complete: bool = True
    unknown_state_ids: frozenset[str] = frozenset()


def source_coverage_complete(
    coverage: Mapping[str, str], dynamic_unresolved: Sequence[str]
) -> bool:
    """Return True only when every required source was actually checked.

    Args:
        coverage: Per-source scan status.
        dynamic_unresolved: Entity ids that only dynamic references could resolve.

    Returns:
        Whether no source or dynamic-reference gap remains.
    """
    if dynamic_unresolved:
        return False
    return all(status in _COMPLETE_SOURCE_STATUSES for status in coverage.values())


def resolve_owner_identity(
    entity: Mapping[str, Any],
    devices_by_id: Mapping[str, Mapping[str, Any]],
) -> OwnerIdentity:
    """Resolve positive owner identity without inferring runtime lifecycle.

    Args:
        entity: Entity registry entry.
        devices_by_id: Device registry entries keyed by device id.

    Returns:
        The supported owner identity, or an unattributed identity.
    """
    config_entry_id = entity.get("config_entry_id")
    if config_entry_id is not None:
        if (
            not isinstance(config_entry_id, str)
            or not config_entry_id
            or config_entry_id != config_entry_id.strip()
        ):
            # Any explicitly present direct link of the wrong type or shape is
            # malformed evidence and must not fall through to a device owner.
            return OwnerIdentity(
                kind="unattributed",
                owner_id="unattributed",
                config_entry_id=None,
                evidence=("entity_registry.config_entry_id",),
            )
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
                if (
                    entries
                    and all(
                        isinstance(value, str) and value and value == value.strip()
                        for value in entries
                    )
                    and len(valid) == 1
                ):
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
    runtime: RuntimeEvidence | None = None,
    entry_states_complete: bool = True,
    devices_available: bool = True,
) -> tuple[str, OwnerIdentity, list[str]]:
    """Classify one registry entity without granting deletion authority.

    ``REGISTRY_ORPHAN_EVIDENCED`` needs positive owner evidence, never the mere
    absence of a static consumer: an authoritative config-entry state under
    which no owner is loaded, a state the runtime marks as restored, a
    definition missing from complete sources while the runtime does not have the
    object either, or an owner missing from the config-entry API while the
    runtime does not have the object. Any gap in that evidence keeps the entity
    a candidate and names the gap, and an observation that contradicts the
    evidence keeps it a candidate as well.

    Args:
        entity_id: Registry entity identifier.
        entity: Entity registry entry.
        devices_by_id: Device registry entries keyed by device id.
        referenced: Entity ids found as static references.
        dynamic_unresolved: Entity ids that only appear in dynamic references.
        coverage: Per-source coverage status.
        entry_states: Config-entry states from the authoritative API, or
            ``None`` when that API is unavailable.
        runtime: Runtime observations; without them nothing is evidenced
            except an explicit owner state under which nothing is loaded. A
            disabled entity or a disabled owner is never evidenced, because a
            disabled object has no runtime state by design.
        entry_states_complete: Whether every row of the config-entry API
            response was usable; an owner is only absent from a complete read.
        devices_available: Whether the device registry was usable. An entity
            whose owner can only be resolved through its device stays a
            candidate when it was not.

    Returns:
        The finding class, the owner identity, and the reasons for the class.
    """
    owner = resolve_owner_identity(entity, devices_by_id)
    if entity_id in referenced:
        return REFERENCE_CANDIDATE, owner, []
    if entity_id in dynamic_unresolved:
        return DYNAMIC_REFERENCE_UNRESOLVED, owner, []

    if not source_coverage_complete(coverage, dynamic_unresolved):
        return REGISTRY_ORPHAN_CANDIDATE, owner, ["INCOMPLETE_SOURCE_COVERAGE"]
    if owner.kind == "unattributed":
        return REGISTRY_ORPHAN_CANDIDATE, owner, ["OWNER_IDENTITY_UNATTRIBUTED"]
    if entity.get("disabled_by"):
        # A disabled entity has no state object by design, so its absence from
        # the runtime and from the scanned definitions says nothing.
        return REGISTRY_ORPHAN_CANDIDATE, owner, ["ENTITY_DISABLED"]

    if (
        not devices_available
        and owner.kind != "config_entry"
        and entity.get("device_id") is not None
    ):
        # The owner can only be resolved through a device, and the device
        # registry could not be trusted; an empty device map would otherwise
        # invent an integration identity and lose the owner's real status.
        return REGISTRY_ORPHAN_CANDIDATE, owner, ["DEVICE_REGISTRY_UNAVAILABLE"]

    disabled_owner_ids = runtime.disabled_owner_ids if runtime is not None else frozenset()
    if runtime is not None and runtime.disabled_owner_ids_known is not None:
        disabled_owners_known = (
            owner.config_entry_id in runtime.disabled_owner_ids_known
            if owner.config_entry_id is not None
            else False
        )
    else:
        disabled_owners_known = runtime.disabled_owners_known if runtime is not None else True

    stale: list[str] = []
    gaps: list[str] = []
    state: Mapping[str, Any] | None = None
    state_known = False
    if runtime is not None and entity_id in runtime.unknown_state_ids:
        gaps.append("RUNTIME_STATE_ID_UNKNOWN")
    elif runtime is not None and runtime.states is not None:
        state = runtime.states.get(entity_id)
        if isinstance(state, Mapping):
            state_known = True
            attributes = state.get("attributes")
            if isinstance(attributes, Mapping) and attributes.get("restored") is True:
                stale.append("ENTITY_RESTORED_BY_RUNTIME")
            else:
                gaps.append("RUNTIME_ENTITY_PRESENT")
        elif runtime.states_complete:
            # The runtime answered completely and does not have the object.
            state_known = True
        else:
            # Rows of the response had to be discarded, so the object may be
            # among them.
            gaps.append("RUNTIME_STATE_UNAVAILABLE")
    else:
        gaps.append("RUNTIME_STATE_UNAVAILABLE")

    platform = entity.get("platform")
    if (
        runtime is not None
        and platform in SOURCE_DEFINED_PLATFORMS
        and platform in (runtime.defined_ids)
    ):
        unique_id = entity.get("unique_id")
        if isinstance(unique_id, str) and unique_id in runtime.defined_ids[platform]:
            gaps.append("SOURCE_DEFINITION_PRESENT")
        elif state_known and state is None and "ENTITY_RESTORED_BY_RUNTIME" not in stale:
            stale.append(f"{str(platform).upper()}_SOURCE_DEFINITION_ABSENT")

    if owner.config_entry_id is not None:
        if entry_states is None:
            gaps.append("CONFIG_ENTRY_API_UNAVAILABLE")
        elif not entry_states_complete:
            gaps.append("CONFIG_ENTRY_API_DEGRADED")
        else:
            owner_state = entry_states.get(owner.config_entry_id)
            if owner_state in _OWNER_ABSENT_API_STATES:
                if owner_state == "not_loaded" and not disabled_owners_known:
                    # A disabled config entry also reports not_loaded, and the
                    # registry that would tell them apart could not be read.
                    gaps.append("OWNER_DISABLED_STATUS_UNKNOWN")
                else:
                    stale.append(f"OWNER_CONFIG_ENTRY_{owner_state.upper()}")
            elif owner_state is None:
                if not entry_states_complete:
                    gaps.append("CONFIG_ENTRY_API_DEGRADED")
                elif state_known and state is None:
                    stale.append("OWNER_CONFIG_ENTRY_ABSENT")
                # Otherwise the runtime has the object or could not be read:
                # the missing API row alone is not evidence.
            elif owner_state in {
                "loaded",
                "failed_unload",
                "setup_retry",
                "setup_in_progress",
                "unload_in_progress",
            }:
                gaps.append(f"OWNER_CONFIG_ENTRY_{owner_state.upper()}")
            else:
                gaps.append("OWNER_CONFIG_ENTRY_STATE_UNKNOWN")

    if owner.config_entry_id is not None and owner.config_entry_id in disabled_owner_ids:
        return REGISTRY_ORPHAN_CANDIDATE, owner, ["OWNER_CONFIG_ENTRY_DISABLED"]
    if stale and not _PROMOTION_BLOCKING_REASONS.isdisjoint(gaps):
        # Positive evidence beside an observation that contradicts it proves
        # nothing yet; the entity stays a candidate and both are named.
        return REGISTRY_ORPHAN_CANDIDATE, owner, stale + gaps
    if stale:
        return REGISTRY_ORPHAN_EVIDENCED, owner, stale
    return REGISTRY_ORPHAN_CANDIDATE, owner, gaps or ["NO_OWNER_EVIDENCE"]


def stable_finding_id(finding_class: str, subject: str, owner_id: str) -> str:
    """Build a finding identity scoped to subject and owner, not config path.

    Args:
        finding_class: Classification attached to the finding.
        subject: Entity or source identifier.
        owner_id: Resolved owner identifier.

    Returns:
        A stable SHA-256 finding identifier.
    """
    payload = f"{finding_class}\0{subject}\0{owner_id}".encode()
    return hashlib.sha256(payload).hexdigest()
