"""
Composite Tools — High-Level AI-Optimised Functions

Combines multiple data sources into single responses to minimise tool calls
and token usage for AI agents.

Problem:  AI agents need 19 tool calls (~15 000 tokens) for a typical
          light-automation investigation.
Solution: Composite functions that aggregate data internally
          → 3-5 calls (~2 500 tokens).

Design Principles
-----------------
* Each composite replaces 3-6 individual tool calls.
* Server-side joins (entity + device + area + automations + state).
* Token-optimised output (blacklisted attributes removed).
* Graceful degradation — partial results on failures, **never crash**.
* ``warnings`` list populated whenever a data source is unavailable so
  the AI agent knows about gaps in the response.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import re
from collections import defaultdict
from collections.abc import Iterable
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import yaml

from tools.automations import _extract_entities_recursive
from tools.config_entry_lifecycle import fetch_entry_state_evidence
from tools.orphan_evidence import (
    DYNAMIC_REFERENCE_UNRESOLVED,
    INSUFFICIENT_COVERAGE,
    MISSING_REFERENCE_CANDIDATE,
    REFERENCE_CANDIDATE,
    REGISTRY_ORPHAN_CANDIDATE,
    REGISTRY_ORPHAN_EVIDENCED,
    RuntimeEvidence,
    classify_registry_entity,
    source_coverage_complete,
    stable_finding_id,
)
from tools.utils import (
    RegistryPayload,
    _build_history_url,
    _error_response,
    _success_response,
    get_best_name,
    load_registry,
    make_ha_request,
    resolve_area_id,
)
from tools.yaml_utils import HomeAssistantLoader, HomeAssistantTag

_logger = logging.getLogger(__name__)

TOOLS_VERSION = "1.0.0"

_USEFUL_ATTRS = frozenset(
    {
        "unit_of_measurement",
        "device_class",
        "friendly_name",
        "brightness",
        "color_temp",
        "rgb_color",
        "temperature",
        "humidity",
        "illuminance",
        "battery_level",
        "current_temperature",
        "hvac_action",
        "last_triggered",
        "current",
    }
)


def _minify_state(state_obj: dict[str, Any]) -> dict[str, Any]:
    """Remove blacklisted attributes from state object."""
    attrs = {k: v for k, v in state_obj.get("attributes", {}).items() if k in _USEFUL_ATTRS}
    return {
        "entity_id": state_obj.get("entity_id"),
        "state": state_obj.get("state"),
        "last_changed": state_obj.get("last_changed"),
        "last_updated": state_obj.get("last_updated"),
        "attributes": attrs or None,
    }


def _load_automations(config_path: str) -> tuple[list, str | None]:  # type: ignore[type-arg]
    """Load automations.yaml safely."""
    try:
        fpath = os.path.join(config_path, "automations.yaml")
        if not os.path.exists(fpath):
            return [], "automations.yaml not found — automation data unavailable"
        with open(fpath, encoding="utf-8") as fh:
            data = yaml.load(fh, Loader=HomeAssistantLoader)  # nosec B506 or []
        return data, None
    except Exception as exc:
        return [], f"Failed to load automations.yaml: {exc}"


def _find_automations_for_entity(entity_id: str, automations: list[Any]) -> list[dict]:  # type: ignore[type-arg]
    """Find automations that use a specific entity."""
    results: list[dict] = []  # type: ignore[type-arg]
    for item in automations:
        item_str = str(item)
        if entity_id not in item_str:
            continue
        usage: list[str] = []
        if entity_id in str(item.get("trigger", [])):
            usage.append("trigger")
        if entity_id in str(item.get("condition", [])):
            usage.append("condition")
        if entity_id in str(item.get("action", [])):
            usage.append("action")
        if usage:
            results.append(
                {
                    "id": item.get("id"),
                    "alias": item.get("alias", "Unnamed"),
                    "mode": item.get("mode", "single"),
                    "usage": usage,
                }
            )
    return results


def _get_conflict_analysis(  # type: ignore[no-untyped-def]
    entity_id_or_automations,
    automations: list | None = None,  # type: ignore[type-arg]
) -> dict[str, Any]:
    if automations is None:
        entity_id = None
        automations_list = entity_id_or_automations or []
    else:
        entity_id = entity_id_or_automations
        automations_list = automations or []

    writers: list[dict] = []  # type: ignore[type-arg]
    readers: list[dict] = []  # type: ignore[type-arg]
    for item in automations_list:
        if entity_id and entity_id not in str(item):
            continue
        alias = item.get("alias", "Unnamed")
        mode = item.get("mode", "single")
        if entity_id is None or entity_id in str(item.get("action", [])):
            writers.append({"alias": alias, "mode": mode})
        if entity_id is None or entity_id in str(item.get("trigger", [])):
            readers.append({"alias": alias, "mode": mode})
    return {
        "controlling_automations": writers,
        "triggering_automations": readers,
        "race_condition_risk": len(writers) > 1,
        "feedback_loop_risk": len(writers) > 0 and len(readers) > 0,
    }


# ========================================
# REGISTRY / STATE HELPERS
# ========================================


def _load_registries(config_path: str) -> tuple[list, list, list]:  # type: ignore[type-arg]
    """Load entity / device / area registries (all cached by utils)."""
    ent = load_registry("core.entity_registry", config_path).get("data", {}).get("entities", [])
    dev = load_registry("core.device_registry", config_path).get("data", {}).get("devices", [])
    area = load_registry("core.area_registry", config_path).get("data", {}).get("areas", [])
    return ent, dev, area


def _get_all_states(ha_url: str, ha_token: str) -> tuple[dict[str, dict], str | None]:  # type: ignore[type-arg]
    """Return ``(entity_id→state_map, warning_or_none)``."""
    if not ha_url or not ha_token:
        return {}, "HA API credentials not configured — live states unavailable"
    result = make_ha_request(ha_url, ha_token, "/api/states")
    if result["success"]:
        return {s["entity_id"]: s for s in result["data"]}, None
    return {}, f"HA API error: {result.get('error', 'unknown')}"


# ========================================
# TOOL LOGIC (_do_ functions)
# ========================================


def _do_get_entity_with_automations(
    entity_id: str,
    include_automation_code: bool,
    config_path: str,
    ha_url: str,
    ha_token: str,
) -> dict[str, Any]:
    """Full entity context + automations + conflicts."""
    warnings: list[str] = []
    try:
        ent_data, dev_data, area_data = _load_registries(config_path)
        dev_map = {d["id"]: d for d in dev_data}
        area_map = {a["id"]: a for a in area_data}
        automations, auto_warn = _load_automations(config_path)
        if auto_warn:
            warnings.append(auto_warn)

        entity = next((e for e in ent_data if e.get("entity_id") == entity_id), None)
        if not entity:
            return {"success": False, "error": f"Entity '{entity_id}' not found in registry"}

        result: dict[str, Any] = {
            "success": True,
            "entity_id": entity_id,
            "entity_info": {
                "name": get_best_name(entity, "entity"),
                "platform": entity.get("platform"),
                "disabled_by": entity.get("disabled_by"),
                "hidden_by": entity.get("hidden_by"),
            },
            "device_info": None,
            "area_info": None,
            "current_state": None,
            "related_entities": [],
            "automations": [],
            "conflict_analysis": None,
            "issues": [],
            "recommendations": [],
            "warnings": warnings,
        }

        did = entity.get("device_id")
        if did and did in dev_map:
            device = dev_map[did]
            result["device_info"] = {
                "name": get_best_name(device, "device"),
                "manufacturer": device.get("manufacturer"),
                "model": device.get("model"),
                "sw_version": device.get("sw_version"),
            }
            result["related_entities"] = [
                {
                    "entity_id": e.get("entity_id"),
                    "name": get_best_name(e, "entity"),
                }
                for e in ent_data
                if e.get("device_id") == did and e.get("entity_id") != entity_id
            ][:15]

        final_area_id = resolve_area_id(entity, dev_map)
        if final_area_id and final_area_id in area_map:
            result["area_info"] = {
                "id": final_area_id,
                "name": area_map[final_area_id].get("name"),
            }

        states_map, state_warn = _get_all_states(ha_url, ha_token)
        if state_warn:
            warnings.append(state_warn)
        if entity_id in states_map:
            result["current_state"] = _minify_state(states_map[entity_id])
            sv = states_map[entity_id].get("state")
            if sv == "unavailable":
                result["issues"].append("Entity is UNAVAILABLE — check device / integration")
            elif sv == "unknown":
                result["issues"].append("Entity state is UNKNOWN")

        auto_refs = _find_automations_for_entity(entity_id, automations)
        if include_automation_code:
            auto_map = {a.get("alias"): a for a in automations}
            for ref in auto_refs:
                src = auto_map.get(ref["alias"])
                if src:
                    code_item = {k: v for k, v in src.items() if k != "id"}
                    ref["code"] = yaml.dump(
                        code_item,
                        allow_unicode=True,
                        default_flow_style=False,
                        sort_keys=False,
                    )
        result["automations"] = auto_refs

        conflicts = _get_conflict_analysis(entity_id, automations)
        result["conflict_analysis"] = conflicts
        if conflicts["race_condition_risk"]:
            n = len(conflicts["controlling_automations"])
            result["issues"].append(
                f"RACE CONDITION: {n} automations control this entity simultaneously"
            )
            result["recommendations"].append(
                "Use 'mode: restart' or 'mode: single' to prevent conflicts"
            )
        if conflicts["feedback_loop_risk"]:
            result["issues"].append("FEEDBACK LOOP: automation triggers on entity it also controls")
            result["recommendations"].append("Add conditions to prevent infinite loops")

        if entity.get("disabled_by"):
            result["issues"].append(f"Entity DISABLED by: {entity['disabled_by']}")
        if not result["issues"]:
            result["recommendations"].append("Entity appears healthy")

        dq_quality: dict[str, str] = {}
        dq_quality["registry"] = "complete"
        dq_quality["automations"] = "failed" if auto_warn else "complete"
        dq_quality["states_api"] = "failed" if state_warn else "complete"
        if dq_quality["automations"] == "failed" and auto_warn:
            dq_quality["automations_error"] = auto_warn
        if dq_quality["states_api"] == "failed" and state_warn:
            dq_quality["states_error"] = state_warn
        if all(v == "complete" for k, v in dq_quality.items() if not k.endswith("_error")):
            dq_quality = {"overall": "complete"}
        result["data_quality"] = dq_quality

        result["warnings"] = warnings
        return result

    except Exception as exc:
        _logger.exception("_do_get_entity_with_automations failed")
        return {"success": False, "error": str(exc)}


def _do_investigate_entity(
    search_term: str,
    include_automation_code: bool,
    include_history: bool,
    hours_back: int,
    config_path: str,
    ha_url: str,
    ha_token: str,
) -> dict[str, Any]:
    """Comprehensive diagnostics for entity/area in one call."""
    warnings: list[str] = []
    try:
        ent_data, dev_data, area_data = _load_registries(config_path)
        dev_map = {d["id"]: d for d in dev_data}
        area_map = {a["id"]: a for a in area_data}
        automations, auto_warn = _load_automations(config_path)
        if auto_warn:
            warnings.append(auto_warn)

        raw_terms = [t.strip().lower() for t in search_term.split(",") if t.strip()]
        if not raw_terms:
            return {"success": False, "error": "Empty search_term"}

        result: dict[str, Any] = {
            "success": True,
            "search_term": search_term,
            "matched_entities": [],
            "area_context": None,
            "automations": [],
            "conflicts": [],
            "related_sensors": [],
            "issues": [],
            "recommendations": [],
            "warnings": warnings,
            "summary": {},
        }

        matched_area: dict | None = None  # type: ignore[type-arg]
        for term in raw_terms:
            for area in area_data:
                area_name = (area.get("name") or "").lower()
                if term in area_name or area_name in term:
                    matched_area = area
                    break
            if matched_area:
                break

        matched_eids: set[str] = set()
        for entity in ent_data:
            eid = entity.get("entity_id", "")
            name = get_best_name(entity, "entity").lower()
            area_id = resolve_area_id(entity, dev_map)
            hit = any(t in eid.lower() or t in name for t in raw_terms)
            if not hit and matched_area and area_id == matched_area.get("id"):
                hit = True
            if hit:
                matched_eids.add(eid)

        states_map, state_warn = _get_all_states(ha_url, ha_token)
        if state_warn:
            warnings.append(state_warn)

        entities_out: list[dict] = []  # type: ignore[type-arg]
        primary_entity: str | None = None
        _primary_domains = {"light", "switch", "climate", "cover", "fan", "vacuum"}

        for entity in ent_data:
            eid = entity.get("entity_id")
            if eid not in matched_eids:
                continue
            domain = eid.split(".")[0]
            info: dict[str, Any] = {
                "entity_id": eid,
                "name": get_best_name(entity, "entity"),
                "platform": entity.get("platform"),
                "domain": domain,
            }
            did = entity.get("device_id")
            if did and did in dev_map:
                info["device"] = get_best_name(dev_map[did], "device")
                info["manufacturer"] = dev_map[did].get("manufacturer")
            aid = resolve_area_id(entity, dev_map)
            if aid and aid in area_map:
                info["area"] = area_map[aid].get("name")
            if eid in states_map:
                s = states_map[eid]
                info["state"] = s.get("state")
                info["last_changed"] = s.get("last_changed")
                if s.get("state") == "unavailable":
                    result["issues"].append(f"{eid} is UNAVAILABLE")
                elif s.get("state") == "unknown":
                    result["issues"].append(f"{eid} has UNKNOWN state")
            entities_out.append(info)

            if primary_entity is None or domain in _primary_domains:
                if any(
                    t in eid.lower() or t in get_best_name(entity, "entity").lower()
                    for t in raw_terms
                ):
                    primary_entity = eid

        result["matched_entities"] = entities_out[:50]

        if matched_area:
            aid = matched_area["id"]
            ae_count = sum(1 for e in ent_data if resolve_area_id(e, dev_map) == aid)
            ad_count = sum(1 for d in dev_data if d.get("area_id") == aid)
            au = sum(
                1
                for e in ent_data
                if resolve_area_id(e, dev_map) == aid
                and e.get("entity_id") in states_map
                and states_map[e["entity_id"]].get("state") in ("unavailable", "unknown")
            )
            result["area_context"] = {
                "id": aid,
                "name": matched_area.get("name"),
                "devices": ad_count,
                "entities": ae_count,
                "unavailable": au,
            }

        seen_autos: set[str] = set()
        all_auto_refs: list[dict] = []  # type: ignore[type-arg]
        for eid in matched_eids:
            for ref in _find_automations_for_entity(eid, automations):
                alias = ref["alias"]
                if alias not in seen_autos:
                    seen_autos.add(alias)
                    ref["related_entity"] = eid
                    all_auto_refs.append(ref)
        for item in automations:
            alias = item.get("alias", "")
            if any(t in alias.lower() for t in raw_terms) and alias not in seen_autos:
                seen_autos.add(alias)
                all_auto_refs.append(
                    {
                        "alias": alias,
                        "mode": item.get("mode", "single"),
                        "usage": ["name_match"],
                        "related_entity": None,
                    }
                )

        if include_automation_code:
            auto_map = {a.get("alias"): a for a in automations}
            for ref in all_auto_refs:
                src = auto_map.get(ref["alias"])
                if src:
                    code_item = {k: v for k, v in src.items() if k != "id"}
                    ref["code"] = yaml.dump(
                        code_item,
                        allow_unicode=True,
                        default_flow_style=False,
                        sort_keys=False,
                    )

        result["automations"] = all_auto_refs[:20]

        if primary_entity:
            conflicts = _get_conflict_analysis(primary_entity, automations)
            if conflicts["race_condition_risk"] or conflicts["feedback_loop_risk"]:
                result["conflicts"] = {"entity": primary_entity, **conflicts}
                if conflicts["race_condition_risk"]:
                    n = len(conflicts["controlling_automations"])
                    result["issues"].append(
                        f"RACE CONDITION on {primary_entity}: {n} automations control it"
                    )
                if conflicts["feedback_loop_risk"]:
                    result["issues"].append(f"FEEDBACK LOOP on {primary_entity}")

        _sensor_kw = {
            "presence",
            "illuminance",
            "temperature",
            "humidity",
            "motion",
            "occupancy",
            "lux",
            "battery",
        }
        if matched_area:
            aid = matched_area["id"]
            for entity in ent_data:
                eid = entity.get("entity_id", "")
                if resolve_area_id(entity, dev_map) != aid:
                    continue
                if eid.split(".")[0] not in ("sensor", "binary_sensor"):
                    continue
                name_low = get_best_name(entity, "entity").lower()
                if any(kw in eid.lower() or kw in name_low for kw in _sensor_kw):
                    si: dict[str, Any] = {
                        "entity_id": eid,
                        "name": get_best_name(entity, "entity"),
                    }
                    if eid in states_map:
                        si["state"] = states_map[eid].get("state")
                        si["unit"] = (
                            states_map[eid].get("attributes", {}).get("unit_of_measurement")
                        )
                    result["related_sensors"].append(si)
        result["related_sensors"] = result["related_sensors"][:15]

        history_success: bool | None = None
        if include_history and primary_entity and ha_url and ha_token:
            end_time = datetime.now(UTC)
            start_time = end_time - timedelta(hours=min(hours_back, 168))
            url = _build_history_url(
                start_time, entity_id=primary_entity, minimal=True, end_time=end_time
            )
            hist_res = make_ha_request(ha_url, ha_token, url)
            if hist_res["success"] and hist_res["data"] and hist_res["data"][0]:
                history_success = True
                raw = hist_res["data"][0]
                result["history"] = {
                    "entity_id": primary_entity,
                    "period_hours": hours_back,
                    "total_changes": len(raw),
                    "recent_changes": [
                        {"state": c.get("state"), "time": c.get("last_changed")} for c in raw[-10:]
                    ],
                }
            else:
                history_success = False
                warnings.append(f"History fetch failed for {primary_entity}")

        data_quality: dict[str, str] = {}
        data_quality["registry"] = "complete"
        data_quality["automations"] = "failed" if auto_warn else "complete"
        data_quality["states_api"] = "failed" if state_warn else "complete"
        if include_history and primary_entity and ha_url and ha_token:
            data_quality["history"] = "complete" if history_success else "failed"
            if history_success is False:
                data_quality["history_error"] = f"History fetch failed for {primary_entity}"
        if data_quality["automations"] == "failed" and auto_warn:
            data_quality["automations_error"] = auto_warn
        if data_quality["states_api"] == "failed" and state_warn:
            data_quality["states_error"] = state_warn
        if all(v == "complete" for k, v in data_quality.items() if not k.endswith("_error")):
            data_quality = {"overall": "complete"}
        result["data_quality"] = data_quality

        if not result["issues"]:
            result["recommendations"].append("All matched entities appear healthy")
        else:
            if any("UNAVAILABLE" in i for i in result["issues"]):
                result["recommendations"].append(
                    "Check device power/connectivity and integration status"
                )
            if any("RACE CONDITION" in i for i in result["issues"]):
                result["recommendations"].append(
                    "Review automations controlling the same entity — use mode: restart"
                )
            if any("FEEDBACK LOOP" in i for i in result["issues"]):
                result["recommendations"].append("Add state conditions to prevent infinite loops")

        result["summary"] = {
            "entities_found": len(entities_out),
            "automations_found": len(all_auto_refs),
            "issues_count": len(result["issues"]),
            "area": matched_area.get("name") if matched_area else None,
            "primary_entity": primary_entity,
        }
        result["warnings"] = warnings
        return result

    except Exception as exc:
        _logger.exception("_do_investigate_entity failed")
        return {"success": False, "error": str(exc)}


def _do_get_area_diagnostic(
    area_name: str,
    include_automations: bool,
    include_sensors: bool,
    config_path: str,
    ha_url: str,
    ha_token: str,
) -> dict[str, Any]:
    """Full area/room diagnostics in a single query."""
    warnings: list[str] = []
    try:
        ent_data, dev_data, area_data = _load_registries(config_path)
        dev_map = {d["id"]: d for d in dev_data}

        name_lower = area_name.lower()
        area: dict | None = None  # type: ignore[type-arg]
        for a in area_data:
            if a.get("id") == area_name or (a.get("name") or "").lower() == name_lower:
                area = a
                break
        if not area:
            for a in area_data:
                if name_lower in (a.get("name") or "").lower():
                    area = a
                    break
        if not area:
            return {"success": False, "error": f"Area '{area_name}' not found"}

        area_id = area["id"]
        states_map, state_warn = _get_all_states(ha_url, ha_token)
        if state_warn:
            warnings.append(state_warn)

        area_entities = [e for e in ent_data if resolve_area_id(e, dev_map) == area_id]
        by_domain: dict[str, list] = defaultdict(list)  # type: ignore[type-arg]
        unavailable: list[str] = []
        sensor_readings: list[dict] = []  # type: ignore[type-arg]

        for entity in area_entities:
            eid = entity.get("entity_id", "")
            domain = eid.split(".")[0]
            name = get_best_name(entity, "entity")
            info: dict[str, Any] = {"entity_id": eid, "name": name}
            if eid in states_map:
                state = states_map[eid].get("state")
                info["state"] = state
                if state in ("unavailable", "unknown"):
                    unavailable.append(eid)
                if (
                    include_sensors
                    and domain == "sensor"
                    and state not in ("unavailable", "unknown", "")
                ):
                    unit = states_map[eid].get("attributes", {}).get("unit_of_measurement", "")
                    sensor_readings.append(
                        {
                            "entity_id": eid,
                            "name": name,
                            "value": state,
                            "unit": unit,
                        }
                    )
            by_domain[domain].append(info)

        area_automations: list[dict] = []  # type: ignore[type-arg]
        auto_warn: str | None = None
        if include_automations:
            automations, auto_warn = _load_automations(config_path)
            if auto_warn:
                warnings.append(auto_warn)
            area_eids = {e.get("entity_id") for e in area_entities}
            seen: set[str] = set()
            for item in automations:
                item_str = str(item)
                alias = item.get("alias", "Unnamed")
                for eid in area_eids:
                    if eid in item_str and alias not in seen:
                        seen.add(alias)
                        area_automations.append(
                            {
                                "alias": alias,
                                "mode": item.get("mode", "single"),
                                "related_entity": eid,
                            }
                        )
                        break
                if name_lower in alias.lower() and alias not in seen:
                    seen.add(alias)
                    area_automations.append(
                        {
                            "alias": alias,
                            "mode": item.get("mode", "single"),
                            "related_entity": None,
                        }
                    )

        issues: list[str] = []
        if unavailable:
            preview = ", ".join(unavailable[:5])
            suffix = f" (+{len(unavailable) - 5} more)" if len(unavailable) > 5 else ""
            issues.append(f"{len(unavailable)} entities unavailable: {preview}{suffix}")
        if not area_entities:
            issues.append("No entities assigned to this area")

        area_devices = [d for d in dev_data if d.get("area_id") == area_id]

        data_quality: dict[str, str] = {}
        data_quality["registry"] = "complete"
        data_quality["states_api"] = "failed" if state_warn else "complete"
        if include_automations:
            data_quality["automations"] = "failed" if auto_warn else "complete"
            if auto_warn:
                data_quality["automations_error"] = auto_warn
        if data_quality["states_api"] == "failed" and state_warn:
            data_quality["states_error"] = state_warn
        if all(v == "complete" for k, v in data_quality.items() if not k.endswith("_error")):
            data_quality = {"overall": "complete"}

        return {
            "success": True,
            "data_quality": data_quality,
            "area_info": {
                "id": area_id,
                "name": area.get("name"),
                "devices_count": len(area_devices),
                "entities_count": len(area_entities),
                "unavailable_count": len(unavailable),
            },
            "entities_by_domain": {
                domain: {"count": len(ents), "entities": ents[:20]}
                for domain, ents in sorted(by_domain.items())
            },
            "sensor_readings": sensor_readings[:20] if include_sensors else None,
            "automations": area_automations[:15],
            "issues": issues,
            "recommendations": (
                ["Check device connectivity for unavailable entities"]
                if unavailable
                else ["Area looks healthy"]
            ),
            "warnings": warnings,
        }

    except Exception as exc:
        _logger.exception("_do_get_area_diagnostic failed")
        return {"success": False, "error": str(exc)}


def _read_audit_yaml(path: Path, *, mapping: bool) -> tuple[list[dict[str, Any]], str]:
    """Read the directly declared script or scene records for a partial audit."""
    try:
        with path.open(encoding="utf-8") as file:
            data = yaml.load(file, Loader=HomeAssistantLoader)  # nosec B506
    except FileNotFoundError:
        return [], "NOT_PRESENT"
    except (OSError, UnicodeError, yaml.YAMLError):
        return [], "FAILED"
    if data is None:
        return [], "SCANNED"
    if mapping:
        if not isinstance(data, dict):
            return [], "FAILED"
        records = list(data.values())
    else:
        if not isinstance(data, list):
            return [], "FAILED"
        records = data
    if not all(isinstance(record, dict) for record in records):
        return [], "FAILED"
    return records, "SCANNED"


def _read_configuration_root(config_path: str) -> tuple[dict[str, Any] | None, str]:
    """Read the root configuration document with an explicit coverage state."""
    path = Path(config_path) / "configuration.yaml"
    try:
        with path.open(encoding="utf-8") as file:
            data = yaml.load(file, Loader=HomeAssistantLoader)  # nosec B506
    except FileNotFoundError:
        return None, "NOT_PRESENT"
    except (OSError, UnicodeError, yaml.YAMLError):
        return None, "FAILED"
    if data is None:
        return {}, "SCANNED"
    if not isinstance(data, dict):
        return None, "FAILED"
    return data, "SCANNED"


def _read_include_file(path: Path) -> Any:
    with path.open(encoding="utf-8") as file:
        return yaml.load(file, Loader=HomeAssistantLoader)  # nosec B506


def _read_cached_include(path: Path, source_cache: dict[Path, Any] | None) -> Any:
    """Read one include once per audit when a source cache is supplied."""
    cache_key = _resolve_path(path) or path
    if source_cache is not None and cache_key in source_cache:
        return source_cache[cache_key]
    data = _read_include_file(path)
    if source_cache is not None:
        source_cache[cache_key] = data
    return data


def _resolve_root_source(
    config_path: str, filename: str, source_cache: dict[Path, Any] | None = None
) -> tuple[Any, bool, str]:
    """Load one root YAML source and resolve its supported includes safely.

    Args:
        config_path: Home Assistant configuration directory.
        filename: Root source file name.

    Returns:
        The resolved source object, whether every include resolved, and the
        coverage status of the read.
    """
    path = Path(config_path) / filename
    if not path.exists():
        return None, False, "NOT_PRESENT"
    try:
        data = _read_cached_include(path, source_cache)
    except (OSError, UnicodeError, yaml.YAMLError):
        return None, False, "FAILED"
    if data is None:
        return None, True, "SCANNED"
    root = Path(config_path).resolve()
    resolved, complete = _resolve_package_data(
        data, root, root, {path.resolve()}, 0, source_cache=source_cache
    )
    if resolved is _CYCLIC_COLLECTION:
        return None, False, "INSUFFICIENT_COVERAGE"
    if isinstance(resolved, HomeAssistantTag):
        return None, False, "INSUFFICIENT_COVERAGE"
    return resolved, complete, "SCANNED"


def _read_root_mapping_audit(
    config_path: str, filename: str, source_cache: dict[Path, Any] | None = None
) -> tuple[list[Any], frozenset[str] | None, str]:
    """Read mapping records and their ids from one source snapshot.

    Args:
        config_path: Home Assistant configuration directory.
        filename: Root source file name.

    Returns:
        The mapping values, their string keys, and the coverage status.
        ``None`` ids mean the source could not be read as a complete mapping.
    """
    resolved, complete, status = _resolve_root_source(config_path, filename, source_cache)
    if status == "NOT_PRESENT":
        return [], frozenset(), status
    if status != "SCANNED":
        return [], None, status
    if isinstance(resolved, dict):
        records = list(resolved.values())
        ids = frozenset(key for key in resolved if isinstance(key, str) and key)
    elif resolved is None:
        records, ids = [], frozenset()
    else:
        return [], None, "FAILED"
    if not all(isinstance(record, dict) for record in records):
        return records, ids, "PARTIAL"
    return records, ids, "SCANNED" if complete else "PARTIAL"


def _read_root_audit_yaml(
    config_path: str,
    filename: str,
    *,
    mapping: bool,
    source_cache: dict[Path, Any] | None = None,
) -> tuple[list[Any], str]:
    """Load one root YAML source and resolve supported includes safely."""
    resolved, complete, status = _resolve_root_source(config_path, filename, source_cache)
    if status != "SCANNED":
        return [], status
    if mapping and isinstance(resolved, dict):
        records = list(resolved.values())
    elif not mapping and isinstance(resolved, list):
        records = resolved
    elif resolved is None:
        records = []
    else:
        return [], "FAILED"
    if not all(isinstance(record, dict) for record in records):
        return records, "PARTIAL"
    return records, "SCANNED" if complete else "PARTIAL"


class _InputCycle(Exception):
    """Raised when substituting blueprint inputs meets a reference cycle."""


def _find_blueprint_instances(value: Any) -> list[dict[str, Any]]:
    """Collect the blueprint instances defined anywhere in a scanned source.

    Each container is visited once per object identity, so a shared alias node is
    scanned once and a reference cycle stops where it started. Distinct
    instances that point at the same blueprint are all kept.

    Args:
        value: Parsed configuration value.

    Returns:
        Every mapping that holds a ``use_blueprint`` mapping.
    """
    found: list[dict[str, Any]] = []
    visited: set[int] = set()

    def walk(node: Any) -> None:
        if not isinstance(node, (dict, list)):
            return
        identity = id(node)
        if identity in visited:
            return
        visited.add(identity)
        if isinstance(node, dict):
            if isinstance(node.get("use_blueprint"), dict):
                found.append(node)
            children: Iterable[Any] = (
                value for key, value in node.items() if key != "use_blueprint"
            )
        else:
            children = node
        for child in children:
            walk(child)

    walk(value)
    return found


def _substitute_blueprint_inputs(value: Any, inputs: dict[str, Any]) -> tuple[Any, bool]:
    """Substitute ``!input`` placeholders while keeping shared nodes shared.

    Args:
        value: Parsed blueprint body, without its metadata.
        inputs: Inputs the instance effectively uses.

    Returns:
        The substituted body and whether it could be walked to the end. A
        reference cycle leaves the body unsubstituted and reports ``False``.
    """
    memo: dict[int, Any] = {}
    active: set[int] = set()

    def walk(node: Any) -> Any:
        if isinstance(node, str) and node.startswith("!input ") and len(node) > 7:
            return inputs.get(node[7:].strip(), node)
        if not isinstance(node, (dict, list)):
            return node
        identity = id(node)
        if identity in memo:
            return memo[identity]
        if identity in active:
            raise _InputCycle
        active.add(identity)
        try:
            if isinstance(node, dict):
                memo[identity] = {key: walk(item) for key, item in node.items()}
            else:
                memo[identity] = [walk(item) for item in node]
        finally:
            active.discard(identity)
        return memo[identity]

    try:
        return walk(value), True
    except _InputCycle:
        return value, False


def _blueprint_has_visibility_rules(declared: Any) -> bool:
    """Return whether metadata is cyclic or uses conditional visibility."""
    active: set[int] = set()
    visited: set[int] = set()

    def walk(node: Any) -> bool:
        if not isinstance(node, (dict, list)):
            return False
        identity = id(node)
        if identity in active:
            return True
        if identity in visited:
            return False
        active.add(identity)
        try:
            if isinstance(node, dict) and "visible" in node:
                return True
            children = node if isinstance(node, list) else node.values()
            return any(walk(child) for child in children)
        finally:
            active.discard(identity)
            visited.add(identity)

    return walk(declared)


def _blueprint_inputs_with_defaults(declared: Any, supplied: dict[str, Any]) -> dict[str, Any]:
    """Resolve the inputs a blueprint instance effectively uses.

    Mirrors Home Assistant: a value under ``blueprint.input`` that is a section
    contributes the inputs of its own ``input`` mapping, and an input the
    instance does not supply takes its declared ``default``.

    Args:
        declared: The ``blueprint.input`` mapping of the blueprint.
        supplied: The ``input`` mapping of the instance.

    Returns:
        The supplied inputs extended with the declared defaults.
    """
    effective: dict[str, Any] = dict(supplied)
    if not isinstance(declared, dict):
        return effective
    flattened: dict[str, Any] = {}
    for name, value in declared.items():
        section = value.get("input") if isinstance(value, dict) and value else None
        if isinstance(section, dict):
            flattened.update(section)
        else:
            flattened[name] = value
    for name, spec in flattened.items():
        if name not in effective and isinstance(spec, dict) and "default" in spec:
            effective[name] = spec["default"]
    return effective


def _has_unresolved_source_tag(value: Any, _visited: set[int] | None = None) -> bool:
    """Return whether a resolved blueprint still contains an unexpanded YAML tag.

    Mapping keys are inspected as well as values: a tagged key hides the
    meaning of the members listed under it just as a tagged value does.
    """
    if isinstance(value, HomeAssistantTag):
        return True
    if not isinstance(value, (dict, list)):
        return False
    visited = set() if _visited is None else _visited
    identity = id(value)
    if identity in visited:
        return False
    visited.add(identity)
    if isinstance(value, list):
        return any(_has_unresolved_source_tag(child, visited) for child in value)
    return any(
        _has_unresolved_source_tag(key, visited) or _has_unresolved_source_tag(child, visited)
        for key, child in value.items()
    )


def _has_unresolved_input(value: Any) -> bool:
    """Return whether a resolved blueprint still contains ``!input`` placeholders.

    Each container is visited once per object identity, so a reference cycle
    stops where it started.

    Args:
        value: A blueprint record after its inputs were substituted.

    Returns:
        True when at least one placeholder was not substituted.
    """
    visited: set[int] = set()

    def walk(node: Any) -> bool:
        if isinstance(node, str):
            return node.startswith("!input ")
        if not isinstance(node, (dict, list)):
            return False
        identity = id(node)
        if identity in visited:
            return False
        visited.add(identity)
        if isinstance(node, dict):
            return any(
                (isinstance(key, str) and key.startswith("!input ")) or walk(item)
                for key, item in node.items()
            )
        return any(walk(item) for item in node)

    return walk(value)


def _used_blueprint_paths(instances: Iterable[dict[str, Any]], domain: str) -> set[str]:
    """Name the blueprint files that the instances of one domain use.

    Args:
        instances: Records that hold a ``use_blueprint`` mapping.
        domain: The blueprint domain, such as ``automation``.

    Returns:
        The used files as paths relative to the ``blueprints`` directory.
    """
    used: set[str] = set()
    for instance in instances:
        use_blueprint = instance.get("use_blueprint")
        if not isinstance(use_blueprint, dict):
            continue
        relative = use_blueprint.get("path")
        if isinstance(relative, str) and relative:
            used.add(Path(domain, relative).as_posix())
    return used


def _collect_blueprint_references(
    config_path: str,
    instances: list[dict[str, Any]],
    domain: str,
) -> tuple[list[dict[str, Any]], str]:
    """Resolve blueprint instance inputs into concrete reference records.

    Home Assistant loads a blueprint only from ``blueprints/<domain>/<path>``,
    with the instance path relative to that domain directory.

    Args:
        config_path: Home Assistant configuration directory.
        instances: Records that hold a ``use_blueprint`` mapping.
        domain: The blueprint domain, such as ``automation``.

    Returns:
        The resolved records and the coverage status of the resolution.
    """
    if not instances:
        return [], "NOT_PRESENT"
    blueprint_root = (Path(config_path).resolve() / "blueprints").resolve()
    domain_root = (blueprint_root / domain).resolve()
    if blueprint_root not in domain_root.parents:
        return [], "FAILED"
    records: list[dict[str, Any]] = []
    complete = True
    for instance in instances:
        use_blueprint = instance.get("use_blueprint")
        if not isinstance(use_blueprint, dict):
            continue
        relative = use_blueprint.get("path")
        if not isinstance(relative, str) or not relative:
            complete = False
            continue
        resolved = _resolve_path(domain_root / relative)
        if resolved is None or domain_root not in resolved.parents or not resolved.is_file():
            complete = False
            continue
        try:
            blueprint = _read_include_file(resolved)
        except (OSError, UnicodeError, yaml.YAMLError):
            complete = False
            continue
        if not isinstance(blueprint, dict):
            complete = False
            continue
        supplied = use_blueprint.get("input", {})
        if not isinstance(supplied, dict):
            supplied = {}
        metadata = blueprint.get("blueprint", {})
        declared_inputs = metadata.get("input") if isinstance(metadata, dict) else None
        if _blueprint_has_visibility_rules(metadata):
            # Conditional visibility can discard supplied values. Until those
            # rules are evaluated, references from this instance are unknown.
            complete = False
            continue
        inputs = _blueprint_inputs_with_defaults(declared_inputs, supplied)
        resolved_blueprint, acyclic = _substitute_blueprint_inputs(
            {key: value for key, value in blueprint.items() if key != "blueprint"}, inputs
        )
        if not acyclic or _has_unresolved_input(resolved_blueprint):
            # An input the instance does not supply and the blueprint does not
            # default, or a reference cycle, leaves the references unknown.
            complete = False
        if _has_unresolved_source_tag(resolved_blueprint):
            # Home Assistant resolves includes when it loads a blueprint; an
            # unexpanded include means the references scanned here are partial.
            complete = False
        records.append(resolved_blueprint)
    return records, "SCANNED" if complete else "PARTIAL"


_DEFAULT_DASHBOARD_FILE = "ui-lovelace.yaml"


def _path_has_symlink_component(root: Path, path: Path) -> bool:
    """Return whether any component below root is a symlink."""
    try:
        relative = path.relative_to(root)
    except ValueError:
        return True
    current = root
    for part in relative.parts:
        current = current / part
        if current.is_symlink():
            return True
    return False


def _read_yaml_dashboard(config_path: str, filename: str) -> tuple[Any, bool]:
    """Read one YAML-mode dashboard file and resolve its includes.

    Args:
        config_path: Home Assistant configuration directory.
        filename: Dashboard file name relative to that directory.

    Returns:
        The resolved dashboard configuration, ``None`` for an empty file, and
        whether the file could be read completely.
    """
    root = Path(config_path).resolve()
    paths = _resolve_package_include_path(root, root, filename)
    if paths is None:
        return None, False
    lexical, dashboard_file = paths
    if _path_has_symlink_component(root, lexical):
        return None, False
    try:
        dashboard_data = _read_include_file(dashboard_file)
    except (OSError, UnicodeError, yaml.YAMLError):
        return None, False
    resolved, complete = _resolve_package_data(
        dashboard_data,
        root,
        dashboard_file.parent,
        {(root / "configuration.yaml").resolve(), dashboard_file},
        0,
        reject_symlinks=True,
    )
    if resolved is None:
        return None, complete
    if isinstance(resolved, dict):
        return resolved, complete
    return None, False


def _collect_storage_dashboards(config_path: str) -> tuple[list[Any], bool]:
    """Read every storage-mode dashboard configuration from ``.storage``.

    Home Assistant keeps each named storage dashboard in
    ``.storage/lovelace.<id>`` under ``data.config``; a dashboard that was never
    edited stores ``config`` as ``null``.

    Args:
        config_path: Home Assistant configuration directory.

    Returns:
        The dashboard configurations and whether every file was readable.
    """
    records: list[Any] = []
    complete = True
    try:
        storage_files = sorted((Path(config_path).resolve() / ".storage").glob("lovelace.*"))
        for storage_file in storage_files:
            if (
                _path_has_symlink_component(Path(config_path).resolve(), storage_file)
                or not storage_file.is_file()
            ):
                complete = False
                continue
            dashboard = load_registry(storage_file.name, config_path, use_cache=False)
            if not isinstance(dashboard, dict):
                complete = False
                continue
            data = dashboard.get("data")
            if not isinstance(data, dict) or "config" not in data:
                complete = False
                continue
            config = data["config"]
            if isinstance(config, dict):
                records.append(config)
            elif config is not None:
                complete = False
    except OSError:
        return [], False
    return records, complete


def _read_dashboard_storage(name: str, config_path: str) -> tuple[dict[str, Any] | None, bool]:
    """Read one dashboard storage file, telling absent from unreadable.

    Args:
        name: Storage file name under ``.storage``.
        config_path: Home Assistant configuration directory.

    Returns:
        The stored object and ``True`` when it was read, ``None`` and ``True``
        when no such file exists, or ``None`` and ``False`` when the file exists
        but was not read as a JSON object.
    """
    root = Path(config_path).resolve()
    path = root / ".storage" / name
    if _path_has_symlink_component(root, path):
        return None, False
    data = load_registry(name, config_path, use_cache=False)
    if isinstance(data, dict) and data:
        return data, True
    return None, not path.exists()


def _collect_dashboard_records(
    config_path: str, configuration: dict[str, Any] | None
) -> tuple[list[Any], str]:
    """Collect storage and YAML dashboard sources, following each declaration.

    A dashboard is read from the file its ``filename`` names, from the default
    YAML file when it declares YAML mode without one, or from its storage file.
    A dashboard that is declared but cannot be read downgrades the coverage.

    Args:
        config_path: Home Assistant configuration directory.
        configuration: Parsed ``configuration.yaml`` content.

    Returns:
        The dashboard records to scan and the coverage status of the sources.
    """
    records: list[Any] = []
    declarations: list[Any] = []
    complete = True
    root = Path(config_path).resolve()
    if isinstance(configuration, dict) and "lovelace" in configuration:
        value, lovelace_complete = _resolve_package_data(
            configuration["lovelace"],
            root,
            root,
            {(root / "configuration.yaml").resolve()},
            0,
            reject_symlinks=True,
        )
        complete = complete and lovelace_complete
        if isinstance(value, (dict, list)):
            declarations.extend(value if isinstance(value, list) else [value])
        elif value is not None:
            complete = False

    # Home Assistant names an extra dashboard by its URL path under dashboards.
    for declaration in list(declarations):
        if isinstance(declaration, dict) and "dashboards" in declaration:
            nested = declaration["dashboards"]
            if isinstance(nested, dict):
                for named in nested.values():
                    if not isinstance(named, dict) or not named:
                        complete = False
                        continue
                    declarations.append(named)
            else:
                complete = False

    storage, storage_readable = _read_dashboard_storage("lovelace", config_path)
    complete = complete and storage_readable
    if storage is not None:
        data = storage.get("data")
        if not isinstance(data, dict):
            complete = False
            named_dashboards: Any = {}
        else:
            named_dashboards = data.get("dashboards", {})
            if "config" in data:
                default_config = data["config"]
                if isinstance(default_config, dict):
                    records.append(default_config)
                elif default_config is not None:
                    complete = False
            elif not isinstance(named_dashboards, dict) or not named_dashboards:
                complete = False
        if isinstance(named_dashboards, dict):
            for declaration in named_dashboards.values():
                if not isinstance(declaration, dict) or not declaration:
                    complete = False
                    continue
                records.append(declaration)
                declarations.append(declaration)
        else:
            complete = False

    dashboards, dashboards_readable = _read_dashboard_storage("lovelace_dashboards", config_path)
    complete = complete and dashboards_readable
    if dashboards is not None:
        data = dashboards.get("data")
        if not isinstance(data, dict):
            complete = False
        else:
            items = data.get("items")
            if isinstance(items, list):
                for item in items:
                    if not isinstance(item, dict) or not item:
                        complete = False
                        continue
                    records.append(item)
                    declarations.append(item)
            else:
                complete = False

    for declaration in declarations:
        if not isinstance(declaration, dict):
            complete = False
            continue
        filename = declaration.get("filename")
        if not (isinstance(filename, str) and filename):
            if declaration.get("mode") != "yaml":
                continue
            filename = _DEFAULT_DASHBOARD_FILE
        record, declaration_complete = _read_yaml_dashboard(config_path, filename)
        complete = complete and declaration_complete
        if record is not None:
            records.append(record)

    stored, storage_complete = _collect_storage_dashboards(config_path)
    records.extend(stored)
    complete = complete and storage_complete
    return records, "SCANNED" if complete else "PARTIAL"


_MAX_PACKAGE_INCLUDE_DEPTH = 32


def _resolve_path(path: Path) -> Path | None:
    try:
        return path.resolve()
    except (OSError, RuntimeError, ValueError):
        # ValueError: pathlib raises it for embedded NUL bytes in include paths.
        return None


def _resolve_package_include_path(
    root: Path, base_dir: Path, relative: str
) -> tuple[Path, Path] | None:
    if not relative:
        return None
    lexical = base_dir / relative
    resolved = _resolve_path(lexical)
    if resolved is None or (resolved != root and root not in resolved.parents):
        return None
    return lexical, resolved


_CYCLIC_COLLECTION = object()

# Upper bound on containers built while resolving the includes of one source.
_RESOLVE_CONTAINER_BUDGET = 100_000


class _ResolveBudget:
    """Per-call state that keeps include resolution bounded.

    ``memo`` maps a source container to its resolved form. The source object is
    stored with the entry so it stays alive and its ``id`` cannot be recycled.
    Only path-independent results are memoized: a result is stored when no
    cycle was met anywhere below the node, because a cycle marker depends on
    the path being walked. ``remaining`` bounds the containers built in all.
    """

    __slots__ = ("remaining", "memo", "cycle_hits")

    def __init__(self) -> None:
        self.remaining = _RESOLVE_CONTAINER_BUDGET
        self.memo: dict[tuple[int, Path, int, frozenset[Path]], tuple[Any, Any, bool]] = {}
        self.cycle_hits = 0


def _resolve_package_data(
    value: Any,
    root: Path,
    base_dir: Path,
    seen: set[Path],
    depth: int,
    active_collections: frozenset[int] = frozenset(),
    budget: _ResolveBudget | None = None,
    source_cache: dict[Path, Any] | None = None,
    reject_symlinks: bool = False,
) -> tuple[Any, bool]:
    """Resolve Home Assistant include directives while preserving coverage gaps.

    A node that many YAML aliases point at is resolved once and stays shared in
    the result instead of being rebuilt once per reference.
    """
    if budget is None:
        budget = _ResolveBudget()
    if depth >= _MAX_PACKAGE_INCLUDE_DEPTH:
        if isinstance(value, (dict, list)):
            return _CYCLIC_COLLECTION, False
        return value, False
    if isinstance(value, HomeAssistantTag):
        if value.tag == "include":
            mode = "!include"
        elif value.tag in {
            "include_dir_list",
            "include_dir_named",
            "include_dir_merge_list",
            "include_dir_merge_named",
        }:
            mode = f"!{value.tag}"
        else:
            return value, True
        paths = _resolve_package_include_path(root, base_dir, value.value)
        if paths is None:
            return value, False
        lexical, target = paths
        if reject_symlinks and _path_has_symlink_component(root, lexical):
            return value, False
        if target in seen:
            return value, False
        next_seen = seen | {target}
        if mode == "!include":
            try:
                data = _read_cached_include(target, source_cache)
            except (OSError, UnicodeError, yaml.YAMLError):
                return value, False
            if data is None:
                data = {}
            return _resolve_package_data(
                data,
                root,
                lexical.parent,
                next_seen,
                depth + 1,
                active_collections,
                budget,
                source_cache,
                reject_symlinks,
            )
        try:
            target_is_dir = target.is_dir()
        except OSError:
            return value, False
        if not target_is_dir:
            return value, False

        complete = True

        def mark_incomplete(_error: OSError) -> None:
            nonlocal complete
            complete = False

        if mode in {"!include_dir_list", "!include_dir_merge_list"}:
            combined: list[Any] = []
            for current_root, dirs, files in os.walk(
                lexical, followlinks=False, onerror=mark_incomplete
            ):
                dirs[:] = sorted(name for name in dirs if not name.startswith("."))
                for name in sorted(files):
                    if name.startswith(".") or name == "secrets.yaml" or not name.endswith(".yaml"):
                        continue
                    path = Path(current_root) / name
                    resolved_path = _resolve_path(path)
                    if resolved_path is None or (
                        resolved_path != root and root not in resolved_path.parents
                    ):
                        complete = False
                        continue
                    if reject_symlinks and _path_has_symlink_component(root, path):
                        complete = False
                        continue
                    try:
                        data = _read_cached_include(resolved_path, source_cache)
                    except (OSError, UnicodeError, yaml.YAMLError):
                        complete = False
                        continue
                    resolved_data, item_complete = _resolve_package_data(
                        data,
                        root,
                        path.parent,
                        next_seen | {resolved_path},
                        depth + 1,
                        active_collections,
                        budget,
                        source_cache,
                        reject_symlinks,
                    )
                    complete = complete and item_complete
                    if resolved_data is _CYCLIC_COLLECTION:
                        complete = False
                    elif resolved_data is None:
                        continue
                    elif mode == "!include_dir_list":
                        combined.append(resolved_data)
                    elif isinstance(resolved_data, list):
                        combined.extend(resolved_data)
                    else:
                        complete = False
            return combined, complete

        combined_mapping: dict[Any, Any] = {}
        for current_root, dirs, files in os.walk(
            lexical, followlinks=False, onerror=mark_incomplete
        ):
            dirs[:] = sorted(name for name in dirs if not name.startswith("."))
            for name in sorted(files):
                if name.startswith(".") or name == "secrets.yaml" or not name.endswith(".yaml"):
                    continue
                path = Path(current_root) / name
                resolved_path = _resolve_path(path)
                if resolved_path is None or (
                    resolved_path != root and root not in resolved_path.parents
                ):
                    complete = False
                    continue
                if reject_symlinks and _path_has_symlink_component(root, path):
                    complete = False
                    continue
                try:
                    data = _read_cached_include(resolved_path, source_cache)
                except (OSError, UnicodeError, yaml.YAMLError):
                    complete = False
                    continue
                resolved_data, item_complete = _resolve_package_data(
                    data,
                    root,
                    path.parent,
                    next_seen | {resolved_path},
                    depth + 1,
                    active_collections,
                    budget,
                    source_cache,
                    reject_symlinks,
                )
                complete = complete and item_complete
                if resolved_data is _CYCLIC_COLLECTION:
                    complete = False
                elif resolved_data is None:
                    if mode == "!include_dir_named":
                        key = path.stem
                        if key in combined_mapping:
                            complete = False
                        combined_mapping[key] = {}
                    continue
                elif mode == "!include_dir_named":
                    key = path.stem
                    if key in combined_mapping:
                        complete = False
                    combined_mapping[key] = resolved_data
                elif isinstance(resolved_data, dict):
                    if combined_mapping.keys() & resolved_data.keys():
                        complete = False
                    combined_mapping.update(resolved_data)
                else:
                    complete = False
        return combined_mapping, complete
    if isinstance(value, str):
        return value, True
    if isinstance(value, (dict, list)):
        identity = id(value)
        if identity in active_collections:
            budget.cycle_hits += 1
            return _CYCLIC_COLLECTION, False
        memo_key = (identity, base_dir, depth, frozenset(seen))
        cached = budget.memo.get(memo_key)
        if cached is not None and cached[0] is value:
            return cached[1], cached[2]
        if budget.remaining <= 0:
            return _CYCLIC_COLLECTION, False
        budget.remaining -= 1
        hits_before = budget.cycle_hits
        next_active = active_collections | {identity}
        if isinstance(value, dict):
            resolved_mapping: dict[Any, Any] = {}
            complete = True
            cyclic = False
            for key, item in value.items():
                resolved_item, item_complete = _resolve_package_data(
                    item,
                    root,
                    base_dir,
                    seen,
                    depth,
                    next_active,
                    budget,
                    source_cache,
                    reject_symlinks,
                )
                complete = complete and item_complete
                if resolved_item is _CYCLIC_COLLECTION:
                    cyclic = True
                    continue
                resolved_mapping[key] = resolved_item
            if cyclic and not resolved_mapping:
                return _CYCLIC_COLLECTION, False
            if budget.cycle_hits == hits_before:
                budget.memo[memo_key] = (value, resolved_mapping, complete)
            return resolved_mapping, complete
        resolved_items: list[Any] = []
        complete = True
        cyclic = False
        for item in value:
            resolved_item, item_complete = _resolve_package_data(
                item,
                root,
                base_dir,
                seen,
                depth,
                next_active,
                budget,
                source_cache,
                reject_symlinks,
            )
            complete = complete and item_complete
            if resolved_item is _CYCLIC_COLLECTION:
                cyclic = True
                continue
            resolved_items.append(resolved_item)
        if cyclic and not resolved_items:
            return _CYCLIC_COLLECTION, False
        if budget.cycle_hits == hits_before:
            budget.memo[memo_key] = (value, resolved_items, complete)

        return resolved_items, complete
    return value, True


def _package_scan_status(
    records: list[dict[str, Any]], failures: int
) -> tuple[list[dict[str, Any]], str]:
    if failures and not records:
        return [], "FAILED"
    return records, "PARTIAL" if failures else "SCANNED"


def _collect_package_records(
    config_path: str,
    configuration: dict[str, Any] | None,
    source_cache: dict[Path, Any] | None = None,
) -> tuple[list[dict[str, Any]], str]:
    """Collect package records from supported configuration include forms."""
    if not isinstance(configuration, dict) or "homeassistant" not in configuration:
        return [], "NOT_PRESENT"
    root = Path(config_path).resolve()
    configuration_path = root / "configuration.yaml"
    homeassistant = configuration["homeassistant"]
    base_dir = root
    seen = {configuration_path}
    depth = 0
    while isinstance(homeassistant, HomeAssistantTag) and homeassistant.tag == "include":
        if depth >= _MAX_PACKAGE_INCLUDE_DEPTH:
            return [], "FAILED"
        paths = _resolve_package_include_path(root, base_dir, homeassistant.value)
        if paths is None:
            return [], "FAILED"
        lexical, target = paths
        if target in seen:
            return [], "FAILED"
        try:
            loaded = _read_cached_include(target, source_cache)
        except (OSError, UnicodeError, yaml.YAMLError):
            return [], "FAILED"
        if loaded is None:
            loaded = {}
        homeassistant = loaded
        base_dir = lexical.parent
        seen = seen | {target}
        depth += 1
    if homeassistant is None:
        return [], "NOT_PRESENT"
    if not isinstance(homeassistant, dict):
        return [], "FAILED"
    packages = homeassistant.get("packages")
    if packages is None:
        return [], "NOT_PRESENT"
    if isinstance(packages, str) and not isinstance(packages, HomeAssistantTag):
        return [], "PARTIAL"
    packages, packages_complete = _resolve_package_data(
        packages, root, base_dir, seen, 0, source_cache=source_cache
    )
    if isinstance(packages, list):
        candidates = packages
    elif isinstance(packages, dict):
        candidates = list(packages.values())
    else:
        return [], "FAILED"
    records: list[dict[str, Any]] = []
    failures = 0 if packages_complete else 1
    for candidate in candidates:
        if isinstance(candidate, dict):
            records.append(candidate)
        else:
            failures += 1
    return _package_scan_status(records, failures)


_COVERAGE_SEVERITY = {"SCANNED": 0, "PARTIAL": 1, "FAILED": 2, "INSUFFICIENT_COVERAGE": 3}


def _worst_coverage(statuses: Iterable[str]) -> str:
    """Return the least complete of the coverage statuses of one source class.

    Args:
        statuses: Coverage statuses of the parts of a source class.

    Returns:
        The status that reports the least complete scan.
    """
    return max(statuses, key=lambda status: _COVERAGE_SEVERITY.get(status, 3))


def _labeled_configuration_values(configuration: dict[str, Any] | None, key: str) -> list[Any]:
    """Collect the values a configuration gives to a key and to its labeled sections.

    Home Assistant lets a key be split into sections that carry a label, such as
    ``automation manual:`` or ``template presence:``.

    Args:
        configuration: Parsed ``configuration.yaml`` content.
        key: The configuration key, for example ``automation``.

    Returns:
        The value of every matching section, in configuration order.
    """
    if not isinstance(configuration, dict):
        return []
    return [
        value
        for name, value in configuration.items()
        if name == key or (isinstance(name, str) and name.startswith(key + " "))
    ]


def _resolve_template_section(value: Any, root: Path, seen: set[Path]) -> tuple[list[Any], str]:
    """Resolve one ``template`` section and report how completely it was read.

    Args:
        value: The value of the section.
        root: Resolved configuration directory.
        seen: Include targets that are already being resolved.

    Returns:
        The template records and the coverage status of the section.
    """
    resolved, complete = _resolve_package_data(value, root, root, seen, 0)
    if resolved is _CYCLIC_COLLECTION or isinstance(resolved, HomeAssistantTag):
        # The template source is declared but entirely unreadable or unsupported.
        return [], "INSUFFICIENT_COVERAGE"
    if isinstance(resolved, list):
        return resolved, "SCANNED" if complete else "PARTIAL"
    if isinstance(resolved, dict):
        return [resolved], "SCANNED" if complete else "PARTIAL"
    if resolved is None:
        return [], "SCANNED" if complete else "INSUFFICIENT_COVERAGE"
    return [], "FAILED"


def _collect_group_records(
    config_path: str,
    configuration: dict[str, Any] | None,
    source_cache: dict[Path, Any] | None = None,
) -> tuple[list[Any], str]:
    """Collect root group declarations and their referenced entities.

    Args:
        config_path: Home Assistant configuration directory.
        configuration: Parsed ``configuration.yaml`` content.
        source_cache: Per-audit cache shared by include resolution.

    Returns:
        The group records and the coverage status of their source. Absent group
        configuration is ``NOT_PRESENT`` and does not reduce coverage.
    """
    sections = _labeled_configuration_values(configuration, "group")
    if not sections:
        return [], "NOT_PRESENT"
    root = Path(config_path).resolve()
    records: list[Any] = []
    complete = True
    for value in sections:
        resolved, resolved_complete = _resolve_package_data(
            value,
            root,
            root,
            {(root / "configuration.yaml").resolve()},
            0,
            source_cache=source_cache,
        )
        complete = complete and resolved_complete
        if isinstance(resolved, dict):
            records.append(resolved)
        elif isinstance(resolved, list):
            records.extend(resolved)
        elif resolved is None:
            continue
        else:
            complete = False
            continue
        if _has_unresolved_source_tag(resolved):
            # Members behind an unexpanded tag were not read. Literal siblings
            # are still scanned, but the section cannot count as complete.
            complete = False
    return records, "SCANNED" if complete else "PARTIAL"


def _collect_template_records(
    config_path: str, configuration: dict[str, Any] | None
) -> tuple[list[Any], str]:
    """Collect template records from the template key and its labeled sections."""
    sections = _labeled_configuration_values(configuration, "template")
    if not sections:
        return [], "NOT_PRESENT"
    root = Path(config_path).resolve()
    records: list[Any] = []
    statuses: list[str] = []
    for value in sections:
        resolved, status = _resolve_template_section(value, root, {root / "configuration.yaml"})
        records.extend(resolved)
        statuses.append(status)
    return records, _worst_coverage(statuses)


_CYCLE_DIGEST = hashlib.sha256(b"C").hexdigest()


def _hash_canonical_value(
    data: Any,
    active: set[int],
    memo: dict[int, str],
) -> str:
    """Hash one YAML node with bounded cycle and shared-alias expansion.

    Every node is tagged with its kind, so values from different type domains
    never share a digest: a mapping is not a sequence, an empty mapping is
    not an empty sequence, a key keeps its own type, and a YAML scalar such as
    a timestamp is not the string it renders to.
    """
    digest = hashlib.sha256()
    if isinstance(data, dict):
        node_id = id(data)
        if node_id in active:
            return _CYCLE_DIGEST
        if node_id in memo:
            return memo[node_id]
        active.add(node_id)
        try:
            digest.update(b"M")
            for key, value in sorted(
                data.items(), key=lambda item: (str(item[0]), type(item[0]).__name__)
            ):
                key_bytes = type(key).__name__.encode("utf-8") + b"\x00" + str(key).encode("utf-8")
                digest.update(len(key_bytes).to_bytes(8, "big"))
                digest.update(key_bytes)
                digest.update(bytes.fromhex(_hash_canonical_value(value, active, memo)))
        finally:
            active.discard(node_id)
        memo[node_id] = digest.hexdigest()
        return memo[node_id]
    if isinstance(data, list):
        node_id = id(data)
        if node_id in active:
            return _CYCLE_DIGEST
        if node_id in memo:
            return memo[node_id]
        active.add(node_id)
        try:
            digest.update(b"S")
            digest.update(len(data).to_bytes(8, "big"))
            for value in data:
                digest.update(bytes.fromhex(_hash_canonical_value(value, active, memo)))
        finally:
            active.discard(node_id)
        memo[node_id] = digest.hexdigest()
        return memo[node_id]
    digest.update(b"V")
    digest.update(type(data).__name__.encode("utf-8"))
    digest.update(b"\x00")
    digest.update(json.dumps(data, sort_keys=True, ensure_ascii=False, default=str).encode("utf-8"))
    return digest.hexdigest()


def _source_generation_digest(config_path: str, sources: dict[str, Any]) -> str:
    """Digest scanned sources without expanding shared YAML aliases."""
    digest = hashlib.sha256()
    root = str(Path(config_path).resolve()).encode("utf-8")
    digest.update(len(root).to_bytes(8, "big"))
    digest.update(root)
    digest.update(bytes.fromhex(_hash_canonical_value(sources, set(), {})))
    return digest.hexdigest()


def _without_dynamic_strings(data: Any, memo: dict[int, Any] | None = None) -> Any:
    """Return source data with Jinja strings and unresolved tags excluded from static scans.

    Each container is rebuilt once per object identity, so a node shared through
    YAML aliases is copied once and stays shared in the result, and a reference
    cycle reproduces itself instead of recursing forever.
    """
    if isinstance(data, HomeAssistantTag):
        return ""
    if isinstance(data, str):
        return "" if "{{" in data or "{%" in data else data
    if isinstance(data, list):
        known = {} if memo is None else memo
        node_id = id(data)
        if node_id in known:
            return known[node_id]
        items: list[Any] = []
        known[node_id] = items
        items.extend(_without_dynamic_strings(item, known) for item in data)
        return items
    if isinstance(data, dict):
        known = {} if memo is None else memo
        node_id = id(data)
        if node_id in known:
            return known[node_id]
        mapping: dict[Any, Any] = {}
        known[node_id] = mapping
        for key, value in data.items():
            mapping[key] = (
                ""
                if key in {"service", "action"} and isinstance(value, str)
                else _without_dynamic_strings(value, known)
            )
        return mapping
    return data


def _collect_dynamic_references(
    data: Any,
    found: set[str],
    visited: set[int] | None = None,
    unresolved: list[str] | None = None,
) -> None:
    """Collect references that require runtime Jinja evaluation.

    Each container is visited once per object identity, so a shared alias node
    is scanned once and a reference cycle stops where it started.

    Args:
        data: Parsed configuration value.
        found: Set receiving every literal entity id read from a template.
        visited: Identities of the containers already visited.
        unresolved: List receiving each template expression from which no
            literal entity id could be read, such as one that computes it.
    """
    if isinstance(data, HomeAssistantTag):
        if unresolved is not None:
            unresolved.append(str(data))
        return
    if isinstance(data, str):
        if "{{" in data or "{%" in data:
            literals: set[str] = set()
            _extract_entities_recursive({"entity_id": data}, literals)
            if literals:
                found.update(literals)
            elif unresolved is not None:
                unresolved.append(data)
    elif isinstance(data, (list, dict)):
        known = set() if visited is None else visited
        node_id = id(data)
        if node_id in known:
            return
        known.add(node_id)
        children = data if isinstance(data, list) else data.values()
        for child in children:
            _collect_dynamic_references(child, found, known, unresolved)


def _without_blueprint_instance_inputs(data: Any, memo: dict[int, Any] | None = None) -> Any:
    """Copy source data without supplied inputs of raw blueprint instances."""
    if not isinstance(data, (dict, list)):
        return data
    known = {} if memo is None else memo
    identity = id(data)
    if identity in known:
        return known[identity]
    if isinstance(data, list):
        items: list[Any] = []
        known[identity] = items
        items.extend(_without_blueprint_instance_inputs(item, known) for item in data)
        return items
    mapping: dict[Any, Any] = {}
    known[identity] = mapping
    for key, value in data.items():
        if key == "use_blueprint" and isinstance(value, dict):
            mapping[key] = {
                nested_key: _without_blueprint_instance_inputs(nested_value, known)
                for nested_key, nested_value in value.items()
                if nested_key != "input"
            }
        else:
            mapping[key] = _without_blueprint_instance_inputs(value, known)
    return mapping


def _extract_direct_script_calls(
    data: Any, found: set[str], _visited: set[int] | None = None
) -> None:
    """Collect direct script invocations before generic action names are blanked."""
    if not isinstance(data, (dict, list)):
        return
    visited = set() if _visited is None else _visited
    identity = id(data)
    if identity in visited:
        return
    visited.add(identity)
    if isinstance(data, dict):
        for key, value in data.items():
            if key in {"action", "service", "perform_action"} and isinstance(value, str):
                if re.fullmatch(r"script\.[a-z0-9_]+", value) and value not in {
                    "script.turn_on",
                    "script.turn_off",
                    "script.toggle",
                    "script.reload",
                }:
                    found.add(value)
            _extract_direct_script_calls(value, found, visited)
    else:
        for item in data:
            _extract_direct_script_calls(item, found, visited)


def _extract_explicit_entity_targets(
    data: Any,
    found: set[str],
    _visited: set[int] | None = None,
    numeric_state: bool = False,
) -> None:
    """Collect explicit entity and numeric-state threshold targets."""
    if not isinstance(data, (dict, list)):
        return
    visited = set() if _visited is None else _visited
    identity = id(data)
    if identity in visited:
        return
    visited.add(identity)
    pattern = re.compile(r"\b[a-z][a-z0-9_]*\.[a-z0-9_]+\b")
    if isinstance(data, dict):
        in_numeric_state = (
            numeric_state
            or data.get("platform") == "numeric_state"
            or data.get("trigger") == "numeric_state"
            or data.get("condition") == "numeric_state"
        )
        for key, value in data.items():
            if key == "entity_id":
                candidates = value if isinstance(value, list) else [value]
                for candidate in candidates:
                    if isinstance(candidate, str):
                        found.update(pattern.findall(candidate))
            elif in_numeric_state and key in {"above", "below"} and isinstance(value, str):
                found.update(pattern.findall(value))
            _extract_explicit_entity_targets(value, found, visited, in_numeric_state)
    else:
        for item in data:
            _extract_explicit_entity_targets(item, found, visited, numeric_state)


def _extract_entities_key_references(data: Any, found: set[str]) -> None:
    """Collect entity ids listed under an ``entities`` key.

    Home Assistant names the targets of a scene, and of a group defined inside a
    package, under ``entities`` rather than ``entity_id``, so the shared static
    extractor does not see them. The caller passes template strings blanked.

    Args:
        data: Parsed configuration value.
        found: Set receiving every listed entity id.
    """
    pattern = re.compile(r"\b[a-z][a-z0-9_]*\.[a-z0-9_]+\b")
    visited: set[int] = set()

    def read(value: Any) -> None:
        entries = value if isinstance(value, list) else [value]
        for entry in entries:
            if isinstance(entry, str):
                found.update(pattern.findall(entry))
            elif isinstance(entry, dict):
                named = entry.get("entity")
                if isinstance(named, str):
                    found.update(pattern.findall(named))
                else:
                    found.update(pattern.findall(" ".join(str(k) for k in entry)))

    def walk(node: Any) -> None:
        if not isinstance(node, (dict, list)):
            return
        identity = id(node)
        if identity in visited:
            return
        visited.add(identity)
        if isinstance(node, dict):
            for key, value in node.items():
                if key == "entities":
                    read(value)
                walk(value)
        else:
            for item in node:
                walk(item)

    walk(data)


def _extract_dashboard_entities(
    data: Any, found: set[str], _visited: set[int] | None = None
) -> None:
    """Extract entity references from Lovelace entity cards and rows.

    Each container is visited once per object identity, so a shared alias node
    is scanned once and a reference cycle stops where it started.

    Args:
        data: Parsed dashboard configuration.
        found: Set receiving every literal entity id.
        _visited: Identities of the containers already visited.
    """
    pattern = re.compile(r"\b[a-z][a-z0-9_]*\.[a-z0-9_]+\b")
    if not isinstance(data, (dict, list)):
        return
    visited = set() if _visited is None else _visited
    identity = id(data)
    if identity in visited:
        return
    visited.add(identity)
    if isinstance(data, dict):
        for key, value in data.items():
            if key in {"entity", "entities", "entity_id"}:
                candidates = value if isinstance(value, list) else [value]
                for candidate in candidates:
                    if isinstance(candidate, str):
                        found.update(pattern.findall(candidate))
                    elif isinstance(candidate, dict):
                        entity = candidate.get("entity")
                        if isinstance(entity, str):
                            found.update(pattern.findall(entity))
            _extract_dashboard_entities(value, found, visited)
    else:
        for item in data:
            _extract_dashboard_entities(item, found, visited)


def _collect_definition_ids(sources: list[Any], *, by_key: bool) -> frozenset[str]:
    """Collect the object ids that scanned definition records define.

    Args:
        sources: Scanned records. Sequence records identify an object by its
            ``id`` value; mapping records identify it by the mapping key.
        by_key: True for mapping-shaped definitions such as ``script:``,
            False for sequence-shaped definitions such as ``automation:``.

    Returns:
        The ids that the sources define.
    """
    ids: set[str] = set()
    for source in sources:
        if isinstance(source, list):
            ids.update(_collect_definition_ids(source, by_key=by_key))
        elif isinstance(source, dict):
            if by_key:
                ids.update(
                    str(key)
                    for key in source
                    if (isinstance(key, str) and key)
                    or (isinstance(key, int) and not isinstance(key, bool))
                )
            else:
                item_id = source.get("id")
                if isinstance(item_id, str):
                    if item_id:
                        ids.add(item_id)
                elif isinstance(item_id, int) and not isinstance(item_id, bool):
                    ids.add(str(item_id))
    return frozenset(ids)


def _disabled_config_entry_ids(config_entries_registry: dict[str, Any]) -> frozenset[str]:
    """Collect the config entry ids the registry records as disabled.

    Args:
        config_entries_registry: Loaded ``core.config_entries`` registry.

    Returns:
        Entry ids that carry a truthy ``disabled_by`` value.
    """
    data = config_entries_registry.get("data")
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return frozenset()
    return frozenset(
        entry_id
        for entry in entries
        if isinstance(entry, dict)
        and isinstance(entry_id := entry.get("entry_id"), str)
        and entry.get("disabled_by")
    )


def _known_disabled_owner_ids(config_entries_registry: dict[str, Any]) -> frozenset[str]:
    """Collect owner ids with a usable enabled-or-disabled registry record."""
    data = config_entries_registry.get("data")
    entries = data.get("entries") if isinstance(data, dict) else None
    if not isinstance(entries, list):
        return frozenset()
    known: set[str] = set()
    for entry in entries:
        if not isinstance(entry, dict) or "disabled_by" not in entry:
            continue
        entry_id = entry.get("entry_id")
        disabled_by = entry.get("disabled_by")
        if (
            isinstance(entry_id, str)
            and entry_id
            and (disabled_by is None or (isinstance(disabled_by, str) and disabled_by))
        ):
            known.add(entry_id)
    return frozenset(known)


def _owner_evidence_sources(reasons: list[str]) -> list[str]:
    """Name the runtime sources a classification reason relied on.

    Args:
        reasons: Classification reasons for one registry finding.

    Returns:
        The consulted sources, sorted; empty for static-only classifications.
    """
    sources: set[str] = set()
    for reason in reasons:
        if reason == "OWNER_CONFIG_ENTRY_ABSENT":
            sources.update({"config_entries_api", "states_api"})
        elif reason.startswith(("OWNER_CONFIG_ENTRY_", "CONFIG_ENTRY_API_")):
            sources.add("config_entries_api")
        if reason.startswith(("ENTITY_RESTORED_BY_RUNTIME", "RUNTIME_")):
            sources.add("states_api")
        if reason.endswith("_SOURCE_DEFINITION_ABSENT"):
            sources.update({"states_api", "scanned_definitions"})
    return sorted(sources)


def _configured_source_coverage(base: str, complete: bool) -> str:
    """Merge the coverage of a root file with the same key in configuration.yaml.

    Args:
        base: Coverage status of the conventional root file.
        complete: Whether the value under the configuration key resolved completely.

    Returns:
        The worse of the two statuses; a root file that could not be read keeps it.
    """
    if base not in {"SCANNED", "NOT_PRESENT"}:
        return base
    return "SCANNED" if complete else "PARTIAL"


def _api_read_status(available: bool, degraded: bool) -> str:
    """Name how completely an authoritative API could be read.

    Args:
        available: Whether the API answered with a usable response.
        degraded: Whether part of the response had to be discarded.

    Returns:
        ``unavailable``, ``degraded`` or ``complete``.
    """
    if not available:
        return "unavailable"
    return "degraded" if degraded else "complete"


def _do_audit_config_orphans(
    config_path: str,
    ha_url: str,
    ha_token: str,
) -> dict[str, Any]:
    """Report incomplete reference-scan candidates without cleanup authority."""
    warnings: list[str] = []
    row_identity_keys = {"entities": "entity_id", "devices": "id", "entries": "entry_id"}

    def registry_payload_usable(payload: Any, records_key: str) -> bool:
        """Require a present, readable registry whose every row carries an identity."""
        if not isinstance(payload, RegistryPayload):
            return True
        if not payload.present or not payload.readable:
            return False
        data = payload.get("data")
        if not isinstance(data, dict):
            return False
        records = data.get(records_key)
        if not isinstance(records, list):
            return False
        identity_key = row_identity_keys[records_key]

        def row_is_well_formed(record: Any) -> bool:
            if not isinstance(record, dict):
                return False
            identity = record.get(identity_key)
            return isinstance(identity, str) and bool(identity) and identity == identity.strip()

        return all(row_is_well_formed(record) for record in records)

    try:
        # Read every registry fresh: a cached payload must not mask a source
        # that disappeared or became unreadable within the cache TTL.
        ent_reg = load_registry("core.entity_registry", config_path, use_cache=False)
        dev_reg = load_registry("core.device_registry", config_path, use_cache=False)
        entry_reg = load_registry("core.config_entries", config_path, use_cache=False)
        entity_registry_usable = registry_payload_usable(ent_reg, "entities")
        device_registry_usable = registry_payload_usable(dev_reg, "devices")
        config_entries_registry_usable = registry_payload_usable(entry_reg, "entries")
        registries_readable = (
            entity_registry_usable and device_registry_usable and config_entries_registry_usable
        )
        entities = ent_reg.get("data", {}).get("entities", []) if entity_registry_usable else []
        devices = dev_reg.get("data", {}).get("devices", []) if device_registry_usable else []

        devices_by_id: dict[str, dict[str, Any]] = {}
        for device in devices:
            if not isinstance(device, dict):
                continue
            device_id = device.get("id")
            if isinstance(device_id, str):
                devices_by_id[device_id] = device
        entity_ids = {e.get("entity_id") for e in entities if e.get("entity_id")}

        source_cache: dict[Path, Any] = {}
        automations, automations_coverage = _read_root_audit_yaml(
            config_path, "automations.yaml", mapping=False, source_cache=source_cache
        )
        scripts, script_source_ids, scripts_coverage = _read_root_mapping_audit(
            config_path, "scripts.yaml", source_cache
        )
        scenes, scenes_coverage = _read_root_audit_yaml(
            config_path, "scenes.yaml", mapping=False, source_cache=source_cache
        )
        configuration, configuration_coverage = _read_configuration_root(config_path)
        root = Path(config_path).resolve()
        configured_root_seen = {(root / "configuration.yaml").resolve()}

        for value in _labeled_configuration_values(configuration, "automation"):
            configured, configured_complete = _resolve_package_data(
                value, root, root, set(configured_root_seen), 0, source_cache=source_cache
            )
            if isinstance(configured, list):
                automations.extend(configured)
            elif configured is not None:
                configured_complete = False
            automations_coverage = _configured_source_coverage(
                automations_coverage, configured_complete
            )

        configured_script_ids: frozenset[str] = frozenset()
        for value in _labeled_configuration_values(configuration, "script"):
            # Scripts can be defined inline or included from any file, so the
            # conventional scripts.yaml alone does not cover this source class.
            configured, configured_complete = _resolve_package_data(
                value, root, root, set(configured_root_seen), 0, source_cache=source_cache
            )
            if isinstance(configured, dict):
                scripts.extend(configured.values())
                configured_script_ids |= _collect_definition_ids([configured], by_key=True)
            elif configured is not None:
                configured_complete = False
            scripts_coverage = _configured_source_coverage(scripts_coverage, configured_complete)

        for value in _labeled_configuration_values(configuration, "scene"):
            configured, configured_complete = _resolve_package_data(
                value, root, root, set(configured_root_seen), 0, source_cache=source_cache
            )
            if isinstance(configured, list):
                scenes.extend(configured)
            elif configured is not None:
                configured_complete = False
            scenes_coverage = _configured_source_coverage(scenes_coverage, configured_complete)

        packages, packages_coverage = _collect_package_records(
            config_path, configuration, source_cache
        )
        groups, groups_coverage = _collect_group_records(config_path, configuration, source_cache)
        templates, templates_coverage = _collect_template_records(config_path, configuration)
        dashboards, dashboards_coverage = _collect_dashboard_records(config_path, configuration)

        automation_instances = _find_blueprint_instances(automations)
        script_instances = _find_blueprint_instances(scripts)
        template_instances = _find_blueprint_instances(templates)
        for package in packages:
            automation_instances.extend(_find_blueprint_instances(package.get("automation")))
            script_instances.extend(_find_blueprint_instances(package.get("script")))
            template_instances.extend(_find_blueprint_instances(package.get("template")))
        resolved_automation_blueprints, automation_blueprint_coverage = (
            _collect_blueprint_references(config_path, automation_instances, "automation")
        )
        resolved_script_blueprints, script_blueprint_coverage = _collect_blueprint_references(
            config_path, script_instances, "script"
        )
        resolved_template_blueprints, template_blueprint_coverage = _collect_blueprint_references(
            config_path, template_instances, "template"
        )
        blueprint_statuses = {
            status
            for status in (
                automation_blueprint_coverage,
                script_blueprint_coverage,
                template_blueprint_coverage,
            )
            if status != "NOT_PRESENT"
        }
        blueprint_coverage = (
            "NOT_PRESENT"
            if not blueprint_statuses
            else "FAILED"
            if "FAILED" in blueprint_statuses
            else "PARTIAL"
            if "PARTIAL" in blueprint_statuses
            else "SCANNED"
        )

        referenced: set[str] = set()
        dynamic_references: set[str] = set()
        unresolved_templates: list[str] = []
        all_audit_sources = [
            automations,
            scripts,
            scenes,
            packages,
            groups,
            templates,
            dashboards,
            resolved_automation_blueprints,
            resolved_script_blueprints,
            resolved_template_blueprints,
        ]
        for source in all_audit_sources:
            for item in source:
                reference_item = _without_blueprint_instance_inputs(item)
                _extract_direct_script_calls(reference_item, referenced)
                static_item = _without_dynamic_strings(reference_item)
                _extract_entities_recursive(static_item, referenced)
                _extract_explicit_entity_targets(static_item, referenced)
                _extract_entities_key_references(static_item, referenced)
                _collect_dynamic_references(
                    reference_item, dynamic_references, unresolved=unresolved_templates
                )
        _extract_dashboard_entities(_without_dynamic_strings(dashboards), referenced)

        orphan_entities = sorted(entity_ids - referenced)

        entry_states: dict[str, str] | None = None
        entry_states_complete = False
        api_disabled_owner_ids: frozenset[str] = frozenset()
        api_known_owner_ids: frozenset[str] = frozenset()
        config_entries_observed_at: str | None = None
        if ha_url and ha_token:
            evidence = fetch_entry_state_evidence(ha_url, ha_token, request_fn=make_ha_request)
            config_entries_observed_at = datetime.now(UTC).isoformat()
            if evidence is not None:
                entry_states = dict(evidence.states)
                entry_states_complete = evidence.complete
                api_disabled_owner_ids = evidence.disabled_owner_ids
                api_known_owner_ids = evidence.known_owner_ids

        never_triggered: list[dict[str, Any]] = []
        never_triggered_degraded = False
        states_api_ok = False
        states_api_error: str | None = None
        states_degraded = False
        states_by_id: dict[str, dict[str, Any]] = {}
        conflicted_state_ids: set[str] = set()
        unknown_state_ids: set[str] = set()
        states_observed_at: str | None = None
        if ha_url and ha_token:
            states_data = make_ha_request(ha_url, ha_token, "/api/states")
            states_observed_at = datetime.now(UTC).isoformat()
            state_objects = states_data.get("data")
            if states_data.get("success") and isinstance(state_objects, list):
                states_api_ok = True
                for state in state_objects:
                    if not isinstance(state, dict):
                        states_degraded = True
                        continue
                    eid = state.get("entity_id")
                    if not isinstance(eid, str) or not eid or eid != eid.strip():
                        if isinstance(eid, str) and eid.strip():
                            canonical_id = eid.strip()
                            unknown_state_ids.add(canonical_id)
                            states_by_id.pop(canonical_id, None)
                            never_triggered = [
                                item
                                for item in never_triggered
                                if item.get("entity_id") != canonical_id
                            ]
                        states_degraded = True
                        continue
                    if eid in unknown_state_ids:
                        states_by_id.pop(eid, None)
                        never_triggered = [
                            item for item in never_triggered if item.get("entity_id") != eid
                        ]
                        states_degraded = True
                        continue
                    state_value = state.get("state")
                    if not isinstance(state_value, str):
                        unknown_state_ids.add(eid)
                        states_by_id.pop(eid, None)
                        never_triggered = [
                            item for item in never_triggered if item.get("entity_id") != eid
                        ]
                        states_degraded = True
                        continue
                    if eid in states_by_id:
                        conflicted_state_ids.add(eid)
                        unknown_state_ids.add(eid)
                        states_by_id.pop(eid, None)
                        never_triggered = [
                            item for item in never_triggered if item.get("entity_id") != eid
                        ]
                        states_degraded = True
                        continue
                    states_by_id[eid] = state
                    if eid.startswith("automation."):
                        attrs = state.get("attributes")
                        if not isinstance(attrs, dict):
                            never_triggered_degraded = True
                            continue
                        if "last_triggered" not in attrs:
                            never_triggered_degraded = True
                            continue
                        lt = attrs["last_triggered"]
                        if lt is not None:
                            if not isinstance(lt, str) or not lt.strip():
                                never_triggered_degraded = True
                                continue
                            try:
                                parsed_trigger = datetime.fromisoformat(lt.replace("Z", "+00:00"))
                            except ValueError:
                                never_triggered_degraded = True
                                continue
                            if parsed_trigger.tzinfo is None or parsed_trigger.utcoffset() is None:
                                never_triggered_degraded = True
                                continue
                        if lt is None and state.get("state") != "unavailable":
                            never_triggered.append(
                                {
                                    "entity_id": eid,
                                    "state": state.get("state"),
                                    "alias": attrs.get("friendly_name", ""),
                                }
                            )
            else:
                states_api_error = states_data.get("error", "Unknown error from /api/states")
        unknown_state_ids_frozen = frozenset(unknown_state_ids)

        # Broken references come from the same sources and the same static
        # extraction as the orphan candidates, so the walk is not repeated.
        all_config_entities = referenced

        broken_references = (
            sorted(all_config_entities - entity_ids) if entity_registry_usable else []
        )

        unused_blueprints: list[str] = []
        try:
            blueprints_dir = Path(config_path) / "blueprints"
            if blueprints_dir.is_dir():
                all_blueprints: set[str] = set()
                for domain in ("automation", "script", "template"):
                    domain_dir = blueprints_dir / domain
                    if domain_dir.is_dir():
                        for dirpath, _, files in os.walk(domain_dir):
                            for name in files:
                                if name.endswith(".yaml"):
                                    rel = Path(dirpath).relative_to(blueprints_dir)
                                    all_blueprints.add((rel / name).as_posix())
                used_blueprints: set[str] = set()
                for domain, instances in (
                    ("automation", automation_instances),
                    ("script", script_instances),
                    ("template", template_instances),
                ):
                    used_blueprints |= _used_blueprint_paths(instances, domain)
                unused_blueprints = sorted(all_blueprints - used_blueprints)
        except Exception:
            warnings.append("Could not scan blueprints directory")

        defined_ids: dict[str, frozenset[str]] = {}
        if automations_coverage in {"SCANNED", "NOT_PRESENT"}:
            defined_ids["automation"] = _collect_definition_ids(
                [automations, *(package.get("automation") for package in packages)],
                by_key=False,
            )
        if scripts_coverage in {"SCANNED", "NOT_PRESENT"}:
            # The reference scan keeps script bodies and drops their keys, so the
            # definition ids are read from the source itself.
            script_ids = script_source_ids
            if script_ids is not None:
                defined_ids["script"] = (
                    configured_script_ids
                    | script_ids
                    | _collect_definition_ids(
                        [package.get("script") for package in packages], by_key=True
                    )
                )

        reference_coverage = {
            "configuration_yaml": configuration_coverage,
            "automations_yaml": automations_coverage,
            "scripts_yaml": scripts_coverage,
            "scenes_yaml": scenes_coverage,
            "packages": packages_coverage,
            "groups": groups_coverage,
            "templates": templates_coverage,
            "dashboards_ui": dashboards_coverage,
            "blueprint_instances": blueprint_coverage,
            "dynamic_references": (
                "UNRESOLVED" if dynamic_references or unresolved_templates else "NONE"
            ),
        }
        static_coverage = {
            key: status for key, status in reference_coverage.items() if key != "dynamic_references"
        }
        source_scan_complete = all(
            status in {"SCANNED", "NOT_PRESENT"} for status in static_coverage.values()
        )
        # A template that computes its entity id cannot be resolved, so it makes
        # the scan incomplete like any other unresolved source.
        reference_coverage_complete = (
            source_coverage_complete(static_coverage, sorted(dynamic_references))
            and not unresolved_templates
        )
        classifier_coverage: dict[str, str] = dict(static_coverage)
        if unresolved_templates:
            classifier_coverage["dynamic_references"] = "UNRESOLVED"
        if not reference_coverage_complete:
            warnings.append(
                "Reference scan is incomplete: candidates are not proven orphans "
                "and MUST NOT authorize deletion or destructive cleanup"
            )
        if unresolved_templates:
            warnings.append(
                f"{len(unresolved_templates)} template expression(s) hold no literal entity "
                "id and could not be resolved; no registry orphan is evidenced"
            )
        observed_at = datetime.now(UTC).isoformat()
        source_identity = str(Path(config_path).resolve())
        generation = _source_generation_digest(
            config_path,
            {
                "configuration": configuration,
                "automations": automations,
                "scripts": scripts,
                "script_definition_ids": (
                    sorted(script_source_ids) if script_source_ids is not None else None
                ),
                "configured_script_definition_ids": sorted(configured_script_ids),
                "scenes": scenes,
                "packages": packages,
                "groups": groups,
                "templates": templates,
                "dashboards": dashboards,
                "resolved_automation_blueprints": resolved_automation_blueprints,
                "resolved_script_blueprints": resolved_script_blueprints,
                "resolved_template_blueprints": resolved_template_blueprints,
            },
        )
        registry_generation = _source_generation_digest(
            config_path,
            {
                "entity_registry": ent_reg,
                "device_registry": dev_reg,
                "config_entries": entry_reg,
            },
        )
        dynamic_unresolved = sorted(dynamic_references)
        if entry_states is not None:
            disabled_owner_ids = api_disabled_owner_ids
            disabled_owner_ids_known = api_known_owner_ids
        else:
            disabled_owner_ids = _disabled_config_entry_ids(entry_reg)
            disabled_owner_ids_known = _known_disabled_owner_ids(entry_reg)
        entity_by_id = {
            entity.get("entity_id"): entity
            for entity in entities
            if isinstance(entity, dict) and isinstance(entity.get("entity_id"), str)
        }
        findings: list[dict[str, Any]] = []
        evidenced_entities: list[str] = []
        candidate_entities: list[str] = []
        reference_entities: list[str] = []
        checked_sources = sorted(static_coverage)
        for entity_id in sorted(entity_ids):
            entity = entity_by_id.get(entity_id, {})
            finding_class, owner, reasons = classify_registry_entity(
                entity_id,
                entity,
                devices_by_id,
                referenced,
                dynamic_unresolved,
                classifier_coverage,
                entry_states,
                RuntimeEvidence(
                    states=states_by_id if states_api_ok else None,
                    defined_ids=defined_ids,
                    disabled_owner_ids=disabled_owner_ids,
                    disabled_owner_ids_known=disabled_owner_ids_known,
                    states_complete=not states_degraded,
                    unknown_state_ids=unknown_state_ids_frozen,
                ),
                entry_states_complete,
                devices_available=device_registry_usable,
            )
            if finding_class == REGISTRY_ORPHAN_EVIDENCED:
                evidenced_entities.append(entity_id)
            elif finding_class == REGISTRY_ORPHAN_CANDIDATE:
                candidate_entities.append(entity_id)
            elif finding_class == REFERENCE_CANDIDATE:
                reference_entities.append(entity_id)
            if finding_class != DYNAMIC_REFERENCE_UNRESOLVED or entity_id in dynamic_unresolved:
                findings.append(
                    {
                        "finding_id": stable_finding_id(finding_class, entity_id, owner.owner_id),
                        "class": finding_class,
                        "entity_id": entity_id,
                        "owner": {
                            "kind": owner.kind,
                            "owner_id": owner.owner_id,
                            "config_entry_id": owner.config_entry_id,
                            "evidence": list(owner.evidence),
                        },
                        "checked_sources": checked_sources,
                        "coverage": {
                            "status": "COMPLETE" if reference_coverage_complete else "INCOMPLETE",
                            "sources": static_coverage,
                            "reasons": reasons,
                        },
                        "source_generation": generation,
                        "registry_generation": registry_generation,
                        "owner_evidence": {
                            "runtime_sources": _owner_evidence_sources(reasons),
                            "states_api": _api_read_status(states_api_ok, states_degraded),
                            "config_entries_api": _api_read_status(
                                entry_states is not None, not entry_states_complete
                            ),
                            "config_entries_observed_at_utc": config_entries_observed_at,
                            "states_observed_at_utc": states_observed_at,
                        },
                    }
                )
        finding_subjects = {
            finding.get("entity_id") for finding in findings if finding.get("entity_id")
        }
        for entity_id in dynamic_unresolved:
            if entity_id in finding_subjects:
                continue
            findings.append(
                {
                    "finding_id": stable_finding_id(
                        DYNAMIC_REFERENCE_UNRESOLVED, entity_id, "dynamic"
                    ),
                    "class": DYNAMIC_REFERENCE_UNRESOLVED,
                    "entity_id": entity_id,
                    "owner": {"kind": "dynamic", "owner_id": "dynamic"},
                    "checked_sources": checked_sources,
                    "coverage": {
                        "status": "INCOMPLETE",
                        "sources": static_coverage,
                        "reasons": ["DYNAMIC_REFERENCE_UNRESOLVED"],
                    },
                    "source_generation": generation,
                    "registry_generation": registry_generation,
                    "observed_at_utc": observed_at,
                }
            )
        for entity_id in broken_references[:100]:
            findings.append(
                {
                    "finding_id": stable_finding_id(
                        MISSING_REFERENCE_CANDIDATE, entity_id, "config_source"
                    ),
                    "class": MISSING_REFERENCE_CANDIDATE,
                    "entity_id": entity_id,
                    "owner": {"kind": "config_source", "owner_id": "config_source"},
                    "checked_sources": checked_sources,
                    "coverage": {
                        "status": "COMPLETE" if reference_coverage_complete else "INCOMPLETE",
                        "sources": static_coverage,
                    },
                    "source_generation": generation,
                    "registry_generation": registry_generation,
                    "observed_at_utc": observed_at,
                }
            )
        for source_name, status in static_coverage.items():
            if status not in {"SCANNED", "NOT_PRESENT"}:
                findings.append(
                    {
                        "finding_id": stable_finding_id(
                            INSUFFICIENT_COVERAGE, source_name, "source"
                        ),
                        "class": INSUFFICIENT_COVERAGE,
                        "subject": source_name,
                        "owner": {"kind": "source", "owner_id": source_name},
                        "checked_sources": checked_sources,
                        "coverage": {"status": "INCOMPLETE", "sources": static_coverage},
                        "source_generation": generation,
                        "registry_generation": registry_generation,
                        "observed_at_utc": observed_at,
                    }
                )

        if unresolved_templates:
            findings.append(
                {
                    "finding_id": stable_finding_id(
                        INSUFFICIENT_COVERAGE, "dynamic_references", "source"
                    ),
                    "class": INSUFFICIENT_COVERAGE,
                    "subject": "dynamic_references",
                    "owner": {"kind": "source", "owner_id": "dynamic_references"},
                    "checked_sources": checked_sources,
                    "coverage": {
                        "status": "INCOMPLETE",
                        "sources": static_coverage,
                        "reasons": ["TEMPLATE_WITHOUT_LITERAL_ENTITY_ID"],
                    },
                    "unresolved_template_count": len(unresolved_templates),
                    "source_generation": generation,
                    "registry_generation": registry_generation,
                    "observed_at_utc": observed_at,
                }
            )

        return {
            "reference_evidence_class": (
                REGISTRY_ORPHAN_EVIDENCED if evidenced_entities else REFERENCE_CANDIDATE
            ),
            "source_snapshot": {
                "config_path": source_identity,
                "observed_at_utc": observed_at,
                "generation": generation,
                "registry_generation": registry_generation,
            },
            "evidence_mode": "READ_EVIDENCE_ONLY",
            "needs_independent_current_readback": True,
            "owner_policy_gate": "REQUIRED",
            "deletion_authorization": {
                "status": "DENIED",
                "reason": "diagnostic evidence never grants deletion or remediation authority",
            },
            "findings": findings[:500],
            "findings_truncated": len(findings) > 500 or len(broken_references) > 100,
            "dynamic_unresolved_references": dynamic_unresolved[:100],
            "dynamic_unresolved_count": len(dynamic_references),
            "unresolved_template_count": len(unresolved_templates),
            "no_consumers_proven": bool(evidenced_entities),
            "reference_source_coverage": reference_coverage,
            "source_scan_complete": source_scan_complete,
            "reference_coverage_complete": reference_coverage_complete,
            "safe_to_delete": False,
            "runtime_evidence": {
                "config_entries_observed_at_utc": config_entries_observed_at,
                "states_observed_at_utc": states_observed_at,
                "states_api": {
                    "status": _api_read_status(states_api_ok, states_degraded),
                    "entity_count": len(states_by_id),
                },
                "config_entries_api": {
                    "status": _api_read_status(entry_states is not None, not entry_states_complete),
                    "entry_count": len(entry_states or {}),
                },
                "note": (
                    "owner and entity evidence were read at separate instants; "
                    "re-read both sources before acting on any finding"
                ),
            },
            "registry_orphan_evidenced": evidenced_entities[:100],
            "registry_orphan_evidenced_count": len(evidenced_entities),
            "registry_orphan_candidates": candidate_entities[:100],
            "registry_orphan_candidate_count": len(candidate_entities),
            "reference_candidates": reference_entities[:100],
            "unreferenced_candidates": orphan_entities[:100],
            "unreferenced_candidate_count": len(orphan_entities),
            "orphan_entities": orphan_entities[:100],
            "orphan_count": len(orphan_entities),
            "never_triggered_automations": never_triggered,
            "never_triggered_count": len(never_triggered),
            "never_triggered_status": (
                "unknown"
                if not states_api_ok
                else "degraded"
                if states_degraded or never_triggered_degraded
                else "complete"
            ),
            "data_quality": (
                {
                    "overall": (
                        "complete"
                        if reference_coverage_complete
                        and not states_degraded
                        and not never_triggered_degraded
                        and entry_states is not None
                        and entry_states_complete
                        and registries_readable
                        else "partial"
                    ),
                    "states_api": "degraded" if states_degraded else "complete",
                    "config_entries_api": _api_read_status(
                        entry_states is not None, not entry_states_complete
                    ),
                    "entity_registry": (
                        "unavailable" if not entity_registry_usable else "complete"
                    ),
                    "device_registry": (
                        "unavailable" if not device_registry_usable else "complete"
                    ),
                    "config_entries_registry": (
                        "unavailable" if not config_entries_registry_usable else "complete"
                    ),
                    "reference_sources": "complete" if source_scan_complete else "partial",
                }
                if states_api_ok
                else {
                    "overall": "partial",
                    "states_api": "failed",
                    "config_entries_api": _api_read_status(
                        entry_states is not None, not entry_states_complete
                    ),
                    "entity_registry": (
                        "unavailable" if not entity_registry_usable else "complete"
                    ),
                    "device_registry": (
                        "unavailable" if not device_registry_usable else "complete"
                    ),
                    "config_entries_registry": (
                        "unavailable" if not config_entries_registry_usable else "complete"
                    ),
                    "reference_sources": "complete" if source_scan_complete else "partial",
                    "states_error": states_api_error or "Unknown error",
                }
            ),
            "broken_references": broken_references[:100],
            "broken_reference_count": len(broken_references),
            "unused_blueprints": unused_blueprints,
            "unused_blueprint_count": len(unused_blueprints),
            "summary": (
                f"{len(orphan_entities)} unreferenced candidates, "
                f"{len(evidenced_entities)} owner-evidenced registry findings (no deletion authority), "
                f"{len(never_triggered)} automations without recorded trigger, "
                f"{len(broken_references)} potentially broken reference candidates, "
                f"{len(unused_blueprints)} unused blueprint candidates"
            ),
            "warnings": warnings,
        }

    except Exception as exc:
        _logger.exception("_do_audit_config_orphans failed")
        return {"success": False, "error": str(exc)}


# ================================================================
# TOOL REGISTRATION
# ================================================================


def register_composite_tools(  # type: ignore[no-untyped-def]
    mcp,
    config_path: str,
    ha_url: str,
    ha_token: str,
) -> None:
    """Register composite (aggregated) tools on the given MCP server."""

    @mcp.tool(name="get_entity_with_automations")
    async def get_entity_with_automations(
        entity_id: str,
        include_automation_code: bool = False,
    ) -> str:
        """Composite: full entity context + automations + conflicts in one call.

        Replaces multiple calls: get_entity_context + search_automations_by_entity
        + get_automation_conflicts.

        Args:
            entity_id: Entity id (e.g., "light.yeelink_color2_0510_light").
            include_automation_code: Include full automation YAML (default: False).

        Returns:
            JSON with entity_info, device_info, area_info, current_state,
            related_entities, automations, conflict_analysis, data_quality,
            issues, recommendations, and warnings.
        """
        try:
            data = _do_get_entity_with_automations(
                entity_id, include_automation_code, config_path, ha_url, ha_token
            )
            if data.get("success", False):
                return _success_response(data)
            return _error_response(data.get("error", "unknown error"))
        except Exception as e:
            _logger.exception("get_entity_with_automations failed")
            return _error_response(str(e))

    @mcp.tool(name="investigate_entity")
    async def investigate_entity(
        search_term: str,
        include_automation_code: bool = False,
        include_history: bool = False,
        hours_back: int = 24,
    ) -> str:
        """Super function: comprehensive diagnostics for entity/area in one call.

        Replaces multiple queries (search_entities, get_entity_context,
        get_entity_state, automation searches, area overview, conflict analysis,
        entity state batch). Token-optimized response.

        Args:
            search_term: Room/device/entity name; supports CSV of terms.
            include_automation_code: Include full automation YAML (default: False).
            include_history: Include history of primary entity (default: False).
            hours_back: History window in hours (default: 24, max: 168).

        Returns:
            JSON with matched_entities, area_context, automations, conflicts,
            related_sensors, optional history, data_quality, issues,
            recommendations, summary, and warnings.
        """
        try:
            data = _do_investigate_entity(
                search_term,
                include_automation_code,
                include_history,
                hours_back,
                config_path,
                ha_url,
                ha_token,
            )
            if data.get("success", False):
                return _success_response(data)
            return _error_response(data.get("error", "unknown error"))
        except Exception as e:
            _logger.exception("investigate_entity failed")
            return _error_response(str(e))

    @mcp.tool(name="get_area_diagnostic")
    async def get_area_diagnostic(
        area_name: str,
        include_automations: bool = True,
        include_sensors: bool = True,
    ) -> str:
        """Full area/room diagnostics in a single query: devices, entities, automations, and sensor readings.

        Replaces: get_area_overview() + search_automations(area)
                   + get_entity_state_batch()
        Savings: 3-5 queries → 1 (reduction ~70% tokens)

        Args:
            area_name: Area name or id (e.g. "living_room", "kitchen")
            include_automations: Search automations (default: True)
            include_sensors: Include sensor readings (default: True)

        Returns:
            JSON with area_info, entities_by_domain, sensor_readings,
            automations, data_quality, issues, recommendations, and warnings.
        """
        try:
            data = _do_get_area_diagnostic(
                area_name,
                include_automations,
                include_sensors,
                config_path,
                ha_url,
                ha_token,
            )
            if data.get("success", False):
                return _success_response(data)
            return _error_response(data.get("error", "unknown error"))
        except Exception as e:
            _logger.exception("get_area_diagnostic failed")
            return _error_response(str(e))

    @mcp.tool(name="audit_config_orphans")
    async def audit_config_orphans() -> str:
        """Find orphan entities, never-triggered automations, broken entity references, and unused blueprints.

        Scans entity registry, automations, scripts, scenes, dashboards, and blueprints
        to identify configuration drift and unused resources.

        Args:
            None

        Returns:
            JSON with:
            - orphan_entities: LEGACY alias for advisory reference candidates (NOT proven orphans)
            - findings: per-entity findings with class, owner identity, coverage reasons, and
              the runtime sources the owner evidence relied on
            - registry_orphan_evidenced: unreferenced registry entities with positive owner
              evidence, such as an owner that is not loaded, an entity the runtime marks as
              restored, or a definition missing from complete sources while the runtime does
              not have the object either
            - registry_orphan_candidates: unreferenced entities whose owner evidence is missing,
              incomplete, or contradicted by a live entity
            - reference_coverage_complete: False when any required source or dynamic reference
              is unresolved; no entity is then evidenced
            - unresolved_template_count: template expressions from which no literal entity id
              could be read; any such expression keeps the whole scan incomplete
            - runtime_evidence: freshness of the states and config-entry reads behind the owner
              evidence; re-read both before acting on a finding
            - never_triggered_automations: automations with no last_triggered
            - broken_references: entity references in configs but missing from registry
            - unused_blueprints: blueprint files not used by any automation or script
            - source_snapshot: config identity plus generation digest of scanned sources
            - evidence_mode: always READ_EVIDENCE_ONLY; findings are evidence, never an action
            - needs_independent_current_readback: always True; re-resolve ownership before acting
            - owner_policy_gate: always REQUIRED; a separate owner policy must admit any cleanup
            - deletion_authorization: always DENIED; output never grants deletion
            - safe_to_delete: always False
            - summary: plain-text summary string
        """
        try:
            data = _do_audit_config_orphans(config_path, ha_url, ha_token)
            if "error" in data:
                return _error_response(data["error"])
            return _success_response(data)
        except Exception as e:
            _logger.exception("audit_config_orphans failed")
            return _error_response(str(e))
