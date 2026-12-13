"""Deterministic regressions for E2E fixture discovery and driver coverage."""

from contextlib import contextmanager
from unittest.mock import patch

import pytest

from tests.e2e import conftest
from tests.e2e.conftest import (
    _TRACE_DISCOVERY_BUDGET,
    _missing_required_arguments,
    discover_trace_owner,
    is_identifier,
    tool_result_ok,
)


def _reset_cache():
    conftest._TRACE_CACHE.clear()


def _evidence(item_id: str, runs: int = 2) -> dict:
    return {
        "success": True,
        "evidence": [{"item_id": item_id} for _ in range(runs)],
        "retention": {"completeness": "RETAINED_TRACES_ONLY"},
    }


@contextmanager
def _patch_call(responses: dict, calls: list[str] | None = None):
    recorded = calls if calls is not None else []

    def _call(name, **params):
        recorded.append(name)
        result = responses[name]
        if isinstance(result, Exception):
            raise result
        return result

    with patch.object(conftest, "_call", side_effect=_call):
        yield recorded


def test_listing_failure_with_no_candidates_fails_loudly() -> None:
    _reset_cache()
    responses = {"list_automations": RuntimeError("connection refused")}
    with _patch_call(responses):
        with pytest.raises(AssertionError, match="list_automations failed"):
            discover_trace_owner()


def test_empty_listing_means_genuine_absence() -> None:
    _reset_cache()
    responses = {
        "list_automations": {"success": True, "automations": []},
        "list_scripts": {"success": True, "scripts": []},
    }
    with _patch_call(responses):
        assert discover_trace_owner() is None


def test_id_less_first_automation_then_valid_owner_is_selected() -> None:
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
        "get_automation_execution_evidence": _evidence("qual53_on", 1),
    }
    with _patch_call(responses) as calls:
        owner = discover_trace_owner()
    assert owner == {"trace_domain": "automation", "trace_item_id": "qual53_on"}
    assert calls.count("get_automation_execution_evidence") == 1


def test_malformed_evidence_shape_is_a_hard_failure() -> None:
    _reset_cache()
    responses = {
        "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
        "list_scripts": {"success": True, "scripts": []},
        "get_automation_execution_evidence": {"success": True, "evidence": "not-a-list"},
    }
    with _patch_call(responses):
        with pytest.raises(AssertionError, match="malformed evidence shape"):
            discover_trace_owner()


def test_unrecognized_error_code_is_a_hard_failure() -> None:
    _reset_cache()
    responses = {
        "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
        "list_scripts": {"success": True, "scripts": []},
        "get_automation_execution_evidence": {
            "success": False,
            "error": {"code": "SOMETHING_ELSE", "message": "boom"},
        },
    }
    with _patch_call(responses):
        with pytest.raises(AssertionError, match="SOMETHING_ELSE"):
            discover_trace_owner()


def test_transport_failure_is_a_hard_failure() -> None:
    _reset_cache()
    responses = {
        "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
        "list_scripts": {"success": True, "scripts": []},
        "get_automation_execution_evidence": RuntimeError("connection reset"),
    }
    with _patch_call(responses):
        with pytest.raises(AssertionError, match="transport=RuntimeError"):
            discover_trace_owner()


def test_trace_not_retained_is_genuine_absence() -> None:
    _reset_cache()
    responses = {
        "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
        "list_scripts": {"success": True, "scripts": []},
        "get_automation_execution_evidence": {
            "success": False,
            "error": {"code": "TRACE_NOT_RETAINED", "message": "none"},
        },
    }
    with _patch_call(responses):
        assert discover_trace_owner() is None


def test_successful_owner_without_evidence_is_absence() -> None:
    _reset_cache()
    responses = {
        "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
        "list_scripts": {"success": True, "scripts": []},
        "get_automation_execution_evidence": {"success": True, "evidence": []},
    }
    with _patch_call(responses):
        assert discover_trace_owner() is None


def test_qualified_owner_is_reused_within_the_session() -> None:
    _reset_cache()
    responses = {
        "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
        "list_scripts": {"success": True, "scripts": []},
        "get_automation_execution_evidence": _evidence("qual53_on", 1),
    }
    with _patch_call(responses) as calls:
        first = discover_trace_owner()
        second = discover_trace_owner()
    assert first == second == {"trace_domain": "automation", "trace_item_id": "qual53_on"}
    assert calls.count("get_automation_execution_evidence") == 1


def test_discovery_budget_is_bounded() -> None:
    _reset_cache()
    automations = [{"id": f"owner_{index}"} for index in range(20)]
    absence = {"success": False, "error": {"code": "TRACE_NOT_RETAINED", "message": "n"}}

    def _call(name, **params):
        if name == "list_automations":
            return {"success": True, "automations": automations}
        if name == "list_scripts":
            return {"success": True, "scripts": []}
        return absence

    with patch.object(conftest, "_call", side_effect=_call) as mock:
        assert discover_trace_owner() is None
    evidence_reads = sum(
        1
        for call_args in mock.call_args_list
        if call_args.args and call_args.args[0] == "get_automation_execution_evidence"
    )
    assert evidence_reads <= _TRACE_DISCOVERY_BUDGET


def test_alias_shaped_owner_is_not_treated_as_an_identifier() -> None:
    assert is_identifier("Morning lights") is False
    assert is_identifier("qual53_on") is True


def test_required_argument_with_unresolved_driver_is_detected() -> None:
    tool = {"parameters": {"type": "object", "required": ["domain", "item_id"]}}
    missing = _missing_required_arguments(tool, {"domain": "automation", "item_id": None})
    assert missing == ["item_id"]
    missing_all = _missing_required_arguments(tool, None)
    assert missing_all == ["domain", "item_id"]
    assert _missing_required_arguments({"parameters": {}}, None) == []


def test_tool_result_contract_is_enforced() -> None:
    ok, reason = tool_result_ok(
        "t",
        {
            "success": True,
            "result": {"success": False, "error": {"code": "TRACE_MALFORMED", "message": "x"}},
        },
    )
    assert ok is False
    assert "TRACE_MALFORMED" in reason


def test_cached_absence_is_replayed_without_raising() -> None:
    _reset_cache()
    responses = {
        "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
        "list_scripts": {"success": True, "scripts": []},
        "get_automation_execution_evidence": {
            "success": False,
            "error": {"code": "TRACE_NOT_RETAINED", "message": "none"},
        },
    }
    with _patch_call(responses) as calls:
        assert discover_trace_owner() is None
        assert discover_trace_owner() is None
    assert calls.count("list_automations") == 1, "cached absence must not re-discover"


def test_cached_hard_failure_is_replayed_as_the_same_error() -> None:
    _reset_cache()
    responses = {
        "list_automations": {"success": True, "automations": [{"id": "qual53_on"}]},
        "list_scripts": {"success": True, "scripts": []},
        "get_automation_execution_evidence": RuntimeError("connection reset"),
    }
    with _patch_call(responses):
        with pytest.raises(AssertionError, match="transport=RuntimeError"):
            discover_trace_owner()
    # A cached failure replays the aggregated message without re-reading the
    # transport: the side_effect below would fail the replay if it re-called.
    with patch.object(conftest, "_call", side_effect=AssertionError("must not re-call")):
        with pytest.raises(AssertionError, match="trace discovery failed"):
            discover_trace_owner()
