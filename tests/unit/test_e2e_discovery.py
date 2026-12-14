"""Deterministic regressions for E2E fixture discovery and driver coverage.

The harness functions receive their ``_call`` callable explicitly, so these
tests drive discovery with synthetic responders and never touch deployment
configuration or the network.
"""

import time
from contextlib import contextmanager

import pytest

from tests.e2e import harness
from tests.e2e.harness import (
    _missing_required_arguments,
    discover_trace_owner,
    is_identifier,
    tool_result_ok,
)

_HARNESS = "tests.e2e.harness"


def _reset_cache() -> None:
    harness._TRACE_CACHE.clear()


@contextmanager
def _recording(responses: dict):
    """Yield a fake ``_call`` that serves ``responses`` and records names."""
    calls: list[str] = []

    def fake_call(name, **params):
        calls.append(name)
        result = responses.get(name)
        if isinstance(result, Exception):
            raise result
        return result

    yield fake_call, calls


def _evidence(item_id: str) -> dict:
    return {
        "success": True,
        "evidence": [{"item_id": item_id}, {"item_id": item_id}],
        "retention": {"completeness": "RETAINED_TRACES_ONLY"},
    }


_ABSENCE = {"success": False, "error": {"code": "TRACE_NOT_RETAINED", "message": "none"}}


class TestListingSemantics:
    def test_listing_failure_alone_fails_loudly(self) -> None:
        _reset_cache()
        with _recording({"list_automations": RuntimeError("connection refused")}) as (
            fake_call,
            _,
        ):
            with pytest.raises(AssertionError, match="list_automations failed"):
                discover_trace_owner(fake_call)

    def test_failed_listing_is_loud_even_when_the_other_listing_works(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
            "list_scripts": RuntimeError("connection refused"),
            "get_automation_execution_evidence": _evidence("qual53_on"),
        }
        with _recording(responses) as (fake_call, _):
            with pytest.raises(AssertionError, match="list_scripts failed"):
                discover_trace_owner(fake_call)

    def test_empty_listings_mean_genuine_absence(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": []},
            "list_scripts": {"success": True, "scripts": []},
        }
        with _recording(responses) as (fake_call, _):
            assert discover_trace_owner(fake_call) is None

    def test_malformed_listing_is_a_hard_failure(self) -> None:
        _reset_cache()
        responses = {"list_automations": {"unexpected": True}}
        with _recording(responses) as (fake_call, _):
            with pytest.raises(AssertionError, match="list_automations failed"):
                discover_trace_owner(fake_call)


class TestCandidateSelection:
    def test_id_less_first_automation_then_valid_owner_is_selected(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {
                "success": True,
                "automations": [
                    {"alias": "Morning lights"},
                    {"id": "qual53_on", "alias": "Qual53 On"},
                ],
            },
            "list_scripts": {"success": True, "scripts": []},
            "get_automation_execution_evidence": _evidence("qual53_on"),
        }
        with _recording(responses) as (fake_call, calls):
            owner = discover_trace_owner(fake_call)
        assert owner == {"trace_domain": "automation", "trace_item_id": "qual53_on"}
        assert calls.count("get_automation_execution_evidence") == 1

    def test_alias_shaped_owner_is_not_treated_as_an_identifier(self) -> None:
        assert is_identifier("Morning lights") is False
        assert is_identifier("qual53_on") is True

    def test_discovery_deadline_exhaustion_is_not_absence(self) -> None:
        _reset_cache()
        automations = [{"id": f"owner_{index}"} for index in range(20)]
        absence = {"success": False, "error": {"code": "TRACE_NOT_RETAINED", "message": "n"}}

        def fake_call(name, **params):
            if name == "list_automations":
                return {"success": True, "automations": automations}
            if name == "list_scripts":
                return {"success": True, "scripts": []}
            time.sleep(0.02)  # outlasts the injected deadline
            return absence

        reads: list[str] = []

        def counting_call(name, **params):
            reads.append(name)
            return fake_call(name, **params)

        # A negative deadline makes the exhaustion check deterministic on the
        # first read; the retained-owner test above covers the positive path.
        with pytest.raises(harness.TraceDiscoveryIncomplete, match="deadline exhausted"):
            discover_trace_owner(counting_call, deadline_s=-1.0)
        assert reads == ["list_automations", "list_scripts"], (
            "a negative deadline must exhaust before any evidence read"
        )


class TestTraceResultSemantics:
    def test_retained_owner_is_qualified_and_cached(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
            "list_scripts": {"success": True, "scripts": []},
            "get_automation_execution_evidence": _evidence("qual53_on"),
        }
        with _recording(responses) as (fake_call, calls):
            first = discover_trace_owner(fake_call)
            second = discover_trace_owner(fake_call)
        assert first == second == {"trace_domain": "automation", "trace_item_id": "qual53_on"}
        assert calls.count("get_automation_execution_evidence") == 1

    def test_malformed_evidence_shape_is_a_hard_failure(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
            "list_scripts": {"success": True, "scripts": []},
            "get_automation_execution_evidence": {"success": True, "evidence": "not-a-list"},
        }
        with _recording(responses) as (fake_call, _):
            with pytest.raises(AssertionError, match="malformed evidence shape"):
                discover_trace_owner(fake_call)

    def test_unrecognized_error_code_is_a_hard_failure(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
            "list_scripts": {"success": True, "scripts": []},
            "get_automation_execution_evidence": {
                "success": False,
                "error": {"code": "SOMETHING_ELSE", "message": "boom"},
            },
        }
        with _recording(responses) as (fake_call, _):
            with pytest.raises(AssertionError, match="SOMETHING_ELSE"):
                discover_trace_owner(fake_call)

    def test_transport_failure_is_a_hard_failure(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
            "list_scripts": {"success": True, "scripts": []},
            "get_automation_execution_evidence": RuntimeError("connection reset"),
        }
        with _recording(responses) as (fake_call, _):
            with pytest.raises(AssertionError, match="transport=RuntimeError"):
                discover_trace_owner(fake_call)

    def test_trace_not_retained_is_genuine_absence(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
            "list_scripts": {"success": True, "scripts": []},
            "get_automation_execution_evidence": _ABSENCE,
        }
        with _recording(responses) as (fake_call, calls):
            assert discover_trace_owner(fake_call) is None
        assert calls.count("get_automation_execution_evidence") == 1

    def test_successful_owner_without_evidence_is_absence(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
            "list_scripts": {"success": True, "scripts": []},
            "get_automation_execution_evidence": {"success": True, "evidence": []},
        }
        with _recording(responses) as (fake_call, _):
            assert discover_trace_owner(fake_call) is None


class TestCacheReplay:
    def test_cached_absence_is_replayed_without_raising(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
            "list_scripts": {"success": True, "scripts": []},
            "get_automation_execution_evidence": _ABSENCE,
        }
        with _recording(responses) as (fake_call, calls):
            assert discover_trace_owner(fake_call) is None
            assert discover_trace_owner(fake_call) is None
        assert calls.count("list_automations") == 1, "cached absence must not re-discover"

    def test_cached_hard_failure_is_replayed_as_the_same_error(self) -> None:
        _reset_cache()

        def fake_call(name, **params):
            _reset_cache()
            if name == "list_automations":
                return {"success": True, "automations": [{"id": "qual53_on"}]}
            if name == "list_scripts":
                return {"success": True, "scripts": []}
            raise RuntimeError("connection reset")

        with pytest.raises(AssertionError, match="transport=RuntimeError"):
            discover_trace_owner(fake_call)
        # The replay raises the cached aggregate without re-reading: a second
        # discovery that resets the cache inside fake_call proves the cached
        # error replays instead of re-reading.
        with pytest.raises(AssertionError, match="trace discovery failed"):
            discover_trace_owner(fake_call)


class TestDriverCoverage:
    def test_required_argument_with_unresolved_driver_is_detected(self) -> None:
        tool = {"parameters": {"type": "object", "required": ["domain", "item_id"]}}
        missing = _missing_required_arguments(tool, {"domain": "automation", "item_id": None})
        assert missing == ["item_id"]
        missing_all = _missing_required_arguments(tool, None)
        assert missing_all == ["domain", "item_id"]
        assert _missing_required_arguments({"parameters": {}}, None) == []

    def test_tool_result_contract_is_enforced(self) -> None:
        ok, reason = tool_result_ok(
            "t",
            {
                "success": True,
                "result": {"success": False, "error": {"code": "TRACE_MALFORMED", "message": "x"}},
            },
        )
        assert ok is False
        assert "TRACE_MALFORMED" in reason


class TestDiscoveryBudgetSemantics:
    """One discovery budget covers listings and every evidence read (F16)."""

    def test_exhausted_budget_stops_initiating_further_reads(self, monkeypatch) -> None:
        _reset_cache()
        automations = [{"id": "owner_one"}]
        clock = iter([0.0, 2.0])  # budget start, then exhausted at the first check
        monkeypatch.setattr(harness.time, "monotonic", lambda: next(clock, 99.0))

        def fake_call(name, **params):
            if name == "list_automations":
                return {"success": True, "automations": automations}
            if name == "list_scripts":
                return {"success": True, "scripts": []}
            raise AssertionError("no evidence read may start after budget exhaustion")

        with pytest.raises(harness.TraceDiscoveryIncomplete, match="1 owners unchecked"):
            discover_trace_owner(fake_call, deadline_s=1.0)

    def test_incomplete_outcome_is_cached_and_replayable(self) -> None:
        _reset_cache()
        responses = {
            "list_automations": {"success": True, "automations": [{"id": "owner_one"}]},
            "list_scripts": {"success": True, "scripts": []},
            "get_automation_execution_evidence": _ABSENCE,
        }
        calls: list[str] = []

        def fake_call(name, **params):
            calls.append(name)
            return responses[name]

        with pytest.raises(harness.TraceDiscoveryIncomplete, match="deadline exhausted"):
            discover_trace_owner(fake_call, deadline_s=-1.0)
        reads_after_first = len(calls)
        with pytest.raises(harness.TraceDiscoveryIncomplete, match="deadline exhausted"):
            discover_trace_owner(fake_call, deadline_s=-1.0)
        assert len(calls) == reads_after_first, (
            "cached incomplete must replay without re-reading listings"
        )

    def test_outcome_kinds_stay_distinct_in_cache(self) -> None:
        _reset_cache()
        # absent: cached as replayable None.
        harness._TRACE_CACHE.update({"kind": "absent"})
        assert discover_trace_owner(lambda name, **params: {}) is None
        # failed: cached as a replayable AssertionError.
        harness._TRACE_CACHE.update({"kind": "failed", "message": "boom"})
        with pytest.raises(AssertionError, match="boom"):
            discover_trace_owner(lambda name, **params: {})
        # incomplete: cached as the typed budget exception.
        harness._TRACE_CACHE.update({"kind": "incomplete", "message": "late"})
        with pytest.raises(harness.TraceDiscoveryIncomplete, match="late"):
            discover_trace_owner(lambda name, **params: {})
        # found: cached as the qualified owner identity.
        harness._TRACE_CACHE.update(
            {"kind": "found", "owner": {"trace_domain": "automation", "trace_item_id": "x"}}
        )
        assert discover_trace_owner(lambda name, **params: {}) == {
            "trace_domain": "automation",
            "trace_item_id": "x",
        }


class TestUnfilteredHistoryClassification:
    """The strict same-parameters differential separates recorded history
    restrictions from unrelated failures (F17)."""

    _RECORDED = {
        "success": False,
        "error": "Failed to fetch history: 400 Client Error: Bad Request",
    }

    @staticmethod
    def _probe(result):
        def probe_call(name, **params):
            assert name == "get_recent_state_changes"
            assert params.get("minutes") == 10, "probe must keep the identical time window"
            return result

        return probe_call

    def test_recorded_rejection_with_successful_probe_is_classified(self) -> None:
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED, self._probe({"success": True, "changes": []}), "sun.sun"
        )
        assert classified is True
        assert "missing-filter restriction confirmed" in why

    def test_unrelated_400_with_failing_probe_is_not_classified(self) -> None:
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED, self._probe({"success": False, "error": "boom"}), "sun.sun"
        )
        assert classified is False
        assert "unrelated breakdown" in why

    def test_authentication_failure_is_never_classified(self) -> None:
        classified, _ = harness.classify_unfiltered_history_rejection(
            {"success": False, "error": "Failed to fetch history: 401 Unauthorized"},
            self._probe({"success": True}),
            "sun.sun",
        )
        assert classified is False

    def test_timeout_is_never_classified(self) -> None:
        classified, _ = harness.classify_unfiltered_history_rejection(
            {"success": False, "error": "Failed to fetch history: ReadTimeout"},
            self._probe({"success": True}),
            "sun.sun",
        )
        assert classified is False

    def test_malformed_response_is_never_classified(self) -> None:
        classified, _ = harness.classify_unfiltered_history_rejection(
            {"success": False, "error": {"code": "MALFORMED"}},
            self._probe({"success": True}),
            "sun.sun",
        )
        assert classified is False

    def test_missing_entity_blocks_classification(self) -> None:
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED, self._probe({"success": True}), None
        )
        assert classified is False
        assert "no state-confirmed entity" in why
