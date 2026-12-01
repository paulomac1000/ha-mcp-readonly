"""Bounded, value-free Repairs evidence from Home Assistant's official WebSocket API.

The only upstream command used here is ``repairs/list_issues``. It reports
active, non-hidden issues; an empty result is therefore evidence about that
scope only, never proof that an integration has no problems. The projection
keeps issue identity and severity, and deliberately drops translation
placeholders, issue data and every other free-form field.
"""

from __future__ import annotations

import hashlib
import json
import logging
import re
import time
from datetime import datetime
from typing import Any
from urllib.parse import urlparse

from tools.invocation import current_deadline_monotonic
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

_LOGGER = logging.getLogger(__name__)

REPAIRS_COMMAND = "repairs/list_issues"
MAX_REPAIRS_ISSUES = 50
MAX_DOMAIN_CHARS = 64
MAX_ISSUE_ID_CHARS = 128
MAX_CREATED_CHARS = 64
KNOWN_SEVERITIES = frozenset({"critical", "error", "warning"})
SESSION_DEADLINE_S = 20.0
COMMAND_TIMEOUT_S = 10.0
EVIDENCE_SCHEMA = "ha-repairs-evidence/v1"


class _RepairsFailure(Exception):
    """A classified Repairs collection failure."""

    def __init__(self, code: str, message: str) -> None:
        super().__init__(message)
        self.code = code
        self.message = message


def _open_session(ha_url: str, ha_token: str) -> HaWebSocketSession:
    """Open one bounded authenticated session, sharing the caller's deadline."""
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


_DOMAIN_ID = re.compile(r"^[a-z0-9_]+$")
_ISSUE_ID = re.compile(r"^[A-Za-z0-9_.:-]+$")
_TIMESTAMP = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}T[0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:Z|[+-][0-9]{2}:[0-9]{2})$"
)


def _bounded_text(value: Any, limit: int, pattern: re.Pattern[str]) -> str | None:
    """Return a short identifier matching its allowlist, or None.

    Identities are never truncated or rewritten: a value outside the allowlist
    (including Unicode bidi overrides and control characters) is rejected.
    """
    if not isinstance(value, str) or not value or len(value) > limit:
        return None
    if not pattern.fullmatch(value):
        return None
    return value


def _valid_offset(value: str) -> bool:
    """Reject offsets whose minute field is out of range before parsing normalizes them."""
    return int(value[1:3]) <= 23 and int(value[4:6]) <= 59


def _project_issue(issue: Any) -> dict[str, Any] | None:
    """Project one official issue into the bounded, value-free evidence shape."""
    if not isinstance(issue, dict):
        raise _RepairsFailure("REPAIRS_MALFORMED", "repairs issue is not an object")
    domain = _bounded_text(issue.get("domain"), MAX_DOMAIN_CHARS, _DOMAIN_ID)
    issue_id = _bounded_text(issue.get("issue_id"), MAX_ISSUE_ID_CHARS, _ISSUE_ID)
    if domain is None or issue_id is None:
        raise _RepairsFailure("REPAIRS_MALFORMED", "repairs issue lacks a bounded identity")
    severity = issue.get("severity")
    if not isinstance(severity, str) or severity not in KNOWN_SEVERITIES:
        severity = "UNKNOWN"
    created = issue.get("created")
    if not isinstance(created, str) or len(created) > MAX_CREATED_CHARS:
        created = None
    elif not _TIMESTAMP.fullmatch(created):
        created = None
    else:
        try:
            parsed = datetime.fromisoformat(created.replace("Z", "+00:00"))
        except ValueError:
            created = None
        else:
            offset = parsed.utcoffset()
            if offset is None or not (-(24 * 60) < offset.total_seconds() / 60 < 24 * 60):
                created = None
            elif created[-6] in "+-" and not _valid_offset(created[-6:]):
                created = None
    return {
        "domain": domain,
        "issue_id": issue_id,
        "severity": severity,
        "created": created,
        "ignored": issue.get("ignored") is True,
        "is_fixable": issue.get("is_fixable") is True,
    }


def collect_repairs_evidence(ha_url: str, ha_token: str) -> dict[str, Any]:
    """Collect bounded Repairs evidence through the shared WebSocket transport.

    Args:
        ha_url: Home Assistant base URL.
        ha_token: Home Assistant access token of the intended credential class.

    Returns:
        A structured result with ``success``, a value-free ``issues`` list, a
        coverage status and a stable evidence digest, or a typed failure code.
    """
    if not ha_url or not ha_token:
        return {"success": False, "error_code": "CONFIG_ERROR"}
    # urlparse strips leading whitespace and removes tabs, so validate the raw
    # string before parsing: the transport's URL builder does neither.
    if any(character in ha_url for character in (" ", "\t", "\r", "\n")) or not (
        ha_url.startswith("http://") or ha_url.startswith("https://")
    ):
        return {"success": False, "error_code": "CONFIG_ERROR"}
    try:
        parsed_url = urlparse(ha_url)
    except ValueError:
        return {"success": False, "error_code": "CONFIG_ERROR"}
    if parsed_url.scheme not in {"http", "https"} or parsed_url.hostname is None:
        # The shared transport's URL builder is case-sensitive and reads the
        # port eagerly, so reject both here before any socket is opened.
        return {"success": False, "error_code": "CONFIG_ERROR"}
    try:
        port = parsed_url.port
    except ValueError:
        return {"success": False, "error_code": "CONFIG_ERROR"}
    authority = parsed_url.netloc.rsplit("@", 1)[-1]
    if port is None and authority.endswith(":"):
        return {"success": False, "error_code": "CONFIG_ERROR"}
    session: HaWebSocketSession | None = None
    try:
        session = _open_session(ha_url, ha_token)
        payload = session.request(REPAIRS_COMMAND)
        if not isinstance(payload, dict) or not isinstance(payload.get("issues"), list):
            raise _RepairsFailure("REPAIRS_MALFORMED", "repairs/list_issues returned no issue list")
        raw_issues = payload["issues"]
        if len(raw_issues) > MAX_REPAIRS_ISSUES:
            raise _RepairsFailure(
                "REPAIRS_OVERSIZED", f"repairs issue list exceeds {MAX_REPAIRS_ISSUES} entries"
            )
        issues = [_project_issue(issue) for issue in raw_issues]
        evidence = {
            "schema": EVIDENCE_SCHEMA,
            "source": "HA_WEBSOCKET_REPAIRS_API",
            "command": REPAIRS_COMMAND,
            "status": "REPAIRS_COLLECTED" if issues else "REPAIRS_EMPTY_ACTIVE",
            "coverage": "ACTIVE_NON_HIDDEN_ISSUES_ONLY",
            "note": (
                "an empty list proves only that no active, non-hidden issue was "
                "reported by this source at this instant"
            ),
            "issues": issues,
        }
        digest_input = json.dumps(evidence, sort_keys=True, separators=(",", ":"))
        evidence["evidence_digest"] = (
            "sha256:" + hashlib.sha256(digest_input.encode("utf-8")).hexdigest()
        )
        return {"success": True, "evidence": evidence}
    except WebSocketAuthError:
        return {"success": False, "error_code": "REPAIRS_UNAUTHORIZED"}
    except WebSocketDeadlineError:
        return {"success": False, "error_code": "REPAIRS_DEADLINE_EXCEEDED"}
    except WebSocketRemoteError as exc:
        if exc.remote_code == "unauthorized":
            return {"success": False, "error_code": "REPAIRS_UNAUTHORIZED"}
        if exc.remote_code in {"unknown_command", "not_found"}:
            return {"success": False, "error_code": "REPAIRS_UNAVAILABLE"}
        return {"success": False, "error_code": "REPAIRS_MALFORMED"}
    except WebSocketOversizedError:
        return {"success": False, "error_code": "REPAIRS_OVERSIZED"}
    except WebSocketProtocolError:
        return {"success": False, "error_code": "REPAIRS_MALFORMED"}
    except WebSocketTransportError:
        return {"success": False, "error_code": "REPAIRS_UNAVAILABLE"}
    except _RepairsFailure as failure:
        return {"success": False, "error_code": failure.code}
    except Exception as exc:
        _LOGGER.warning("repairs collection failed: %s", type(exc).__name__)
        return {"success": False, "error_code": "REPAIRS_UNAVAILABLE"}
    finally:
        if session is not None:
            session.close()
