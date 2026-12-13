"""E2E test conftest — real HA, temp output dir."""

import os
import socket
import tempfile
from pathlib import Path
from typing import Any

import pytest

# Load .env
env_paths = [Path("/app/.env"), Path(".env")]
for env_path in env_paths:
    if env_path.exists():
        try:
            with open(env_path) as f:
                for line in f:
                    line = line.strip()
                    if line and not line.startswith("#") and "=" in line:
                        key, value = line.split("=", 1)
                        os.environ.setdefault(key.strip(), value.strip().strip('"').strip("'"))
        except Exception:
            pass

HA_URL = os.getenv("HA_URL", "http://localhost:8123")
HA_TOKEN = os.getenv("HA_TOKEN", "")
HA_CONFIG_PATH = os.getenv("HA_CONFIG_PATH", "/config")
REST_API_PORT = int(os.getenv("REST_API_PORT", "9093"))
REST_API_URL = f"http://localhost:{REST_API_PORT}"

REST_API_TOKEN = os.getenv("REST_API_TOKEN") or os.getenv("MCP_AUTH_TOKEN", "")
REST_AUTH_CONFIGURED = bool(REST_API_TOKEN)
REST_HEADERS = {"Authorization": f"Bearer {REST_API_TOKEN}"}


def _server_running():
    """Check if MCP server is reachable on the REST API port."""
    try:
        sock = socket.create_connection(("localhost", REST_API_PORT), timeout=1)
        sock.close()
        return True
    except (OSError, ConnectionRefusedError):
        return False


def _call(name: str, **params):
    """Call a tool through the authenticated REST adapter."""
    import requests

    response = requests.post(
        f"{REST_API_URL}/api/tools/{name}",
        json=params,
        headers=REST_HEADERS,
        timeout=60,
    )
    response.raise_for_status()
    payload = response.json()
    return payload.get("result", payload)


def _first_item(name: str, list_key: str, **params):
    """Return the first list entry for a discovery tool, or None."""
    try:
        data = _call(name, **params)
    except Exception:
        return None
    if not isinstance(data, dict):
        return None
    items = data.get(list_key)
    return items[0] if isinstance(items, list) and items else None


def _discover_config_root() -> str:
    """Return the configured filesystem root reported by the live server."""
    listing = _call("list_directory")
    if not isinstance(listing, dict):
        raise AssertionError("list_directory discovery did not return an object")
    path = listing.get("path")
    if not isinstance(path, str) or not path.strip():
        raise AssertionError("list_directory discovery did not report the configured root")
    return path


def tool_result_ok(tool_name: str, payload: object) -> tuple[bool, str]:
    """Validate the complete REST tool envelope, not just the transport layer.

    The adapter returns HTTP 200 with ``success: true`` even when the nested
    operation failed (for example ``TRACE_MALFORMED``), so positive-path
    acceptance must inspect the nested ``result`` as well.

    Returns:
        ``(ok, reason)``. ``reason`` names the tool and carries a bounded,
        sanitized detail; full Home Assistant payloads are never included.
    """
    if not isinstance(payload, dict):
        return False, f"{tool_name}: response is not a JSON object"
    if payload.get("success") is not True:
        error = payload.get("error")
        if isinstance(error, dict):
            detail = str(error.get("code", "UNKNOWN"))[:60]
        else:
            detail = str(error)[:60] if error else "no error detail"
        return False, f"{tool_name}: envelope success=False ({detail})"
    result = payload.get("result")
    if not isinstance(result, dict):
        return False, (f"{tool_name}: nested result missing or malformed ({type(result).__name__})")
    if result.get("success") is not True:
        error = result.get("error")
        if isinstance(error, dict):
            detail = f"{error.get('code', 'UNKNOWN')}: {str(error.get('message', ''))[:120]}"
        else:
            detail = str(error)[:120] if error else "no error detail"
        return False, f"{tool_name}: operation failed ({detail})"
    return True, ""


def is_identifier(value: object) -> bool:
    """Return whether a value is an identifier-shaped automation reference."""
    if not isinstance(value, str) or not value.strip() or value != value.strip():
        return False
    return all(character.isalnum() or character in "_.-" for character in value)


_TRACE_DISCOVERY_BUDGET = 10
_TRACE_CACHE: dict[str, Any] = {}


def _listing(name: str, list_key: str) -> tuple[list[dict[str, Any]], str | None]:
    """Read one listing, separating valid emptiness from a failed call.

    Returns:
        ``(items, None)`` for a successful (possibly empty) listing, or
        ``((), reason)`` when the call itself failed.
    """
    try:
        payload = _call(name)
    except Exception as exc:
        return [], f"{name} failed: {type(exc).__name__}"
    if not isinstance(payload, dict) or payload.get("success") is not True:
        error = payload.get("error") if isinstance(payload, dict) else None
        reason = error.get("code", "UNKNOWN") if isinstance(error, dict) else "malformed listing"
        return [], f"{name} failed: {reason}"
    items = payload.get(list_key)
    if items is None:
        return [], f"{name} response is missing '{list_key}'"
    if not isinstance(items, list):
        return [], f"{name} response '{list_key}' is not a list"
    return [item for item in items if isinstance(item, dict)], None


def _missing_required_arguments(tool: dict, params: dict | None) -> list[str]:
    """Return required argument names that no driver supplies."""
    schema = tool.get("parameters") or {}
    required = schema.get("required") if isinstance(schema, dict) else None
    if not isinstance(required, list):
        return []
    provided = params if isinstance(params, dict) else {}
    return [str(name) for name in required if provided.get(name) in (None, "")]


def discover_trace_owner() -> dict | None:
    """Resolve an owner with retained execution traces, using real identifiers.

    The qualified fixture is cached for the process so repeated calls reuse the
    same evidence identity. Failure semantics: only a successful read without
    retained traces (``TRACE_NOT_RETAINED`` or an explicitly empty evidence
    list) means the candidate is not a fixture; malformed responses, unknown
    error codes, authorization failures and transport errors fail the discovery
    loudly instead of being reported as "no fixture". Candidate enumeration is
    bounded by ``_TRACE_DISCOVERY_BUDGET``.

    Returns:
        ``{"trace_domain", "trace_item_id"}`` for the qualified owner, or None
        when this environment genuinely exposes no trace-bearing owner.

    Raises:
        AssertionError: when a candidate read fails for a non-absence reason.
    """
    if _TRACE_CACHE:
        if _TRACE_CACHE.get("error"):
            raise AssertionError(_TRACE_CACHE["error"])
        owner = _TRACE_CACHE.get("owner")
        return dict(owner) if isinstance(owner, dict) else None

    candidates: list[tuple[str, str]] = []
    listing_failures: list[str] = []
    for name, key in (("list_automations", "automations"), ("list_scripts", "scripts")):
        items, failure = _listing(name, key)
        if failure:
            listing_failures.append(failure)
            continue
        for item in items:
            item_id = item.get("id") or item.get("script_id")
            if is_identifier(item_id):
                candidates.append(
                    ("automation" if name == "list_automations" else "script", str(item_id))
                )
        if len(candidates) >= _TRACE_DISCOVERY_BUDGET:
            break
    if listing_failures:
        # A failed listing is a real discovery failure even when another
        # listing supplied candidates; it must not be reported as absence.
        raise AssertionError(
            "trace discovery could not list owners: " + "; ".join(listing_failures)
        )

    candidates = candidates[:_TRACE_DISCOVERY_BUDGET]
    if not candidates:
        _TRACE_CACHE.clear()
        _TRACE_CACHE["owner"] = None
        return None

    absence_codes = {None, "TRACE_NOT_RETAINED"}
    hard_failures: list[str] = []
    for domain, item_id in candidates:
        try:
            data = _call(
                "get_automation_execution_evidence",
                domain=domain,
                item_id=item_id,
                hours=168,
                limit=1,
            )
        except Exception as exc:
            hard_failures.append(f"{domain}:{item_id}: transport={type(exc).__name__}")
            continue
        if not isinstance(data, dict) or data.get("success") is not True:
            error = data.get("error") if isinstance(data, dict) else None
            code = error.get("code", "UNKNOWN") if isinstance(error, dict) else "malformed"
            if code in absence_codes:
                continue
            hard_failures.append(f"{domain}:{item_id}: {code}")
            continue
        evidence = data.get("evidence")
        if not isinstance(evidence, list) or not all(isinstance(item, dict) for item in evidence):
            hard_failures.append(f"{domain}:{item_id}: malformed evidence shape")
            continue
        if not evidence:
            continue
        state = {"trace_domain": domain, "trace_item_id": item_id}
        _TRACE_CACHE["owner"] = state
        return dict(state)
    if hard_failures:
        message = "trace discovery failed for every candidate: " + "; ".join(hard_failures[:5])
        _TRACE_CACHE.clear()
        _TRACE_CACHE["error"] = message
        raise AssertionError(message)
    _TRACE_CACHE.clear()
    _TRACE_CACHE["owner"] = None
    return None


def discover_live_context() -> dict:
    """Discover real identifiers from the live server for smoke/e2e parameters.

    The agent that authored the e2e suite had no Home Assistant access, so the
    parameter map used placeholder ids that do not exist on any real instance.
    This resolves ids from the live system so the suite runs against whatever
    HA instance the server is observing.
    """
    context: dict = {"snapshot_id": None}

    # State-dependent drivers need an entity the state engine can serve;
    # registry entries alone may be disabled or absent from live states.
    if "entity_id" not in context:
        try:
            registry = _call("get_entity_registry", limit=10)
            registry_entities = registry.get("entities") or []
        except Exception:
            registry_entities = []
        candidates = [
            item.get("entity_id")
            for item in registry_entities
            if isinstance(item, dict) and item.get("entity_id")
        ][:5]
        for candidate in candidates:
            try:
                state = _call("get_entity_state", entity_id=candidate)
            except Exception:
                continue
            if isinstance(state, dict) and state.get("success") is True:
                context["entity_id"] = candidate
                break

    try:
        automations = _call("list_automations").get("automations") or []
    except Exception:
        automations = []
    # Prefer a genuine identifier for readiness; keep the alias fallback for
    # tools that accept aliases (first usable id wins, not just the first item).
    automation_owner_id = next(
        (
            item["id"]
            for item in automations
            if isinstance(item, dict) and is_identifier(item.get("id"))
        ),
        None,
    )
    automation = automations[0] if automations else None
    if automation_owner_id:
        context["automation_owner_id"] = automation_owner_id
    if automation:
        context["automation_id"] = automation.get("id") or automation.get("alias")
        context["automation_alias"] = automation.get("alias") or automation.get("id")

    trace_owner = discover_trace_owner()
    if trace_owner:
        context.update(trace_owner)

    area = _first_item("get_area_registry", "areas")
    if area:
        context["area_id"] = area.get("id") or area.get("name")

    device = _first_item("search_devices", "devices")
    if device:
        context["device_id"] = device.get("device_id")

    entry = _first_item("get_config_entries", "entries")
    if entry:
        context["entry_id"] = entry.get("entry_id") or entry.get("id")

    script = _first_item("list_scripts", "scripts")
    if script:
        context["script_id"] = script.get("id") or script.get("script_id")

    scene = _first_item("list_scenes", "scenes")
    if scene:
        context["scene_id"] = scene.get("id") or scene.get("name")

    blueprint = _first_item("list_blueprints", "blueprints")
    if blueprint:
        context["blueprint_path"] = blueprint.get("path")

    template = _first_item("get_template_entities", "templates")
    if template:
        context["template_entity_id"] = template.get("entity_id")

    person = _first_item("get_persons", "persons")
    if person:
        person_id = person.get("id")
        if person_id:
            context["person_entity_id"] = f"person.{person_id}"

    domains = _first_item("list_config_entry_domains", "domains")
    if domains:
        context["integration_domain"] = domains.get("domain")

    try:
        snapshot = _call("take_entity_health_snapshot")
        if isinstance(snapshot, dict) and snapshot.get("snapshot_id"):
            context["snapshot_id"] = snapshot["snapshot_id"]
    except Exception:
        pass

    # Filesystem-root discovery is a required deployment contract, not an
    # optional fixture. Fail closed instead of falling back to /config, because
    # a fallback would hide regressions on deployments using HA_CONFIG_PATH.
    context["config_root"] = _discover_config_root()

    return context


@pytest.fixture
def tmp_output_path():
    """Temporary output path for context generation."""
    with tempfile.NamedTemporaryFile(suffix=".md", delete=False) as f:
        path = f.name
    yield path
    try:
        os.unlink(path)
    except OSError:
        pass
