"""
Bounded, deterministic discovery and owner resolution for HA automations.

One canonical mechanism shared by automation code, batch, usage, entity
lookup, file-location and blueprint-resolution tools. It distinguishes:

- source discovery status (ok / absent / unreadable / malformed / unsupported)
- source provenance (root file, ``automation:`` key, package, include chain)
- identity evidence (YAML id, registry unique_id, entity_id, alias)
- coverage (what was traversed and what was skipped)

It never resolves ``!secret`` / ``!env_var`` / ``!file`` values, never
derives entity ids by slugging, never picks the first match among ambiguous
candidates, and never turns incomplete traversal into verified absence.
"""

from __future__ import annotations

import logging
import os
from dataclasses import dataclass, field
from typing import Any

import yaml

from tools.utils import load_registry
from tools.yaml_utils import HomeAssistantLoader, HomeAssistantTag

_logger = logging.getLogger(__name__)

# Source discovery statuses.
STATUS_OK = "ok"
STATUS_ABSENT = "absent"
STATUS_UNREADABLE = "unreadable"
STATUS_MALFORMED = "malformed"
STATUS_UNSUPPORTED = "unsupported"

# Supported Home Assistant include tag names for automation-bearing keys.
_INCLUDE_FILE_TAGS = frozenset({"include"})
_INCLUDE_DIR_LIST_TAGS = frozenset({"include_dir_list", "include_dir_merge_list"})
_INCLUDE_DIR_NAMED_TAGS = frozenset({"include_dir_named", "include_dir_merge_named"})
_NEVER_RESOLVE_TAGS = frozenset({"secret", "env_var", "file", "input"})

# Catalog-level statuses that must surface as typed errors instead of being
# treated as an empty automation set.
SOURCE_ERROR_STATUSES = (STATUS_MALFORMED, STATUS_UNREADABLE, STATUS_UNSUPPORTED)

# Traversal budgets. Deterministic by construction: directory entries are
# visited in sorted order and budgets are checked in document order.
MAX_INCLUDE_DEPTH = 8
MAX_SOURCE_FILES = 64
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 1 * 1024 * 1024


@dataclass
class DiscoveryBudget:
    """Mutable budget counters shared across one catalog build."""

    files_used: int = 0
    bytes_used: int = 0
    limits_hit: list[str] = field(default_factory=list)

    def can_read_file(self, size: int) -> bool:
        """Return whether reading a file of ``size`` stays within budgets."""
        if self.files_used >= MAX_SOURCE_FILES:
            self.limits_hit.append(f"max_source_files({MAX_SOURCE_FILES})")
            return False
        if size > MAX_FILE_BYTES:
            self.limits_hit.append(f"max_file_bytes({MAX_FILE_BYTES})")
            return False
        if self.bytes_used + size > MAX_TOTAL_BYTES:
            self.limits_hit.append(f"max_total_bytes({MAX_TOTAL_BYTES})")
            return False
        return True


def _contained_real_path(config_root_real: str, target: str) -> str | None:
    """Resolve ``target`` and keep it strictly inside the config root.

    Returns the resolved absolute path, or ``None`` when the target escapes
    the configuration root (path traversal, symlink escape).
    """
    candidate = os.path.realpath(target)
    try:
        if os.path.commonpath([config_root_real, candidate]) != config_root_real:
            return None
    except ValueError:
        # Different drives / unrelated roots.
        return None
    return candidate


def _relative_to_config(config_root_real: str, real_path: str) -> str:
    """Best-effort config-relative path for response payloads."""
    try:
        return os.path.relpath(real_path, config_root_real)
    except ValueError:
        return real_path


def _read_yaml_source(
    real_path: str,
    budget: DiscoveryBudget,
) -> tuple[Any | None, str, str | None]:
    """Read one YAML file with bounded budgets and typed outcomes.

    Returns ``(data, status, detail)``. ``data`` is ``None`` unless the file
    parsed as a mapping or sequence.
    """
    try:
        size = os.path.getsize(real_path)
    except FileNotFoundError:
        return None, STATUS_ABSENT, None
    except OSError as exc:
        return None, STATUS_UNREADABLE, str(exc)

    if not budget.can_read_file(size):
        return None, STATUS_UNSUPPORTED, "source exceeds discovery budget"

    try:
        with open(real_path, encoding="utf-8") as fh:
            data = yaml.load(fh, Loader=HomeAssistantLoader)  # nosec B506
    except FileNotFoundError:
        return None, STATUS_ABSENT, None
    except PermissionError as exc:
        budget.bytes_used += size
        budget.files_used += 1
        return None, STATUS_UNREADABLE, str(exc)
    except (OSError, UnicodeError, yaml.YAMLError) as exc:
        budget.bytes_used += size
        budget.files_used += 1
        status = (
            STATUS_MALFORMED
            if isinstance(exc, (yaml.YAMLError, UnicodeError))
            else STATUS_UNREADABLE
        )
        return None, status, str(exc)

    budget.bytes_used += size
    budget.files_used += 1

    if data is None:
        return {}, STATUS_OK, None
    if not isinstance(data, (dict, list)):
        return None, STATUS_MALFORMED, "top-level document is not a mapping or sequence"
    return data, STATUS_OK, None


def _is_include_tag(value: Any, tags: frozenset[str]) -> bool:
    """Whether ``value`` is a HomeAssistantTag for one of ``tags``."""
    return isinstance(value, HomeAssistantTag) and value.tag in tags


def _load_dir_includes(
    real_dir: str,
    named: bool,
    merge: bool,
    config_root_real: str,
    budget: DiscoveryBudget,
    chain: frozenset[str],
    depth: int,
    unsupported: list[dict[str, str]],
) -> dict[str, Any]:
    """Load ``*.yaml`` files of one directory in sorted order.

    ``named`` selects the named/merge-named family where each document is a
    mapping merged by its top-level keys. ``merge`` keeps merge semantics
    (duplicates merge instead of erroring); plain list/named variants treat a
    duplicate key as malformed input for that source.
    """
    merged: dict[str, Any] = {}
    try:
        entries = sorted(os.listdir(real_dir))
    except OSError as exc:
        unsupported.append({"reason": "unreadable_directory", "detail": str(exc)})
        return merged

    duplicate_keys = False
    for entry in entries:
        if not entry.endswith((".yaml", ".yml")):
            continue
        real_file = _contained_real_path(config_root_real, os.path.join(real_dir, entry))
        if real_file is None or real_file in chain:
            unsupported.append({"reason": "path_escaped_or_cycle", "detail": entry})
            continue
        data, status, _detail = _read_yaml_source(real_file, budget)
        if status != STATUS_OK or not isinstance(data, dict):
            unsupported.append({"reason": f"dir_entry_{status}", "detail": entry})
            continue
        for key, value in data.items():
            if key in merged:
                duplicate_keys = True
            if merge:
                existing = merged.get(key)
                if isinstance(existing, list) and isinstance(value, list):
                    merged[key] = existing + value
                elif isinstance(existing, dict) and isinstance(value, dict):
                    merged[key] = {**existing, **value}
                else:
                    merged[key] = value
            else:
                merged[key] = value
    if duplicate_keys and not merge:
        unsupported.append({"reason": "duplicate_keys_non_merge_include", "detail": real_dir})
    return merged


def _resolve_automation_value(
    value: Any,
    config_root_real: str,
    budget: DiscoveryBudget,
    chain: frozenset[str],
    depth: int,
    unsupported: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Resolve one ``automation`` key value into normalized automation items.

    Returns ``(items, sources)`` where ``sources`` records the provenance of
    every contributing file (config-relative path and status). Inline list and
    inline dict forms carry the containing file as provenance (passed via
    ``chain``'s origin file by the caller context).
    """
    items: list[dict[str, Any]] = []
    sources: list[dict[str, Any]] = []

    def _collect(raw: Any) -> None:
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict):
                    items.append(entry)
        elif isinstance(raw, dict):
            for entry in raw.values():
                if isinstance(entry, dict):
                    items.append(entry)

    if isinstance(value, (list, dict)):
        _collect(value)
        return items, sources

    if isinstance(value, HomeAssistantTag):
        if value.tag in _NEVER_RESOLVE_TAGS:
            unsupported.append(
                {"reason": "unresolvable_tag_in_automation_key", "detail": value.tag}
            )
            return items, sources
        if value.tag in _INCLUDE_FILE_TAGS:
            if depth >= MAX_INCLUDE_DEPTH:
                budget.limits_hit.append(f"max_include_depth({MAX_INCLUDE_DEPTH})")
                unsupported.append({"reason": "max_include_depth", "detail": value.value})
                return items, sources
            real_file = _contained_real_path(
                config_root_real, os.path.join(config_root_real, value.value)
            )
            if real_file is None or real_file in chain:
                unsupported.append({"reason": "path_escaped_or_cycle", "detail": value.value})
                return items, sources
            data, status, _detail = _read_yaml_source(real_file, budget)
            sources.append(
                {"path": _relative_to_config(config_root_real, real_file), "status": status}
            )
            if status != STATUS_OK:
                return items, sources
            _collect(data)
            return items, sources
        if value.tag in _INCLUDE_DIR_LIST_TAGS or value.tag in _INCLUDE_DIR_NAMED_TAGS:
            if depth >= MAX_INCLUDE_DEPTH:
                budget.limits_hit.append(f"max_include_depth({MAX_INCLUDE_DEPTH})")
                unsupported.append({"reason": "max_include_depth", "detail": value.value})
                return items, sources
            real_dir = _contained_real_path(
                config_root_real, os.path.join(config_root_real, value.value)
            )
            if real_dir is None or real_dir in chain:
                unsupported.append({"reason": "path_escaped_or_cycle", "detail": value.value})
                return items, sources
            named = value.tag in _INCLUDE_DIR_NAMED_TAGS
            merge = "merge" in value.tag
            merged = _load_dir_includes(
                real_dir, named, merge, config_root_real, budget, chain, depth, unsupported
            )
            sources.append(
                {
                    "path": _relative_to_config(config_root_real, real_dir),
                    "status": STATUS_OK,
                }
            )
            _collect(merged)
            return items, sources
        unsupported.append({"reason": "unsupported_include_tag", "detail": value.tag})
        return items, sources

    unsupported.append(
        {"reason": "unsupported_automation_value_type", "detail": type(value).__name__}
    )
    return items, sources


def _collect_package_automations(
    package_name: str,
    package: Any,
    config_root_real: str,
    budget: DiscoveryBudget,
    chain: frozenset[str],
    depth: int,
    unsupported: list[dict[str, str]],
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """Extract automation items from one package payload."""
    if not isinstance(package, dict):
        unsupported.append({"reason": "package_not_a_mapping", "detail": package_name})
        return [], []
    if "automation" not in package:
        return [], []
    items, sources = _resolve_automation_value(
        package["automation"], config_root_real, budget, chain, depth, unsupported
    )
    for source in sources:
        source["package"] = package_name
    return items, sources


def load_automation_catalog(config_path: str | None) -> dict[str, Any]:
    """Build the bounded automation source catalog for a config directory.

    The catalog records every contributing source with its status and
    provenance, all discovered automation items, and explicit coverage
    information. Missing or unreadable pieces are typed outcomes, never
    silent absence.
    """
    catalog: dict[str, Any] = {
        "status": STATUS_OK,
        "sources": [],
        "items": [],
        "unsupported": [],
        "coverage": {
            "traversal_complete": True,
            "limits_hit": [],
            "keys_considered": ["automation", "homeassistant.packages"],
        },
        "errors": [],
    }
    if not config_path or not isinstance(config_path, str) or not config_path.strip():
        catalog["status"] = STATUS_ABSENT
        catalog["coverage"]["traversal_complete"] = False
        catalog["errors"].append("config_path is required")
        return catalog

    config_root_real = os.path.realpath(config_path)
    budget = DiscoveryBudget()
    unsupported: list[dict[str, str]] = catalog["unsupported"]
    covered_real_paths: set[str] = set()

    def _status_rank() -> str:
        # Aggregate worst status across contributing sources.
        statuses = [str(s.get("status", STATUS_OK)) for s in catalog["sources"]]
        for candidate in (STATUS_MALFORMED, STATUS_UNREADABLE, STATUS_UNSUPPORTED):
            if candidate in statuses:
                return candidate
        if all(s == STATUS_ABSENT for s in statuses) and statuses:
            return STATUS_ABSENT
        return STATUS_OK

    # --- configuration.yaml: automation key and packages -------------------
    config_real = _contained_real_path(
        config_root_real, os.path.join(config_root_real, "configuration.yaml")
    )
    configuration_data: Any = None
    if config_real is None:
        catalog["sources"].append(
            {
                "type": "configuration",
                "path": "configuration.yaml",
                "status": STATUS_UNSUPPORTED,
            }
        )
        unsupported.append({"reason": "path_escaped_or_cycle", "detail": "configuration.yaml"})
    else:
        data, status, _detail = _read_yaml_source(config_real, budget)
        catalog["sources"].append(
            {"type": "configuration", "path": "configuration.yaml", "status": status}
        )
        if status == STATUS_OK:
            configuration_data = data
            if isinstance(data, dict) and "automation" in data:
                items, sources = _resolve_automation_value(
                    data["automation"],
                    config_root_real,
                    budget,
                    frozenset({config_real}),
                    1,
                    unsupported,
                )
                for item in items:
                    catalog["items"].append(
                        {
                            "item": item,
                            "source_type": "automation_key",
                            "source_path": sources[0]["path"] if sources else "configuration.yaml",
                            "package": None,
                        }
                    )
                catalog["sources"].extend(sources)
                for source in sources:
                    real_source = _contained_real_path(
                        config_root_real, os.path.join(config_root_real, str(source["path"]))
                    )
                    if real_source is not None:
                        covered_real_paths.add(real_source)

    if isinstance(configuration_data, dict):
        homeassistant = configuration_data.get("homeassistant")
        packages: dict[str, Any] = {}
        if isinstance(homeassistant, dict) and "packages" in homeassistant:
            packages_value = homeassistant["packages"]
            if isinstance(packages_value, dict):
                packages = packages_value
            elif _is_include_tag(packages_value, _INCLUDE_FILE_TAGS):
                real_file = _contained_real_path(
                    config_root_real,
                    os.path.join(config_root_real, str(getattr(packages_value, "value", ""))),
                )
                if real_file is None or real_file in {config_real}:
                    unsupported.append(
                        {"reason": "path_escaped_or_cycle", "detail": str(packages_value)}
                    )
                else:
                    data, status, _detail = _read_yaml_source(real_file, budget)
                    catalog["sources"].append(
                        {
                            "type": "packages_include",
                            "path": _relative_to_config(config_root_real, real_file),
                            "status": status,
                        }
                    )
                    if status == STATUS_OK and isinstance(data, dict):
                        packages = data
                    elif status != STATUS_OK:
                        catalog["coverage"]["traversal_complete"] = False
            elif _is_include_tag(packages_value, _INCLUDE_DIR_NAMED_TAGS):
                real_dir = _contained_real_path(
                    config_root_real,
                    os.path.join(config_root_real, str(getattr(packages_value, "value", ""))),
                )
                if real_dir is None:
                    unsupported.append(
                        {"reason": "path_escaped_or_cycle", "detail": str(packages_value)}
                    )
                else:
                    merge = "merge" in str(getattr(packages_value, "tag", ""))
                    packages = _load_dir_includes(
                        real_dir,
                        named=True,
                        merge=merge,
                        config_root_real=config_root_real,
                        budget=budget,
                        chain=frozenset({config_real}) if config_real else frozenset(),
                        depth=1,
                        unsupported=unsupported,
                    )
                    catalog["sources"].append(
                        {
                            "type": "packages_dir_include",
                            "path": _relative_to_config(config_root_real, real_dir),
                            "status": STATUS_OK,
                        }
                    )
            else:
                unsupported.append(
                    {
                        "reason": "unsupported_packages_include_form",
                        "detail": str(
                            getattr(packages_value, "tag", type(packages_value).__name__)
                        ),
                    }
                )
                catalog["sources"].append(
                    {
                        "type": "packages_include",
                        "path": "configuration.yaml",
                        "status": STATUS_UNSUPPORTED,
                    }
                )
                catalog["coverage"]["traversal_complete"] = False

        for package_name in sorted(packages):
            items, sources = _collect_package_automations(
                package_name,
                packages[package_name],
                config_root_real,
                budget,
                frozenset({config_real}) if config_real else frozenset(),
                1,
                unsupported,
            )
            for item in items:
                catalog["items"].append(
                    {
                        "item": item,
                        "source_type": "package",
                        "source_path": sources[0]["path"] if sources else "configuration.yaml",
                        "package": package_name,
                    }
                )
            catalog["sources"].extend(sources)

    # --- root automations.yaml (default location) ---------------------------
    root_real = _contained_real_path(
        config_root_real, os.path.join(config_root_real, "automations.yaml")
    )
    if root_real is not None and root_real not in covered_real_paths:
        data, status, _detail = _read_yaml_source(root_real, budget)
        catalog["sources"].append(
            {"type": "root_file", "path": "automations.yaml", "status": status}
        )
        if status == STATUS_OK and isinstance(data, list):
            for entry in data:
                if isinstance(entry, dict):
                    catalog["items"].append(
                        {
                            "item": entry,
                            "source_type": "root_file",
                            "source_path": "automations.yaml",
                            "package": None,
                        }
                    )
        elif status != STATUS_ABSENT:
            catalog["coverage"]["traversal_complete"] = False
    elif root_real is None:
        catalog["sources"].append(
            {
                "type": "root_file",
                "path": "automations.yaml",
                "status": STATUS_UNSUPPORTED,
            }
        )
        unsupported.append({"reason": "path_escaped_or_cycle", "detail": "automations.yaml"})

    catalog["coverage"]["limits_hit"] = sorted(set(budget.limits_hit))
    if budget.limits_hit or unsupported:
        catalog["coverage"]["traversal_complete"] = False
    catalog["status"] = _status_rank()
    return catalog


def _automation_id(item: dict[str, Any]) -> str | None:
    """Return the item's YAML ``id`` as a string, when present."""
    value = item.get("id")
    return str(value) if value is not None else None


def _automation_alias(item: dict[str, Any]) -> str | None:
    """Return the item's ``alias`` as a string, when present."""
    value = item.get("alias")
    if value is None:
        return None
    return str(value)


def registry_automation_entities(config_path: str | None) -> list[dict[str, Any]]:
    """Load automation-domain entities from the local entity registry."""
    if not config_path:
        return []
    payload = load_registry("core.entity_registry", config_path)
    entities = payload.get("data", {}).get("entities", []) if payload else []
    return [
        entry
        for entry in entities
        if isinstance(entry, dict) and str(entry.get("entity_id", "")).startswith("automation.")
    ]


def _match_items(
    catalog: dict[str, Any],
    predicate: Any,
) -> list[dict[str, Any]]:
    """Return catalog entries whose item satisfies ``predicate``."""
    return [entry for entry in catalog.get("items", []) if predicate(entry["item"])]


def _owner_entry(
    catalog_entry: dict[str, Any],
    registry_entities: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the typed owner payload for one catalog entry."""
    item = catalog_entry["item"]
    yaml_id = _automation_id(item)
    alias = _automation_alias(item)
    unique_id = None
    entity_id = None
    registry_status = "registry_absent"
    for entity in registry_entities:
        candidate_id = entity.get("entity_id", "")
        if not candidate_id.startswith("automation."):
            continue
        if yaml_id is not None and str(entity.get("unique_id", "")) == yaml_id:
            unique_id = str(entity.get("unique_id", ""))
            entity_id = candidate_id
            registry_status = "matched"
            break
    if registry_status == "registry_absent" and registry_entities:
        registry_status = "no_matching_registry_entry"
    return {
        "yaml_id": yaml_id,
        "unique_id": unique_id,
        "entity_id": entity_id,
        "alias": alias,
        "registry_status": registry_status,
        "source_type": catalog_entry.get("source_type"),
        "source_path": catalog_entry.get("source_path"),
        "package": catalog_entry.get("package"),
    }


def resolve_automation_owner(
    identifier: str,
    catalog: dict[str, Any],
    registry_entities: list[dict[str, Any]],
) -> dict[str, Any]:
    """Resolve one identifier to its exact automation owner.

    Accepted selectors, in precedence order: full ``automation.<id>`` entity
    id, registry unique_id, YAML ``id``, unambiguous ``alias``. Ambiguous or
    conflicting evidence yields a typed conflict with all candidates; no
    first-match selection and no slugging ever happens.
    """
    result: dict[str, Any] = {
        "identity_status": "unresolved",
        "selector_kind": None,
        "owner": None,
        "candidates": [],
        "conflicts": [],
    }
    if not identifier or not isinstance(identifier, str) or not identifier.strip():
        result["identity_status"] = "invalid_identifier"
        return result
    identifier = identifier.strip()

    if identifier.startswith("automation."):
        remainder = identifier[len("automation.") :]
        if not remainder or remainder.startswith("automation."):
            result["identity_status"] = "invalid_identifier"
            return result
        result["selector_kind"] = "entity_id"
        for entity in registry_entities:
            if entity.get("entity_id", "") == identifier:
                unique_id = str(entity.get("unique_id", ""))
                by_yaml_id = _match_items(
                    catalog, lambda item: _automation_id(item) == unique_id and unique_id != ""
                )
                if len(by_yaml_id) > 1:
                    result["identity_status"] = "conflict"
                    result["conflicts"].append(
                        {
                            "reason": "multiple_yaml_sources_share_registry_unique_id",
                            "unique_id": unique_id,
                            "candidates": [_owner_entry(e, registry_entities) for e in by_yaml_id],
                        }
                    )
                    return result
                if len(by_yaml_id) == 1:
                    result["identity_status"] = "resolved"
                    result["owner"] = _owner_entry(by_yaml_id[0], registry_entities)
                    return result
                result["identity_status"] = "resolved"
                result["owner"] = {
                    "yaml_id": None,
                    "unique_id": unique_id,
                    "entity_id": identifier,
                    "alias": entity.get("name") or entity.get("original_name"),
                    "registry_status": "matched",
                    "source_type": "registry_only",
                    "source_path": None,
                    "package": None,
                }
                return result
        result["identity_status"] = "unresolved"
        return result

    by_yaml_id = _match_items(catalog, lambda item: _automation_id(item) == identifier)
    if len(by_yaml_id) > 1:
        result["selector_kind"] = "yaml_id"
        result["identity_status"] = "conflict"
        result["conflicts"].append(
            {
                "reason": "duplicate_yaml_id",
                "identifier": identifier,
                "candidates": [_owner_entry(e, registry_entities) for e in by_yaml_id],
            }
        )
        return result
    if len(by_yaml_id) == 1:
        result["selector_kind"] = "yaml_id"
        result["owner"] = _owner_entry(by_yaml_id[0], registry_entities)
        result["identity_status"] = "resolved"
        return result

    for entity in registry_entities:
        if (
            entity.get("entity_id", "").startswith("automation.")
            and str(entity.get("unique_id", "")) == identifier
        ):
            result["selector_kind"] = "registry_unique_id"
            result["owner"] = {
                "yaml_id": identifier
                if _match_items(catalog, lambda item: _automation_id(item) == identifier)
                else None,
                "unique_id": identifier,
                "entity_id": entity.get("entity_id", ""),
                "alias": entity.get("name") or entity.get("original_name"),
                "registry_status": "matched",
                "source_type": "registry_only",
                "source_path": None,
                "package": None,
            }
            result["identity_status"] = "resolved"
            return result

    identifier_lower = identifier.lower()
    by_alias = _match_items(
        catalog,
        lambda item: (
            (_automation_alias(item) or "").lower() == identifier_lower
            and _automation_alias(item) is not None
        ),
    )
    if len(by_alias) > 1:
        result["selector_kind"] = "alias"
        result["identity_status"] = "conflict"
        result["conflicts"].append(
            {
                "reason": "duplicate_alias",
                "identifier": identifier,
                "candidates": [_owner_entry(e, registry_entities) for e in by_alias],
            }
        )
        return result
    if len(by_alias) == 1:
        result["selector_kind"] = "alias"
        result["owner"] = _owner_entry(by_alias[0], registry_entities)
        result["identity_status"] = "resolved"
        return result

    registry_alias_matches = [
        entity
        for entity in registry_entities
        if entity.get("entity_id", "").startswith("automation.")
        and (
            str(entity.get("name") or "").lower() == identifier_lower
            or str(entity.get("original_name") or "").lower() == identifier_lower
        )
    ]
    if len(registry_alias_matches) > 1:
        result["selector_kind"] = "registry_alias"
        result["identity_status"] = "conflict"
        result["conflicts"].append(
            {
                "reason": "duplicate_registry_alias",
                "identifier": identifier,
                "candidates": [
                    {
                        "entity_id": entity.get("entity_id", ""),
                        "unique_id": str(entity.get("unique_id", "")),
                    }
                    for entity in registry_alias_matches
                ],
            }
        )
        return result
    if len(registry_alias_matches) == 1:
        entity = registry_alias_matches[0]
        result["selector_kind"] = "registry_alias"
        result["owner"] = {
            "yaml_id": None,
            "unique_id": str(entity.get("unique_id", "")),
            "entity_id": entity.get("entity_id", ""),
            "alias": entity.get("name") or entity.get("original_name"),
            "registry_status": "matched",
            "source_type": "registry_only",
            "source_path": None,
            "package": None,
        }
        result["identity_status"] = "resolved"
        return result

    return result


def get_catalog_item(
    catalog: dict[str, Any],
    owner: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return the raw YAML item for a resolved owner, or ``None``.

    A registry-only owner (no local source) yields ``None`` by definition.
    """
    if not owner:
        return None
    yaml_id = owner.get("yaml_id")
    source_path = owner.get("source_path")
    if yaml_id is None or source_path is None:
        return None
    for entry in catalog.get("items", []):
        item: dict[str, Any] = entry["item"]
        if _automation_id(item) == yaml_id and entry.get("source_path") == source_path:
            return item
    return None
