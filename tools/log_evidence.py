"""Shared bounded log-evidence contract for Home Assistant log tools.

Single normalization seam used by ``analyze_log_errors``, ``get_log_insights``
and ``get_log_timeline``: event parsing, trusted source-clock correction, boot
and rotation identity, coverage accounting, pattern counting and stable
evidence identity. The startup-marker scan is intentionally the only copy in
the codebase; a shared boot-prerequisite provider remains open as issue #58.

Source timestamps are naive wall-clock values. They are converted to UTC only
when the caller supplies a trusted IANA timezone or fixed offset; a naive
local timestamp is never labeled UTC. One clock value is captured per call.
"""

from __future__ import annotations

import hashlib
import json
import re
from bisect import bisect_right
from collections import Counter
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta, timezone, tzinfo
from typing import Any
from zoneinfo import ZoneInfo, ZoneInfoNotFoundError

CONTRACT_VERSION = 4

STARTUP_MARKER = "Starting Home Assistant"

# Home Assistant core logs the startup record in ``async_start`` through its own
# logger: "Starting Home Assistant" up to 2025.1 and "Starting Home Assistant
# <version>" from 2026.9.1. The separate "Starting Home Assistant core loop"
# record belongs to the test-only ``start()`` entry point, and bootstrap.py does
# not log the phrase at all.
_STARTUP_LOGGER = "homeassistant.core"
_STARTUP_MESSAGE_PATTERN = re.compile(r"Starting Home Assistant(?: \d\S*)?")

# A record is read from its header at the start of the line: an optional
# timestamp with an optional fraction and zone, an optional severity, an
# optional thread in parentheses and an optional component in brackets. The
# text that follows is the message and is never searched for a timestamp or a
# severity, so a continuation line that quotes both stays unparsed.
_RECORD_HEADER_PATTERN = re.compile(
    r"^\s*"
    r"(?:(?P<timestamp>\d{4}-\d{2}-\d{2} \d{2}:\d{2}:\d{2})(?:[.,]\d+)?"
    r"(?:\s*(?:Z|[+-]\d{2}:?\d{2}))?)?"
    r"(?:\s*(?P<level>ERROR|WARNING|INFO|DEBUG)\b)?"
    r":?"
    r"\s*(?:\((?P<thread>[^)]*)\))?"
    r"\s*(?:\[(?P<component>[^\]]*)\])?"
    r"\s*(?P<message>.*)$"
)
_OFFSET_PATTERN = re.compile(r"([+-])(\d{2}):(\d{2})")

_SOURCE_TIME_FORMAT = "%Y-%m-%d %H:%M:%S"
_SEVERITY_LEVELS = frozenset({"ERROR", "WARNING"})
_NO_TRUSTED_OFFSET_REASON = "Source timestamps have no trusted UTC offset"
_NO_SIGHTINGS_REASON = "No dated error or warning sightings in the selected window"
_NO_DATED_LINES_REASON = "No dated source lines in the selected window"
_AMBIGUOUS_LOCAL_TIME_REASON = (
    "A requested or observed local time is skipped or occurs twice in the source timezone"
)


@dataclass(frozen=True, slots=True)
class ParsedEvent:
    """One normalized log line.

    Attributes:
        source_time: Naive wall-clock timestamp string read from the record
            header, or None when the header has none or it names no real instant.
        level: Severity token (ERROR/WARNING/INFO/DEBUG), or None when absent.
        component: Bracketed component name, or empty string.
        message: Free-form message text after the component bracket.
    """

    source_time: str | None
    level: str | None
    component: str
    message: str

    @property
    def unparsed(self) -> bool:
        """True when the line carries neither a timestamp nor a severity token."""
        return self.source_time is None and self.level is None

    @property
    def parsing_class(self) -> str:
        """Return "dated", "undated" or "unparsed" for parsing-quality counts."""
        if self.source_time is not None:
            return "dated"
        return "unparsed" if self.unparsed else "undated"


def _usable_source_time(value: str | None) -> str | None:
    """Return a header timestamp only when it names a real instant.

    Args:
        value: Timestamp text read from a record header, or None.

    Returns:
        The timestamp, or None when it is absent or invalid, such as a day
        that does not exist in its month.
    """
    if value is None:
        return None
    try:
        datetime.strptime(value, _SOURCE_TIME_FORMAT)
    except ValueError:
        return None
    return value


def parse_event(line: str) -> ParsedEvent:
    """Parse a single log line from the record header at its start.

    A timestamp or a severity that only appears inside the message does not
    make a record. A header timestamp that names no real instant is dropped:
    the record keeps its severity and counts as a parsing gap.
    """
    header = _RECORD_HEADER_PATTERN.match(line)
    if header is None:
        return ParsedEvent(source_time=None, level=None, component="", message=line.strip())
    timestamp = header.group("timestamp")
    level = header.group("level")
    if timestamp is None and level is None:
        return ParsedEvent(source_time=None, level=None, component="", message=line.strip())
    return ParsedEvent(
        source_time=_usable_source_time(timestamp),
        level=level,
        component=header.group("component") or "",
        message=header.group("message").strip(),
    )


def normalize_pattern(message: str) -> str:
    """Normalize a message into a comparable grouped signature."""
    normalized = re.sub(r"\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:\.\d+)?", "TIMESTAMP", message)
    normalized = re.sub(r"[a-f0-9]{8,}", "ID", normalized)
    normalized = re.sub(r"\d+\.\d+\.\d+\.\d+", "IP", normalized)
    normalized = re.sub(r"(?<![a-z_])\d+(?![a-z_])", "N", normalized)
    return normalized[:150].strip()


def parse_trusted_timezone(value: str | None) -> tzinfo | None:
    """Parse a caller-supplied IANA timezone or fixed UTC offset."""
    if value is None:
        return None
    candidate = value.strip()
    if not candidate:
        return None
    if candidate.upper() in {"Z", "UTC"}:
        return UTC
    offset_match = _OFFSET_PATTERN.fullmatch(candidate)
    if offset_match is not None:
        sign = 1 if offset_match.group(1) == "+" else -1
        delta = timedelta(hours=int(offset_match.group(2)), minutes=int(offset_match.group(3)))
        return timezone(sign * delta)
    try:
        return ZoneInfo(candidate)
    except (ZoneInfoNotFoundError, ValueError):
        return None


@dataclass(frozen=True, slots=True)
class TrustedClock:
    """One clock capture per call, with optional trusted source timezone."""

    zone: tzinfo | None
    source_timezone: str | None
    now_utc: datetime

    @classmethod
    def capture(cls, source_timezone: str | None, zone: tzinfo | None) -> TrustedClock:
        """Capture a single trusted clock value for one tool call."""
        return cls(zone=zone, source_timezone=source_timezone, now_utc=datetime.now(UTC))

    @property
    def clock_confidence(self) -> str:
        """Return CALLER_TRUSTED_OFFSET when a trusted timezone is present."""
        return "CALLER_TRUSTED_OFFSET" if self.zone is not None else "TIME_BASIS_UNKNOWN"

    @property
    def timezone_source(self) -> str:
        """Return the provenance of the timezone used for UTC conversion."""
        return "CALLER" if self.zone is not None else "UNKNOWN"

    def to_utc(self, source_time: str) -> datetime | None:
        """Convert a naive source-local timestamp using the trusted timezone."""
        if self.zone is None:
            return None
        naive = datetime.strptime(source_time, _SOURCE_TIME_FORMAT)
        return self.to_utc_from_naive(naive)

    def to_utc_from_naive(self, naive: datetime) -> datetime | None:
        """Convert an already-parsed naive datetime using the trusted timezone.

        Returns None when the local time is skipped or occurs twice in a zone
        with daylight-saving transitions: such a time has no single exact UTC
        instant, and evidence must not pick one silently. Fixed-offset zones
        never report such a time.
        """
        if self.zone is None:
            return None
        first_occurrence = naive.replace(tzinfo=self.zone)
        second_occurrence = naive.replace(tzinfo=self.zone, fold=1)
        if first_occurrence.utcoffset() != second_occurrence.utcoffset():
            return None
        return first_occurrence.astimezone(UTC)

    def source_local_now_naive(self) -> datetime:
        """Return the captured now as naive source-local wall-clock time."""
        zone = self.zone if self.zone is not None else self.now_utc.astimezone().tzinfo
        return self.now_utc.astimezone(zone).replace(tzinfo=None)

    def rolling_cutoff_naive(self, hours: int) -> datetime:
        """Return an elapsed-hours cutoff in source-local wall-clock time."""
        cutoff_utc = self.now_utc - timedelta(hours=hours)
        zone = self.zone if self.zone is not None else self.now_utc.astimezone().tzinfo
        return cutoff_utc.astimezone(zone).replace(tzinfo=None)

    def local_offset_label(self, source_time: str | None) -> str | None:
        """Return the source-local +HH:MM offset for a naive timestamp.

        Returns None when the timestamp has no single exact UTC instant.
        """
        if self.zone is None or source_time is None:
            return None
        naive = datetime.strptime(source_time, _SOURCE_TIME_FORMAT)
        if self.to_utc_from_naive(naive) is None:
            return None
        return naive.replace(tzinfo=self.zone).isoformat()[-6:]

    def basis(self, local_offset: str | None) -> dict[str, Any]:
        """Build the comparable time-basis receipt."""
        return {
            "clock_confidence": self.clock_confidence,
            "timezone_source": self.timezone_source,
            "source_timezone": self.source_timezone,
            "local_offset": local_offset,
        }


def is_startup_record(event: ParsedEvent) -> bool:
    """Return whether an event is the startup record of a boot.

    The startup record is a dated INFO record of the Home Assistant core logger
    whose message is the startup phrase, with or without a version suffix. A
    message that only begins with the phrase, or the same message from another
    logger, is not one.

    Args:
        event: One parsed log record.

    Returns:
        True for the startup record of a boot.
    """
    return (
        event.source_time is not None
        and event.level == "INFO"
        and event.component == _STARTUP_LOGGER
        and _STARTUP_MESSAGE_PATTERN.fullmatch(event.message) is not None
    )


def scan_generation(log_lines: list[str]) -> dict[str, Any]:
    """Derive boot generation and file span without assuming a clean boot.

    The generation is the digest of the startup record, so it names the boot
    itself: another record appended to the same boot leaves it unchanged,
    while the content revision stays visible through ``excerpt_sha256``.
    """
    events = [parse_event(line) for line in log_lines]
    marker_indices = [i for i, event in enumerate(events) if is_startup_record(event)]
    dated = [event.source_time for event in events if event.source_time is not None]
    marker_count = len(marker_indices)
    marker_source_time: str | None = None
    generation: str | None = None
    if marker_indices:
        marker_source_time = events[marker_indices[-1]].source_time
    if marker_count == 1:
        generation = (
            "sha256:" + hashlib.sha256(log_lines[marker_indices[0]].encode("utf-8")).hexdigest()
        )
        status = "DERIVED"
    elif marker_count > 1:
        status = "MIXED_GENERATIONS"
    else:
        status = "START_MARKER_MISSING"
    return {
        "status": status,
        "generation": generation,
        "startup_marker_count": marker_count,
        "startup_marker_source_time": marker_source_time,
        "marker_indices": marker_indices,
        "source_file_span": {
            "earliest": min(dated, default=None),
            "latest": max(dated, default=None),
        },
    }


@dataclass
class EvidenceSession:
    """Accumulates bounded evidence for one tool call over one log excerpt.

    Attributes:
        lines: The bounded log excerpt under analysis.
        log_source: Logical source label (current or previous log file).
        source_meta: Acquisition metadata (backend, truncated, max_lines).
        clock: The per-call trusted clock capture.
        rotated: True when the source is a rotated/previous log file.
        window: Requested source-local window (since, until); None sides open.
        captured_until: Source-local capture time of a rolling window, set only
            when the capture time is on the source's clock. Records dated after
            it are not selected; it is not a coverage bound.
        dated_after_captured_end: Dated lines that lie after ``captured_until``.
            Under a trusted timezone a line counts only when both readings of
            its local time lie after the capture.
        source_earliest: Earliest dated line of the whole excerpt.
        source_latest: Latest dated line of the whole excerpt.
        observed_ambiguous: True when a selected dated line has no single
            exact UTC instant.
        sighting_ambiguous: True when a selected severity sighting has no
            single exact UTC instant.
    """

    lines: list[str]
    log_source: str
    source_meta: dict[str, Any]
    clock: TrustedClock
    rotated: bool
    window: tuple[str | None, str | None] | None
    excerpt_sha256: str = field(init=False)
    generation: dict[str, Any] = field(init=False)
    observed_at_utc: str = field(init=False)
    dated: int = field(init=False, default=0)
    undated: int = field(init=False, default=0)
    unparsed: int = field(init=False, default=0)
    observed_in_window: int = field(init=False, default=0)
    observed_earliest: str | None = field(init=False, default=None)
    observed_latest: str | None = field(init=False, default=None)
    sighting_earliest: str | None = field(init=False, default=None)
    sighting_latest: str | None = field(init=False, default=None)
    captured_until: str | None = field(init=False, default=None)
    dated_after_captured_end: int = field(init=False, default=0)
    _rolling: tuple[datetime, datetime, tzinfo] | None = field(init=False, default=None)
    source_earliest: str | None = field(init=False, default=None)
    source_latest: str | None = field(init=False, default=None)
    observed_ambiguous: bool = field(init=False, default=False)
    sighting_ambiguous: bool = field(init=False, default=False)

    def __post_init__(self) -> None:
        self.truncated = bool(self.source_meta.get("truncated"))
        # The line sequence is hashed as such, so two excerpts that differ only
        # in where a line breaks never share a content revision.
        self.excerpt_sha256 = hashlib.sha256(
            json.dumps(self.lines, ensure_ascii=False).encode("utf-8")
        ).hexdigest()
        self.generation = scan_generation(self.lines)
        self.observed_at_utc = self.clock.now_utc.isoformat()
        self._raw: Counter[str] = Counter()
        self._patterns: dict[tuple[str, str, str], dict[str, Any]] = {}
        self._exact_instant: dict[str, bool] = {}
        self._instants: dict[str, tuple[datetime, datetime]] = {}

    def parse(self, line: str) -> ParsedEvent:
        """Parse one line and account for its parsing-quality class.

        A dated line also extends the dated source extent, on whichever side
        of the requested window it lies.
        """
        event = parse_event(line)
        ts = event.source_time
        if event.parsing_class == "dated" and ts is not None:
            self.dated += 1
            if self.source_earliest is None or ts < self.source_earliest:
                self.source_earliest = ts
            if self.source_latest is None or ts > self.source_latest:
                self.source_latest = ts
            if self._is_after_captured_end(ts):
                # Dated after the capture on the source's own clock, so it is
                # reported rather than silently dropped from the window.
                self.dated_after_captured_end += 1
        elif event.parsing_class == "undated":
            self.undated += 1
        else:
            self.unparsed += 1
        return event

    def _has_exact_instant(self, source_time: str) -> bool:
        """Return whether the trusted clock gives a timestamp one exact instant."""
        if self.clock.zone is None:
            return False
        known = self._exact_instant.get(source_time)
        if known is None:
            known = self.clock.to_utc(source_time) is not None
            self._exact_instant[source_time] = known
        return known

    def select_rolling_window(self, hours: int) -> str:
        """Select the rolling window of the ``hours`` before the capture.

        Under a trusted source timezone both bounds are on the source's clock,
        so membership is decided on instants: a local time that occurs twice or
        never is selected when either of its neighbouring instants lies in the
        window, and it lies after the capture only when both of them do.
        Without a trusted timezone the capture time is the host's wall clock,
        and the window then stays open at the end.

        Args:
            hours: Effective length of the window in whole hours.

        Returns:
            The lower bound as a source-local timestamp string.
        """
        since, captured_until = rolling_selection(self.clock, hours)
        self.window = (since, None)
        self.captured_until = captured_until
        now = self.clock.now_utc
        self._rolling = (
            (
                (now - timedelta(hours=hours)).replace(microsecond=0),
                now.replace(microsecond=0),
                self.clock.zone,
            )
            if self.clock.zone is not None
            else None
        )
        return since

    def _candidate_instants(self, source_time: str, zone: tzinfo) -> tuple[datetime, datetime]:
        """Return the two readings of a local time in a zone.

        Args:
            source_time: Local timestamp read from a record header.
            zone: The trusted source timezone.

        Returns:
            The reading with ``fold`` 0 and the reading with ``fold`` 1, in
            UTC. They differ when the local time is skipped or occurs twice.
        """
        known = self._instants.get(source_time)
        if known is None:
            naive = datetime.strptime(source_time, _SOURCE_TIME_FORMAT)
            known = (
                naive.replace(tzinfo=zone).astimezone(UTC),
                naive.replace(tzinfo=zone, fold=1).astimezone(UTC),
            )
            self._instants[source_time] = known
        return known

    def _is_after_captured_end(self, source_time: str) -> bool:
        """Return whether a dated line lies after the captured end time.

        Under a trusted source timezone the line is after the capture only when
        both readings of its local time are, so a repeated local time written
        before the capture is not mistaken for one written after it.
        """
        if self.captured_until is None:
            return False
        if self._rolling is not None:
            _since_utc, until_utc, zone = self._rolling
            return min(self._candidate_instants(source_time, zone)) > until_utc
        return source_time > self.captured_until

    def in_window(self, source_time: str | None) -> bool:
        """Return True when a dated timestamp falls inside the selected window.

        A rolling window under a trusted source timezone is decided on instants,
        so a local time that occurs twice or never is selected when any of its
        neighbouring instants lies in the window. Other windows compare the
        source-local strings, and no record dated after the captured end time of
        a rolling window is selected.
        """
        if source_time is None:
            return self.window is None
        rolling = self._rolling
        if rolling is not None:
            since_utc, until_utc, zone = rolling
            return any(
                since_utc <= instant <= until_utc
                for instant in self._candidate_instants(source_time, zone)
            )
        if self.captured_until is not None and source_time > self.captured_until:
            return False
        if self.window is None:
            return True
        since, until = self.window
        if since is not None and source_time < since:
            return False
        return until is None or source_time <= until

    def observe(self, event: ParsedEvent, in_window: bool) -> None:
        """Account for a dated line's window coverage (all severities)."""
        if event.source_time is None or not in_window:
            return
        self.observed_in_window += 1
        ts = event.source_time
        if not self._has_exact_instant(ts):
            # The instant does not exist in the source zone, so it cannot be
            # an endpoint or an interior point of a verified span.
            self.observed_ambiguous = True
        if self.observed_earliest is None or ts < self.observed_earliest:
            self.observed_earliest = ts
        if self.observed_latest is None or ts > self.observed_latest:
            self.observed_latest = ts

    def consider(self, event: ParsedEvent, line_index: int) -> None:
        """Count one severity event into raw and derived pattern counts."""
        level = event.level or ""
        if level not in _SEVERITY_LEVELS:
            return
        self._raw[level] += 1
        key = (level, event.component, normalize_pattern(event.message))
        entry = self._patterns.setdefault(
            key,
            {
                "severity": level,
                "component": event.component,
                "pattern": key[2],
                "count": 0,
                "first_source_time": None,
                "last_source_time": None,
                "segments": set(),
            },
        )
        entry["count"] += 1
        entry["segments"].add(self._segment(line_index))
        if event.source_time is not None:
            ts = event.source_time
            if not self._has_exact_instant(ts):
                self.sighting_ambiguous = True
            if entry["first_source_time"] is None or ts < entry["first_source_time"]:
                entry["first_source_time"] = ts
            if entry["last_source_time"] is None or ts > entry["last_source_time"]:
                entry["last_source_time"] = ts
            if self.sighting_earliest is None or ts < self.sighting_earliest:
                self.sighting_earliest = ts
            if self.sighting_latest is None or ts > self.sighting_latest:
                self.sighting_latest = ts

    def _segment(self, line_index: int) -> int:
        marker_indices: list[int] = self.generation["marker_indices"]
        if not marker_indices:
            return -1
        return bisect_right(marker_indices, line_index) - 1

    def _generation_scope(self, segments: set[int]) -> str:
        marker_count = int(self.generation["startup_marker_count"])
        if marker_count == 0:
            return "UNKNOWN"
        if marker_count == 1 or len(segments) == 1:
            return "SINGLE"
        return "MIXED"

    def raw_level_counts(self) -> dict[str, int]:
        """Return the comparable raw severity counts observed so far."""
        return {"ERROR": self._raw["ERROR"], "WARNING": self._raw["WARNING"]}

    def pattern_entries(self, limit: int) -> tuple[list[dict[str, Any]], int]:
        """Return bounded pattern counts with per-signature boot scope."""
        entries = []
        for entry in sorted(
            self._patterns.values(),
            key=lambda e: (-e["count"], e["severity"], e["component"], e["pattern"]),
        ):
            entries.append(
                {
                    "severity": entry["severity"],
                    "component": entry["component"],
                    "pattern": entry["pattern"],
                    "count": entry["count"],
                    "first_source_time": entry["first_source_time"],
                    "last_source_time": entry["last_source_time"],
                    "generation_scope": self._generation_scope(entry["segments"]),
                }
            )
        return entries[:limit], max(0, len(entries) - limit)

    def coverage(self) -> dict[str, Any]:
        """Derive rotation coverage, cutoff reason and coverage status."""
        marker_count = int(self.generation["startup_marker_count"])
        if self.rotated:
            rotation_coverage = "LOG_ROTATED"
        elif marker_count == 0:
            rotation_coverage = "UNKNOWN"
        elif marker_count > 1:
            rotation_coverage = "MIXED_GENERATIONS"
        else:
            rotation_coverage = "SINGLE_GENERATION"
        if self.truncated:
            cutoff_reason = "TRUNCATED_MAX_LINES"
        elif self.rotated:
            cutoff_reason = "ROTATION"
        elif marker_count == 0:
            cutoff_reason = "UNKNOWN"
        else:
            cutoff_reason = "NONE"
        parsing_gap = self.undated + self.unparsed > 0
        if self.truncated or parsing_gap or marker_count != 1 or self.rotated:
            coverage_status = "PARTIAL"
        elif self.window is not None and not self._window_fully_covered():
            coverage_status = "WINDOW_UNVERIFIED"
        else:
            coverage_status = "SOURCE_SNAPSHOT_ONLY"
        return {
            "rotation_coverage": rotation_coverage,
            "cutoff_reason": cutoff_reason,
            "coverage_status": coverage_status,
        }

    def _window_fully_covered(self) -> bool:
        """Return whether the dated source extent reaches the requested bounds.

        Only the lines inside the window are selected and reported, but a
        source that has records on both sides of the window shows that the
        window was reached; looking at the selected lines alone would report a
        quiet window as uncovered.
        """
        if self.window is None or self.observed_in_window == 0:
            return False
        since, until = self.window
        if since is not None and (self.source_earliest is None or self.source_earliest > since):
            return False
        if until is None:
            return True
        return self.source_latest is not None and self.source_latest >= until

    @staticmethod
    def _unverified_window(reason: str, first_key: str, last_key: str) -> dict[str, Any]:
        return {"status": "UNVERIFIED", first_key: None, last_key: None, "reason": reason}

    def covered_utc_window(self) -> dict[str, Any]:
        """Return the UTC interval spanned by the dated source lines in the window.

        This is real source coverage: every dated line counts, not only the
        lines that carry an ERROR or WARNING. Where those severity sightings
        sit inside the interval is reported by :meth:`sighting_utc_span`. A
        selected line whose local time has no single exact instant keeps the
        interval unverified, even between two endpoints that convert.
        """
        if self.clock.zone is None:
            return self._unverified_window(
                _NO_TRUSTED_OFFSET_REASON, "first_line_utc", "last_line_utc"
            )
        if self.observed_earliest is None:
            return self._unverified_window(
                _NO_DATED_LINES_REASON, "first_line_utc", "last_line_utc"
            )
        first_utc = self.clock.to_utc(self.observed_earliest)
        last_utc = self.clock.to_utc(self.observed_latest or self.observed_earliest)
        if self.observed_ambiguous or first_utc is None or last_utc is None:
            return self._unverified_window(
                _AMBIGUOUS_LOCAL_TIME_REASON, "first_line_utc", "last_line_utc"
            )
        return {
            "status": "VERIFIED",
            "first_line_utc": first_utc.isoformat(),
            "last_line_utc": last_utc.isoformat(),
        }

    def sighting_utc_span(self) -> dict[str, Any]:
        """Return the UTC interval between the first and last ERROR/WARNING sightings.

        A selected sighting whose local time has no single exact instant keeps
        the span unverified, even between two endpoints that convert.
        """
        if self.clock.zone is None:
            return self._unverified_window(
                _NO_TRUSTED_OFFSET_REASON, "first_seen_utc", "last_seen_utc"
            )
        if self.sighting_earliest is None:
            return self._unverified_window(_NO_SIGHTINGS_REASON, "first_seen_utc", "last_seen_utc")
        first_utc = self.clock.to_utc(self.sighting_earliest)
        last_utc = self.clock.to_utc(self.sighting_latest or self.sighting_earliest)
        if self.sighting_ambiguous or first_utc is None or last_utc is None:
            return self._unverified_window(
                _AMBIGUOUS_LOCAL_TIME_REASON, "first_seen_utc", "last_seen_utc"
            )
        return {
            "status": "VERIFIED",
            "first_seen_utc": first_utc.isoformat(),
            "last_seen_utc": last_utc.isoformat(),
        }

    def build(
        self,
        requested_utc_window: dict[str, Any],
        digest_extra: dict[str, Any],
        pattern_limit: int,
    ) -> dict[str, Any]:
        """Build the comparable evidence block with its stable identity."""
        cov = self.coverage()
        full_patterns, _ = self.pattern_entries(limit=len(self._patterns))
        parsing = {
            "dated_lines": self.dated,
            "undated_lines": self.undated,
            "unparsed_lines": self.unparsed,
        }
        generation = self.generation["generation"]
        block: dict[str, Any] = {
            "contract_version": CONTRACT_VERSION,
            "log_source": self.log_source,
            "backend": self.source_meta.get("source", "unknown"),
            "observed_lines": len(self.lines),
            "source_limits": {
                "max_lines": self.source_meta.get("max_lines"),
                "truncated": self.truncated,
            },
            "dated_lines_after_captured_end": self.dated_after_captured_end,
            "excerpt_sha256": self.excerpt_sha256,
            "boot_generation": generation if isinstance(generation, str) else "UNKNOWN",
            "generation_status": self.generation["status"],
            "startup_marker_count": self.generation["startup_marker_count"],
            "startup_marker_source_time": self.generation["startup_marker_source_time"],
            "source_file_span": self.generation["source_file_span"],
            "rotation_coverage": cov["rotation_coverage"],
            "cutoff_reason": cov["cutoff_reason"],
            "coverage_status": cov["coverage_status"],
            "parsing": parsing,
            "time_basis": self.clock.basis(None),
            "requested_utc_window": requested_utc_window,
            "covered_utc_window": self.covered_utc_window(),
            "sighting_utc_span": self.sighting_utc_span(),
            "observed_source_window": {
                "earliest": self.observed_earliest,
                "latest": self.observed_latest,
            },
            "raw_level_counts": self.raw_level_counts(),
            "pattern_counts": full_patterns[:pattern_limit],
            "pattern_counts_omitted": max(0, len(full_patterns) - pattern_limit),
            "observed_at_utc": self.observed_at_utc,
        }
        digest_payload: dict[str, Any] = {
            key: value for key, value in block.items() if key != "observed_at_utc"
        }
        digest_payload["pattern_counts"] = full_patterns
        digest_payload.update(digest_extra)
        block["evidence_digest"] = hashlib.sha256(
            json.dumps(digest_payload, sort_keys=True, separators=(",", ":"), default=str).encode(
                "utf-8"
            )
        ).hexdigest()
        return block


def bounds_requested_utc_window(
    since: str | None, until: str | None, clock: TrustedClock
) -> dict[str, Any]:
    """Build the explicit-bounds requested UTC window receipt."""
    if clock.zone is not None and (since is not None or until is not None):
        since_utc = clock.to_utc(since) if since else None
        until_utc = clock.to_utc(until) if until else None
        if (since is not None and since_utc is None) or (until is not None and until_utc is None):
            # A bound with no single exact instant cannot anchor a verified window.
            return {
                "status": "UNVERIFIED",
                "since_utc": None,
                "until_utc": None,
                "reason": _AMBIGUOUS_LOCAL_TIME_REASON,
            }
        return {
            "status": "VERIFIED",
            "since_utc": since_utc.isoformat() if since_utc else None,
            "until_utc": until_utc.isoformat() if until_utc else None,
        }
    if clock.zone is not None:
        return {"status": "NOT_REQUESTED", "since_utc": None, "until_utc": None}
    return {
        "status": "UNVERIFIED",
        "since_utc": None,
        "until_utc": None,
        "reason": _NO_TRUSTED_OFFSET_REASON,
    }


def rolling_selection(clock: TrustedClock, hours: int) -> tuple[str, str | None]:
    """Return the source-local bounds that select a rolling window.

    The window starts ``hours`` before the capture. It stops at the capture
    time only when that time is on the source's clock, which is the case when
    the caller supplied a trusted source timezone. Without one the capture time
    is the host's wall clock, and cutting records by it would silently drop
    every record of a source that keeps a different clock.

    Args:
        clock: The per-call trusted clock capture.
        hours: Effective length of the window in whole hours.

    Returns:
        The lower bound, and the upper bound or None when the end stays open.
    """
    since = clock.rolling_cutoff_naive(hours).strftime(_SOURCE_TIME_FORMAT)
    until = (
        clock.source_local_now_naive().strftime(_SOURCE_TIME_FORMAT)
        if clock.zone is not None
        else None
    )
    return since, until


def hours_requested_utc_window(
    requested_hours: int, effective_hours: int, clock: TrustedClock
) -> dict[str, Any]:
    """Build the hours-based requested UTC window receipt with clamp provenance."""
    until_utc = clock.now_utc
    since_utc = until_utc - timedelta(hours=effective_hours)
    receipt: dict[str, Any] = {
        "requested_hours": requested_hours,
        "effective_hours": effective_hours,
        "clamped": requested_hours != effective_hours,
    }
    if clock.zone is not None:
        receipt.update(
            {
                "status": "VERIFIED",
                "since_utc": since_utc.isoformat(),
                "until_utc": until_utc.isoformat(),
            }
        )
    else:
        receipt.update(
            {
                "status": "UNVERIFIED",
                "since_utc": None,
                "until_utc": None,
                "reason": _NO_TRUSTED_OFFSET_REASON,
            }
        )
    return receipt


def clean_claim(
    evidence: dict[str, Any], owner_outcome: str | None = None
) -> tuple[str, list[str]]:
    """Gate a clean claim on complete, trusted evidence.

    Args:
        evidence: The comparable evidence block produced by ``EvidenceSession.build``.
        owner_outcome: The adapter's owner outcome label; observed owner errors
            force the claim to UNVERIFIED.

    Returns:
        The requested and the covered UTC window must both be verified; no
        severity sighting and no explicit bound is required.

    Returns:
        Tuple of ("VERIFIED" | "UNVERIFIED", missing-evidence reason list).
    """
    reasons: list[str] = []
    if owner_outcome == "OWNER_ERRORS_OBSERVED":
        reasons.append("OWNER_ERRORS_OBSERVED")
    if evidence["time_basis"]["clock_confidence"] != "CALLER_TRUSTED_OFFSET":
        reasons.append("TIME_BASIS_UNKNOWN")
    coverage_status = evidence["coverage_status"]
    if coverage_status == "PARTIAL":
        reasons.append("COVERAGE_PARTIAL")
    elif coverage_status == "WINDOW_UNVERIFIED":
        reasons.append("WINDOW_UNVERIFIED")
    requested_window = evidence.get("requested_utc_window") or {}
    covered_window = evidence.get("covered_utc_window") or {}
    if requested_window.get("status") == "UNVERIFIED":
        # A requested local bound with no single exact instant anchors nothing.
        reasons.append("REQUESTED_WINDOW_UNVERIFIED")
    if covered_window.get("status") == "UNVERIFIED":
        reasons.append("COVERED_WINDOW_UNVERIFIED")
    generation_status = evidence["generation_status"]
    if generation_status == "START_MARKER_MISSING":
        reasons.append("START_MARKER_MISSING")
    elif generation_status == "MIXED_GENERATIONS":
        reasons.append("MIXED_GENERATIONS")
    if evidence["rotation_coverage"] == "LOG_ROTATED":
        reasons.append("LOG_ROTATED")
    parsing = evidence["parsing"]
    if parsing["undated_lines"] or parsing["unparsed_lines"]:
        reasons.append("INCOMPLETE_PARSING")
    return ("UNVERIFIED" if reasons else "VERIFIED"), reasons
