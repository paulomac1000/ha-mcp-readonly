"""Tests for bounded Repairs evidence collection (issue #47)."""

from __future__ import annotations

import json
import pathlib
from unittest.mock import patch

import pytest

from tools import repairs_evidence as repairs
from tools.ws_transport import (
    WebSocketAuthError,
    WebSocketOversizedError,
    WebSocketRemoteError,
    WebSocketTransportError,
)


class FakeSession:
    """Minimal official-session shape with a lifecycle assertion."""

    def __init__(self, payload: object, error: Exception | None = None) -> None:
        self.payload = payload
        self.error = error
        self.calls: list[tuple[str, dict[str, object] | None]] = []
        self.close_calls = 0

    def request(self, command: str, payload: dict[str, object] | None = None) -> object:
        self.calls.append((command, payload))
        if self.error is not None:
            raise self.error
        return self.payload

    def close(self) -> None:
        self.close_calls += 1


def _issue(index: int = 1, **overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "domain": "climate",
        "issue_id": f"garden_pump_{index}",
        "severity": "critical",
        "created": "2026-11-30T10:00:00.000+00:00",
        "ignored": False,
        "is_fixable": False,
        "translation_placeholders": {"secret": "alarm-code-1234"},
        "issue_data": {"raw": "do-not-return"},
    }
    row.update(overrides)
    return row


def _collect(session: FakeSession) -> dict[str, object]:
    with patch.object(repairs.HaWebSocketSession, "connect", return_value=session):
        return repairs.collect_repairs_evidence("http://localhost:8123", "token")


def test_collects_bounded_issue_identity_without_free_form_data() -> None:
    session = FakeSession({"issues": [_issue()]})

    result = _collect(session)

    assert result["success"] is True
    evidence = result["evidence"]
    assert evidence["status"] == "REPAIRS_COLLECTED"
    assert evidence["coverage"] == "ACTIVE_NON_HIDDEN_ISSUES_ONLY"
    assert evidence["issues"] == [
        {
            "domain": "climate",
            "issue_id": "garden_pump_1",
            "severity": "critical",
            "created": "2026-11-30T10:00:00.000+00:00",
            "ignored": False,
            "is_fixable": False,
        }
    ]
    assert "alarm-code-1234" not in str(result)
    assert "do-not-return" not in str(result)
    assert session.calls == [("repairs/list_issues", None)]
    assert session.close_calls == 1


def test_empty_active_list_is_not_a_clean_claim() -> None:
    session = FakeSession({"issues": []})

    result = _collect(session)

    evidence = result["evidence"]
    assert evidence["status"] == "REPAIRS_EMPTY_ACTIVE"
    assert "active, non-hidden issue" in evidence["note"]
    assert session.close_calls == 1


def test_digest_is_stable_for_the_same_evidence() -> None:
    first = _collect(FakeSession({"issues": [_issue()]}))
    second = _collect(FakeSession({"issues": [_issue()]}))

    assert first["evidence"]["evidence_digest"] == second["evidence"]["evidence_digest"]
    assert first["evidence"]["evidence_digest"].startswith("sha256:")


def test_digest_changes_when_an_issue_changes() -> None:
    first = _collect(FakeSession({"issues": [_issue(1)]}))
    second = _collect(FakeSession({"issues": [_issue(2)]}))

    assert first["evidence"]["evidence_digest"] != second["evidence"]["evidence_digest"]


@pytest.mark.parametrize(
    ("payload", "code"),
    [
        ({"issues": "not-a-list"}, "REPAIRS_MALFORMED"),
        ({"issues": [_issue(issue_id="bad id")]}, "REPAIRS_MALFORMED"),
        ({"issues": [_issue(severity="unexpected")]}, "REPAIRS_COLLECTED"),
    ],
)
def test_malformed_identity_fails_closed_but_unknown_severity_is_typed(
    payload: object, code: str
) -> None:
    result = _collect(FakeSession(payload))

    if result["success"]:
        assert result["evidence"]["issues"][0]["severity"] == "UNKNOWN"
    else:
        assert result["error_code"] == code


def test_oversized_list_is_rejected() -> None:
    session = FakeSession(
        {"issues": [_issue(index) for index in range(repairs.MAX_REPAIRS_ISSUES + 1)]}
    )

    result = _collect(session)

    assert result == {"success": False, "error_code": "REPAIRS_OVERSIZED"}
    assert session.close_calls == 1


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (WebSocketAuthError("denied"), "REPAIRS_UNAUTHORIZED"),
        (WebSocketOversizedError("too big"), "REPAIRS_OVERSIZED"),
        (WebSocketTransportError("offline"), "REPAIRS_UNAVAILABLE"),
    ],
)
def test_transport_failures_are_typed_and_close_the_session(error: Exception, code: str) -> None:
    session = FakeSession({}, error=error)

    result = _collect(session)

    assert result == {"success": False, "error_code": code}
    assert session.close_calls == 1


@pytest.mark.parametrize(
    ("overrides", "expected"),
    [
        ({"created": "private alarm note"}, None),
        ({"created": "not-a-timestamp"}, None),
        ({"created": "2026-11-30T10:00:00 PRIVATE alarm-code-1234"}, None),
        ({"created": "2026-13-45T99:99:99Z"}, None),
        ({"created": "2026-11-30T10:00:00+00:60"}, None),
        ({"created": "２０２６-11-30T10:00:00Z"}, None),
        ({"severity": []}, "UNKNOWN"),
        ({"severity": 7}, "UNKNOWN"),
    ],
)
def test_free_form_fields_are_never_projected(overrides: object, expected: object) -> None:
    result = _collect(FakeSession({"issues": [_issue(**overrides)]}))

    assert result["success"] is True
    issue = result["evidence"]["issues"][0]
    if "created" in overrides:
        assert issue["created"] is expected
    else:
        assert issue["severity"] == expected


@pytest.mark.parametrize(
    "overrides",
    [
        {"domain": "not/a/domain"},
        {"issue_id": "issue\u202eoverride"},
        {"issue_id": "bad id"},
    ],
)
def test_invalid_identities_are_rejected(overrides: object) -> None:
    result = _collect(FakeSession({"issues": [_issue(**overrides)]}))

    assert result == {"success": False, "error_code": "REPAIRS_MALFORMED"}


def test_malformed_payload_closes_the_session_exactly_once() -> None:
    session = FakeSession({"issues": "not-a-list"})

    result = _collect(session)

    assert result["error_code"] == "REPAIRS_MALFORMED"
    assert session.close_calls == 1


def test_unknown_command_is_an_availability_failure() -> None:
    session = FakeSession({}, error=WebSocketRemoteError("unknown_command", "unsupported"))

    result = _collect(session)

    assert result == {"success": False, "error_code": "REPAIRS_UNAVAILABLE"}
    assert session.close_calls == 1


@pytest.mark.parametrize(
    "url",
    ["ftp://localhost:8123", "http://[::1", "not-a-url", "http://"],
)
def test_invalid_url_configuration_fails_before_connecting(url: str) -> None:
    with patch.object(repairs.HaWebSocketSession, "connect") as connect:
        result = repairs.collect_repairs_evidence(url, "token")

    assert result == {"success": False, "error_code": "CONFIG_ERROR"}
    connect.assert_not_called()


@pytest.mark.parametrize(
    "url",
    [
        "HTTP://localhost:8123",
        "http://localhost:abc",
        " HtTp://localhost:8123",
        "http://localhost:81\t23",
        "https://localhost ",
    ],
)
def test_unusable_url_fails_before_connecting(url: str) -> None:
    with patch.object(repairs.HaWebSocketSession, "connect") as connect:
        result = repairs.collect_repairs_evidence(url, "token")

    assert result == {"success": False, "error_code": "CONFIG_ERROR"}
    connect.assert_not_called()


def test_remote_unauthorized_is_an_authorization_failure() -> None:
    error = WebSocketRemoteError("unauthorized", "denied")
    session = FakeSession({}, error=error)

    result = _collect(session)

    assert result == {"success": False, "error_code": "REPAIRS_UNAUTHORIZED"}
    assert session.close_calls == 1


def test_missing_configuration_fails_before_opening_a_session() -> None:
    with patch.object(repairs.HaWebSocketSession, "connect") as connect:
        result = repairs.collect_repairs_evidence("", "token")

    assert result == {"success": False, "error_code": "CONFIG_ERROR"}
    connect.assert_not_called()


class TestRecordedUpstreamCassette:
    """Replay of a real recorded upstream response (disposable HA 2026.11.3)."""

    def _cassette(self) -> dict:
        path = (
            pathlib.Path(__file__).parent.parent
            / "fixtures"
            / "upstream"
            / "repairs_list_issues_2026.11.3.json"
        )
        return json.loads(path.read_text(encoding="utf-8"))

    def test_recorded_response_projects_value_free(self) -> None:
        cassette = self._cassette()
        issues = cassette["payload"]["issues"]
        assert issues, "the recorded cassette must contain at least one issue"

        session = FakeSession({"issues": [dict(issue) for issue in issues]})
        result = _collect(session)

        assert result["success"] is True
        evidence = result["evidence"]
        assert evidence["status"] == "REPAIRS_COLLECTED"
        assert len(evidence["issues"]) == len(issues)
        projection = json.dumps(result)
        # No free-form upstream fields may leak through the projection.
        assert "translation_placeholders" not in projection
        assert "issue_data" not in projection
        assert "learn_more_url" not in projection
        assert session.close_calls == 1

    def test_recorded_cassette_declares_its_provenance(self) -> None:
        cassette = self._cassette()
        provenance = cassette["recording_provenance"]
        assert provenance["command"] == "repairs/list_issues"
        assert provenance["ha_version"] == "2026.11.3"
        assert "disposable lab" in provenance["credential_class"]
        assert "issue_id" in cassette["payload"]["issues"][0]
