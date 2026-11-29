"""
Tests for tools/log_evidence.py primitives.
"""

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import tools.log_evidence as log_evidence_module

NEW_YORK = ZoneInfo("America/New_York")
MARKER = "2026-11-02 10:00:00 INFO (MainThread) [homeassistant.core] Starting Home Assistant\n"


def _session(lines, clock=None, window=None) -> log_evidence_module.EvidenceSession:
    """Build one evidence session over the given excerpt."""
    return log_evidence_module.EvidenceSession(
        lines=lines,
        log_source="home-assistant.log",
        source_meta={"source": "log_file", "truncated": False, "max_lines": 100},
        clock=clock or log_evidence_module.TrustedClock.capture("UTC", UTC),
        rotated=False,
        window=window,
    )


def _feed(session) -> None:
    """Account for every line the way the log tools do."""
    for index, line in enumerate(session.lines):
        event = session.parse(line)
        inside = session.in_window(event.source_time)
        session.observe(event, inside)
        if inside:
            session.consider(event, index)


class TestEvidenceSessionParsing:
    """EvidenceSession.parse accounts for every parsing-quality class."""

    def _session(self) -> log_evidence_module.EvidenceSession:
        clock = log_evidence_module.TrustedClock.capture(None, None)
        return log_evidence_module.EvidenceSession(
            lines=[],
            log_source="home-assistant.log",
            source_meta={"source": "log_file", "truncated": False, "max_lines": 10},
            clock=clock,
            rotated=False,
            window=None,
        )

    def test_parse_counters_increment_per_quality_class(self):
        session = self._session()
        session.parse("2099-01-01 12:00:00 ERROR [c] dated line\n")
        session.parse("WARNING [c] undated severity-only line\n")
        session.parse("pure garbage continuation line\n")

        assert session.dated == 1
        assert session.undated == 1
        assert session.unparsed == 1

    def test_untrusted_clock_uses_host_local_wall_clock(self):
        clock = log_evidence_module.TrustedClock.capture(None, None)
        naive_now = clock.source_local_now_naive()
        local_now = datetime.now().replace(microsecond=0)

        assert naive_now.tzinfo is None
        assert abs((naive_now - local_now).total_seconds()) <= 5

    def test_open_ended_window_requires_source_to_reach_requested_start(self):
        clock = log_evidence_module.TrustedClock.capture("UTC", UTC)
        session = log_evidence_module.EvidenceSession(
            lines=[
                "2026-01-01 12:00:00 INFO [homeassistant.core] Starting Home Assistant\n",
                "2026-01-01 12:01:00 INFO [homeassistant.components.climate] ready\n",
            ],
            log_source="home-assistant.log",
            source_meta={"source": "log_file", "truncated": False, "max_lines": 10},
            clock=clock,
            rotated=False,
            window=("2026-01-01 10:00:00", None),
        )
        for line in session.lines:
            event = session.parse(line)
            session.observe(event, session.in_window(event.source_time))

        assert session.coverage()["coverage_status"] == "WINDOW_UNVERIFIED"

    def test_rolling_hour_window_uses_elapsed_utc_across_dst(self):
        zone = ZoneInfo("America/New_York")
        clock = log_evidence_module.TrustedClock(
            zone=zone,
            source_timezone="America/New_York",
            now_utc=datetime(2026, 3, 8, 7, 30, tzinfo=UTC),
        )

        receipt = log_evidence_module.hours_requested_utc_window(1, 1, clock)

        assert receipt["since_utc"] == "2026-03-08T06:30:00+00:00"
        assert receipt["until_utc"] == "2026-03-08T07:30:00+00:00"
        assert clock.rolling_cutoff_naive(1).strftime("%Y-%m-%d %H:%M:%S") == "2026-03-08 01:30:00"


class TestBootGenerationIdentity:
    """A generation names the boot; the excerpt digest names the content revision."""

    def test_generation_is_stable_while_the_same_boot_keeps_logging(self):
        boot = [MARKER, "2026-11-02 10:00:01 INFO [integration.a] ready\n"]
        later = [*boot, "2026-11-02 10:00:02 WARNING [integration.a] still starting\n"]

        first = log_evidence_module.scan_generation(boot)
        second = log_evidence_module.scan_generation(later)

        assert first["status"] == second["status"] == "DERIVED"
        assert first["generation"] == second["generation"]
        # What changes when another record is appended is the content revision.
        assert _session(boot).excerpt_sha256 != _session(later).excerpt_sha256

    def test_generation_differs_between_boots(self):
        later_boot = [MARKER.replace("10:00:00", "11:00:00")]
        assert (
            log_evidence_module.scan_generation([MARKER])["generation"]
            != log_evidence_module.scan_generation(later_boot)["generation"]
        )

    def test_generation_ignores_records_before_the_marker(self):
        with_tail = [
            "2026-11-02 09:59:00 WARNING [integration.a] previous boot tail\n",
            MARKER,
        ]
        assert (
            log_evidence_module.scan_generation([MARKER])["generation"]
            == log_evidence_module.scan_generation(with_tail)["generation"]
        )


class TestDaylightSavingLocalTimes:
    """A local time that occurs twice or never has no exact UTC instant."""

    def _clock(self) -> log_evidence_module.TrustedClock:
        return log_evidence_module.TrustedClock(
            zone=NEW_YORK,
            source_timezone="America/New_York",
            now_utc=datetime(2026, 11, 2, 12, 0, tzinfo=UTC),
        )

    @pytest.mark.parametrize(
        "source_time",
        ["2026-03-08 02:30:00", "2026-11-01 01:30:00"],
    )
    def test_nonexistent_or_ambiguous_local_time_has_no_exact_utc(self, source_time):
        clock = self._clock()
        assert clock.to_utc(source_time) is None
        assert clock.local_offset_label(source_time) is None

    def test_normal_local_time_keeps_its_exact_utc(self):
        clock = self._clock()
        assert clock.to_utc("2026-11-02 01:30:00") == datetime(2026, 11, 2, 6, 30, tzinfo=UTC)
        assert clock.local_offset_label("2026-11-02 01:30:00") == "-05:00"

    def test_fixed_offset_zone_has_no_ambiguous_times(self):
        clock = log_evidence_module.TrustedClock(
            zone=timezone(timedelta(hours=-5)),
            source_timezone="-05:00",
            now_utc=datetime(2026, 3, 8, 12, 0, tzinfo=UTC),
        )
        assert clock.to_utc("2026-03-08 02:30:00") == datetime(2026, 3, 8, 7, 30, tzinfo=UTC)

    def test_requested_bound_without_exact_utc_is_not_a_verified_window(self):
        receipt = log_evidence_module.bounds_requested_utc_window(
            "2026-11-01 01:30:00", None, self._clock()
        )
        assert receipt == {
            "status": "UNVERIFIED",
            "since_utc": None,
            "until_utc": None,
            "reason": log_evidence_module._AMBIGUOUS_LOCAL_TIME_REASON,
        }


class TestCoveredWindowVersusSightings:
    """Source coverage and the span of severity sightings are different facts."""

    def test_covered_window_spans_every_dated_line_not_only_severity_sightings(self):
        session = _session(
            [
                MARKER,
                "2026-11-02 10:00:05 INFO [integration.a] ready\n",
                "2026-11-02 10:00:09 ERROR [integration.a] one failure\n",
                "2026-11-02 10:00:30 INFO [integration.b] ready\n",
            ]
        )
        _feed(session)
        assert session.covered_utc_window() == {
            "status": "VERIFIED",
            "first_line_utc": "2026-11-02T10:00:00+00:00",
            "last_line_utc": "2026-11-02T10:00:30+00:00",
        }
        assert session.sighting_utc_span() == {
            "status": "VERIFIED",
            "first_seen_utc": "2026-11-02T10:00:09+00:00",
            "last_seen_utc": "2026-11-02T10:00:09+00:00",
        }

    def test_clean_log_still_reports_source_coverage(self):
        session = _session([MARKER, "2026-11-02 10:00:05 INFO [integration.a] ready\n"])
        _feed(session)
        assert session.covered_utc_window()["status"] == "VERIFIED"
        assert session.sighting_utc_span() == {
            "status": "UNVERIFIED",
            "first_seen_utc": None,
            "last_seen_utc": None,
            "reason": log_evidence_module._NO_SIGHTINGS_REASON,
        }

    def test_evidence_block_reports_both_windows(self):
        session = _session([MARKER, "2026-11-02 10:00:09 ERROR [integration.a] failure\n"])
        _feed(session)
        block = session.build({"status": "NOT_REQUESTED"}, {}, 10)
        assert block["covered_utc_window"]["last_line_utc"] == "2026-11-02T10:00:09+00:00"
        assert block["sighting_utc_span"]["first_seen_utc"] == "2026-11-02T10:00:09+00:00"

    def test_ambiguous_sighting_does_not_claim_an_exact_span(self):
        clock = log_evidence_module.TrustedClock(
            zone=NEW_YORK,
            source_timezone="America/New_York",
            now_utc=datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
        )
        session = _session(
            [
                "2026-10-31 23:00:00 INFO (MainThread) [homeassistant.core] "
                "Starting Home Assistant\n",
                "2026-11-01 01:30:00 ERROR [integration.a] failure in the repeated hour\n",
            ],
            clock,
        )
        _feed(session)
        assert session.sighting_utc_span() == {
            "status": "UNVERIFIED",
            "first_seen_utc": None,
            "last_seen_utc": None,
            "reason": log_evidence_module._AMBIGUOUS_LOCAL_TIME_REASON,
        }


class TestRecordHeader:
    """A record is read from its header, never from tokens inside its payload."""

    def test_payload_tokens_do_not_form_a_record(self):
        event = log_evidence_module.parse_event(
            "ValueError: previous ERROR at 2026-11-02 10:00:00\n"
        )

        assert event.source_time is None
        assert event.level is None
        assert event.unparsed is True

    def test_header_is_read_at_the_start_of_the_record(self):
        event = log_evidence_module.parse_event(
            "2026-11-02 10:00:00 ERROR (MainThread) [integration.a] failed with INFO and DEBUG\n"
        )

        assert (event.source_time, event.level, event.component) == (
            "2026-11-02 10:00:00",
            "ERROR",
            "integration.a",
        )
        assert event.message == "failed with INFO and DEBUG"

    def test_supported_header_shapes(self):
        parse = log_evidence_module.parse_event
        fractional = parse("2026-11-02 10:00:00.123 WARNING (SyncWorker_1) [py.warnings] text\n")
        zoned = parse("2026-11-02 10:00:00,456+00:00 INFO (MainThread) [homeassistant.core] text\n")
        undated = parse("WARNING [integration.a] undated severity-only line\n")
        dated_only = parse("2026-11-02 10:00:00 record without a severity that says error\n")

        assert (fractional.source_time, fractional.level, fractional.component) == (
            "2026-11-02 10:00:00",
            "WARNING",
            "py.warnings",
        )
        assert (zoned.source_time, zoned.level) == ("2026-11-02 10:00:00", "INFO")
        assert (undated.source_time, undated.level) == (None, "WARNING")
        assert undated.parsing_class == "undated"
        assert (dated_only.source_time, dated_only.level) == ("2026-11-02 10:00:00", None)

    def test_invalid_calendar_date_is_a_parsing_gap(self):
        parse = log_evidence_module.parse_event
        impossible = parse("2026-11-31 12:00:00 WARNING [integration.a] impossible date\n")
        not_leap = parse("2027-02-29 12:00:00 INFO [integration.a] not a leap year\n")
        leap = parse("2028-02-29 12:00:00 INFO [integration.a] leap year\n")

        assert (impossible.source_time, impossible.level) == (None, "WARNING")
        assert impossible.parsing_class == "undated"
        assert not_leap.source_time is None
        assert leap.source_time == "2028-02-29 12:00:00"

    def test_continuation_line_is_not_a_dated_severity(self):
        session = _session(
            [
                MARKER,
                "2026-11-02 10:00:01 ERROR (MainThread) [integration.a] failed\n",
                "ValueError: previous ERROR at 2026-11-02 10:00:01\n",
            ]
        )
        _feed(session)

        assert session.raw_level_counts() == {"ERROR": 1, "WARNING": 0}
        assert (session.dated, session.undated, session.unparsed) == (2, 0, 1)


class TestImpossibleSourceTimestamps:
    """A timestamp that names no real instant never becomes a coverage endpoint."""

    def test_impossible_date_keeps_the_valid_records_and_the_parsing_gap(self):
        session = _session(
            [
                MARKER,
                "2026-11-02 10:01:00 INFO [integration.a] ready\n",
                "2026-11-31 12:00:00 WARNING [integration.a] impossible date\n",
            ]
        )
        _feed(session)

        assert session.covered_utc_window() == {
            "status": "VERIFIED",
            "first_line_utc": "2026-11-02T10:00:00+00:00",
            "last_line_utc": "2026-11-02T10:01:00+00:00",
        }
        assert (session.dated, session.undated, session.unparsed) == (2, 1, 0)
        assert session.generation["source_file_span"] == {
            "earliest": "2026-11-02 10:00:00",
            "latest": "2026-11-02 10:01:00",
        }
        assert session.coverage()["coverage_status"] == "PARTIAL"


class TestStartupRecord:
    """Boot identity comes only from the startup record, not from a mention."""

    DECOY = (
        "2026-11-02 10:00:05 INFO (MainThread) [custom.integration] "
        "Check for Starting Home Assistant in the log\n"
    )

    def test_a_mention_of_the_phrase_is_not_a_startup_record(self):
        result = log_evidence_module.scan_generation([MARKER, self.DECOY])

        assert (result["status"], result["startup_marker_count"]) == ("DERIVED", 1)
        assert result["marker_indices"] == [0]
        assert result["generation"] == log_evidence_module.scan_generation([MARKER])["generation"]
        assert log_evidence_module.scan_generation([self.DECOY])["status"] == "START_MARKER_MISSING"

    def test_startup_record_needs_a_timestamp_and_the_info_level(self):
        scan = log_evidence_module.scan_generation
        failure = (
            "2026-11-02 10:00:00 ERROR (MainThread) [homeassistant.core] "
            "Starting Home Assistant failed\n"
        )

        assert scan(["Starting Home Assistant\n"])["startup_marker_count"] == 0
        assert scan([failure])["startup_marker_count"] == 0


def test_excerpt_digest_keeps_line_boundaries():
    joined = _session(["2026-11-02 10:00:00 ERROR [c] first\nsecond\n"])
    split = _session(["2026-11-02 10:00:00 ERROR [c] first\n", "second\n"])

    assert joined.excerpt_sha256 != split.excerpt_sha256
    assert _session(["a\n", "b\n"]).excerpt_sha256 == _session(["a\n", "b\n"]).excerpt_sha256


class TestWindowReach:
    """The dated source extent shows whether the source reaches the bounds."""

    WINDOW = ("2026-01-01 10:05:00", "2026-01-01 10:09:00")
    MARKER_LINE = "2026-01-01 {} INFO (MainThread) [homeassistant.core] Starting Home Assistant\n"

    def _session(self, lines):
        session = _session(lines, window=self.WINDOW)
        _feed(session)
        return session

    def test_bracketing_source_lines_show_that_the_window_is_reached(self):
        session = self._session(
            [
                self.MARKER_LINE.format("09:59:00"),
                "2026-01-01 10:00:00 INFO [integration.a] before\n",
                "2026-01-01 10:06:00 INFO [integration.a] inside\n",
                "2026-01-01 10:10:00 INFO [integration.a] after\n",
            ]
        )

        assert session.coverage()["coverage_status"] == "SOURCE_SNAPSHOT_ONLY"
        assert session.covered_utc_window() == {
            "status": "VERIFIED",
            "first_line_utc": "2026-01-01T10:06:00+00:00",
            "last_line_utc": "2026-01-01T10:06:00+00:00",
        }

    def test_source_that_starts_inside_the_window_is_unverified(self):
        session = self._session(
            [
                self.MARKER_LINE.format("10:06:00"),
                "2026-01-01 10:10:00 INFO [integration.a] after\n",
            ]
        )

        assert session.coverage()["coverage_status"] == "WINDOW_UNVERIFIED"

    def test_source_that_ends_inside_the_window_is_unverified(self):
        session = self._session(
            [
                self.MARKER_LINE.format("09:59:00"),
                "2026-01-01 10:06:00 INFO [integration.a] inside\n",
            ]
        )

        assert session.coverage()["coverage_status"] == "WINDOW_UNVERIFIED"


class TestInteriorNonConvertibleTimestamps:
    """A time with no single exact instant inside a span keeps that span unverified."""

    def _clock(self):
        return log_evidence_module.TrustedClock(
            zone=NEW_YORK,
            source_timezone="America/New_York",
            now_utc=datetime(2026, 3, 8, 12, 0, tzinfo=UTC),
        )

    def _session(self, middle_level):
        session = _session(
            [
                "2026-03-08 01:59:00 ERROR [integration.a] first\n",
                f"2026-03-08 02:30:00 {middle_level} [integration.a] inside the skipped hour\n",
                "2026-03-08 03:01:00 ERROR [integration.a] last\n",
            ],
            self._clock(),
        )
        _feed(session)
        return session

    def test_skipped_hour_inside_the_severity_span_keeps_it_unverified(self):
        session = self._session("ERROR")

        assert session.sighting_utc_span() == {
            "status": "UNVERIFIED",
            "first_seen_utc": None,
            "last_seen_utc": None,
            "reason": log_evidence_module._AMBIGUOUS_LOCAL_TIME_REASON,
        }
        assert session.covered_utc_window()["status"] == "UNVERIFIED"

    def test_skipped_hour_on_a_plain_line_affects_only_source_coverage(self):
        session = self._session("INFO")

        assert session.sighting_utc_span() == {
            "status": "VERIFIED",
            "first_seen_utc": "2026-03-08T06:59:00+00:00",
            "last_seen_utc": "2026-03-08T07:01:00+00:00",
        }
        assert session.covered_utc_window()["status"] == "UNVERIFIED"


class TestCleanClaimReceipts:
    """A clean claim needs verified UTC receipts for the requested and covered window."""

    def test_unverified_utc_windows_block_the_claim(self):
        clock = log_evidence_module.TrustedClock(
            zone=NEW_YORK,
            source_timezone="America/New_York",
            now_utc=datetime(2026, 11, 1, 12, 0, tzinfo=UTC),
        )
        session = _session(
            [
                "2026-10-31 23:00:00 INFO (MainThread) [homeassistant.core] "
                "Starting Home Assistant\n",
                "2026-11-01 01:30:00 INFO [integration.a] repeated hour\n",
            ],
            clock,
            window=("2026-11-01 01:30:00", None),
        )
        _feed(session)
        requested = log_evidence_module.bounds_requested_utc_window(
            "2026-11-01 01:30:00", None, clock
        )

        assert requested["status"] == "UNVERIFIED"
        status, reasons = log_evidence_module.clean_claim(session.build(requested, {}, 10))

        assert status == "UNVERIFIED"
        assert "REQUESTED_WINDOW_UNVERIFIED" in reasons
        assert "COVERED_WINDOW_UNVERIFIED" in reasons

    def test_a_request_without_bounds_needs_no_requested_window(self):
        session = _session([MARKER])
        _feed(session)
        requested = log_evidence_module.bounds_requested_utc_window(None, None, session.clock)

        status, reasons = log_evidence_module.clean_claim(session.build(requested, {}, 10))

        assert requested["status"] == "NOT_REQUESTED"
        assert (status, reasons) == ("VERIFIED", [])


class TestRealStartupRecord:
    """The marker is the record Home Assistant core writes, once per boot.

    Verified in home-assistant/core: ``homeassistant/core.py`` logs the startup
    record in ``async_start`` as "Starting Home Assistant" (2023.1 to 2025.1)
    or "Starting Home Assistant <version>" (2026.9.1). ``bootstrap.py`` does not
    log it, and ``start()``, which is only used for testing, logs the separate
    "Starting Home Assistant core loop" record.
    """

    CORE = "homeassistant.core"

    def test_versioned_startup_record_is_counted_once_per_boot(self):
        boot = [
            "2026-11-02 10:00:00.000 INFO (MainThread) [homeassistant.core] "
            "Starting Home Assistant 2026.9.1\n",
            "2026-11-02 10:00:00.001 INFO (MainThread) [homeassistant.core] "
            "Starting Home Assistant core loop\n",
            "2026-11-02 10:00:01 INFO [integration.a] ready\n",
        ]

        result = log_evidence_module.scan_generation(boot)

        assert (result["status"], result["startup_marker_count"]) == ("DERIVED", 1)
        assert result["marker_indices"] == [0]
        assert result["startup_marker_source_time"] == "2026-11-02 10:00:00"

    def test_unversioned_startup_record_from_older_versions_still_counts(self):
        older = (
            "2026-11-02 10:00:00 INFO (MainThread) [homeassistant.core] Starting Home Assistant\n"
        )

        result = log_evidence_module.scan_generation([older])

        assert (result["status"], result["startup_marker_count"]) == ("DERIVED", 1)

    def test_message_that_only_begins_with_the_phrase_is_not_a_startup_record(self):
        connectivity = (
            "2026-11-02 10:00:05 INFO [custom.integration] "
            "Starting Home Assistant connectivity check\n"
        )

        result = log_evidence_module.scan_generation([connectivity])

        assert (result["status"], result["startup_marker_count"]) == ("START_MARKER_MISSING", 0)
        assert result["generation"] is None

    def test_startup_record_needs_the_core_logger(self):
        scan = log_evidence_module.scan_generation
        bare = "2026-11-02 10:00:05 INFO [custom.integration] Starting Home Assistant\n"
        versioned = (
            "2026-11-02 10:00:05 INFO [custom.integration] Starting Home Assistant 2026.9.1\n"
        )

        assert scan([bare])["startup_marker_count"] == 0
        assert scan([versioned])["startup_marker_count"] == 0


class TestRollingWindowAcrossClockTransitions:
    """Under a trusted timezone a rolling window is decided on instants."""

    STARTUP = (
        "2026-{} 00:30:00 INFO (MainThread) [homeassistant.core] Starting Home Assistant 2026.9.1\n"
    )

    def _session(self, now_utc, lines):
        clock = log_evidence_module.TrustedClock(
            zone=NEW_YORK, source_timezone="America/New_York", now_utc=now_utc
        )
        session = _session(lines, clock)
        session.select_rolling_window(1)
        _feed(session)
        return session

    def test_repeated_hour_keeps_records_from_both_sides_of_the_capture(self):
        # America/New_York, 2026-11-01: 01:30 occurs twice and the capture is
        # the second one. Local strings order 01:45 EDT before 01:25 EST, although
        # the first record is 45 minutes and the second 5 minutes old.
        session = self._session(
            datetime(2026, 11, 1, 6, 30, tzinfo=UTC),
            [
                self.STARTUP.format("11-01"),
                "2026-11-01 01:45:00 ERROR [integration.a] written in EDT, 45 minutes old\n",
                "2026-11-01 01:25:00 ERROR [integration.a] written in EST, 5 minutes old\n",
                "2026-11-01 00:45:00 WARNING [integration.a] written 1h45m earlier\n",
            ],
        )

        assert session.window == ("2026-11-01 01:30:00", None)
        assert session.captured_until == "2026-11-01 01:30:00"
        assert session.raw_level_counts() == {"ERROR": 2, "WARNING": 0}
        assert session.observed_in_window == 2
        assert session.dated_after_captured_end == 0

    def test_skipped_hour_places_a_time_that_does_not_exist_conservatively(self):
        # America/New_York, 2026-03-08: 02:30 does not exist. It is kept when
        # either of its neighbouring instants lies in the window, and a record
        # after the capture is still reported as after it.
        session = self._session(
            datetime(2026, 3, 8, 7, 30, tzinfo=UTC),
            [
                self.STARTUP.format("03-08"),
                "2026-03-08 01:30:00 ERROR [integration.a] written at the cutoff instant\n",
                "2026-03-08 02:30:00 ERROR [integration.a] a local time that does not exist\n",
                "2026-03-08 03:45:00 ERROR [integration.a] written after the capture\n",
                "2026-03-08 01:15:00 WARNING [integration.a] written before the cutoff\n",
            ],
        )

        assert session.raw_level_counts() == {"ERROR": 2, "WARNING": 0}
        assert session.dated_after_captured_end == 1

    def test_unambiguous_records_are_placed_as_the_local_strings_place_them(self):
        # Away from a transition the instant reading and the local string agree,
        # including the inclusive whole second of each bound.
        session = self._session(
            datetime(2026, 11, 3, 6, 30, tzinfo=UTC),
            [
                self.STARTUP.format("11-03"),
                "2026-11-03 00:30:00 ERROR [integration.a] written at the cutoff instant\n",
                "2026-11-03 00:29:00 ERROR [integration.a] written one second before the cutoff\n",
                "2026-11-03 01:30:00 WARNING [integration.a] written at the capture instant\n",
                "2026-11-03 01:30:01 INFO [integration.a] written after the capture\n",
            ],
        )

        assert session.window == ("2026-11-03 00:30:00", None)
        assert session.captured_until == "2026-11-03 01:30:00"
        assert session.raw_level_counts() == {"ERROR": 1, "WARNING": 1}
        assert session.observed_in_window == 3
        assert session.dated_after_captured_end == 1
