"""Bounded Logbook evidence for qualified causal correlation (issue #53).

Home Assistant's ``logbook/get_events`` accepts an exact UTC window plus either
entity selectors (``entity_ids``/``device_ids``) or an exact ``context_id`` —
never both. The context-scoped query proves that the returned observations
belong to that context within the qualified API scope, even though the
humanified response does not echo the identifier back.

This module keeps that distinction explicit: membership is evidence about the
request scope, not proof that a specific action executed, and it never lets a
malformed context identifier degrade into an unscoped read.
"""

from __future__ import annotations

import re
import time
from collections.abc import Callable
from datetime import UTC, datetime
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


def validate_context_id(value: Any) -> str | None:
    """Return the canonical context identifier or None when it is not one.

    Args:
        value: Candidate context identifier.

    Returns:
        The identifier when it is a well-formed ULID, otherwise None. A
        malformed value is never forwarded to the backend, because Home
        Assistant could resolve it to an unscoped read.
    """
    if not isinstance(value, str) or not value:
        return None
    candidate = value.strip()
    if not candidate or not candidate.isascii():
        return None
    candidate = candidate.upper()
    if not _CONTEXT_ID.fullmatch(candidate):
        return None
    return candidate


def _bounded_sanitized(value: Any, limit: int) -> str | None:
    """Sanitize the complete value first, then bound it; never truncate a secret."""
    if not isinstance(value, str) or not value:
        return None
    cleaned = sanitize_response_data(value)
    if not isinstance(cleaned, str):
        return None
    if len(cleaned) > limit:
        cleaned = cleaned[:limit]
    if any(ord(character) < 32 and character not in "" for character in cleaned):
        cleaned = "".join(character for character in cleaned if ord(character) >= 32)
    return cleaned or None


def _parse_when(value: Any) -> str | None:
    """Return a normalized UTC ISO timestamp, or None.

    Home Assistant's Logbook WebSocket command is requested with
    ``timestamp=True``, so real entries carry a numeric epoch value; some
    versions also render an ISO string. Anything else is not an instant.
    """
    if isinstance(value, bool):
        return None
    if isinstance(value, (int, float)):
        try:
            parsed = datetime.fromtimestamp(float(value), tz=UTC)
        except (OverflowError, OSError, ValueError):
            return None
        return parsed.isoformat()
    if not isinstance(value, str) or not value or len(value) > 64:
        return None
    try:
        parsed = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except ValueError:
        return None
    if parsed.tzinfo is None or parsed.utcoffset() is None:
        return None
    return parsed.astimezone(UTC).isoformat()


def _project_entry(entry: Any) -> dict[str, Any] | None:
    """Project one humanified Logbook entry; never echo free-form payloads."""
    if not isinstance(entry, dict):
        raise _LogbookFailure("LOGBOOK_MALFORMED", "logbook entry is not an object")
    domain = entry.get("domain")
    if not isinstance(domain, str) or not domain or len(domain) > MAX_DOMAIN_CHARS:
        domain = None
    entity_id = entry.get("entity_id")
    if not isinstance(entity_id, str) or not _ENTITY_ID.fullmatch(entity_id):
        entity_id = None
    when = _parse_when(entry.get("when"))
    return {
        "domain": domain,
        "entity_id": entity_id,
        "name": _bounded_sanitized(entry.get("name"), MAX_NAME_CHARS),
        "when": when,
        "message": _bounded_sanitized(entry.get("message"), MAX_MESSAGE_CHARS),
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


def _validate_window(start_utc: Any, end_utc: Any) -> tuple[str, str] | None:
    """Return the canonical exact UTC window, or None when inadmissible."""
    parsed: list[datetime] = []
    for value in (start_utc, end_utc):
        if not isinstance(value, str) or not value:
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
        parsed.port
    except ValueError:
        return False
    return parsed.hostname is not None


def _request(
    session: HaWebSocketSession,
    payload: dict[str, Any],
) -> list[dict[str, Any]]:
    """Execute one logbook query and validate the response envelope."""
    raw = session.request(LOGBOOK_COMMAND, payload)
    if not isinstance(raw, list):
        raise _LogbookFailure("LOGBOOK_MALFORMED", "logbook/get_events did not return a list")
    if len(raw) > MAX_LOGBOOK_EVENTS:
        raise _LogbookFailure(
            "LOGBOOK_OVERSIZED", f"logbook response exceeds {MAX_LOGBOOK_EVENTS} entries"
        )
    projected = [_project_entry(entry) for entry in raw]
    return [entry for entry in projected if entry is not None]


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
        entries = _request(
            session,
            {"start_time": start_utc, "end_time": end_utc, "entity_ids": entities},
        )
        return {
            "success": True,
            "evidence": {
                "schema": EVIDENCE_SCHEMA,
                "mode": "ENTITY_SCOPED",
                "requested_utc_window": {"start_utc": start_utc, "end_utc": end_utc},
                "entity_scope": entities,
                "entries": entries,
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
    allow_domain_scope: bool = False,
) -> dict[str, Any]:
    """Collect bounded Logbook events proven to belong to one exact context.

    The context identifier must be an explicit, well-formed ULID that the
    caller obtained from authoritative evidence (for example a trace run). A
    malformed identifier is rejected before any I/O so it can never degrade
    into an unscoped Logbook read. Because Home Assistant does not intersect a
    context query with entity selectors, entries are additionally filtered
    against the caller's allowed entity names.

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
        allowed_domains = {entity_id.split(".", 1)[0] for entity_id in allowed_set}
        filtered = []
        for entry in entries:
            entity_id = entry.get("entity_id")
            if isinstance(entity_id, str):
                if entity_id in allowed_set:
                    filtered.append(entry)
                continue
            # Home Assistant's humanified rows may omit the entity id. A row
            # without a subject can only be authorized at domain granularity,
            # which the caller must opt into explicitly; otherwise it is
            # dropped rather than exposing another entity's text.
            if not allow_domain_scope:
                continue
            domain = entry.get("domain")
            if domain is None or allowed_domains != {domain}:
                continue
            filtered.append(entry)
        return {
            "success": True,
            "evidence": {
                "schema": EVIDENCE_SCHEMA,
                "mode": "CONTEXT_SCOPED",
                "requested_utc_window": {"start_utc": start_utc, "end_utc": end_utc},
                "requested_context_id": canonical,
                "context_membership": "QUALIFIED_BY_REQUEST_SCOPE",
                "authorization_scope": "ENTITY_AND_APPROVED_DOMAIN"
                if allow_domain_scope
                else "EXACT_ENTITY_ONLY",
                "membership_note": (
                    "upstream filters by context_id_bin; the humanified response "
                    "does not echo the identifier, so membership is evidence "
                    "about the qualified query scope, not proof of an action"
                ),
                "entity_scope": sorted(allowed),
                "entries": filtered,
                "excluded_entries": len(entries) - len(filtered),
                "coverage": "LOGBOOK_HUMANIFIED_EVENTS_ONLY",
            },
        }

    return _run_collection(ha_url, ha_token, collect)
