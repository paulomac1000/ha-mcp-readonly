"""
Decision-table tests for the central resolution contract (issue #106, gen-4).

These exercise `tools.automation_resolution.resolve` directly: the same
observations must produce the same qualified conclusion regardless of which
selector representation the caller used (G3-F06), incomplete coverage must
never upgrade to verified absence/uniqueness (G3-F01), and runtime/registry
disagreements must conflict instead of guessing (G3-F07/F09).
"""

import pathlib
import sys

import pytest

sys.path.insert(0, str(pathlib.Path(__file__).resolve().parents[2]))

from tools.automation_resolution import (  # noqa: E402
    Basis,
    Claims,
    Coverage,
    Gap,
    GapKind,
    Identity,
    Kind,
    Observations,
    Plane,
    Read,
    RegistryRow,
    RuntimeState,
    YamlRecord,
    resolve,
)


def _record(index, yaml_id=None, alias=None, path="automations.yaml"):
    return YamlRecord(
        source_path=path,
        package=None,
        source_type="root_file",
        record_index=index,
        yaml_id=yaml_id,
        alias=alias,
        item={},
        referenced=True,
    )


def _row(entity_id, unique_id, name=None):
    return RegistryRow(
        entity_id=entity_id, unique_id=unique_id, name=name, original_name=name, row_index=0
    )


def _state(entity_id, friendly=None, state="on", last_triggered=None):
    return RuntimeState(
        entity_id=entity_id, state=state, friendly_name=friendly, last_triggered=last_triggered
    )


def _observations(**kw):
    gaps = kw.pop("gaps", ())
    defaults = dict(
        sources=(),
        records=(),
        registry_rows=(),
        registry_read=Read.OK,
        registry_malformed_rows=0,
        runtime_states=(),
        runtime_coverage=Coverage.COMPLETE,
        source_coverage=Coverage.COMPLETE,
        gaps=gaps,
    )
    defaults.update(kw)
    return Observations(**defaults)


def _status(identifier, obs):
    return resolve(identifier, obs).identity_status


def _out(identifier, obs):
    return resolve(identifier, obs)


class TestSelectorInvariance:
    """The same evidence must qualify identically through every selector."""

    def _complete_owner(self):
        return _observations(
            records=(_record(0, "9001", "Pump Watchdog"),),
            registry_rows=(_row("automation.pump_9001", "9001", "Pump Watchdog"),),
            runtime_states=(_state("automation.pump_9001", "Pump Watchdog"),),
        )

    @pytest.mark.parametrize(
        "selector",
        [
            "9001",
            "Pump Watchdog",
            "automation.pump_9001",
        ],
    )
    def test_resolved_owner_is_invariant(self, selector):
        assert _status(selector, self._complete_owner()) is Identity.RESOLVED

    def test_projected_entity_is_invariant(self):
        for selector in ("9001", "Pump Watchdog", "automation.pump_9001"):
            outcome = _out(selector, self._complete_owner())
            assert outcome.entity_id == "automation.pump_9001"
            assert Basis.REGISTRY in outcome.entity_id_basis

    def test_claim_shape_when_resolved(self):
        outcome = _out("9001", self._complete_owner())
        assert outcome.claims.can_claim_unique_owner is True
        assert outcome.claims.can_claim_source_available is True
        assert outcome.claims.can_claim_entity_id is True
        assert outcome.claims.can_claim_runtime_present is True


class TestAmbiguityInvariance:
    """An ambiguous identity stays a conflict through every selector (G3-F06)."""

    def _ambiguous_registry(self):
        return _observations(
            records=(_record(0, "9001", "Original"),),
            registry_rows=(
                _row("automation.alpha", "9001", "Renamed Alpha"),
                _row("automation.beta", "9001", "Renamed Beta"),
            ),
        )

    @pytest.mark.parametrize(
        "selector",
        [
            "9001",
            "Original",
            "Renamed Alpha",
            "Renamed Beta",
            "automation.alpha",
            "automation.beta",
        ],
    )
    def test_conflict_is_invariant(self, selector):
        assert _status(selector, self._ambiguous_registry()) is Identity.CONFLICT

    def test_conflict_lists_candidates(self):
        outcome = _out("automation.beta", self._ambiguous_registry())
        assert outcome.conflicts
        assert {c.entity_id for c in outcome.candidates if c.plane is Plane.REGISTRY} == {
            "automation.alpha",
            "automation.beta",
        }


class TestDuplicateRuntimeName:
    def test_ambiguous_friendly_name_conflicts(self):
        obs = _observations(
            runtime_states=(
                _state("automation.first", "Twin"),
                _state("automation.second", "Twin"),
            ),
        )
        assert _status("Twin", obs) is Identity.CONFLICT


class TestRegistryRuntimeDisagreement:
    def test_registry_binding_beats_runtime_name_collision(self):
        """The registry join is authoritative: a runtime name collision with a
        different entity never replaces or contests the established owner."""
        obs = _observations(
            records=(_record(0, "g1", "Garage"),),
            registry_rows=(_row("automation.registry_garage", "g1", "Garage"),),
            runtime_states=(_state("automation.other_garage", "Garage"),),
        )
        outcome = _out("Garage", obs)
        assert outcome.identity_status is Identity.RESOLVED
        assert outcome.entity_id == "automation.registry_garage"
        assert Basis.REGISTRY in outcome.entity_id_basis
        assert outcome.claims.can_claim_runtime_present is False


class TestCoverageQualification:
    def test_positive_witness_under_partial_is_observed(self, tmp_path=None):
        gap = Gap(
            Plane.SOURCE, GapKind.REQUIRED_MISSING, "missing_extra.yaml", "required include missing"
        )
        obs = _observations(
            records=(_record(0, "root1", "Root Present"),),
            source_coverage=Coverage.PARTIAL,
            gaps=(gap,),
        )
        outcome = _out("Root Present", obs)
        assert outcome.identity_status is Identity.OBSERVED
        assert outcome.claims.can_claim_unique_owner is False
        assert outcome.claims.can_claim_source_available is True
        assert any(g.key == "missing_extra.yaml" for g in outcome.gaps)

    def test_not_found_under_partial_is_unverified(self):
        gap = Gap(
            Plane.SOURCE, GapKind.REQUIRED_MISSING, "missing_extra.yaml", "required include missing"
        )
        obs = _observations(
            source_coverage=Coverage.PARTIAL,
            gaps=(gap,),
        )
        outcome = _out("Ghost", obs)
        assert outcome.identity_status is Identity.ABSENCE_UNVERIFIED
        assert outcome.claims.can_claim_absence is False

    def test_verified_absence_requires_all_planes(self):
        obs = _observations()
        outcome = _out("Ghost", obs)
        assert outcome.identity_status is Identity.ABSENCE_VERIFIED
        assert outcome.claims.can_claim_absence is True

    def test_registry_absent_is_conclusive_empty(self):
        """A missing registry file is a fresh instance: conclusive zero rows.
        Only unreadable/malformed registry sources block verification."""
        obs = _observations(
            registry_read=Read.ABSENT,
            runtime_coverage=Coverage.COMPLETE,
        )
        outcome = _out("Ghost", obs)
        assert outcome.identity_status is Identity.ABSENCE_VERIFIED
        assert Plane.REGISTRY in outcome.scope
        unreadable = _observations(
            registry_read=Read.UNREADABLE,
            runtime_coverage=Coverage.COMPLETE,
        )
        assert _status("Ghost", unreadable) is Identity.ABSENCE_UNVERIFIED

    def test_source_unavailable_observed_registry_row(self):
        obs = _observations(
            registry_rows=(_row("automation.reg_only", "rid1", "Registry Only"),),
            registry_read=Read.OK,
            source_coverage=Coverage.UNAVAILABLE,
        )
        outcome = _out("Registry Only", obs)
        assert outcome.identity_status is Identity.OBSERVED
        assert outcome.record is None
        assert outcome.claims.can_claim_source_available is False
        assert outcome.claims.can_claim_entity_id is True


class TestRuntimeOnlyOwners:
    def test_unique_friendly_name_is_observed_runtime_owner(self):
        obs = _observations(
            runtime_states=(_state("automation.ui_made", "UI Made Auto"),),
        )
        outcome = _out("UI Made Auto", obs)
        assert outcome.identity_status is Identity.OBSERVED
        assert outcome.entity_id == "automation.ui_made"
        assert outcome.claims.can_claim_runtime_present is True
        assert outcome.claims.can_claim_source_available is False
        assert outcome.record is None

    def test_registry_only_unique_id(self):
        obs = _observations(registry_rows=(_row("automation.reg_only", "rid1"),))
        outcome = _out("rid1", obs)
        assert outcome.identity_status is Identity.OBSERVED
        assert outcome.claims.can_claim_entity_id is True
        assert outcome.claims.can_claim_source_available is False

    def test_failed_runtime_lookup_grants_no_runtime_claim(self):
        obs = _observations(
            registry_rows=(_row("automation.reg_only", "rid1", "Registry Only"),),
            runtime_coverage=Coverage.UNAVAILABLE,
        )
        outcome = _out("Registry Only", obs)
        assert outcome.claims.can_claim_runtime_present is False
        assert outcome.runtime_state is None
        # Registry-established identity survives the state observation gap.
        assert outcome.entity_id == "automation.reg_only"


class TestEntityIdGrammar:
    @pytest.mark.parametrize(
        "bad",
        [
            "automation..x",
            "automation.x/y",
            "automation.x?entity=y",
            "automation.MixedCase",
            "automation._lead",
            "automation.trail_",
            "automation.a b",
            "automation.a\tb",
            "automation.a\x00b",
            "automation.a" + "b" * 400,
        ],
    )
    def test_invalid_entity_selectors_are_rejected_before_qualification(self, bad):
        obs = _observations(records=(_record(0, bad.split(".", 1)[-1], "Whatever"),))
        outcome = _out(bad, obs)
        assert outcome.identity_status is Identity.INVALID_IDENTIFIER
        assert outcome.claims == Claims()

    @pytest.mark.parametrize(
        "good",
        ["automation.pump_9001", "automation.a", "automation.a_b_c", "automation.a1_b2"],
    )
    def test_valid_entity_selectors_pass_the_grammar_gate(self, good):
        outcome = _out(good, _observations())
        assert outcome.identity_status in (
            Identity.ABSENCE_VERIFIED,
            Identity.ABSENCE_UNVERIFIED,
        )
        assert outcome.selector is not None and outcome.selector.kind is Kind.ENTITY_ID

    def test_non_automation_domain_is_valid_grammar_for_the_consumer_to_filter(self):
        """Domain filtering is the consumer's operation contract, not the grammar."""
        outcome = _out("light.valid", _observations())
        assert outcome.identity_status in (
            Identity.ABSENCE_VERIFIED,
            Identity.ABSENCE_UNVERIFIED,
        )

    def test_non_string_selector_is_invalid(self):
        outcome = _out(123, _observations())  # type: ignore[arg-type]
        assert outcome.identity_status is Identity.INVALID_IDENTIFIER


class TestExecutionNeverClaimable:
    def test_trigger_timestamp_is_not_execution_evidence(self):
        obs = _observations(
            records=(_record(0, "9001", "Pump Watchdog"),),
            registry_rows=(_row("automation.pump_9001", "9001", "Pump Watchdog"),),
            runtime_states=(
                _state(
                    "automation.pump_9001",
                    "Pump Watchdog",
                    last_triggered="2025-01-01T00:00:00+00:00",
                ),
            ),
        )
        outcome = _out("Pump Watchdog", obs)
        assert not hasattr(outcome.claims, "can_claim_execution") or not getattr(
            outcome.claims, "can_claim_execution", False
        )
        assert outcome.claims.can_claim_runtime_present is True


class TestMalformedEvidence:
    def test_malformed_registry_row_is_a_typed_gap(self):
        gap = Gap(Plane.REGISTRY, GapKind.MALFORMED_ROW, "3", "row is not a mapping")
        obs = _observations(
            records=(_record(0, "9001", "Pump Watchdog"),),
            registry_read=Read.OK,
            registry_malformed_rows=1,
            gaps=(gap,),
        )
        outcome = _out("Pump Watchdog", obs)
        # Positive evidence survives; uniqueness cannot be certified because a
        # malformed row could have carried a competing binding.
        assert outcome.identity_status is Identity.OBSERVED
        assert outcome.claims.can_claim_unique_owner is False
        assert any(g.kind is GapKind.MALFORMED_ROW for g in outcome.gaps)

    def test_registry_unreadable_is_typed_gap(self):
        gap = Gap(Plane.REGISTRY, GapKind.READ_FAILURE, "core.entity_registry", "permission denied")
        obs = _observations(registry_read=Read.UNREADABLE, gaps=(gap,))
        outcome = _out("Ghost", obs)
        assert outcome.identity_status is Identity.ABSENCE_UNVERIFIED
        assert any(g.kind is GapKind.READ_FAILURE for g in outcome.gaps)


class TestMalformedRegistryEvidenceQualification:
    """A malformed registry row could hold the identity (G4-F01)."""

    def test_absence_not_certified_with_malformed_registry_rows(self):
        obs = _observations(registry_malformed_rows=1)
        assert _status("ghost", obs) is Identity.ABSENCE_UNVERIFIED

    def test_absence_certified_when_registry_conclusive(self):
        obs = _observations()
        assert _status("ghost", obs) is Identity.ABSENCE_VERIFIED


class TestDuplicateEntitySelectorInvariance:
    """Sibling rows sharing an entity join for every representation (G4-F04)."""

    def _dup_entity(self):
        return _observations(
            records=(_record(0, "s1", "Shared"),),
            registry_rows=(
                _row("automation.shared", "s1", "Shared"),
                _row("automation.shared", "s2", "Other"),
            ),
        )

    @pytest.mark.parametrize("selector", ["s1", "automation.shared"])
    def test_duplicate_entity_rows_conflict_through_every_selector(self, selector):
        assert _status(selector, self._dup_entity()) is Identity.CONFLICT


class TestNameOnlyRuntimeInvariance:
    """G5-F03: alias and id selectors of one record qualify identically."""

    def _two_name_runtime(self):
        return _observations(
            records=(_record(0, "9001", "Pump"),),
            runtime_states=(
                _state("automation.pump_a", "Pump"),
                _state("automation.pump_b", "Pump"),
            ),
        )

    @pytest.mark.parametrize("selector", ["9001", "Pump"])
    def test_two_name_only_runtime_matches_do_not_conflict(self, selector):
        outcome = _out(selector, self._two_name_runtime())
        assert outcome.identity_status is Identity.RESOLVED
        assert outcome.entity_id is None
        assert outcome.runtime_state is None


class TestNameMatchCountInvariance:
    """G6-F02: 0/1/many runtime name matches qualify identically per selector."""

    def _obs(self, count: int):
        states = tuple(_state(f"automation.pump_{i}", "Pump") for i in range(count))
        return _observations(
            records=(_record(0, "9001", "Pump"),),
            runtime_states=states,
        )

    @pytest.mark.parametrize("selector", ["9001", "Pump"])
    @pytest.mark.parametrize("count", [0, 1, 2])
    def test_zero_one_many_runtime_matches_are_invariant(self, selector, count):
        for outcome_a, outcome_b in (
            (_out("9001", self._obs(count)), _out("Pump", self._obs(count))),
        ):
            assert outcome_a.identity_status is outcome_b.identity_status
            assert outcome_a.entity_id == outcome_b.entity_id
            assert (outcome_a.runtime_state is None) == (outcome_b.runtime_state is None)

    def test_multiple_name_matches_leave_impostor_gap(self):
        outcome = _out("9001", self._obs(2))
        gap_kinds = {gap.kind.value for gap in outcome.gaps}
        assert "runtime_name_impostor" in gap_kinds


class TestRegistryNameImpostor:
    """G7-F03: registry-only neighborhoods keep impostor evidence."""

    def test_discarded_impostor_reported_for_registry_only_owner(self):
        obs = _observations(
            registry_rows=(_row("automation.pump", "9001", "Pump"),),
            runtime_states=(
                _state("automation.pump", "Pump"),
                _state("automation.ghost", "Pump"),
            ),
        )
        outcome = _out("9001", obs)
        gap_kinds = {gap.kind.value for gap in outcome.gaps}
        assert "runtime_name_impostor" in gap_kinds
        assert outcome.entity_id == "automation.pump"
