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
from typing import Any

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
SESSION_DEADLINE_S = 20.0
COMMAND_TIMEOUT_S = 10.0
EVIDENCE_SCHEMA = "ha-logbook-evidence/v1"

# Home Assistant context identifiers are ULIDs: 26 Crockford base32 characters.
_CONTEXT_ID = re.compile(r"^[0-9A-HJKMNP-TV-Z]{26}$")
_ENTITY_ID = re.compile(r"^[a-z0-9_]+\.[a-z0-9_]+$")


class _LogbookFailure(Exception):
    """A classified Logbook collection failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _open_session(ha_url: str, ha_token: str) -> HaWebSocketSession:
    """Open one bounded authenticated session sharing the caller's deadline."""
    deadline = current_deadline_monotonic()
    remaining = None if deadline is None else max(0.0, deadline - time.monotonic())
    session_deadline = (
        SESSION_DEADLINE_S if remaining is None else min(SESSION_DEADLINE_S, remaining)
    )
    return HaWebSocketSession.connect(
        ha_url,
        ha_token,
        limits=TransportLimits(
            command_timeout_s=COMMAND_TIMEOUT_S,
            session_deadline_s=session_deadline,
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
    candidate = value.strip().upper()
    if not _CONTEXT_ID.fullmatch(candidate):
        return None
    return candidate


def _project_entry(entry: Any) -> dict[str, Any] | None:
    """Project one humanified Logbook entry; never echo free-form payloads."""
    if not isinstance(entry, dict):
        raise _LogbookFailure("LOGBOOK_MALFORMED", "logbook entry is not an object")
    domain = entry.get("domain")
    if not isinstance(domain, str) or not domain or len(domain) > MAX_DOMAIN_CHARS:
        domain = None
    name = entry.get("name")
    if not isinstance(name, str) or len(name) > MAX_NAME_CHARS:
        name = None
    when = entry.get("when")
    if not isinstance(when, str) or len(when) > 64:
        when = None
    message = entry.get("message")
    if isinstance(message, str):
        if len(message) > MAX_MESSAGE_CHARS:
            message = message[:MAX_MESSAGE_CHARS]
        message = sanitize_response_data(message)
    else:
        message = None
    return {
        "domain": domain,
        "name": name,
        "when": when,
        "message": message,
    }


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
    if not ha_url or not ha_token:
        return {"success": False, "error_code": "CONFIG_ERROR"}
    if not (ha_url.startswith("http://") or ha_url.startswith("https://")):
        return {"success": False, "error_code": "CONFIG_ERROR"}
    if any(character in ha_url for character in (" ", "\t", "\r", "\n")):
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
    if not isinstance(entity_ids, list) or not entity_ids:
        return {"success": False, "error_code": "INVALID_ARGUMENTS"}
    if len(entity_ids) > MAX_LOGBOOK_ENTITIES:
        return {"success": False, "error_code": "LOGBOOK_TOO_MANY_ENTITIES"}
    entities: list[str] = []
    for entity_id in entity_ids:
        if not isinstance(entity_id, str) or not _ENTITY_ID.fullmatch(entity_id):
            return {"success": False, "error_code": "INVALID_ARGUMENTS"}
        if entity_id not in entities:
            entities.append(entity_id)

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
    allowed = {entity_id for entity_id in allowed_entity_ids if isinstance(entity_id, str)}

    def collect(session: HaWebSocketSession) -> dict[str, Any]:
        entries = _request(
            session,
            {"start_time": start_utc, "end_time": end_utc, "context_id": canonical},
        )
        # Context-scoped queries are not entity-bounded upstream, so the
        # authorization filter is applied to what is returned.
        filtered = [
            entry
            for entry in entries
            if entry.get("domain") is not None
            and any(entity_id.startswith(f"{entry['domain']}.") for entity_id in allowed)
        ]
        return {
            "success": True,
            "evidence": {
                "schema": EVIDENCE_SCHEMA,
                "mode": "CONTEXT_SCOPED",
                "requested_utc_window": {"start_utc": start_utc, "end_utc": end_utc},
                "requested_context_id": canonical,
                "context_membership": "QUALIFIED_BY_REQUEST_SCOPE",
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
