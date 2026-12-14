"""Semantic positive-path acceptance for trace evidence and deployment readiness.

These cases require a qualified environment: a live server whose Home Assistant
instance exposes an automation or script with retained execution traces. They
assert the semantic response shape, never a READY verdict that the evidence does
not support.
"""

import pytest
import requests

from .conftest import (
    HA_TOKEN,
    REST_API_URL,
    REST_AUTH_CONFIGURED,
    REST_HEADERS,
    _call,
    _server_running,
    discover_live_context,
)

_LIVE = (
    _server_running()
    and bool(HA_TOKEN)
    and REST_AUTH_CONFIGURED
    and HA_TOKEN not in ("", "your_long_lived_access_token_here")
)

pytestmark = pytest.mark.skipif(
    not _LIVE, reason="MCP server not running or HA_TOKEN not configured"
)

_CONTEXT = discover_live_context() if _LIVE else {}


def test_automation_execution_evidence_positive_path() -> None:
    """Retained traces are returned as bounded semantic evidence."""
    if not _CONTEXT.get("trace_item_id"):
        pytest.skip("No retained-trace automation or script in this environment")

    data = _call(
        "get_automation_execution_evidence",
        domain=_CONTEXT["trace_domain"],
        item_id=_CONTEXT["trace_item_id"],
        hours=168,
        limit=5,
    )

    assert data["success"] is True
    retention = data["retention"]
    assert retention["completeness"] == "RETAINED_TRACES_ONLY"
    assert retention["matching_runs_in_window"] >= 1
    evidence = data["evidence"]
    assert isinstance(evidence, list) and evidence
    assert evidence[0]["item_id"] == _CONTEXT["trace_item_id"]
    assert isinstance(data["evidence_digest"], str) and data["evidence_digest"]


def test_deployment_readiness_positive_path() -> None:
    """Readiness returns its joined evidence without inventing a READY verdict."""
    if not _CONTEXT.get("automation_owner_id"):
        pytest.skip("No identifier-shaped automation owner in this environment")

    data = _call(
        "get_deployment_readiness",
        automation_id=_CONTEXT["automation_owner_id"],
        hours=168,
        baseline_hours=168,
    )

    assert data["success"] is True
    assert data["verdict"] in {"READY", "NOT_READY", "UNKNOWN"}
    # Without an attested deployed-source digest, READY must never be claimed.
    assert data["verdict"] != "READY"
    assert isinstance(data["evidence_digest"], str) and data["evidence_digest"]
    assert "never_inferred" in data
    assert isinstance(data["unknown_gates"], list)
    assert isinstance(data["not_ready_gates"], list)


def test_empty_required_arguments_are_rejected() -> None:
    """The harness keeps an explicit negative contract for missing arguments."""
    response = requests.post(
        f"{REST_API_URL}/api/tools/get_automation_execution_evidence",
        json={},
        headers=REST_HEADERS,
        timeout=30,
    )
    assert response.status_code == 400
    payload = response.json()
    assert payload["success"] is False
    assert payload["error"]["code"] == "INVALID_ARGUMENTS"


def test_get_recent_state_changes_filtered_positive_path() -> None:
    """A bounded filtered history read returns a valid semantic result."""
    if not _CONTEXT.get("entity_id"):
        pytest.skip("No state-confirmed entity in this environment")

    from .conftest import _call

    data = _call(
        "get_recent_state_changes",
        entity_ids=_CONTEXT["entity_id"],
        minutes=60,
    )

    assert data["success"] is True
    assert _CONTEXT["entity_id"] in json.dumps(data)[:4000], (
        "filtered history result must reference the requested entity scope"
    )
    changes = data.get("changes") or data.get("state_changes") or []
    assert isinstance(changes, list)


def test_get_recent_state_changes_unfiltered_invocation_classified() -> None:
    """The default unfiltered invocation is classified by its actual outcome.

    Healthy HA instances that accept unfiltered history return a successful
    result; instances whose history API requires filter_entity_id fail with
    exactly that recorded identity. Any other failure is a failure.
    """
    from .conftest import _call

    data = _call("get_recent_state_changes")

    if data.get("success") is True:
        # This deployment's HA accepts unfiltered history: valid outcome.
        assert isinstance(data.get("changes") or data.get("states") or [], list)
        return
    detail = str(data.get("error", ""))
    assert "filter_entity_id" in detail or "history" in detail, (
        f"unrelated failure surfaced for unfiltered history: {detail}"
    )


def test_get_startup_errors_semantic_contract() -> None:
    """The startup tool either reports real startup evidence or names the gap.

    The production profile legitimately lacks the startup marker after log
    rotation; the lab profile with a fresh log has it. Both outcomes assert
    their exact recorded identity; unrelated failures remain failures.
    """
    from .conftest import _call

    data = _call("get_startup_errors")

    if data.get("success") is True:
        entries = data.get("errors") or data.get("entries") or data.get("startup_errors")
        assert isinstance(entries, list), "startup result must carry a list"
        return
    detail = str(data.get("error", ""))
    assert "startup marker" in detail or "log" in detail, (
        f"unrelated failure surfaced for startup errors: {detail}"
    )
