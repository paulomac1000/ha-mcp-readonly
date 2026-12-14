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

        # A negative deadline makes the exhaustion check deterministic before
        # the first listing; no transport call may be initiated at all.
        with pytest.raises(
            harness.TraceDiscoveryIncomplete, match="before owner listing list_automations"
        ):
            discover_trace_owner(counting_call, deadline_s=-1.0)
        assert reads == [], "a negative deadline must exhaust before any listing or evidence read"

    def test_budget_exhausted_between_listings(self, monkeypatch) -> None:
        _reset_cache()
        clock = iter([0.0, 0.5, 2.0])  # start, first listing ok, second listing exhausted
        monkeypatch.setattr(harness.time, "monotonic", lambda: next(clock, 99.0))
        reads: list[str] = []

        def counting_call(name, **params):
            reads.append(name)
            if name == "list_automations":
                return {"success": True, "automations": [{"id": "owner_one"}]}
            raise AssertionError("the second listing must not be initiated")

        with pytest.raises(
            harness.TraceDiscoveryIncomplete, match="before owner listing list_scripts"
        ):
            discover_trace_owner(counting_call, deadline_s=1.0)
        assert reads == ["list_automations"], (
            "budget exhaustion between listings must keep the completed first listing only"
        )

    def test_remaining_budget_is_passed_to_the_request_wrapper(self, monkeypatch) -> None:
        _reset_cache()
        budgets: list[float] = []
        clock_values = iter([0.0, 0.5, 0.6, 2.5])
        monkeypatch.setattr(harness.time, "monotonic", lambda: next(clock_values, 3.0))

        def fake_call(name, **params):
            if name == "list_automations":
                return {"success": True, "automations": [{"id": "owner_one"}]}
            if name == "list_scripts":
                return {"success": True, "scripts": []}
            budgets.append(params["_budget_s"])
            return _ABSENCE

        discover_trace_owner(fake_call, deadline_s=3.0)
        assert budgets, "the wrapper must receive the applicable remaining budget"
        assert budgets == sorted(budgets, reverse=True), (
            "remaining budget must shrink monotonically across reads"
        )
        assert all(0 < value < 3.0 for value in budgets)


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
        # budget start, two listing checks pass, first evidence read exhausted
        clock = iter([0.0, 0.5, 0.6, 2.0])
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
    """The recorded missing-filter restriction requires qualified upstream
    environment evidence plus a structurally valid filtered probe (F17)."""

    _RECORDED = {
        "success": False,
        "error": "Failed to fetch history: 400 Client Error: Bad Request",
    }

    @staticmethod
    def _valid_probe(entity: str = "sun.sun") -> dict:
        return {
            "success": True,
            "changes": [
                {"entity_id": entity, "state": "on", "last_changed": "2026-01-01T00:00:00+00:00"}
            ],
            "total_changes": 1,
            "period_minutes": 10,
            "requested_utc_window": {"source": "HA_RECORDER_HISTORY_API"},
        }

    @staticmethod
    def _probe(result):
        def probe_call(name, **params):
            assert name == "get_recent_state_changes"
            assert params.get("minutes") == 10, "probe must keep the identical time window"
            return result

        return probe_call

    _UPSTREAM = "filter_entity_id is missing"

    def test_genuine_restriction_with_qualified_evidence_is_classified(self) -> None:
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED,
            self._probe(self._valid_probe()),
            "sun.sun",
            upstream_reason=self._UPSTREAM,
        )
        assert classified is True
        assert "missing-filter restriction confirmed" in why

    def test_unrelated_400_with_successful_probe_is_not_classified(self) -> None:
        """Regression for the pre-fix defect: a differential probe alone
        cannot establish the cause of the preceding 400."""
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED,
            self._probe(self._valid_probe()),
            "sun.sun",
            upstream_reason=None,
        )
        assert classified is False
        assert "cause not established" in why

    def test_probe_with_success_but_missing_payload_is_not_classified(self) -> None:
        bare_success = {"success": True}
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED,
            self._probe(bare_success),
            "sun.sun",
            upstream_reason=self._UPSTREAM,
        )
        assert classified is False
        assert "structurally valid" in why

    def test_wrong_entity_scope_in_probe_is_not_classified(self) -> None:
        foreign = self._valid_probe(entity="light.living_room")
        foreign["changes"] = [{"entity_id": "light.other", "state": "on"}]
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED,
            self._probe(foreign),
            "sun.sun",
            upstream_reason=self._UPSTREAM,
        )
        assert classified is False
        assert "structurally valid" in why

    def test_empty_changes_with_consistent_totals_probe_is_accepted(self) -> None:
        empty = {
            "success": True,
            "changes": [],
            "total_changes": 0,
            "period_minutes": 10,
            "requested_utc_window": {"source": "HA_RECORDER_HISTORY_API"},
        }
        classified, _ = harness.classify_unfiltered_history_rejection(
            self._RECORDED, self._probe(empty), "sun.sun", upstream_reason=self._UPSTREAM
        )
        assert classified is True

    def test_filtered_operation_failure_is_not_classified(self) -> None:
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED,
            self._probe({"success": False, "error": "recorder unavailable"}),
            "sun.sun",
            upstream_reason=self._UPSTREAM,
        )
        assert classified is False
        assert "structurally valid" in why

    def test_authentication_failure_is_never_classified(self) -> None:
        classified, _ = harness.classify_unfiltered_history_rejection(
            {"success": False, "error": "Failed to fetch history: 401 Unauthorized"},
            self._probe(self._valid_probe()),
            "sun.sun",
            upstream_reason=self._UPSTREAM,
        )
        assert classified is False

    def test_timeout_is_never_classified(self) -> None:
        classified, _ = harness.classify_unfiltered_history_rejection(
            {"success": False, "error": "Failed to fetch history: ReadTimeout"},
            self._probe(self._valid_probe()),
            "sun.sun",
            upstream_reason=self._UPSTREAM,
        )
        assert classified is False

    def test_malformed_operation_is_never_classified(self) -> None:
        classified, _ = harness.classify_unfiltered_history_rejection(
            {"success": False, "error": {"code": "MALFORMED"}},
            self._probe(self._valid_probe()),
            "sun.sun",
            upstream_reason=self._UPSTREAM,
        )
        assert classified is False

    def test_missing_entity_blocks_classification(self) -> None:
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED,
            self._probe(self._valid_probe()),
            None,
            upstream_reason=self._UPSTREAM,
        )
        assert classified is False
        assert "no state-confirmed entity" in why

    def test_non_naming_upstream_reason_is_rejected(self) -> None:
        classified, why = harness.classify_unfiltered_history_rejection(
            self._RECORDED,
            self._probe(self._valid_probe()),
            "sun.sun",
            upstream_reason="some unrelated upstream text",
        )
        assert classified is False
        assert "cause not established" in why


class TestHistoryEnvironmentQualifier:
    """The environment capability qualifier is offline-safe and caches."""

    def setup_method(self) -> None:
        harness.reset_history_environment_cache()

    def teardown_method(self) -> None:
        # A cached qualification must never leak into later suites in the
        # same process (e.g. E2E checks executed by make test-all).
        harness.reset_history_environment_cache()

    def test_no_credentials_short_circuits_without_network(self) -> None:
        assert harness.qualify_history_environment_contract("", "") is None

    def test_result_is_cached_per_identity(self, monkeypatch) -> None:
        harness.reset_history_environment_cache()
        calls: list[str] = []

        class FakeResponse:
            def __init__(self, status, body=None):
                self.status_code = status
                self._body = body or {}

            def json(self):
                return self._body

        class FakeRequests:
            RequestException = Exception

            @staticmethod
            def get(url, **params):
                calls.append(url)
                if "filter_entity_id" in url:
                    return FakeResponse(200)
                return FakeResponse(400, {"message": "filter_entity_id is missing"})

        monkeypatch.setitem(__import__("sys").modules, "requests", FakeRequests)
        first = harness.qualify_history_environment_contract("http://ha.local", "token")
        second = harness.qualify_history_environment_contract("http://ha.local", "token")
        assert first == second == "filter_entity_id is missing"
        assert len(calls) == 2, "qualification must be cached after the first run"

    def test_non_naming_body_is_not_qualified(self, monkeypatch) -> None:
        harness.reset_history_environment_cache()

        class FakeResponse:
            def __init__(self, status, body=None):
                self.status_code = status
                self._body = body or {}

            def json(self):
                return self._body

        class FakeRequests:
            RequestException = Exception

            @staticmethod
            def get(url, **params):
                if "filter_entity_id" in url:
                    return FakeResponse(200)
                return FakeResponse(400, {"message": "unrelated upstream failure"})

        monkeypatch.setitem(__import__("sys").modules, "requests", FakeRequests)
        assert harness.qualify_history_environment_contract("http://ha.local", "token") is None
