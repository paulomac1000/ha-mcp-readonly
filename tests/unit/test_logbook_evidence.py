"""Tests for bounded Logbook evidence collection (issue #53)."""

from __future__ import annotations

import json
from unittest.mock import patch

import pytest

from tools import logbook_evidence as logbook
from tools.ws_transport import (
    WebSocketAuthError,
    WebSocketOversizedError,
    WebSocketRemoteError,
    WebSocketTransportError,
)

CONTEXT = "01J8ZQ6N8K7Y3M2V4R5T6W7X8Y"  # 26-char Crockford base32 ULID
WINDOW = ("2026-12-01T00:00:00+00:00", "2026-12-01T01:00:00+00:00")


class FakeSession:
    """Official session shape with a request log and close counter."""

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


def _entry(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "domain": "switch",
        "name": "Desk lamp",
        "when": "2026-12-01T00:30:00.000000+00:00",
        "message": "turned on",
        "icon": "mdi:lamp",
    }
    row.update(overrides)
    return row


def _run(fn, session: FakeSession, *args, **kwargs):
    with patch.object(logbook.HaWebSocketSession, "connect", return_value=session):
        return fn("http://127.0.0.1:18123", "token", *args, **kwargs)


def test_entity_scoped_query_sends_exact_window_and_entities() -> None:
    session = FakeSession([_entry()])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    assert result["success"] is True
    evidence = result["evidence"]
    assert evidence["mode"] == "ENTITY_SCOPED"
    assert evidence["entries"][0]["domain"] == "switch"
    command, payload = session.calls[0]
    assert command == "logbook/get_events"
    assert payload == {
        "start_time": WINDOW[0],
        "end_time": WINDOW[1],
        "entity_ids": ["switch.desk"],
    }
    assert session.close_calls == 1


def test_context_scoped_query_proves_membership_without_echoing_the_id() -> None:
    session = FakeSession([_entry()])

    result = _run(
        logbook.collect_logbook_context_events,
        session,
        *WINDOW,
        CONTEXT,
        ["switch.desk"],
        allow_domain_scope=True,
    )

    evidence = result["evidence"]
    assert evidence["mode"] == "CONTEXT_SCOPED"
    assert evidence["context_membership"] == "QUALIFIED_BY_REQUEST_SCOPE"
    assert evidence["requested_context_id"] == CONTEXT
    assert "context_id" not in evidence["entries"][0]
    assert session.calls[0][1] == {
        "start_time": WINDOW[0],
        "end_time": WINDOW[1],
        "context_id": CONTEXT,
    }


@pytest.mark.parametrize(
    "bad_context",
    [
        "",
        "   ",
        "not-a-ulid",
        "01J8ZQ6N8K7Y3M2V4R5T6W7X8",
        CONTEXT.lower() + "!",
        "0" * 25,
        "8" + CONTEXT[1:],  # first Crockford digit must be 0-7
        "０1J8ZQ6N8K7Y3M2V4R5T6W7X8Y",  # non-ASCII digit
    ],
)
def test_malformed_context_is_rejected_before_io(bad_context: str) -> None:
    session = FakeSession([_entry()])

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, bad_context, ["switch.desk"]
    )

    assert result == {"success": False, "error_code": "INVALID_CONTEXT_ID"}
    assert session.calls == []
    assert session.close_calls == 0


def test_lowercase_context_is_normalized_to_the_canonical_ulid() -> None:
    session = FakeSession([_entry()])

    result = _run(
        logbook.collect_logbook_context_events,
        session,
        *WINDOW,
        CONTEXT.lower(),
        ["switch.desk"],
    )

    assert result["evidence"]["requested_context_id"] == CONTEXT


def test_same_domain_but_unauthorized_entity_is_excluded() -> None:
    session = FakeSession(
        [
            _entry(entity_id="switch.desk"),
            _entry(entity_id="switch.garage"),
            {"domain": "switch", "name": "No subject", "when": None, "message": "x"},
        ]
    )

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, ["switch.desk"]
    )

    evidence = result["evidence"]
    # A row with no subject id is dropped unless the caller explicitly opts
    # into domain-granularity authorization.
    assert [entry.get("entity_id") for entry in evidence["entries"]] == ["switch.desk"]
    assert evidence["excluded_entries"] == 2
    assert evidence["authorization_scope"] == "EXACT_ENTITY_ONLY"

    opted_in = _run(
        logbook.collect_logbook_context_events,
        session,
        *WINDOW,
        CONTEXT,
        ["switch.desk"],
        allow_domain_scope=True,
    )
    assert len(opted_in["evidence"]["entries"]) == 2
    assert opted_in["evidence"]["authorization_scope"] == "ENTITY_AND_APPROVED_DOMAIN"


@pytest.mark.parametrize(
    "bad_window",
    [
        ("2026-12-01T01:00:00+00:00", "2026-12-01T00:00:00+00:00"),
        ("2026-12-01T00:00:00", "2026-12-01T01:00:00+00:00"),
        ("not-a-time", "2026-12-01T01:00:00+00:00"),
    ],
)
def test_invalid_windows_are_rejected_before_io(bad_window: tuple[str, str]) -> None:
    session = FakeSession([])

    result = _run(logbook.collect_logbook_entity_events, session, *bad_window, ["switch.desk"])

    assert result == {"success": False, "error_code": "INVALID_WINDOW"}
    assert session.calls == []


@pytest.mark.parametrize(
    "url", ["ftp://localhost:8123", "http://localhost:abc", "http://[::1", "HTTP://localhost:8123"]
)
def test_invalid_url_is_rejected_before_connecting(url: str) -> None:
    with patch.object(logbook.HaWebSocketSession, "connect") as connect:
        result = logbook.collect_logbook_entity_events(url, "token", *WINDOW, ["switch.desk"])

    assert result == {"success": False, "error_code": "CONFIG_ERROR"}
    connect.assert_not_called()


def test_context_allowlist_is_validated_like_the_entity_mode() -> None:
    session = FakeSession([])
    too_many = [f"light.room_{index}" for index in range(logbook.MAX_LOGBOOK_ENTITIES + 1)]

    assert _run(logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, too_many) == {
        "success": False,
        "error_code": "INVALID_ARGUMENTS",
    }
    assert _run(logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, []) == {
        "success": False,
        "error_code": "INVALID_ARGUMENTS",
    }
    assert _run(logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, None) == {
        "success": False,
        "error_code": "INVALID_ARGUMENTS",
    }
    assert session.calls == []


def test_context_entries_outside_the_allowed_entities_are_excluded() -> None:
    session = FakeSession(
        [
            _entry(domain="switch", entity_id="switch.desk"),
            _entry(domain="light", entity_id="light.hall"),
        ]
    )

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, ["switch.desk"]
    )

    evidence = result["evidence"]
    assert [entry["entity_id"] for entry in evidence["entries"]] == ["switch.desk"]
    assert evidence["excluded_entries"] == 1


def test_entity_ids_must_be_exact_and_bounded() -> None:
    session = FakeSession([])
    too_many = [f"light.room_{index}" for index in range(logbook.MAX_LOGBOOK_ENTITIES + 1)]

    assert _run(logbook.collect_logbook_entity_events, session, *WINDOW, too_many) == {
        "success": False,
        "error_code": "LOGBOOK_TOO_MANY_ENTITIES",
    }
    assert _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["not an id"]) == {
        "success": False,
        "error_code": "INVALID_ARGUMENTS",
    }


def test_oversized_response_is_rejected() -> None:
    session = FakeSession([_entry() for _ in range(logbook.MAX_LOGBOOK_EVENTS + 1)])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    assert result == {"success": False, "error_code": "LOGBOOK_OVERSIZED"}
    assert session.close_calls == 1


@pytest.mark.parametrize("epoch", [1764547200, 1764547200.5])
def test_numeric_event_times_are_preserved(epoch: float) -> None:
    session = FakeSession([_entry(when=epoch)])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    when = result["evidence"]["entries"][0]["when"]
    assert isinstance(when, str)
    assert when.endswith("+00:00")


def test_free_form_event_times_are_dropped() -> None:
    session = FakeSession([_entry(when="yesterday-ish")])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    assert result["evidence"]["entries"][0]["when"] is None


def test_messages_are_bounded_and_sanitized() -> None:
    long_secret = "password=" + "s" * 400
    session = FakeSession([_entry(message=long_secret, extra={"secret": "do-not-return"})])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    entry = result["evidence"]["entries"][0]
    assert len(entry["message"]) <= logbook.MAX_MESSAGE_CHARS
    assert "s" * 100 not in entry["message"]
    assert "do-not-return" not in json.dumps(result)
    assert "icon" not in entry


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (WebSocketAuthError("denied"), "LOGBOOK_UNAUTHORIZED"),
        (WebSocketRemoteError("unauthorized", "no"), "LOGBOOK_UNAUTHORIZED"),
        (WebSocketOversizedError("big"), "LOGBOOK_OVERSIZED"),
        (WebSocketTransportError("down"), "LOGBOOK_UNAVAILABLE"),
    ],
)
def test_transport_failures_are_typed_and_close_once(error: Exception, code: str) -> None:
    session = FakeSession([], error=error)

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    assert result == {"success": False, "error_code": code}
    assert session.close_calls == 1


def test_invalid_configuration_fails_before_connecting() -> None:
    with patch.object(logbook.HaWebSocketSession, "connect") as connect:
        result = logbook.collect_logbook_entity_events("", "token", *WINDOW, ["switch.desk"])

    assert result == {"success": False, "error_code": "CONFIG_ERROR"}
    connect.assert_not_called()


class TestRecordedLogbookCassette:
    """Replay of a real recorded context-scoped response (HA 2026.11.3)."""

    def _cassette(self) -> dict:
        import pathlib

        path = (
            pathlib.Path(__file__).parent.parent
            / "fixtures"
            / "upstream"
            / "logbook_context_2026.11.3.json"
        )
        return json.loads(path.read_text(encoding="utf-8"))

    def test_recorded_context_membership_projects_the_producer_entry(self) -> None:
        cassette = self._cassette()
        entries = [
            {
                "domain": entry["domain"],
                "name": "Recorded Probe",
                "when": "2026-12-01T00:30:00.000000+00:00",
                "message": entry["message"],
            }
            for entry in cassette["payload"]["entries"]
        ]
        session = FakeSession(entries)

        result = _run(
            logbook.collect_logbook_context_events,
            session,
            *WINDOW,
            CONTEXT,
            ["automation.qual47_probe"],
            allow_domain_scope=True,
        )

        evidence = result["evidence"]
        assert evidence["context_membership"] == "QUALIFIED_BY_REQUEST_SCOPE"
        assert evidence["entries"][0]["domain"] == "automation"
        assert "triggered by event" in evidence["entries"][0]["message"]
        assert cassette["recording_provenance"]["ha_version"] == "2026.11.3"
        assert session.close_calls == 1
