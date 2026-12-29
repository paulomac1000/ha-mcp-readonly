"""Final response redaction for all model-visible operation results."""

from __future__ import annotations

import re
from typing import Any

from tools.utils import _is_trusted_provenance_child, sanitize_log_line

REDACTED = "[REDACTED]"
_CAMEL_ACRONYM_BOUNDARY = re.compile(r"(?<=[A-Z])(?=[A-Z][a-z])")
_CAMEL_WORD_BOUNDARY = re.compile(r"(?<=[a-z0-9])(?=[A-Z])")
_NORMALIZE_KEY = re.compile(r"[^a-z0-9]+")
_SENSITIVE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "pwd",
        "token",
        "access_token",
        "refresh_token",
        "id_token",
        "api_key",
        "apikey",
        "api_token",
        "secret",
        "client_secret",
        "private_key",
        "authorization",
        "cookie",
        "set_cookie",
        "credential",
        "credentials",
        "ssid",
    }
)
_SENSITIVE_SUFFIXES = (
    "_password",
    "_passwd",
    "_token",
    "_secret",
    "_api_key",
    "_private_key",
    "_credential",
    "_credentials",
    "_cookie",
)


def _normalized_key(value: object) -> str:
    raw = str(value).strip()
    raw = _CAMEL_ACRONYM_BOUNDARY.sub("_", raw)
    raw = _CAMEL_WORD_BOUNDARY.sub("_", raw)
    return _NORMALIZE_KEY.sub("_", raw.casefold()).strip("_")


def _is_sensitive_key(value: object) -> bool:
    key = _normalized_key(value)
    return key in _SENSITIVE_KEYS or any(key.endswith(suffix) for suffix in _SENSITIVE_SUFFIXES)


def sanitize_response_data(
    value: Any,
    _depth: int = 0,
    _in_trusted: bool = False,
    trusted_provenance: bool = False,
) -> Any:
    """Recursively remove credential-bearing fields and sanitize free-form strings.

    Key-aware redaction runs before string-pattern sanitization. This prevents a
    secret stored as a plain value under a field such as ``password`` or
    ``refresh_token`` from bypassing regexes that only see the value itself.

    Trusted provenance entries follow the SAME schema-bound policy as the
    utils sanitizer (see tools.utils._is_trusted_provenance_child): only the
    top-level ``inputs_source`` container of the automation tools, with every
    value in the closed label enum, keeps its labels; everything else stays
    fully protected. ``trusted_provenance`` is the explicit application
    producer/dispatcher gate (see tools.utils.is_trusted_provenance_operation);
    generic calls never enable it.
    """
    if isinstance(value, str):
        return sanitize_log_line(value)
    if isinstance(value, dict):
        out: dict[Any, Any] = {}
        for key, item in value.items():
            key_str = key if isinstance(key, str) else str(key)
            child_trusted = _is_trusted_provenance_child(
                key_str, item, _depth, _in_trusted, trusted_provenance
            )
            if _is_sensitive_key(key) and not (child_trusted or _in_trusted):
                out[key] = REDACTED
            else:
                out[key] = sanitize_response_data(
                    item, _depth + 1, child_trusted, trusted_provenance
                )
        return out
    if isinstance(value, list):
        return [
            sanitize_response_data(item, _depth + 1, _in_trusted, trusted_provenance)
            for item in value
        ]
    if isinstance(value, tuple):
        return tuple(
            sanitize_response_data(item, _depth + 1, _in_trusted, trusted_provenance)
            for item in value
        )
    return value
