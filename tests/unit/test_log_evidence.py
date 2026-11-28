"""
Tests for tools/log_evidence.py primitives.
"""

from datetime import UTC, datetime, timedelta, timezone
from zoneinfo import ZoneInfo

import pytest

import tools.log_evidence as log_evidence_module

NEW_YORK = ZoneInfo("America/New_York")
MARKER = "2026-11-02 10:00:00 INFO (MainThread) [homeassistant.bootstrap] Starting Home Assistant\n"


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
                "2026-01-01 12:00:00 INFO [homeassistant.bootstrap] Starting Home Assistant\n",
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
                "2026-10-31 23:00:00 INFO (MainThread) [homeassistant.bootstrap] "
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
