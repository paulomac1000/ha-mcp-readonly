"""Tests for bounded Logbook evidence collection (issue #53)."""

from __future__ import annotations

import json
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import patch

import pytest

from tools import logbook_evidence as logbook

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


def _epoch(hour: int = 0, minute: int = 30) -> float:
    return datetime(2026, 12, 1, hour, minute, tzinfo=UTC).timestamp()


def _entry(**overrides: object) -> dict[str, object]:
    row: dict[str, object] = {
        "domain": "switch",
        "entity_id": "switch.desk",
        "item_id": "desk_probe",
        "run_id": "run0001",
        "context_id": CONTEXT,
        "source": "event 'probe'",
        "name": "Desk lamp",
        "when": _epoch(),
        "message": "turned on",
        "context_user_id": "must-not-leak",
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


def test_context_scoped_query_confirms_membership_via_the_echo() -> None:
    session = FakeSession([_entry()])

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, ["switch.desk"]
    )

    evidence = result["evidence"]
    assert evidence["mode"] == "CONTEXT_SCOPED"
    # Upstream echoes context_id for automation entries, so membership is
    # confirmed directly rather than only inferred from the request scope.
    assert evidence["context_membership"] == "CONFIRMED_BY_UPSTREAM_CONTEXT_ID"


def test_context_row_without_echo_is_qualified_by_request_scope_only() -> None:
    no_echo = _entry()
    no_echo.pop("context_id")
    session = FakeSession([no_echo])

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, ["switch.desk"]
    )

    evidence = result["evidence"]
    assert evidence["entries"][0]["context_echo"] == "ABSENT"
    assert evidence["entries"][0]["context_id"] is None
    assert evidence["context_membership"] == "QUALIFIED_BY_REQUEST_SCOPE"
    assert evidence["requested_context_id"] == CONTEXT
    assert session.calls[0][1] == {
        "start_time": WINDOW[0],
        "end_time": WINDOW[1],
        "context_id": CONTEXT,
    }


def test_echoed_structural_identities_are_preserved_without_user_ids() -> None:
    session = FakeSession([_entry()])

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, ["switch.desk"]
    )

    entry = result["evidence"]["entries"][0]
    assert entry["context_id"] == CONTEXT
    assert entry["item_id"] == "desk_probe"
    assert entry["run_id"] == "run0001"
    assert "context_user_id" not in entry
    assert "must-not-leak" not in json.dumps(result)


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
            {
                "domain": "switch",
                "name": "No subject",
                "when": _epoch(),
                "message": "x",
            },
        ]
    )

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, ["switch.desk"]
    )

    evidence = result["evidence"]
    # Only the exact authorized entity survives; a subject-less row is dropped
    # because the read capability is entity-scoped, not domain-scoped.
    assert [entry["entity_id"] for entry in evidence["entries"]] == ["switch.desk"]
    assert evidence["authorization_scope"] == "EXACT_ENTITY_ONLY"


def test_conflicting_upstream_context_is_excluded() -> None:
    session = FakeSession(
        [
            _entry(entity_id="switch.desk"),
            _entry(entity_id="switch.desk", context_id="01J8ZQ6N8K7Y3M2V4R5T6W7X8Z"),
        ]
    )

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, ["switch.desk"]
    )

    evidence = result["evidence"]
    assert len(evidence["entries"]) == 1
    assert evidence["excluded_context_conflicts"] == 1


def test_entries_outside_the_requested_window_are_excluded() -> None:
    session = FakeSession([_entry(entity_id="switch.desk", when=_epoch(hour=5))])

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, ["switch.desk"]
    )

    assert result["evidence"]["entries"] == []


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


@pytest.mark.parametrize("epoch", [_epoch(), _epoch() + 0.5])
def test_numeric_event_times_are_preserved(epoch: float) -> None:
    session = FakeSession([_entry(when=epoch)])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    when = result["evidence"]["entries"][0]["when"]
    assert isinstance(when, str)
    assert when.endswith("+00:00")


def test_free_form_event_times_are_excluded() -> None:
    session = FakeSession([_entry(when="yesterday-ish")])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    # An unparseable timestamp cannot prove window membership, so the row is
    # excluded rather than returned with a null time.
    assert result["evidence"]["entries"] == []
    assert result["evidence"]["excluded_entries"] == 1


def test_message_field_is_omitted_entirely() -> None:
    session = FakeSession([_entry(message="x" * 5000)])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    entry = result["evidence"]["entries"][0]
    assert "message" not in entry


@pytest.mark.parametrize(
    ("error", "code"),
    [
        (logbook.WebSocketAuthError("denied"), "LOGBOOK_UNAUTHORIZED"),
        (logbook.WebSocketDeadlineError("slow"), "LOGBOOK_DEADLINE_EXCEEDED"),
        (logbook.WebSocketOversizedError("big"), "LOGBOOK_OVERSIZED"),
        (logbook.WebSocketRemoteError("boom", 32000), "LOGBOOK_UNAVAILABLE"),
        (logbook.WebSocketProtocolError("bad"), "LOGBOOK_MALFORMED"),
        (logbook.WebSocketTransportError("drop"), "LOGBOOK_UNAVAILABLE"),
        (logbook._LogbookFailure("LOGBOOK_MALFORMED", "bad entry"), "LOGBOOK_MALFORMED"),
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
    """Replay of a real recorded entity-scoped response (HA 2026.11.3)."""

    def _cassette(self) -> dict:
        import pathlib

        path = (
            pathlib.Path(__file__).parent.parent
            / "fixtures"
            / "upstream"
            / "logbook_context_2026.11.3.json"
        )
        return json.loads(path.read_text(encoding="utf-8"))

    def test_recorded_entity_scoped_payload_replays_through_the_collector(self) -> None:
        cassette = self._cassette()
        session = FakeSession(cassette["payload"])

        result = _run(
            logbook.collect_logbook_entity_events,
            session,
            "2026-12-01T00:00:00+00:00",
            "2026-12-01T01:00:00+00:00",
            ["automation.qual47_probe"],
        )

        evidence = result["evidence"]
        entry = evidence["entries"][0]
        assert entry["domain"] == "automation"
        assert entry["item_id"] == "qual47_probe"
        assert entry["run_id"].startswith("run")
        assert "message" not in entry
        assert entry["entity_id"] == "automation.qual47_probe"
        assert entry["context_echo"] in {"CONFIRMED", "ABSENT"}
        assert cassette["recording_provenance"]["ha_version"] == "2026.11.3"
        assert cassette["recording_provenance"]["timestamp_type"] in {"int", "float"}
        assert cassette["recording_provenance"]["payload_shape"].startswith("upstream result list")
        assert session.close_calls == 1

    def test_recorded_row_echo_confirms_context_membership(self) -> None:
        cassette = self._cassette()
        row = dict(cassette["payload"][0])
        session = FakeSession([row])

        result = _run(
            logbook.collect_logbook_context_events,
            session,
            "2026-12-01T00:00:00+00:00",
            "2026-12-01T01:00:00+00:00",
            row["context_id"],
            ["automation.qual47_probe"],
        )

        assert result["evidence"]["context_membership"] == "CONFIRMED_BY_UPSTREAM_CONTEXT_ID"


def test_malformed_row_is_rejected_without_aborting_siblings() -> None:
    session = FakeSession(
        [
            _entry(entity_id="switch.desk"),
            _entry(entity_id="bad entity id"),
            _entry(entity_id="switch.desk", context_id="not-a-ulid"),
        ]
    )

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    evidence = result["evidence"]
    assert len(evidence["entries"]) == 1
    assert evidence["rejected_rows"] == 2


def test_padded_context_echo_does_not_confirm_membership() -> None:
    session = FakeSession([_entry(context_id=" " + CONTEXT + " ")])

    result = _run(
        logbook.collect_logbook_context_events, session, *WINDOW, CONTEXT, ["switch.desk"]
    )

    assert result["evidence"]["entries"] == []
    assert result["evidence"]["rejected_rows"] == 1


def test_row_exactly_on_the_bound_is_retained_and_just_outside_is_dropped() -> None:
    on_bound = _entry(when=datetime(2026, 12, 1, 1, 0, tzinfo=UTC).timestamp())
    just_outside = _entry(when=datetime(2026, 12, 1, 1, 0, 0, 900, tzinfo=UTC).timestamp())
    session = FakeSession([on_bound])
    kept = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])
    assert len(kept["evidence"]["entries"]) == 1

    session = FakeSession([just_outside])
    dropped = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])
    assert dropped["evidence"]["entries"] == []


def test_null_entry_does_not_abort_siblings() -> None:
    session = FakeSession([_entry(entity_id="switch.desk"), None, _entry(entity_id="switch.desk")])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    evidence = result["evidence"]
    assert len(evidence["entries"]) == 2
    assert evidence["rejected_rows"] == 1


def test_malformed_domain_is_rejected() -> None:
    session = FakeSession([_entry(domain="not a domain\nfree text")])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    assert result["evidence"]["entries"] == []
    assert result["evidence"]["rejected_rows"] == 1


def test_one_microsecond_outside_the_bound_is_dropped() -> None:
    end = datetime(2026, 12, 1, 1, 0, tzinfo=UTC).timestamp()
    just_outside = _entry(when=end + 1e-06)

    session = FakeSession([just_outside])
    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    assert result["evidence"]["entries"] == []


@pytest.mark.parametrize(
    ("when", "kept"),
    [
        ("2026-12-01T00:30:00.123456+00:00", True),
        ("2026-12-01T01:00:00.0000001Z", False),
        ("2026-12-01T00:30:00", False),
        (10**309, False),
        (-(10**309), False),
        ("9999-12-31T23:59:59.9999997Z", False),
    ],
)
def test_timestamp_parsing_is_bounded_and_precise(when: object, kept: bool) -> None:
    session = FakeSession([_entry(when=when)])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    evidence = result["evidence"]
    if kept:
        assert len(evidence["entries"]) == 1
        assert evidence["entries"][0]["when"].endswith("+00:00")
    else:
        assert evidence["entries"] == []


def test_overflowing_numeric_timestamp_does_not_abort_siblings() -> None:
    session = FakeSession([_entry(when=10**309), _entry(entity_id="switch.desk")])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    evidence = result["evidence"]
    assert len(evidence["entries"]) == 1
    assert evidence["excluded_entries"] == 1


@pytest.mark.parametrize(
    ("bound", "raw", "kept"),
    [
        # The float literal is not exactly the bound, so exact comparison must
        # exclude it; a value strictly inside stays.
        ("2026-12-01T01:00:00.000003Z", 1796086800.000003, False),
        ("2026-12-01T01:00:00.000003Z", 1796086800.000002, True),
        ("9999-12-31T23:59:59.999999Z", 253402300800, False),
        ("2300-01-01T00:00:00.000020Z", 10413792000.000021, False),
    ],
)
def test_numeric_bounds_are_compared_in_exact_microseconds(
    bound: str, raw: float, kept: bool
) -> None:
    session = FakeSession([_entry(when=raw)])

    result = _run(
        logbook.collect_logbook_entity_events,
        session,
        "2026-12-01T00:00:00+00:00",
        bound,
        ["switch.desk"],
    )

    assert bool(result["evidence"]["entries"]) is kept


@pytest.mark.parametrize("offset", ["+00:60", "+24:00", "-00:60"])
def test_out_of_range_offsets_are_rejected(offset: str) -> None:
    session = FakeSession([_entry(when=f"2026-12-01T01:30:00{offset}")])

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    assert result["evidence"]["entries"] == []


def test_free_form_fields_are_omitted_fail_closed() -> None:
    """Arbitrary free-form text never leaves the collector, at any escaping depth."""
    import json

    deep = json.dumps({"data": json.dumps({"data": json.dumps({"token": "secret-deep-789"})})})
    session = FakeSession(
        [
            _entry(message='plain {"token": "secret-a"}'),
            _entry(message=deep),
            _entry(
                message='{"token": "one"} tail {"api_key": "secret-b"}',
                name="secret-in-name",
                source="secret-in-source",
            ),
        ]
    )

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    entries = result["evidence"]["entries"]
    serialized = json.dumps(entries)
    for marker in ("secret-a", "secret-deep-789", "secret-b", "secret-in-name", "secret-in-source"):
        assert marker not in serialized
    for entry in entries:
        assert "message" not in entry
        assert "name" not in entry
        assert "source" not in entry


def test_deeply_nested_frame_is_a_typed_failure_and_closes_once() -> None:
    session = FakeSession([])
    session.request = lambda command, payload=None: (_ for _ in ()).throw(  # type: ignore[method-assign]
        __import__(
            "tools.ws_transport", fromlist=["WebSocketProtocolError"]
        ).WebSocketProtocolError("frame is not valid JSON")
    )

    result = _run(logbook.collect_logbook_entity_events, session, *WINDOW, ["switch.desk"])

    assert result == {"success": False, "error_code": "LOGBOOK_MALFORMED"}
    assert session.close_calls == 1


FIXTURE_RAW = Path("tests/fixtures/upstream/logbook_context_raw_2026.11.3.json")


class _RawCassetteSession:
    """Strictly replay recorded upstream exchanges through the real collector.

    A recorded response is returned only for a request that matches the
    recording exactly: command, mode selector (context id or entity ids),
    start and end time. A mismatched request or an extra command fails the
    replay instead of silently replaying evidence recorded for another query.
    """

    def __init__(self, exchanges, requests, upstream_command):
        self._exchanges = exchanges
        self._requests = list(requests)
        self._recorded_count = len(self._requests)
        self._upstream_command = upstream_command
        self.requests = []
        self.closed = False

    def request(self, command, payload):
        self.requests.append(dict(payload))
        if len(self.requests) > self._recorded_count:
            raise AssertionError(
                f"replay sent {len(self.requests)} commands, cassette recorded "
                f"{self._recorded_count}"
            )
        if command != self._upstream_command:
            raise AssertionError(
                f"replay command {command!r} != recorded {self._upstream_command!r}"
            )
        mode = "CONTEXT_SCOPED" if "context_id" in payload else "ENTITY_SCOPED"
        recorded = next((r for r in self._requests if r["mode"] == mode), None)
        if recorded is None:
            raise AssertionError(f"cassette recorded no {mode} exchange")
        # Consume the matching exchange: a repeated request for the same mode
        # overruns the recording even when other modes remain unused.
        self._requests.remove(recorded)
        for field in ("start_time", "end_time"):
            if payload.get(field) != recorded["request"][field]:
                raise AssertionError(
                    f"replay {field} {payload.get(field)!r} != recorded "
                    f"{recorded['request'][field]!r}"
                )
        selector = "context_id" if mode == "CONTEXT_SCOPED" else "entity_ids"
        if payload.get(selector) != recorded["request"][selector]:
            raise AssertionError(f"replay {selector} does not match the recording")
        return [dict(row) for row in self._exchanges[mode]]

    def close(self):
        self.closed = True


def _raw_cassette():
    import json as _json

    doc = _json.loads(FIXTURE_RAW.read_text(encoding="utf-8"))
    exchanges = {exchange["mode"]: exchange["response"] for exchange in doc["exchanges"]}
    return doc, exchanges


def _strict_session():
    doc, exchanges = _raw_cassette()
    return doc, _RawCassetteSession(exchanges, doc["exchanges"], doc["upstream_command"])


def test_raw_context_cassette_replays_the_upstream_event_shape(monkeypatch) -> None:
    """The recorded context query keeps upstream fields and no message text."""
    doc, exchanges = _raw_cassette()
    request = doc["exchanges"][0]["request"]
    session = _RawCassetteSession(exchanges, doc["exchanges"], doc["upstream_command"])
    monkeypatch.setattr(logbook, "_open_session", lambda *_a, **_k: session)

    result = logbook.collect_logbook_context_events(
        "http://localhost:8123",
        "token",
        request["start_time"],
        request["end_time"],
        request["context_id"],
        ["automation.probe_owner"],
    )

    assert result["success"] is True
    evidence = result["evidence"]
    assert evidence["context_membership"] == "CONFIRMED_BY_UPSTREAM_CONTEXT_ID"
    entry = evidence["entries"][0]
    assert entry["record_kind"] == "EVENT"
    assert entry["context_echo"] == "CONFIRMED"
    assert "message" not in entry and "name" not in entry
    assert "when" in entry and entry["when"].endswith("+00:00")


def test_strict_replay_rejects_a_different_context(monkeypatch) -> None:
    """A well-formed context id absent from the recording fails the replay.

    Format validation cannot catch it, so the replay session itself must: the
    request reaches the session, the mismatch is detected, and no recorded
    evidence is returned.
    """
    doc, exchanges = _raw_cassette()
    session = _RawCassetteSession(exchanges, doc["exchanges"], doc["upstream_command"])
    monkeypatch.setattr(logbook, "_open_session", lambda *_a, **_k: session)
    request = doc["exchanges"][0]["request"]

    with pytest.raises(AssertionError, match="context_id"):
        logbook.collect_logbook_context_events(
            "http://localhost:8123",
            "token",
            request["start_time"],
            request["end_time"],
            "01BX5ZZKBKACTAV9WEVGEMMVS0",
            ["automation.probe_owner"],
        )

    assert len(session.requests) == 1


def test_strict_replay_rejects_a_different_window(monkeypatch) -> None:
    """A request outside the recorded UTC bounds is not a replay."""
    doc, exchanges = _raw_cassette()
    session = _RawCassetteSession(exchanges, doc["exchanges"], doc["upstream_command"])
    monkeypatch.setattr(logbook, "_open_session", lambda *_a, **_k: session)
    request = doc["exchanges"][0]["request"]

    with pytest.raises(AssertionError, match="start_time"):
        logbook.collect_logbook_context_events(
            "http://localhost:8123",
            "token",
            "2026-12-03T23:00:00+00:00",
            request["end_time"],
            request["context_id"],
            ["automation.probe_owner"],
        )


def test_strict_replay_rejects_a_command_overrun(monkeypatch) -> None:
    """Replaying more commands than the cassette recorded fails the replay."""
    doc, exchanges = _raw_cassette()
    session = _RawCassetteSession(exchanges, doc["exchanges"], doc["upstream_command"])
    request = doc["exchanges"][0]["request"]
    context_payload = dict(request, context_id=request["context_id"])

    session.request(doc["upstream_command"], context_payload)
    entity_request = doc["exchanges"][1]["request"]
    entity_payload = dict(entity_request)
    session.request(doc["upstream_command"], entity_payload)

    # The cassette recorded two exchanges; a third command overruns it.
    with pytest.raises(AssertionError, match="commands"):
        session.request(doc["upstream_command"], context_payload)


def test_raw_entity_cassette_replays_numeric_epoch_state_rows(monkeypatch) -> None:
    """State rows keep numeric-epoch upstream timestamps and no echo."""
    doc, exchanges = _raw_cassette()
    request = doc["exchanges"][1]["request"]
    session = _RawCassetteSession(exchanges, doc["exchanges"], doc["upstream_command"])
    monkeypatch.setattr(logbook, "_open_session", lambda *_a, **_k: session)
    monkeypatch.setattr(logbook, "_open_session", lambda *_a, **_k: session)

    result = logbook.collect_logbook_entity_events(
        "http://localhost:8123",
        "token",
        request["start_time"],
        request["end_time"],
        ["input_boolean.probe_helper"],
    )

    assert result["success"] is True
    entries = result["evidence"]["entries"]
    assert len(entries) == 2
    assert {entry["state"] for entry in entries} == {"on", "off"}
    for entry in entries:
        assert entry["record_kind"] == "STATE_OBSERVATION"
        assert entry["context_id"] is None
        assert entry["context_echo"] == "ABSENT"
        assert entry["when"].endswith("+00:00")
        assert "message" not in entry and "name" not in entry
