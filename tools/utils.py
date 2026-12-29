"""
Shared Utilities for MCP Tools

Provides common functionality used across all tools:
- HTTP client for Home Assistant API with retry logic
- Registry file loading with caching and blocklist
- Log sanitization (security -- prevents token/credential leaks)
- Common helper functions

CHANGES vs original:
- Added BLOCKED_REGISTRIES frozenset (security)
- Added sanitize_log_line() (security)
- Added get_registry_cache_stats() (observability)
- Enhanced load_registry() with blocklist + hit/miss counters
- Added invalidate_registry_cache() for manual invalidation
- All existing public functions preserved -- zero breaking changes
"""

import ipaddress
import json
import logging
import os
import re
import socket
import subprocess
import threading
import time
from datetime import datetime
from email.message import Message
from pathlib import Path
from typing import Any, cast
from urllib.parse import urlencode, urlparse

import requests
import yaml

logger = logging.getLogger(__name__)

# =============================================================================
# CONFIGURATION
# =============================================================================

_REGISTRY_CACHE: dict[str, tuple[Any, float]] = {}
_REGISTRY_TTL = 300  # seconds -- 5 minutes

_REGISTRY_CACHE_STATS: dict[str, int] = {"hits": 0, "misses": 0, "blocked": 0}
_CACHE_LOCK = threading.Lock()

# =============================================================================
# SECURITY: BLOCKED REGISTRIES
# =============================================================================

BLOCKED_REGISTRIES = frozenset(
    {
        "auth",
        "auth_provider.homeassistant",
        "onboarding",
    }
)
"""Registry names that must never be loaded or returned to AI agents.
These contain credentials, password hashes, and auth tokens."""

# =============================================================================
# SECURITY: LOG SANITIZATION
# =============================================================================

_SENSITIVE_PATTERNS: list[tuple[re.Pattern[str], str]] = [
    # JWT must come before Bearer (JWT is a superset pattern)
    (
        re.compile(r"eyJ[A-Za-z0-9_\-]{10,}\.eyJ[A-Za-z0-9_\-]{10,}\.[A-Za-z0-9_\-]+"),
        "[JWT_REDACTED]",
    ),
    (re.compile(r"Bearer\s+[A-Za-z0-9._~+/=\-]+"), "Bearer [REDACTED]"),
    (re.compile(r"(?i)\b(password|passwd|pwd)\s*[=:]\s*\S+"), r"\1=[REDACTED]"),
    (
        re.compile(r"(?i)\b(token|access_token|refresh_token)\s*[=:]\s*\S+"),
        r"\1=[REDACTED]",
    ),
    (re.compile(r"(?i)\b(api_key|apikey|api-key)\s*[=:]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"(?i)\b(secret|client_secret)\s*[=:]\s*\S+"), r"\1=[REDACTED]"),
    (re.compile(r"\b\d{1,3}\.\d{1,3}\.\d{1,3}\.\d{1,3}\b"), "[IP_REDACTED]"),
]


def sanitize_log_line(line: str) -> str:
    """
    Remove sensitive data from a log line before returning to AI agents.

    Redacts: JWTs, Bearer tokens, passwords, tokens, API keys, secrets,
    and IPv4 addresses.

    This function is designed to be called at the output boundary -- just
    before log content is serialised into a tool response.
    """
    for pattern, replacement in _SENSITIVE_PATTERNS:
        line = pattern.sub(replacement, line)
    return line


def get_registry_cache_stats() -> dict[str, Any]:
    """
    Return cache hit / miss / blocked statistics for monitoring.

    Useful for verifying the 70%+ hit rate target in production.
    """
    with _CACHE_LOCK:
        total = _REGISTRY_CACHE_STATS["hits"] + _REGISTRY_CACHE_STATS["misses"]
        hit_rate = (_REGISTRY_CACHE_STATS["hits"] / total * 100) if total > 0 else 0.0
        return {
            "hits": _REGISTRY_CACHE_STATS["hits"],
            "misses": _REGISTRY_CACHE_STATS["misses"],
            "blocked": _REGISTRY_CACHE_STATS["blocked"],
            "total": total,
            "hit_rate_percent": round(hit_rate, 1),
            "cached_keys": len(_REGISTRY_CACHE),
        }


# =============================================================================
# HTTP CLIENT
# =============================================================================


class HostnameResolutionTimeout(TimeoutError):
    """The resolver did not answer within the caller's budget."""


# ``socket.getaddrinfo`` cannot be interrupted. A stalled resolver would otherwise
# hold the calling worker thread (and its bounded-executor permit) indefinitely.
_HOSTNAME_RESOLUTION_TIMEOUT_S = 5.0

# A stalled lookup cannot be cancelled: it keeps its thread until the system
# resolver gives up. This caps how many such lookups may be alive at once, so
# repeated stalls cannot accumulate threads without limit.
_HOSTNAME_RESOLVER_SLOTS = 8
_resolver_slots = threading.BoundedSemaphore(_HOSTNAME_RESOLVER_SLOTS)

_AddressInfo = tuple[int, int, int, str, tuple[str, int] | tuple[str, int, int, int]]


def resolve_addresses(host: str, port: int | None, timeout: float) -> list[_AddressInfo]:
    """Resolve a hostname with a deadline.

    The lookup runs on a throwaway daemon thread. When the resolver stalls, the
    caller gets its deadline back and the worker thread it occupies is released;
    the abandoned lookup cannot keep an executor permit or block interpreter exit.

    Args:
        host: Hostname or literal address to resolve.
        port: Service port, passed through to the resolver.
        timeout: Maximum seconds to wait for an answer.

    Returns:
        The ``getaddrinfo`` entries for stream sockets.

    At most ``_HOSTNAME_RESOLVER_SLOTS`` lookups may be in flight. A caller that
    finds no free slot fails fast with the timeout instead of adding another
    thread that would stay alive for as long as the resolver stalls.

    Raises:
        HostnameResolutionTimeout: No answer arrived within ``timeout``, or no
            resolver slot was free.
        OSError: The resolver failed for the usual name-service reasons.
    """
    answers: list[list[_AddressInfo]] = []
    failures: list[OSError | UnicodeError] = []
    resolver_slots = _resolver_slots

    def lookup() -> None:
        try:
            answers.append(
                cast(
                    list[_AddressInfo],
                    socket.getaddrinfo(host, port, type=socket.SOCK_STREAM),
                )
            )
        except (OSError, UnicodeError) as exc:
            failures.append(exc)
        finally:
            # The slot returns only once the lookup has really ended.
            resolver_slots.release()

    if not resolver_slots.acquire(blocking=False):
        raise HostnameResolutionTimeout(
            "too many hostname lookups are still waiting for the system resolver"
        )
    worker = threading.Thread(target=lookup, name="ha-hostname-resolver", daemon=True)
    try:
        worker.start()
    except BaseException:
        resolver_slots.release()
        raise
    worker.join(timeout)
    if worker.is_alive():
        raise HostnameResolutionTimeout(f"hostname resolution did not finish within {timeout:g} s")
    if failures:
        raise failures[0]
    return answers[0]


def _private_target(infos: list[_AddressInfo]) -> _AddressInfo | None:
    """Return the first entry of an answer whose addresses are all private, else None.

    Args:
        infos: ``getaddrinfo`` entries for one hostname.

    Returns:
        The entry carrying the first validated address, or ``None`` when any
        resolved address is not private or cannot be parsed.
    """
    addresses: list[ipaddress.IPv4Address | ipaddress.IPv6Address] = []
    for info in infos:
        try:
            address = ipaddress.ip_address(info[4][0])
        except ValueError:
            return None
        if address not in addresses:
            addresses.append(address)
    if not addresses or not all(address.is_private for address in addresses):
        return None
    return next(info for info in infos if ipaddress.ip_address(info[4][0]) == addresses[0])


def _validated_cleartext_target(ha_url: str) -> tuple[str, dict[str, str]] | None:
    """Validate a cleartext HTTP destination and pin it to a vetted address.

    HTTPS passes through unchanged. Every hostname - single-label names,
    mDNS-style names, and fully qualified names alike - is resolved fresh on
    every request, within a bounded wait, and all returned addresses must be
    private; the request is then rewritten to the validated address with the
    original authority preserved in the Host header, so a later DNS or
    search-domain change cannot reroute the token. Cleartext is allowed without
    resolution only for literal private or loopback addresses.

    Args:
        ha_url: The configured Home Assistant base URL.

    Returns:
        Tuple of (pinned base URL, extra headers), or ``None`` when the
        destination is refused.

    Raises:
        HostnameResolutionTimeout: The resolver did not answer in time.
    """
    parsed = urlparse(ha_url)
    host = parsed.hostname or ""
    if not host:
        return None

    try:
        address = ipaddress.ip_address(host)
    except ValueError:
        address = None
    if address is not None:
        return (ha_url, {}) if address.is_private else None

    hostname = host.lower().rstrip(".")
    try:
        infos = resolve_addresses(hostname, None, _HOSTNAME_RESOLUTION_TIMEOUT_S)
    except HostnameResolutionTimeout:
        raise
    except (OSError, UnicodeError):
        return None
    target = _private_target(infos)
    if target is None:
        return None

    validated = ipaddress.ip_address(target[4][0])
    pinned_host = f"[{validated}]" if validated.version == 6 else str(validated)
    pinned_netloc = f"{pinned_host}:{parsed.port}" if parsed.port else pinned_host
    pinned_url = f"http://{pinned_netloc}"
    return pinned_url, {"Host": parsed.netloc}


def make_ha_request(
    ha_url: str | None,
    ha_token: str | None,
    endpoint: str,
    method: str = "GET",
    data: dict[str, Any] | None = None,
    timeout: int = 10,
    retries: int = 1,
    backoff: float = 1.0,
) -> dict[str, Any]:
    """
    Execute an HA API request. Automatic retries are disabled by default.

    A caller may opt into multiple attempts only when its operation contract
    explicitly permits retry and the request is safe to repeat. POST requests
    are never retried by this shared helper.

    Returns ``{"success": True, "data": ...}`` on success,
    ``{"success": False, "error": "..."}`` on failure.
    """
    if ha_url is None or ha_token is None:
        return {
            "success": False,
            "error": "HA_URL or HA_TOKEN not configured",
            "error_code": "CONFIG_ERROR",
            "retryable": False,
        }
    if retries < 1:
        raise ValueError("retries must be at least 1")
    if not isinstance(method, str):
        raise ValueError("HTTP method must be a string")
    normalized_method = method.upper()
    if normalized_method not in {"GET", "POST"}:
        raise ValueError(f"Unsupported HTTP method: {method}")
    if normalized_method == "POST" and retries != 1:
        raise ValueError(
            "POST retries require operation-specific handling and are not supported here"
        )

    extra_headers: dict[str, str] = {}
    if urlparse(ha_url).scheme == "http":
        try:
            validated_target = _validated_cleartext_target(ha_url)
        except HostnameResolutionTimeout as exc:
            # A stalled resolver is a timeout, not an unsafe destination.
            return {
                "success": False,
                "error": f"hostname resolution timed out: {exc}",
                "error_code": "TIMEOUT",
                "retryable": True,
            }
        if validated_target is None:
            return {
                "success": False,
                "error": (
                    "refusing to send the bearer token over cleartext HTTP to a "
                    "non-local destination; use HTTPS or a local address"
                ),
                "error_code": "INSECURE_TRANSPORT",
                "retryable": False,
            }
        ha_url, extra_headers = validated_target

    url = f"{ha_url}{endpoint}"
    headers = {
        "Authorization": f"Bearer {ha_token}",
        "Content-Type": "application/json",
        **extra_headers,
    }

    last_error: str | None = None
    last_code = "HTTP_ERROR"
    last_retryable = True

    # The invocation kernel exposes one absolute deadline for queueing and
    # execution. Nested HTTP requests must not start a retry that cannot finish
    # inside that same budget.
    from tools.invocation import remaining_budget_seconds

    for attempt in range(retries):
        remaining = remaining_budget_seconds()
        if remaining is not None and remaining <= 0:
            return {
                "success": False,
                "error": "Invocation deadline exceeded",
                "error_code": "TIMEOUT",
                "retryable": True,
            }
        request_timeout = timeout if remaining is None else max(0.001, min(timeout, remaining))
        try:
            session = requests.Session()
            session.trust_env = False
            try:
                if normalized_method == "POST":
                    response = session.post(
                        url, headers=headers, json=data, timeout=request_timeout
                    )
                else:
                    response = session.get(url, headers=headers, timeout=request_timeout)
            finally:
                session.close()

            response.raise_for_status()

            try:
                return {"success": True, "data": response.json()}
            except ValueError:
                # The Supervisor HA OS log proxy serves UTF-8 text/plain without
                # a charset. Requests defaults such responses to ISO-8859-1,
                # corrupting non-ASCII log search terms and diagnostic evidence.
                # Limit the override to the known proxy, leaving explicit
                # charsets and all other API responses unchanged.
                if endpoint.partition("?")[0] in {
                    "/api/hassio/core/logs",
                    "/api/hassio/core/logs/boots/-1",
                }:
                    content_type = Message()
                    content_type["Content-Type"] = response.headers.get("Content-Type", "")
                    declared = content_type.get_param("charset")
                    if isinstance(declared, tuple):
                        declared = declared[2]
                    if isinstance(declared, str) and declared:
                        try:
                            return {"success": True, "data": response.content.decode(declared)}
                        except (LookupError, UnicodeDecodeError):
                            # Preserve legacy response decoding for invalid bytes.
                            pass
                    else:
                        try:
                            return {"success": True, "data": response.content.decode("utf-8")}
                        except UnicodeDecodeError:
                            # Preserve legacy response decoding for invalid bytes.
                            pass
                return {"success": True, "data": response.text}

        except requests.exceptions.RequestException as exc:
            last_error = str(exc)
            if isinstance(exc, requests.exceptions.Timeout):
                last_code = "TIMEOUT"
                last_retryable = True
            elif isinstance(exc, requests.exceptions.HTTPError):
                last_code = "HTTP_ERROR"
                status = getattr(getattr(exc, "response", None), "status_code", None)
                last_retryable = status is None or (isinstance(status, int) and status >= 500)
            else:
                last_code = "HTTP_ERROR"
                last_retryable = True
            if not last_retryable:
                # A classified non-retryable failure (4xx with unchanged
                # credentials) must not consume further retry attempts.
                break
            if attempt < retries - 1:
                sleep_for = backoff * (2**attempt)
                remaining = remaining_budget_seconds()
                if remaining is not None:
                    if remaining <= sleep_for:
                        break
                    sleep_for = min(sleep_for, remaining)
                time.sleep(sleep_for)

    # ``error`` stays a string for backward compatibility; ``error_code`` and
    # ``retryable`` are the structured (extended error contract) siblings.
    return {
        "success": False,
        "error": last_error,
        "error_code": last_code,
        "retryable": last_retryable,
    }


# =============================================================================
# REGISTRY LOADING WITH CACHE + BLOCKLIST
# =============================================================================


class RegistryPayload(dict[str, Any]):
    """Registry payload carrying the source-read status alongside its data."""

    present: bool = True
    readable: bool = True


def load_registry(
    registry_name: str,
    config_path: str | None,
    use_cache: bool = True,
) -> RegistryPayload:
    """
    Load a registry file from ``.storage`` with caching and blocklist.

    Blocked registries (``auth``, ``auth_provider.homeassistatet``,
    ``onboarding``) silently return an empty payload to prevent credential
    leaks. The returned payload preserves whether the source was present and
    readable so callers can distinguish that state from valid emptiness.

    Args:
        registry_name: File name under ``.storage``, for example
            ``core.entity_registry``.
        config_path: Home Assistant configuration directory, or ``None`` when
            no configuration directory is configured.
        use_cache: Whether a payload cached within the TTL may be returned.

    Returns:
        The registry payload. An absent, blocked, or unreadable source yields
        an empty payload whose ``present`` and ``readable`` attributes say
        which of these it was.
    """
    return load_registry_with_status(registry_name, config_path, use_cache=use_cache)[0]


def load_registry_with_status(
    registry_name: str,
    config_path: str | None,
    use_cache: bool = True,
) -> tuple[RegistryPayload, bool]:
    """
    Load a registry file and report whether the source itself was readable.

    A blocked registry, absent file, or valid empty document is readable.

    Args:
        registry_name: File name under ``.storage``.
        config_path: Home Assistant configuration directory, or ``None`` when
            no configuration directory is configured.
        use_cache: Whether a payload cached within the TTL may be returned.

    Returns:
        The payload and a readability flag. The flag is ``False`` only when a
        present source could not be decoded as a JSON object; the payload's
        ``present`` attribute separately records whether a source existed.
    """

    if registry_name in BLOCKED_REGISTRIES or any(
        registry_name.startswith(prefix) for prefix in ("auth_provider.",)
    ):
        with _CACHE_LOCK:
            _REGISTRY_CACHE_STATS["blocked"] += 1
        return RegistryPayload(), True

    if config_path is None:
        payload = RegistryPayload()
        payload.present = False
        return payload, True

    cache_key = f"{config_path}/{registry_name}"
    now = time.time()

    with _CACHE_LOCK:
        if use_cache and cache_key in _REGISTRY_CACHE:
            data, timestamp = _REGISTRY_CACHE[cache_key]
            if now - timestamp < _REGISTRY_TTL:
                _REGISTRY_CACHE_STATS["hits"] += 1
                return data, True

        _REGISTRY_CACHE_STATS["misses"] += 1

    try:
        path = Path(config_path) / ".storage" / registry_name
        try:
            fh = open(path, encoding="utf-8")
        except FileNotFoundError:
            payload = RegistryPayload()
            payload.present = False
            return payload, True
        # Only a missing file means absent. Opening the path directly lets a
        # permission or traversal error reach the unreadable branch instead of
        # being mistaken for an absent source.
        with fh:
            data = json.load(fh)

        if not isinstance(data, dict):
            # A registry is a JSON object. Anything else is a malformed source
            # and must not be mistaken for a valid empty registry.
            logger.warning(f"Registry {registry_name} is not a JSON object")
            with _CACHE_LOCK:
                # A payload cached from an earlier valid read must not outlive
                # a source that has since become unreadable.
                _REGISTRY_CACHE.pop(cache_key, None)
            payload = RegistryPayload()
            payload.readable = False
            return payload, False

        payload = RegistryPayload(data)
        payload.readable = True
        with _CACHE_LOCK:
            _REGISTRY_CACHE[cache_key] = (payload, now)
        return payload, True

    except (OSError, UnicodeError, json.JSONDecodeError, KeyError) as exc:
        logger.warning(f"Error loading registry {registry_name}: {exc}")
        with _CACHE_LOCK:
            _REGISTRY_CACHE.pop(cache_key, None)
        payload = RegistryPayload()
        payload.readable = False
        return payload, False


def invalidate_registry_cache(
    registry_name: str | None = None,
    config_path: str | None = None,
) -> None:
    """
    Invalidate registry cache entries.

    Call with no arguments to flush all entries.
    """
    global _REGISTRY_CACHE

    with _CACHE_LOCK:
        if registry_name is None and config_path is None:
            _REGISTRY_CACHE.clear()
        else:
            keys_to_remove = []
            for key in list(_REGISTRY_CACHE):
                key_str = str(key)
                if registry_name and registry_name in key_str:
                    keys_to_remove.append(key)
                elif config_path and key_str.startswith(f"{config_path}/"):
                    keys_to_remove.append(key)

            for key in keys_to_remove:
                del _REGISTRY_CACHE[key]


def get_registry_entities(config_path: str) -> list[dict[str, Any]]:
    """Shorthand: get entities from entity registry."""
    return load_registry("core.entity_registry", config_path).get("data", {}).get("entities", [])  # type: ignore[no-any-return]


def get_registry_devices(config_path: str) -> list[dict[str, Any]]:
    """Shorthand: get devices from device registry."""
    return load_registry("core.device_registry", config_path).get("data", {}).get("devices", [])  # type: ignore[no-any-return]


def get_registry_areas(config_path: str) -> list[dict[str, Any]]:
    """Shorthand: get areas from area registry."""
    return load_registry("core.area_registry", config_path).get("data", {}).get("areas", [])  # type: ignore[no-any-return]


def get_registry_config_entries(config_path: str) -> list[dict[str, Any]]:
    """Shorthand: get config entries from registry."""
    return load_registry("core.config_entries", config_path).get("data", {}).get("entries", [])  # type: ignore[no-any-return]


# =============================================================================
# LOG FILE UTILITIES
# =============================================================================


def tail_log_file(
    log_path: str,
    lines: int = 1000,
    encoding: str = "utf-8",
) -> list[str]:
    """Read last *lines* from log file using ``tail``."""
    if not os.path.exists(log_path):
        return []

    try:
        result = subprocess.run(
            ["tail", "-n", str(lines), log_path],
            capture_output=True,
            text=True,
            timeout=10,
        )
        return result.stdout.splitlines()
    except (subprocess.TimeoutExpired, subprocess.SubprocessError) as exc:
        logger.warning(f"Error reading log file: {exc}")
        return []


# =============================================================================
# COMMON HELPERS
# =============================================================================


def get_best_name(item: dict[str, Any], item_type: str = "entity") -> str:
    """
    Best available name for an entity or device.

    Priority: ``name_by_user > name > original_name > entity_id/id``.
    """
    if item_type == "device":
        return item.get("name_by_user") or item.get("name") or "Unknown Device"
    return item.get("name") or item.get("original_name") or item.get("entity_id", "Unknown")  # type: ignore[no-any-return]


def resolve_area_id(entity: dict[str, Any], device_map: dict[str, dict[str, Any]]) -> str | None:
    """Resolve area: entity area → device area → ``None``."""
    if entity.get("area_id"):
        return entity["area_id"]  # type: ignore[no-any-return]
    device_id = entity.get("device_id")
    if device_id and device_id in device_map:
        return device_map[device_id].get("area_id")
    return None


def sanitize_for_json(obj: Any) -> Any:
    """Deep-sanitize a dict/list, replacing values whose keys look sensitive."""
    sensitive_keys = {
        "password",
        "token",
        "api_key",
        "secret",
        "client_id",
        "client_secret",
        "ssid",
        "key",
    }
    if isinstance(obj, dict):
        return {
            k: "***REDACTED***"
            if any(s in k.lower() for s in sensitive_keys)
            else sanitize_for_json(v)
            for k, v in obj.items()
        }
    if isinstance(obj, list):
        return [sanitize_for_json(item) for item in obj]
    return obj


def _success_response(
    data: dict[str, Any] | None = None,
    _meta: dict[str, object] | None = None,
    trusted_provenance: bool = False,
) -> str:
    """Format a successful tool response. All tools MUST use this.

    Args:
        data: Result data dict or any serializable value.
        _meta: Optional metadata envelope (build_meta output).
    """
    response: dict[str, Any] = {"success": True}

    if data is not None:
        sanitized = sanitize_response_data(data, trusted_provenance=trusted_provenance)
        if isinstance(sanitized, dict):
            response.update(sanitized)
        else:
            response["data"] = sanitized

    if _meta is not None:
        response["_meta"] = _meta

    return json.dumps(response, indent=2, ensure_ascii=False)


def _error_response(error: str | dict[str, Any]) -> str:
    """Format an error tool response. All tools MUST use this.

    Accepts both a plain string (backward compatible) and a structured
    error dict (extended L2+ error contract).

    Args:
        error: Error message string or structured error dict with code/message/retryable.
    """
    return json.dumps(
        {"success": False, "error": sanitize_response_data(error)},
        indent=2,
        ensure_ascii=False,
    )


def create_error_response(
    code: str,
    message: str,
    retryable: bool = False,
    suggestion: str | None = None,
    available_names: list[str] | None = None,
) -> dict[str, Any]:
    """Create a structured error dict for internal functions (before JSON serialization).

    Use this in ``_do_*`` functions to return structured errors with
    machine-readable codes that AI agents can branch on.

    Args:
        code: Machine-readable UPPER_SNAKE_CASE identifier (e.g. ``TIMEOUT``).
        message: Human-readable error message.
        retryable: Whether the agent SHOULD retry with backoff.
        suggestion: Optional one-sentence actionable next step.
        available_names: Optional list of valid alternatives (capped at 50).

    Returns:
        Dict of the form ``{"success": False, "error": {...}}``.

    Example:
        return create_error_response("TIMEOUT", "HA API timed out", True,
                                      "Check HA connectivity and retry")
    """
    error: dict[str, Any] = {"code": code, "message": message, "retryable": retryable}
    if suggestion:
        error["suggestion"] = suggestion
    if available_names:
        error["available_names"] = available_names[:50]
    return {"success": False, "error": error}


# =============================================================================
# RESPONSE ENVELOPE — build_meta + sanitize_response_data
# =============================================================================


def build_meta(tool_name: str, start_time: float) -> dict[str, object]:
    """Build _meta envelope dict with request_id, duration_ms and tool_version.

    The request_id is read from the current observability context so it is
    the SAME id written to that invocation's log lines (Observability-10).

    Args:
        tool_name: Name of the tool being invoked.
        start_time: Time.monotonic() value captured at tool entry.

    Returns:
        Dict with request_id, duration_ms and tool_version for _meta envelope.
    """
    from tools import TOOLS_VERSION as _tools_ver
    from tools.observability import get_request_id

    return {
        "request_id": get_request_id(),
        "duration_ms": int((time.monotonic() - start_time) * 1000),
        "tool_version": _tools_ver,
    }


_FIXED_PROVENANCE_LABELS = frozenset({"explicit_user", "blueprint_default"})
_PROVENANCE_CONTAINER_KEY = "inputs_source"
# Application-owned declaration: the ONLY operations permitted to emit the
# trusted provenance container. The dispatcher consults this set, so the
# provenance policy is bound to producer + operation identity, never to
# payload shape alone.
_TRUSTED_PROVENANCE_OPERATIONS = frozenset({"resolve_blueprint_automation"})


def is_trusted_provenance_operation(tool_name: object) -> bool:
    """Whether the named operation may carry the trusted provenance container.

    Args:
        tool_name: Operation name as registered with the dispatcher
            (e.g. ``resolve_blueprint_automation``).

    Returns:
        True when the operation is declared in
        ``_TRUSTED_PROVENANCE_OPERATIONS`` and may receive the provenance
        exemption at the final response boundary; False for every other
        operation name.
    """
    return str(tool_name) in _TRUSTED_PROVENANCE_OPERATIONS


def _is_trusted_provenance_child(
    container_key: str,
    value: object,
    depth: int,
    in_trusted: bool,
    trusted_provenance: bool = False,
) -> bool:
    """Schema-bound provenance exemption predicate (single coherent policy,
    shared by the utils and redaction response sanitizers).

    The automation tools emit exactly ONE trusted provenance container: the
    top-level ``inputs_source`` mapping, whose values are members of the
    closed ``_FIXED_PROVENANCE_LABELS`` enum produced by tool code, never by
    backend data. The exemption requires ALL of: depth 0 (top-level response
    field), the container key, a non-empty mapping whose every value is an
    exact enum label. Fail-closed: one non-enum value disqualifies the whole
    container; anything deeper than depth 0 never qualifies, so arbitrary
    backend-provided mappings cannot acquire trusted status; no global
    value-only exemption exists (a credential field whose value coincides
    with a label stays masked).
    ``trusted_provenance`` is the explicit application producer/dispatcher
    gate: generic sanitization calls never enable it, so the policy is
    unavailable to arbitrary data paths.
    """
    return (
        trusted_provenance
        and not in_trusted
        and depth == 0
        and container_key == _PROVENANCE_CONTAINER_KEY
        and isinstance(value, dict)
        and bool(value)
        and all(
            isinstance(entry, str) and entry in _FIXED_PROVENANCE_LABELS for entry in value.values()
        )
    )


_SENSITIVE_RESPONSE_KEYS = frozenset(
    {
        "password",
        "passwd",
        "token",
        "access_token",
        "refresh_token",
        "bearer_token",
        "api_key",
        "apikey",
        "secret",
        "client_secret",
        "authorization",
        "credentials",
        "credential",
        "private_key",
        "session_key",
    }
)


def sanitize_response_data(
    data: object,
    _depth: int = 0,
    _in_trusted: bool = False,
    trusted_provenance: bool = False,
) -> object:
    """Recursively sanitize response data before returning to the agent.

    Two trust boundaries are applied: sensitive KEYS (exact, case-insensitive
    match against a fixed allowlist of credential field names) redact their
    values regardless of content, and every string value passes through
    sanitize_log_line() so embedded credentials are pattern-redacted. A
    credential read from a backend would reach the agent even if logging is
    clean — this boundary is the last line of defense.
    """
    if isinstance(data, str):
        return sanitize_log_line(data)
    if isinstance(data, dict):
        sanitized: dict[Any, Any] = {}
        for key, value in data.items():
            key_str = key if isinstance(key, str) else str(key)
            child_trusted = _is_trusted_provenance_child(
                key_str, value, _depth, _in_trusted, trusted_provenance
            )
            if key_str.lower() in _SENSITIVE_RESPONSE_KEYS and not (child_trusted or _in_trusted):
                sanitized[key] = "***REDACTED***"
            else:
                sanitized[key] = sanitize_response_data(
                    value, _depth + 1, child_trusted, trusted_provenance
                )
        return sanitized
    if isinstance(data, list):
        return [
            sanitize_response_data(item, _depth + 1, _in_trusted, trusted_provenance)
            for item in data
        ]
    return data


# =============================================================================
# HISTORY URL BUILDER
# =============================================================================


_HA_ENTITY_ID_RE = re.compile(
    r"^(?!.+__)(?!_)[0-9a-z_]+(?<!_)\.(?!_)[0-9a-z_]+(?<!_)\Z",
    re.ASCII,
)
_HA_MAX_ENTITY_ID_LENGTH = 255

# HA REST API path timestamps: ISO-8601 with T or space separator, optional
# fractional seconds and optional UTC offset (``datetime.isoformat()`` output
# and trailing ``Z``). Every character is URL-path-safe per RFC 3986, so HA
# receives the raw segment (repo convention: never quote() API paths).
_HA_PATH_TIMESTAMP_RE = re.compile(
    r"^[0-9]{4}-[0-9]{2}-[0-9]{2}[T ][0-9]{2}:[0-9]{2}:[0-9]{2}"
    r"(?:\.[0-9]+)?(?:[+-][0-9]{2}:[0-9]{2}|[Zz])?$",
    re.ASCII,
)


def validate_entity_id(value: object) -> str:
    """Validate one entity id against the Home Assistant wire grammar.

    ASCII-digit variant of ``core.VALID_ENTITY_ID`` plus a 255-character
    bound (recorder schema). No trimming, decoding, lowercasing or str()
    coercion: caller and registry data are untrusted. Raises ValueError on
    any non-conforming input; returns the input unchanged on success.
    """
    if not isinstance(value, str):
        raise ValueError("entity id must be a string")
    if len(value) > _HA_MAX_ENTITY_ID_LENGTH:
        raise ValueError("entity id exceeds 255 characters")
    if _HA_ENTITY_ID_RE.match(value) is None:
        raise ValueError(f"invalid entity id: {value!r}")
    return value


def _validated_path_timestamp(value: object) -> str:
    """Validate one API path timestamp segment; returns it unchanged.

    Accepts only ISO-8601 shapes HA writes and accepts (``T``/space
    separator, optional fractional seconds, optional ``+HH:MM``/``Z``
    offset). Anything else — including path escapes or query characters —
    raises ValueError before any dispatch.
    """
    if not isinstance(value, str):
        raise ValueError("path timestamp must be a string")
    if _HA_PATH_TIMESTAMP_RE.match(value) is None:
        raise ValueError(f"invalid api path timestamp: {value!r}")
    return value


def ha_state_url(entity_id: str) -> str:
    """Validated ``/api/states/<id>`` path; raises before any dispatch."""
    return f"/api/states/{validate_entity_id(entity_id)}"


def ha_logbook_url(start_time: str, entity_id: str, end_time: str) -> str:
    """Validated logbook path with entity and window as query args.

    The window MUST carry an explicit ``end_time``: HA otherwise caps the
    query at ``start_time + 1 day`` and silently drops older triggers. The
    path timestamp is grammar-validated and inserted raw (no URL-encoding).
    """
    validate_entity_id(entity_id)
    _validated_path_timestamp(start_time)
    query = urlencode(
        {"entity": entity_id, "end_time": end_time},
        safe="",
    )
    return f"/api/logbook/{start_time}?{query}"


def ha_history_url(start_time: str, entity_ids: list[str], minimal: bool) -> str:
    """Validated history path; every id in the list is grammar-checked."""
    validated = [validate_entity_id(e) for e in entity_ids]
    _validated_path_timestamp(start_time)
    query = urlencode(
        {
            "filter_entity_id": ",".join(validated),
            "minimal_response": "true" if minimal else "false",
        }
    )
    return f"/api/history/period/{start_time}?{query}"


_REDACT_SUBSTRINGS = (
    "password",
    "passwd",
    "pwd",
    "token",
    "secret",
    "api_key",
    "apikey",
    "api-key",
    "private_key",
    "credential",
    "auth",
    "cookie",
    "session",
)


def is_sensitive_key(key: object) -> bool:
    """Whether a key name matches a credential-shaped marker (public API).

    Module-level counterpart of the redactor's nested predicate — callers
    that project key names outside ``redact_public_tree`` (e.g. provenance
    maps) apply the SAME sensitivity classification so both projections of
    one declaration stay consistent (post-release reconciliation #106).
    """
    key_str = key if isinstance(key, str) else str(key)
    lowered = key_str.lower()
    return any(marker in lowered for marker in _REDACT_SUBSTRINGS)


class RedactionLimitError(RuntimeError):
    """Raised when redaction exceeds its structural work budget."""


def redact_public_tree(
    obj: object,
    max_depth: int = 64,
    max_nodes: int = 20_000,
    max_bytes: int | None = None,
    byte_state: dict[str, int] | None = None,
) -> Any:
    """Bounded, cycle-safe redaction of a structure BEFORE serialization.

    Values under credential-like keys are replaced wholesale; other strings
    pass through the log-line pattern sanitizer; HA tags (``!secret x``)
    become inert placeholders that keep the tag but drop the operand.

    G5-F02: when ``max_bytes`` is supplied, cumulative scalar bytes are
    charged DURING projection (including repeated alias-expanded strings),
    so an oversized result is refused before the full output is
    materialized.
    """
    counters = byte_state if byte_state is not None else {"nodes": 0, "bytes": 0}
    counters.setdefault("nodes", 0)
    counters.setdefault("bytes", 0)
    active: set[int] = set()

    def _charge_bytes(text: str) -> None:
        if max_bytes is None:
            return
        counters["bytes"] += len(text.encode("utf-8", "replace"))
        if counters["bytes"] > max_bytes:
            raise RedactionLimitError("projected output exceeds the public byte budget")

    def _is_sensitive_key(key: object) -> bool:
        key_str = key if isinstance(key, str) else str(key)
        lowered = key_str.lower()
        return any(marker in lowered for marker in _REDACT_SUBSTRINGS)

    def _ha_tag_placeholder(node: object) -> str | None:
        tag = getattr(node, "tag", None)
        if isinstance(node, str) and tag:
            return f"[!{tag.lstrip('!')} unresolved]"
        return None

    def walk(value: object, depth: int = 0) -> object:
        counters["nodes"] += 1
        if counters["nodes"] > max_nodes:
            raise RedactionLimitError("redaction node budget exceeded")
        if depth > max_depth:
            raise RedactionLimitError("redaction depth budget exceeded")
        placeholder = _ha_tag_placeholder(value)
        if placeholder is not None:
            _charge_bytes(placeholder)
            return placeholder
        if isinstance(value, dict):
            if id(value) in active:
                _charge_bytes("[RECURSIVE]")
                return "[RECURSIVE]"
            active.add(id(value))
            try:
                out: dict[object, object] = {}
                for key, item in value.items():
                    # G7-F08: keys cross the public boundary too — HA-tagged
                    # keys collapse to inert placeholders, string keys pass
                    # the sanitizer, and collisions get deterministic
                    # suffixes instead of silent overwrites.
                    if isinstance(key, str) and _ha_tag_placeholder(key) is not None:
                        public_key: object = _ha_tag_placeholder(key)
                    elif isinstance(key, str):
                        public_key = sanitize_log_line(key) or key
                    else:
                        # Parity: non-string keys cross the SAME credential
                        # sanitizer as string keys before projection.
                        public_key = sanitize_log_line(str(key)) or str(key)
                    base_name = str(public_key)
                    suffix = 2
                    # G14-F03: only the FINAL emitted key is charged —
                    # discarded candidates (the occupied base and earlier
                    # suffixes) are not billed. The loop still terminates:
                    # each retry advances the suffix and `out` is bounded.
                    while str(public_key) in out:
                        public_key = f"{base_name}#{suffix}"
                        suffix += 1
                    _charge_bytes(str(public_key))
                    if _is_sensitive_key(key):
                        out[public_key] = "***REDACTED***"
                        _charge_bytes("***REDACTED***")
                    else:
                        out[public_key] = walk(item, depth + 1)
                return out
            finally:
                active.discard(id(value))
        if isinstance(value, (list, tuple)):
            if id(value) in active:
                _charge_bytes("[RECURSIVE]")
                return "[RECURSIVE]"
            active.add(id(value))
            try:
                return [walk(item, depth + 1) for item in value]
            finally:
                active.discard(id(value))
        if isinstance(value, str):
            redacted: str = sanitize_log_line(value)
            _charge_bytes(redacted)
            return redacted
        if isinstance(value, (int, float, bool)) or value is None:
            _charge_bytes(str(value))
            return value
        _charge_bytes(str(value))
        return sanitize_log_line(str(value))

    return walk(obj)


def safe_yaml_dump(data: object, max_bytes: int = 128 * 1024) -> str:
    """Redact under a cumulative byte budget, then serialize to YAML.

    G5-F02: the byte budget is enforced DURING projection so alias-amplified
    output is refused before the oversized YAML string is materialized; the
    final rendered-size check remains as an exact backstop.
    """
    projection = redact_public_tree(data, max_bytes=max_bytes)
    rendered: str = yaml.safe_dump(
        projection, allow_unicode=True, default_flow_style=False, sort_keys=False
    )
    if len(rendered.encode("utf-8")) > max_bytes:
        raise RedactionLimitError("rendered yaml exceeds the public output budget")
    return rendered


def _build_history_url(
    start_time: datetime,
    entity_id: str | None = None,
    minimal: bool = True,
) -> str:
    """
    Build a Home Assistant history API URL path with proper parameters.

    Centralises the ``/api/history/period/`` URL construction to prevent
    divergence and URL-encoding bugs across tools.

    Args:
        start_time: Start time for the history query (uses ``.isoformat()``
            raw — no ``urllib.parse.quote``, so colons and plus signs are
            sent as-is, which HA accepts).
        entity_id: Optional entity ID or comma-separated list to filter by.
        minimal: When True, appends ``&minimal_response=true`` (default).

    Returns:
        A URL path string ready for use with ``make_ha_request``.
    """
    minimal_str = "true" if minimal else "false"
    start_str = start_time.isoformat()
    if entity_id:
        return (
            f"/api/history/period/{start_str}"
            f"?filter_entity_id={entity_id}"
            f"&minimal_response={minimal_str}"
        )
    return f"/api/history/period/{start_str}?minimal_response={minimal_str}"


# Backward-compatible aliases
success_response = _success_response
error_response = _error_response


def _error_dict_extended(
    code: str,
    message: str,
    retryable: bool,
    suggestion: str | None = None,
    available_names: list[str] | None = None,
) -> dict[str, Any]:
    """Return a structured error dict (legacy signature kept for backward compat).

    Prefer ``create_error_response()`` in new code.
    """
    return create_error_response(code, message, retryable, suggestion, available_names)


def _error_response_extended(
    code: str,
    message: str,
    retryable: bool,
    suggestion: str | None = None,
    available_names: list[str] | None = None,
) -> str:
    """Format a structured error response (legacy signature kept for backward compat).

    Prefer ``create_error_response()`` + ``_error_response(dict)`` in new code.
    """
    return json.dumps(
        sanitize_response_data(
            create_error_response(code, message, retryable, suggestion, available_names)
        ),
        indent=2,
        ensure_ascii=False,
    )
