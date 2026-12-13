"""Contract regressions for the E2E harness result validator.

The REST adapter answers HTTP 200 with an outer ``success: true`` envelope even
when the nested operation failed; the harness must accept only a genuinely
successful operation.
"""

from tests.e2e.conftest import tool_result_ok


def test_http_and_operation_success_is_accepted() -> None:
    payload = {
        "success": True,
        "tool": "get_entity_registry",
        "result": {"success": True, "entities": [1]},
    }
    ok, reason = tool_result_ok("get_entity_registry", payload)
    assert ok is True
    assert reason == ""


def test_nested_operation_failure_is_rejected() -> None:
    payload = {
        "success": True,
        "tool": "get_automation_execution_evidence",
        "result": {"success": False, "error": {"code": "TRACE_MALFORMED", "message": "bad frame"}},
    }
    ok, reason = tool_result_ok("get_automation_execution_evidence", payload)
    assert ok is False
    assert "TRACE_MALFORMED" in reason
    assert "bad frame" in reason
    assert "get_automation_execution_evidence" in reason


def test_missing_result_is_rejected() -> None:
    ok, reason = tool_result_ok("get_entity_registry", {"success": True, "tool": "x"})
    assert ok is False
    assert "nested result missing" in reason


def test_malformed_result_shape_is_rejected() -> None:
    ok, reason = tool_result_ok("t", {"success": True, "result": ["not", "a", "dict"]})
    assert ok is False
    assert "malformed" in reason


def test_envelope_failure_is_reported_with_typed_code() -> None:
    payload = {"success": False, "error": {"code": "FORBIDDEN", "message": "no"}}
    ok, reason = tool_result_ok("t", payload)
    assert ok is False
    assert "FORBIDDEN" in reason


def test_typed_domain_error_is_bounded_and_named() -> None:
    payload = {
        "success": True,
        "result": {"success": False, "error": {"code": "TRACE_NOT_RETAINED", "message": "x" * 500}},
    }
    ok, reason = tool_result_ok("t", payload)
    assert ok is False
    assert "TRACE_NOT_RETAINED" in reason
    assert len(reason) < 300, "diagnostics must stay bounded"


def test_non_object_payload_is_rejected() -> None:
    ok, reason = tool_result_ok("t", ["unexpected"])
    assert ok is False
    assert "not a JSON object" in reason


def test_unexpected_result_type_is_reported() -> None:
    payload = {"success": True, "result": "raw string body"}
    ok, reason = tool_result_ok("t", payload)
    assert ok is False
    assert "str" in reason
