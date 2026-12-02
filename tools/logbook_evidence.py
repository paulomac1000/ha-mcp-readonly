"""Bounded Logbook evidence for qualified causal correlation (issue #53).

Home Assistant's ``logbook/get_events`` accepts an exact UTC window plus either
entity selectors (``entity_ids``/``device_ids``) or an exact ``context_id`` —
never both. Automation rows usually echo ``context_id`` back, which confirms
membership directly; other humanified rows may omit it, in which case
membership is derived from the qualified request scope only.

This module keeps that distinction explicit: membership is evidence about the
request scope, not proof that a specific action executed, and it never lets a
malformed context identifier degrade into an unscoped read.
"""

from __future__ import annotations

import math
import re
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta
from fractions import Fraction
from typing import Any
from urllib.parse import urlparse

from tools.invocation import current_deadline_monotonic
from tools.redaction import sanitize_response_data
from tools.ws_transport import (
    HaWebSocketSession,
    TransportLimits,
    WebSocketAuthError,
    WebSocketDeadlineError,
    WebSocketOversizedError,
    WebSocketProtocolError,
    WebSocketRemoteError,
    WebSocketTransportError,
)

LOGBOOK_COMMAND = "logbook/get_events"
MAX_LOGBOOK_ENTITIES = 10
MAX_LOGBOOK_EVENTS = 50
MAX_MESSAGE_CHARS = 200
MAX_NAME_CHARS = 64
MAX_DOMAIN_CHARS = 64
MAX_ENTITY_ID_CHARS = 128
SESSION_DEADLINE_S = 20.0
COMMAND_TIMEOUT_S = 10.0
EVIDENCE_SCHEMA = "ha-logbook-evidence/v1"
MAX_ITEM_ID_CHARS = 128
MAX_RUN_ID_CHARS = 128
MAX_SOURCE_CHARS = 128

# Home Assistant context identifiers are ULIDs: 26 Crockford base32 characters.
_CONTEXT_ID = re.compile(r"^[0-7][0-9A-HJKMNP-TV-Z]{25}$")
_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


class _LogbookFailure(Exception):
    """A classified Logbook collection failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _open_session(ha_url: str, ha_token: str) -> HaWebSocketSession:
    """Open one bounded authenticated session sharing the caller's deadline."""
    caller = current_deadline_monotonic()
    local_deadline = time.monotonic() + SESSION_DEADLINE_S
    deadline = local_deadline if caller is None else min(caller, local_deadline)
    remaining = max(0.0, deadline - time.monotonic())
    return HaWebSocketSession.connect(
        ha_url,
        ha_token,
        limits=TransportLimits(
            command_timeout_s=COMMAND_TIMEOUT_S,
            session_deadline_s=remaining,
        ),
        deadline_monotonic=deadline,
    )


def _bounded_text(value: Any, limit: int) -> str | None:
    """Return a clean, bounded string or None; never truncate silently."""
    if not isinstance(value, str) or not value or len(value) > limit:
        return None
    if value != value.strip() or any(
        character.isspace() and character in "\t\r\n" or ord(character) < 32 for character in value
    ):
        return None
    return value


def validate_context_id(value: Any, *, strict: bool = False) -> str | None:
    """Return the canonical context identifier or None when it is not one.

    Args:
        value: Candidate context identifier.

    Returns:
        The identifier when it is a well-formed ULID, otherwise None. A
        malformed value is never forwarded to the backend, because Home
        Assistant could resolve it to an unscoped read.
    """
    if not isinstance(value, str) or not value or not value.isascii():
        return None
    candidate = value if strict else value.strip()
    if not candidate or candidate != candidate.strip():
        return None
    candidate = candidate.upper()
    if not _CONTEXT_ID.fullmatch(candidate):
        return None
    return candidate


_QUOTED_SECRET = re.compile(
    r'((?:\\)?"(?:password|passwd|token|access_token|refresh_token|api_key|apikey|'
    r'client_secret|secret|authorization)(?:\\)?"\s*:\s*(?:\\)?")'
    r'(?:\\.|[^"\\])*'
    r'((?:\\)?")',
    re.IGNORECASE,
)


def _redact_structured_secrets(value: str) -> str:
    """Redact credential-shaped fields inside serialized JSON text.

    The key-aware redactor only sees object keys; a message that embeds JSON as
    a string would otherwise pass a quoted credential straight through.  Each
    structural quote may arrive bare or escaped, so credentials inside JSON
    that was itself serialized into an outer JSON string are covered too; the
    value terminator accepts an optional preceding escape for the same reason.
    """
    return _QUOTED_SECRET.sub(r"\1[REDACTED]\2", value)


def _bounded_sanitized(value: Any, limit: int) -> str | None:
    """Sanitize the complete value first, then bound it; never truncate a secret."""
    if not isinstance(value, str) or not value:
        return None
    cleaned = sanitize_response_data(_redact_structured_secrets(value))
    if not isinstance(cleaned, str):
        return None
    if len(cleaned) > limit:
        cleaned = cleaned[:limit]
    if any(ord(character) < 32 and character not in "" for character in cleaned):
        cleaned = "".join(character for character in cleaned if ord(character) >= 32)
    return cleaned or None


_IDENTIFIER = re.compile(r"^[A-Za-z0-9_.:-]+$")
_DOMAIN = re.compile(r"^[a-z0-9_]+$")


def _membership_label(entries: list[dict[str, Any]]) -> str:
    """Label the batch only as strongly as every retained row supports."""
    if not entries:
        return "NO_ENTRIES"
    echoes = [entry.get("context_echo") for entry in entries]
    if all(echo == "CONFIRMED" for echo in echoes):
        return "CONFIRMED_BY_UPSTREAM_CONTEXT_ID"
    if any(echo == "CONFIRMED" for echo in echoes):
        return "PARTIAL_UPSTREAM_CONTEXT_ECHO"
    return "QUALIFIED_BY_REQUEST_SCOPE"


_EPOCH = datetime(1970, 1, 1, tzinfo=UTC)


def _epoch_us(moment: datetime) -> int:
    """Return exact microseconds since the epoch, without float rounding."""
    return (moment - _EPOCH) // timedelta(microseconds=1)


def _within_window(raw_when: Any, start_utc: str, end_utc: str) -> bool:
    """Report whether the raw upstream instant lies inside the exact window.

    Both bounds are parsed once into aware instants and compared directly, so
    no display rounding can move a row across a boundary.
    """
    start = _parse_instant(start_utc)
    end = _parse_instant(end_utc)
    if start is None or end is None:
        return False
    if isinstance(raw_when, (int, float)) and not isinstance(raw_when, bool):
        # Exact rational comparison: ``Fraction(raw)`` is exact for a float and
        # ``Fraction(epoch_us, 1_000_000)`` is exact for the bound, so no
        # multiplication rounding can move a row across the boundary.
        if isinstance(raw_when, float) and (math.isnan(raw_when) or math.isinf(raw_when)):
            return False
        value = Fraction(raw_when)
        return Fraction(_epoch_us(start), 1_000_000) <= value <= Fraction(_epoch_us(end), 1_000_000)
    moment = _parse_instant(raw_when)
    if moment is None:
        return False
    return start <= moment <= end


def _bounded_identifier(value: Any, limit: int) -> str | None:
    """Return a bounded structural identifier, or None; never truncate."""
    if not isinstance(value, str) or not value or len(value) > limit:
        return None
    if not _IDENTIFIER.fullmatch(value):
        return None
    return value


_ISO_INSTANT = re.compile(
    r"^(?P<date>[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2})"
    r"(?:\.(?P<fraction>[0-9]{1,6}))?"
    r"(?P<offset>Z|[+-][0-9]{2}:[0-9]{2})$"
)


def _parse_instant(value: Any) -> datetime | None:
    """Parse one upstream timestamp into a timezone-aware instant, or None.

    The fractional field is validated on its own group, so offset digits can
    never be mistaken for precision, and a value finer than microseconds is
    rejected instead of being silently truncated.

    Args:
        value: A numeric epoch or an ISO string from the upstream response.

    Returns:
        The aware instant, or None when the value is not a representable one.
    """
    if isinstance(value, bool) or value is None:
        return None
    if isinstance(value, int):
        try:
            return datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if isinstance(value, float):
        if math.isnan(value) or math.isinf(value):
            return None
        try:
            return datetime.fromtimestamp(value, tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
    if not isinstance(value, str):
        return None
    match = _ISO_INSTANT.fullmatch(value)
    if match is None:
        return None
    base = match.group("date")
    fraction = match.group("fraction") or ""
    offset = match.group("offset")
    if offset != "Z":
        hours = int(offset[1:3])
        minutes = int(offset[4:6])
        if hours > 23 or minutes > 59:
            return None
        offset = f"{offset[0]}{hours:02d}:{minutes:02d}"
    else:
        offset = "+00:00"
    fraction = (fraction + "000000")[:6] if fraction else "000000"
    try:
        return datetime.fromisoformat(f"{base}.{fraction}{offset}")
    except ValueError:
        return None


def _parse_when(value: Any) -> str | None:
    """Return the normalized UTC display text for an upstream timestamp."""
    instant = _parse_instant(value)
    if instant is None:
        return None
    try:
        return instant.astimezone(UTC).isoformat()
    except (OverflowError, ValueError):
        return None


def _project_entry(entry: Any) -> dict[str, Any] | None:
    """Project one humanified Logbook entry; never echo free-form payloads."""
    if not isinstance(entry, dict):
        return None
    domain = entry.get("domain")
    if domain is not None and (
        not isinstance(domain, str)
        or not domain
        or len(domain) > MAX_DOMAIN_CHARS
        or not _DOMAIN.fullmatch(domain)
    ):
        return None
    if not isinstance(domain, str):
        domain = None
    entity_id = entry.get("entity_id")
    if entity_id is not None and (
        not isinstance(entity_id, str) or not _ENTITY_ID.fullmatch(entity_id)
    ):
        # A malformed row is not evidence, and it must not abort its siblings.
        return None
    context_id = entry.get("context_id")
    context_echo = "ABSENT"
    if context_id is not None:
        canonical_echo = validate_context_id(context_id, strict=True)
        if canonical_echo is None:
            return None
        context_id = canonical_echo
        context_echo = "CONFIRMED"
    # Structural projection only: free-form message/name/source text is the
    # one field class upstream can fill with arbitrary strings (including
    # credentials at arbitrary JSON-escaping depth), so it is omitted
    # fail-closed instead of carried through layered redaction. Causal
    # qualification needs identities, timestamps and provenance, not prose.
    # Upstream state-observation rows carry a state value while automation and
    # external event rows do not, so a bounded sanitized state plus a record
    # discriminator let a consumer qualify an observation identity without
    # importing arbitrary text.
    raw_state = entry.get("state")
    state_value = _bounded_sanitized(raw_state, 64)
    state_truncated = (
        state_value is not None and raw_state is not None and str(raw_state) != state_value
    )
    record_kind = "STATE_OBSERVATION" if state_value else "EVENT"
    return {
        "domain": domain,
        "entity_id": entity_id,
        "item_id": _bounded_identifier(entry.get("item_id"), MAX_ITEM_ID_CHARS),
        "run_id": _bounded_identifier(entry.get("run_id"), MAX_RUN_ID_CHARS),
        "context_id": context_id,
        "context_echo": context_echo,
        "when": _parse_when(entry.get("when")),
        "_raw_when": entry.get("when"),
        "state": state_value,
        "state_truncated": state_truncated,
        "record_kind": record_kind,
    }


def _validate_entity_allowlist(values: Any) -> list[str] | None:
    """Return the canonical exact entity allowlist, or None when inadmissible."""
    if not isinstance(values, list) or not values:
        return None
    if len(values) > MAX_LOGBOOK_ENTITIES:
        return None
    canonical: list[str] = []
    for value in values:
        if not isinstance(value, str) or not _ENTITY_ID.fullmatch(value):
            return None
        if len(value) > MAX_ENTITY_ID_CHARS:
            return None
        if value not in canonical:
            canonical.append(value)
    return canonical


_UTC_WINDOW = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}(?:\.[0-9]{1,6})?(?:Z|\+00:00)$"
)


def _validate_window(start_utc: Any, end_utc: Any) -> tuple[str, str] | None:
    """Return the canonical exact UTC window, or None when inadmissible."""
    parsed: list[datetime] = []
    for value in (start_utc, end_utc):
        if not isinstance(value, str) or not _UTC_WINDOW.fullmatch(value):
            return None
        try:
            moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except ValueError:
            return None
        if moment.tzinfo is None or moment.utcoffset() is None:
            return None
        parsed.append(moment)
    if parsed[0] >= parsed[1]:
        return None
    return start_utc, end_utc


def _validate_ha_url(ha_url: Any) -> bool:
    """Reject unusable configuration before any socket is opened."""
    if not isinstance(ha_url, str) or not ha_url:
        return False
    if any(character in ha_url for character in (" ", "\t", "\r", "\n")):
        return False
    if not (ha_url.startswith("http://") or ha_url.startswith("https://")):
        return False
    try:
        parsed = urlparse(ha_url)
        port = parsed.port
    except ValueError:
        return False
    # An explicit empty port (``host:``) is unusable configuration, while an
    # omitted port is fine.
    authority = parsed.netloc.rsplit("@", 1)[-1]
    if port is None and authority.endswith(":"):
        return False
    return parsed.hostname is not None


def _request(
    session: HaWebSocketSession,
    payload: dict[str, Any],
) -> list[dict[str, Any] | None]:
    """Execute one logbook query and return projections with rejected slots."""
    raw = session.request(LOGBOOK_COMMAND, payload)
    if not isinstance(raw, list):
        raise _LogbookFailure("LOGBOOK_MALFORMED", "logbook/get_events did not return a list")
    if len(raw) > MAX_LOGBOOK_EVENTS:
        raise _LogbookFailure(
            "LOGBOOK_OVERSIZED", f"logbook response exceeds {MAX_LOGBOOK_EVENTS} entries"
        )
    return [_project_entry(entry) for entry in raw]


def _run_collection(
    ha_url: str,
    ha_token: str,
    payload_factory: Callable[[HaWebSocketSession], dict[str, Any]],
) -> dict[str, Any]:
    """Shared transport/error handling for both Logbook query modes."""
    if not ha_token or not _validate_ha_url(ha_url):
        return {"success": False, "error_code": "CONFIG_ERROR"}
    session: HaWebSocketSession | None = None
    try:
        session = _open_session(ha_url, ha_token)
        return payload_factory(session)
    except WebSocketAuthError:
        return {"success": False, "error_code": "LOGBOOK_UNAUTHORIZED"}
    except WebSocketDeadlineError:
        return {"success": False, "error_code": "LOGBOOK_DEADLINE_EXCEEDED"}
    except WebSocketOversizedError:
        return {"success": False, "error_code": "LOGBOOK_OVERSIZED"}
    except WebSocketRemoteError as exc:
        if exc.remote_code == "unauthorized":
            return {"success": False, "error_code": "LOGBOOK_UNAUTHORIZED"}
        return {"success": False, "error_code": "LOGBOOK_UNAVAILABLE"}
    except (WebSocketProtocolError,):
        return {"success": False, "error_code": "LOGBOOK_MALFORMED"}
    except WebSocketTransportError:
        return {"success": False, "error_code": "LOGBOOK_UNAVAILABLE"}
    except _LogbookFailure as failure:
        return {"success": False, "error_code": failure.code}
    finally:
        if session is not None:
            session.close()


def collect_logbook_entity_events(
    ha_url: str,
    ha_token: str,
    start_utc: str,
    end_utc: str,
    entity_ids: list[str],
) -> dict[str, Any]:
    """Collect bounded Logbook events for an exact entity-scoped UTC window.

    Args:
        ha_url: Home Assistant base URL.
        ha_token: Home Assistant access token of the intended credential class.
        start_utc: Exact timezone-aware ISO start of the window.
        end_utc: Exact timezone-aware ISO end of the window.
        entity_ids: One to ``MAX_LOGBOOK_ENTITIES`` exact entity identifiers.

    Returns:
        A structured result with the bounded entry projection and its scope, or
        a typed failure code.
    """
    if isinstance(entity_ids, list) and len(entity_ids) > MAX_LOGBOOK_ENTITIES:
        return {"success": False, "error_code": "LOGBOOK_TOO_MANY_ENTITIES"}
    entities = _validate_entity_allowlist(entity_ids)
    if entities is None:
        return {"success": False, "error_code": "INVALID_ARGUMENTS"}
    window = _validate_window(start_utc, end_utc)
    if window is None:
        return {"success": False, "error_code": "INVALID_WINDOW"}
    start_utc, end_utc = window

    def collect(session: HaWebSocketSession) -> dict[str, Any]:
        raw_entries = _request(
            session,
            {"start_time": start_utc, "end_time": end_utc, "entity_ids": entities},
        )
        allowed = set(entities)
        entries = []
        excluded_scope = 0
        rejected_rows = 0
        for entry in raw_entries:
            if entry is None:
                rejected_rows += 1
                continue
            entity_id = entry.get("entity_id")
            if entity_id is None or entity_id not in allowed:
                excluded_scope += 1
                continue
            if not _within_window(entry.get("_raw_when"), start_utc, end_utc):
                excluded_scope += 1
                continue
            entry.pop("_raw_when", None)
            entries.append(entry)
        return {
            "success": True,
            "evidence": {
                "schema": EVIDENCE_SCHEMA,
                "mode": "ENTITY_SCOPED",
                "requested_utc_window": {"start_utc": start_utc, "end_utc": end_utc},
                "entity_scope": entities,
                "entries": entries,
                "excluded_entries": excluded_scope,
                "rejected_rows": rejected_rows,
                "coverage": "LOGBOOK_HUMANIFIED_EVENTS_ONLY",
                "note": (
                    "the Logbook is not a complete Recorder read; continuous "
                    "sensors and some events are omitted"
                ),
            },
        }

    return _run_collection(ha_url, ha_token, collect)


def collect_logbook_context_events(
    ha_url: str,
    ha_token: str,
    start_utc: str,
    end_utc: str,
    context_id: str,
    allowed_entity_ids: list[str],
) -> dict[str, Any]:
    """Collect bounded Logbook events for one exact context.

    The context identifier must be an explicit, well-formed ULID that the
    caller obtained from authoritative evidence (for example a trace run). A
    malformed identifier is rejected before any I/O so it can never degrade
    into an unscoped Logbook read. Rows that echo a different context id are
    excluded. Retained rows that echo are confirmed directly; retained rows
    without an echo are qualified only by the request scope, and the batch is
    labelled accordingly so the two are never conflated.
    Because Home Assistant does not intersect a context query with entity
    selectors, entries are additionally filtered against the caller's allowed
    entity names.

    Args:
        ha_url: Home Assistant base URL.
        ha_token: Home Assistant access token of the intended credential class.
        start_utc: Exact timezone-aware ISO start of the window.
        end_utc: Exact timezone-aware ISO end of the window.
        context_id: Exact ULID context identifier from authoritative evidence.
        allowed_entity_ids: Entity identifiers the caller is authorized to see.

    Returns:
        A structured result carrying the qualified context membership and the
        bounded projection, or a typed failure code.
    """
    canonical = validate_context_id(context_id)
    if canonical is None:
        return {"success": False, "error_code": "INVALID_CONTEXT_ID"}
    allowed = _validate_entity_allowlist(allowed_entity_ids)
    if allowed is None:
        return {"success": False, "error_code": "INVALID_ARGUMENTS"}
    window = _validate_window(start_utc, end_utc)
    if window is None:
        return {"success": False, "error_code": "INVALID_WINDOW"}
    start_utc, end_utc = window

    def collect(session: HaWebSocketSession) -> dict[str, Any]:
        entries = _request(
            session,
            {"start_time": start_utc, "end_time": end_utc, "context_id": canonical},
        )
        # Context-scoped queries are not entity-bounded upstream, so the
        # authorization filter is applied to what is returned.
        allowed_set = set(allowed)
        filtered = []
        excluded_conflict = 0
        excluded_scope = 0
        rejected_rows = 0
        for entry in entries:
            if entry is None:
                rejected_rows += 1
                continue
            entry_context = entry.get("context_id")
            if entry_context is not None and entry_context != canonical:
                # Upstream echoed a different context: the row is not evidence
                # for the requested one.
                excluded_conflict += 1
                continue
            entity_id = entry.get("entity_id")
            if entity_id is None or entity_id not in allowed_set:
                excluded_scope += 1
                continue
            if not _within_window(entry.get("_raw_when"), start_utc, end_utc):
                excluded_scope += 1
                continue
            entry.pop("_raw_when", None)
            filtered.append(entry)
        return {
            "success": True,
            "evidence": {
                "schema": EVIDENCE_SCHEMA,
                "mode": "CONTEXT_SCOPED",
                "requested_utc_window": {"start_utc": start_utc, "end_utc": end_utc},
                "requested_context_id": canonical,
                "context_membership": _membership_label(filtered),
                "authorization_scope": "EXACT_ENTITY_ONLY",
                "excluded_context_conflicts": excluded_conflict,
                "membership_note": (
                    "membership is derived from the echoed context_id when the "
                    "upstream row provides one, and from the qualified request "
                    "scope otherwise; the batch is confirmed only when every "
                    "retained row echoes it. Membership never proves that a "
                    "specific action executed."
                ),
                "entity_scope": sorted(allowed),
                "entries": filtered,
                "excluded_entries": excluded_scope,
                "rejected_rows": rejected_rows,
                "coverage": "LOGBOOK_HUMANIFIED_EVENTS_ONLY",
            },
        }

    return _run_collection(ha_url, ha_token, collect)
