"""
Central resolution-outcome contract for automation owner lookup (issue #106).

This module is the SINGLE authority for turning raw observations (discovered
source records, registry rows, runtime states) into a qualified identity
conclusion. Consumers render projections from an :class:`Outcome`; they never
classify evidence themselves, so the same observations always produce the
same conclusion regardless of which selector representation the caller used.

Observations are facts recorded by evidence collectors. Conclusions
(``identity_status`` and ``claims``) are derived only by :func:`resolve`.
A positive observation survives an unrelated coverage gap; an absence
observed while any relevant lookup was unavailable is never reported as
verified. Execution is never claimable from these inputs: ``last_triggered``
is a recorded trigger timestamp, not proof that the automation's actions
completed.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

__all__ = [
    "Basis",
    "Claims",
    "Conflict",
    "ConflictKind",
    "Coverage",
    "Gap",
    "GapKind",
    "Identity",
    "Kind",
    "MAX_ENTITY_ID_LENGTH",
    "Observations",
    "Outcome",
    "Plane",
    "Read",
    "RegistryRow",
    "RuntimeState",
    "Selector",
    "Source",
    "validate_entity_id",
    "YamlRecord",
    "resolve",
]


class Coverage(StrEnum):
    """How completely one evidence plane was observed."""

    COMPLETE = "complete"
    PARTIAL = "partial"
    UNAVAILABLE = "unavailable"


class Read(StrEnum):
    """Outcome of one evidence read (a file, the registry, the state API)."""

    OK = "ok"
    ABSENT = "absent"
    UNREADABLE = "unreadable"
    MALFORMED = "malformed"
    UNSUPPORTED = "unsupported"
    PARTIAL = "partial"
    NOT_QUERIED = "not_queried"


class Kind(StrEnum):
    """Selector representation chosen by the caller."""

    ENTITY_ID = "entity_id"
    OPAQUE = "opaque"


class Identity(StrEnum):
    """Qualified identity conclusion."""

    INVALID_IDENTIFIER = "invalid_identifier"
    CONFLICT = "conflict"
    OBSERVED = "observed"
    RESOLVED = "resolved"
    ABSENCE_UNVERIFIED = "absence_unverified"
    ABSENCE_VERIFIED = "absence_verified"


class Plane(StrEnum):
    """Evidence plane a gap, scope or candidate refers to."""

    SOURCE = "source"
    REGISTRY = "registry"
    RUNTIME = "runtime"


class Basis(StrEnum):
    """Authority a projected entity id was established by."""

    REGISTRY = "registry"
    STATE_ENGINE = "state_engine"


class GapKind(StrEnum):
    REQUIRED_MISSING = "required_missing"
    LIMIT = "limit"
    UNSUPPORTED = "unsupported"
    READ_FAILURE = "read_failure"
    MALFORMED_ROW = "malformed_row"
    # G4-F04: runtime identity evidence that lives entirely outside the
    # registry binding — typed, never an owner, never a conflict (G3-F06).
    RUNTIME_NAME_IMPOSTOR = "runtime_name_impostor"


class ConflictKind(StrEnum):
    MULTIPLE_MATCHES = "multiple_matches"
    DUPLICATE_UNIQUE_ID = "duplicate_unique_id"
    DUPLICATE_ENTITY_ID = "duplicate_entity_id"
    INCONSISTENT_BINDING = "inconsistent_binding"


# Conservative wire policy for entity ids: Home Assistant's own grammar
# (homeassistant/core.py: ``(?!_)[\da-z_]+(?<!_)`` per component, no double
# underscores in the domain) restricted to ASCII digits, and a 255-character
# bound matching the recorder schema. Nothing is trimmed, decoded, lowercased
# or stringified here: caller and registry data are untrusted, so any
# non-conforming value is rejected before authenticated dispatch.
MAX_ENTITY_ID_LENGTH = 255

_ENTITY_ID_RE = re.compile(
    r"^(?!.+__)(?!_)[0-9a-z_]+(?<!_)\.(?!_)[0-9a-z_]+(?<!_)\Z",
    re.ASCII,
)


def validate_entity_id(value: Any) -> str:
    """Validate one entity id against the Home Assistant wire grammar.

    Raises :class:`ValueError` on any non-conforming value; on success the
    input is returned unchanged (there is no normalized form).
    """
    if not isinstance(value, str):
        raise ValueError("entity id must be a string")
    if len(value) > MAX_ENTITY_ID_LENGTH:
        raise ValueError("entity id exceeds 255 characters")
    if _ENTITY_ID_RE.match(value) is None:
        raise ValueError(f"invalid entity id: {value!r}")
    return value


def _entity_id_valid(value: str) -> bool:
    try:
        validate_entity_id(value)
    except ValueError:
        return False
    return True


@dataclass(frozen=True)
class Selector:
    """The caller's requested identity and its representation."""

    kind: Kind
    value: str


@dataclass(frozen=True)
class Source:
    """One contributing configuration source file."""

    type: str
    path: str
    package: str | None
    status: Read
    referenced: bool = True


@dataclass(frozen=True)
class YamlRecord:
    """One automation record discovered in a configuration source."""

    source_path: str
    package: str | None
    source_type: str
    record_index: int
    yaml_id: str | None
    alias: str | None
    item: dict[str, Any]
    span: tuple[int, int] | None = None
    referenced: bool = True


@dataclass(frozen=True)
class RegistryRow:
    """One automation-domain row of the entity registry."""

    entity_id: str
    unique_id: str
    name: str | None
    original_name: str | None
    row_index: int


@dataclass(frozen=True)
class RuntimeState:
    """One observed automation entity state."""

    entity_id: str
    state: str
    friendly_name: str | None
    last_triggered: str | None


@dataclass(frozen=True)
class Gap:
    """A typed evidence gap recorded while collecting observations."""

    plane: Plane
    kind: GapKind
    key: str | None
    detail: str


@dataclass(frozen=True)
class Observations:
    """Raw evidence collected for one resolution request."""

    sources: tuple[Source, ...]
    records: tuple[YamlRecord, ...]
    registry_rows: tuple[RegistryRow, ...]
    registry_read: Read
    registry_malformed_rows: int
    runtime_states: tuple[RuntimeState, ...]
    runtime_coverage: Coverage
    source_coverage: Coverage
    gaps: tuple[Gap, ...] = field(default_factory=tuple)


@dataclass(frozen=True)
class Claims:
    """Which conclusions the evidence actually supports.

    Computed only by the qualifier. Consumers branch on these instead of
    re-interpreting raw fields, so evidence cannot be upgraded accidentally.
    ``can_claim_execution`` is permanently False on this contract: a logbook
    trigger entry records that the automation fired, not that its actions
    completed.
    """

    can_claim_unique_owner: bool = False
    can_claim_absence: bool = False
    can_claim_source_available: bool = False
    can_claim_entity_id: bool = False
    can_claim_runtime_present: bool = False


@dataclass(frozen=True)
class Conflict:
    """One qualified identity contradiction."""

    kind: ConflictKind
    detail: str


@dataclass(frozen=True)
class Candidate:
    """Diagnostic projection of a competing candidate."""

    plane: Plane
    identity: str
    source_path: str | None = None
    entity_id: str | None = None
    yaml_id: str | None = None


@dataclass(frozen=True)
class Outcome:
    """The qualified resolution conclusion for one selector."""

    identity_status: Identity
    selector: Selector | None
    record: YamlRecord | None
    entity_id: str | None
    entity_id_basis: frozenset[Basis]
    runtime_state: RuntimeState | None
    registry_name: str | None
    unique_id: str | None
    claims: Claims
    gaps: tuple[Gap, ...]
    conflicts: tuple[Conflict, ...]
    candidates: tuple[Candidate, ...]
    scope: frozenset[Plane]


def _classify(value: str) -> Kind:
    """Entity-form selectors are validated and dispatched as such."""
    if value.startswith("automation.") and len(value) > len("automation."):
        return Kind.ENTITY_ID
    return Kind.OPAQUE


def _name_of(row: RegistryRow) -> str | None:
    return row.name or row.original_name or None


def _outcome(
    *,
    identity_status: Identity,
    selector: Selector | None,
    record: YamlRecord | None = None,
    entity_id: str | None = None,
    entity_id_basis: frozenset[Basis] = frozenset(),
    runtime_state: RuntimeState | None = None,
    registry_name: str | None = None,
    unique_id: str | None = None,
    claims: Claims | None = None,
    gaps: tuple[Gap, ...] = (),
    conflicts: tuple[Conflict, ...] = (),
    candidates: tuple[Candidate, ...] = (),
    scope: frozenset[Plane] = frozenset(),
) -> Outcome:
    """Single constructor for Outcome results (keyword-only, no drift)."""
    return Outcome(
        identity_status=identity_status,
        selector=selector,
        record=record,
        entity_id=entity_id,
        entity_id_basis=entity_id_basis,
        runtime_state=runtime_state,
        registry_name=registry_name,
        unique_id=unique_id,
        claims=Claims() if claims is None else claims,
        gaps=gaps,
        conflicts=conflicts,
        candidates=candidates,
        scope=scope,
    )


def _resolve(identifier: str, observations: Observations) -> Outcome:
    """Expand one selector across all planes, then qualify the outcome."""
    if not isinstance(identifier, str) or not identifier.strip():
        return _outcome(
            identity_status=Identity.INVALID_IDENTIFIER,
            selector=None,
            scope=frozenset(),
        )
    kind = _classify(identifier)
    selector = Selector(kind, identifier)
    identifier_lower = identifier.lower()

    if kind is Kind.ENTITY_ID and not _entity_id_valid(identifier):
        return _outcome(
            identity_status=Identity.INVALID_IDENTIFIER,
            selector=selector,
        )

    # --- expand the seed across all planes ---------------------------------
    yaml_matches: list[YamlRecord] = []
    registry_matches: list[RegistryRow] = []
    direct_runtime: list[RuntimeState] = []
    name_candidates: list[RuntimeState] = []

    if kind is Kind.ENTITY_ID:
        registry_matches = [
            row for row in observations.registry_rows if row.entity_id == identifier
        ]
        direct_runtime = [
            state for state in observations.runtime_states if state.entity_id == identifier
        ]
        linked = {row.unique_id for row in registry_matches if row.unique_id}
        yaml_matches = [rec for rec in observations.records if rec.yaml_id in linked]
    else:
        yaml_matches = [
            rec
            for rec in observations.records
            if rec.yaml_id == identifier or (rec.alias or "").lower() == identifier_lower
        ]
        registry_matches = [
            row
            for row in observations.registry_rows
            if row.unique_id == identifier or (_name_of(row) or "").lower() == identifier_lower
        ]
        # Name-only runtime matches are observations for runtime-only owners;
        # they never participate in ownership conflicts when a YAML/registry
        # anchor exists (G3-F06: never reconcile planes by name guessing).
        name_candidates = [
            state
            for state in observations.runtime_states
            if (state.friendly_name or "").lower() == identifier_lower
        ]

    # Expand the seed to a fixed point across every identity edge —
    # unique_id <-> yaml id AND the shared entity_id closure (G4-F04: a
    # registry entity bound to two unique_ids is one identity neighborhood,
    # so sibling rows join the candidate set for EVERY selector
    # representation, not only for the explicit entity-ID selector).
    expanded = True
    while expanded:
        expanded = False
        for rec in yaml_matches:
            if rec.yaml_id is None:
                continue
            for row in observations.registry_rows:
                if row.unique_id == rec.yaml_id and row not in registry_matches:
                    registry_matches.append(row)
                    expanded = True
        for row in registry_matches:
            if not row.unique_id:
                continue
            for rec in observations.records:
                if rec.yaml_id == row.unique_id and rec not in yaml_matches:
                    yaml_matches.append(rec)
                    expanded = True
        bound_entities = {row.entity_id for row in registry_matches}
        for row in observations.registry_rows:
            if row.entity_id in bound_entities and row not in registry_matches:
                registry_matches.append(row)
                expanded = True

    # Runtime attribution happens AFTER the fixed point (G4-F04): the
    # registry is authoritative for the name -> entity mapping, so runtime
    # evidence is recomputed against the FINAL candidate set and can no
    # longer depend on which selector representation was requested. With no
    # registry anchor at all, exact-name runtime matches remain the
    # runtime-only owner evidence (G3-F06).
    # G6-F02/G7-F03: name-only runtime candidates are matched against the
    # FINAL identity neighborhood — the aliases of the matched YAML records
    # AND the names of the matched registry rows — never against the
    # original selector representation. With an anchor, a single
    # unambiguous name match stays attributed (runtime-only owner
    # evidence, G3-F06/c3); multiple matches are impostor observations
    # reported to the qualifier, never a conflict, so alias and id
    # selectors of one record qualify identically.
    anchor_names = {rec.alias.lower() for rec in yaml_matches if rec.alias} | {
        (_name_of(row) or "").lower() for row in registry_matches if _name_of(row)
    }
    has_anchor = bool(registry_matches or yaml_matches)
    name_candidates = (
        [
            state
            for state in observations.runtime_states
            if (state.friendly_name or "").lower() in anchor_names
        ]
        if has_anchor
        else name_candidates
    )
    registry_entities = {row.entity_id for row in registry_matches}
    if registry_matches:
        runtime_matches = [
            state for state in observations.runtime_states if state.entity_id in registry_entities
        ]
        if kind is Kind.ENTITY_ID:
            runtime_matches = direct_runtime
    elif not has_anchor:
        # G5-F03: name-only runtime attribution is an owner only when NO
        # yaml/registry anchor exists at all (runtime-only owners, G3-F06).
        runtime_matches = direct_runtime + name_candidates
    else:
        # G5-F03/G6-F02: a YAML anchor without a registry binding. Name-
        # matched runtime entities carry no registry-backed identity edge,
        # so they are attributed only when UNAMBIGUOUS (one candidate);
        # multiple name-only matches are impostor observations, never a
        # conflict.
        runtime_matches = direct_runtime + (name_candidates if len(name_candidates) == 1 else [])

    # G4-F04: the disagreement check is evaluated on the PRE-filter evidence
    # set so it can actually fire. Runtime identity observations that live
    # entirely outside the registry binding are impostors under the
    # registry-authoritative rule (G3-F06): they are typed as a gap by the
    # qualifier, never owners and never a conflict.
    runtime_seen_entities = {
        state.entity_id for state in (direct_runtime + runtime_matches + name_candidates)
    }
    inconsistent = (
        bool(registry_entities)
        and bool(runtime_seen_entities)
        and registry_entities.isdisjoint(runtime_seen_entities)
    ) or (
        # G6-F02/G7-F03: ANY discarded name-only match under an anchor is
        # projected as typed impostor evidence — including partial overlap
        # (the attributed entity plus same-name impostors) and
        # registry-only neighborhoods.
        has_anchor
        and len(name_candidates) > len([s for s in runtime_matches if s in name_candidates])
    )

    return _qualify(
        selector,
        identifier,
        yaml_matches,
        registry_matches,
        runtime_matches,
        inconsistent,
        observations,
    )


def _qualify(
    selector: Selector,
    identifier: str,
    yaml_matches: list[YamlRecord],
    registry_matches: list[RegistryRow],
    runtime_matches: list[RuntimeState],
    inconsistent: bool,
    observations: Observations,
) -> Outcome:
    """Derive the conclusion. The only place identity evidence is classified."""
    gaps = observations.gaps
    conflicts: list[Conflict] = []
    candidates: list[Candidate] = []
    registry_ok = observations.registry_read in (Read.OK, Read.ABSENT)
    source_complete = observations.source_coverage is Coverage.COMPLETE
    runtime_enumerated = observations.runtime_coverage is Coverage.COMPLETE
    all_planes = frozenset({Plane.SOURCE, Plane.REGISTRY, Plane.RUNTIME})

    # --- contradiction checks ----------------------------------------------
    if len(yaml_matches) > 1:
        distinct = len({rec.yaml_id for rec in yaml_matches if rec.yaml_id}) > 1
        conflicts.append(
            Conflict(
                ConflictKind.MULTIPLE_MATCHES,
                "several YAML records match this selector"
                + (" with distinct ids" if distinct else " sharing one id"),
            )
        )
    unique_ids = {row.unique_id for row in registry_matches if row.unique_id}
    if len(registry_matches) > 1:
        conflicts.append(
            Conflict(
                ConflictKind.DUPLICATE_UNIQUE_ID,
                "several registry rows bind this identity (ids: "
                + ", ".join(sorted(unique_ids))
                + ")",
            )
        )
    entity_ids = {row.entity_id for row in registry_matches}
    if len(entity_ids) > 1:
        conflicts.append(
            Conflict(
                ConflictKind.DUPLICATE_ENTITY_ID,
                "registry rows disagree on the projected entity id",
            )
        )
    if len(runtime_matches) > 1:
        conflicts.append(
            Conflict(
                ConflictKind.MULTIPLE_MATCHES,
                "several runtime entities match this selector",
            )
        )
    if inconsistent:
        # G3-F06/G4-F04: the registry binding is authoritative. Runtime
        # identity evidence living entirely outside the bound entities is
        # impostor evidence — typed as a gap, never an owner, never a
        # conflict.
        gaps = gaps + (
            Gap(
                plane=Plane.RUNTIME,
                kind=GapKind.RUNTIME_NAME_IMPOSTOR,
                key=None,
                detail=(
                    "runtime identity evidence resolves to entities outside the registry binding"
                ),
            ),
        )
    for observed in runtime_matches:
        if not _entity_id_valid(observed.entity_id):
            conflicts.append(
                Conflict(
                    ConflictKind.INCONSISTENT_BINDING,
                    "runtime state carries an invalid entity id",
                )
            )
            break
    for row in registry_matches:
        if not _entity_id_valid(row.entity_id):
            conflicts.append(
                Conflict(
                    ConflictKind.INCONSISTENT_BINDING,
                    "registry row carries an invalid entity id",
                )
            )
            break

    if conflicts:
        for rec in yaml_matches:
            candidates.append(
                Candidate(
                    plane=Plane.SOURCE,
                    identity=rec.alias or rec.yaml_id or f"record#{rec.record_index}",
                    source_path=rec.source_path,
                    yaml_id=rec.yaml_id,
                )
            )
        for row in registry_matches:
            candidates.append(
                Candidate(
                    plane=Plane.REGISTRY,
                    identity=row.unique_id,
                    entity_id=row.entity_id,
                )
            )
        for observed in runtime_matches:
            candidates.append(
                Candidate(
                    plane=Plane.RUNTIME,
                    identity=observed.friendly_name or observed.entity_id,
                    entity_id=observed.entity_id,
                )
            )
        return _outcome(
            identity_status=Identity.CONFLICT,
            selector=selector,
            gaps=gaps,
            conflicts=tuple(conflicts),
            candidates=tuple(candidates),
            scope=all_planes,
        )

    # --- positive qualification --------------------------------------------
    record = yaml_matches[0] if yaml_matches else None
    state = runtime_matches[0] if runtime_matches else None
    registry_row = registry_matches[0] if registry_matches else None

    evidence_complete = (
        source_complete and registry_ok and observations.registry_malformed_rows == 0
    )
    entity_id: str | None = None
    entity_id_basis: set[Basis] = set()
    if registry_row is not None:
        entity_id = registry_row.entity_id
        entity_id_basis.add(Basis.REGISTRY)
    if state is not None and state.entity_id == entity_id:
        entity_id_basis.add(Basis.STATE_ENGINE)
    elif registry_row is None and state is not None:
        entity_id = state.entity_id
        entity_id_basis.add(Basis.STATE_ENGINE)

    can_runtime = state is not None
    can_entity = registry_row is not None or (
        state is not None and _entity_id_valid(state.entity_id)
    )
    registry_name = _name_of(registry_row) if registry_row is not None else None
    unique_id: str | None = None
    if record is not None and record.yaml_id is not None:
        unique_id = record.yaml_id
    elif registry_row is not None and registry_row.unique_id:
        unique_id = registry_row.unique_id

    if record is not None:
        identity = Identity.RESOLVED if evidence_complete else Identity.OBSERVED
        claims = Claims(
            can_claim_unique_owner=identity is Identity.RESOLVED,
            can_claim_source_available=True,
            can_claim_entity_id=can_entity,
            can_claim_runtime_present=can_runtime,
        )
        return _outcome(
            identity_status=identity,
            selector=selector,
            record=record,
            entity_id=entity_id,
            entity_id_basis=frozenset(entity_id_basis),
            runtime_state=state if can_runtime else None,
            registry_name=registry_name,
            unique_id=unique_id,
            claims=claims,
            gaps=gaps,
            scope=all_planes,
        )

    if registry_row is not None and state is None:
        claims = Claims(can_claim_entity_id=can_entity)
        return _outcome(
            identity_status=Identity.OBSERVED,
            selector=selector,
            entity_id=entity_id,
            entity_id_basis=frozenset({Basis.REGISTRY}),
            registry_name=registry_name,
            unique_id=unique_id,
            claims=claims,
            gaps=gaps,
            scope=frozenset({Plane.REGISTRY}),
        )

    if state is not None:
        claims = Claims(
            can_claim_entity_id=can_entity,
            can_claim_runtime_present=True,
        )
        return _outcome(
            identity_status=Identity.OBSERVED,
            selector=selector,
            entity_id=entity_id,
            entity_id_basis=frozenset(entity_id_basis),
            runtime_state=state,
            registry_name=registry_name,
            unique_id=unique_id,
            claims=claims,
            gaps=gaps,
            scope=frozenset({Plane.RUNTIME}),
        )

    # --- negative qualification --------------------------------------------
    # G4-F01: a malformed registry row could contain the requested identity,
    # so absence is certifiable only when the registry is conclusive — the
    # same registry-conclusiveness predicate the positive branch applies.
    if source_complete and registry_ok and observations.registry_malformed_rows == 0:
        scope_planes = {Plane.SOURCE, Plane.REGISTRY}
        if runtime_enumerated:
            scope_planes.add(Plane.RUNTIME)
        claims = Claims(can_claim_absence=True)
        return _outcome(
            identity_status=Identity.ABSENCE_VERIFIED,
            selector=selector,
            claims=claims,
            gaps=gaps,
            scope=frozenset(scope_planes),
        )
    return _outcome(
        identity_status=Identity.ABSENCE_UNVERIFIED,
        selector=selector,
        claims=Claims(),
        gaps=gaps,
        scope=all_planes,
    )


def resolve(identifier: str, observations: Observations) -> Outcome:
    """Resolve one selector against collected observations.

    The public entry point of this contract; every consumer must obtain its
    conclusion here instead of classifying evidence itself.
    """
    return _resolve(identifier, observations)
