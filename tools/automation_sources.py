"""
Bounded, deterministic discovery and owner resolution for HA automations.

One canonical mechanism shared by automation code, batch, usage, entity
lookup, file-location and blueprint-resolution tools. It distinguishes:

- source discovery status (ok / absent / unreadable / malformed / unsupported)
- source provenance (root file, ``automation:`` key, package, include chain,
  down to the exact contributing file per record)
- identity evidence (YAML id, registry unique_id, entity_id, alias)
- coverage (what was traversed, what was skipped, and which missing include
  was required rather than optional)

It never resolves ``!secret`` / ``!env_var`` / ``!file`` values, never
derives entity ids by slugging, never picks the first match among ambiguous
candidates, never reads restricted configuration paths (``.storage``, logs,
databases, hidden files) even when an include names them, and never turns
incomplete traversal into verified absence.
"""

from __future__ import annotations

import logging
import os
import stat
from dataclasses import dataclass, field
from typing import Any

import yaml

from tools.utils import load_registry, load_registry_with_status
from tools.yaml_utils import HomeAssistantLoader, HomeAssistantTag

_logger = logging.getLogger(__name__)

# Source discovery statuses.
STATUS_OK = "ok"
STATUS_ABSENT = "absent"
STATUS_UNREADABLE = "unreadable"
STATUS_MALFORMED = "malformed"
STATUS_UNSUPPORTED = "unsupported"
STATUS_PARTIAL = "partial"

# Catalog-level statuses that must surface as typed errors instead of being
# treated as an empty automation set.
SOURCE_ERROR_STATUSES = (STATUS_MALFORMED, STATUS_UNREADABLE, STATUS_UNSUPPORTED)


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


def registry_snapshot(config_path: str | None) -> tuple[list[dict[str, Any]], str]:
    """Load automation-domain entities with an explicit availability status.

    Returns ``(entities, status)`` where status is ``absent``, ``unreadable``
    or ``ok``. The nested registry payload schema is validated: a structurally
    malformed registry is reported ``unreadable`` instead of silently treated
    as an available-but-empty source (G2-F11).
    """
    if not config_path:
        return [], "absent"
    payload, readable = load_registry_with_status("core.entity_registry", config_path)
    if not readable:
        return [], "unreadable"
    if not getattr(payload, "present", True):
        return [], "absent"
    data = payload.get("data")
    if not isinstance(data, dict):
        return [], "unreadable"
    entities = data.get("entities")
    if not isinstance(entities, list):
        return [], "unreadable"
    return [
        entry
        for entry in entities
        if isinstance(entry, dict) and str(entry.get("entity_id", "")).startswith("automation.")
    ], "ok"


# Supported Home Assistant include tag names for automation-bearing keys.
_INCLUDE_FILE_TAGS = frozenset({"include"})
_INCLUDE_DIR_LIST_TAGS = frozenset({"include_dir_list", "include_dir_merge_list"})
_INCLUDE_DIR_NAMED_TAGS = frozenset({"include_dir_named", "include_dir_merge_named"})
_NEVER_RESOLVE_TAGS = frozenset({"secret", "env_var", "file", "input"})

# Traversal budgets. Deterministic by construction: directory entries are
# visited in sorted order and budgets are checked in document order.
MAX_INCLUDE_DEPTH = 8
MAX_SOURCE_FILES = 64
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 1 * 1024 * 1024
MAX_DIR_ENTRIES = 256
MAX_YAML_NODES = 50_000
MAX_YAML_ALIASES = 1_000
MAX_YAML_DEPTH = 200
MAX_UNSUPPORTED_ENTRIES = 200

# File suffixes and name fragments that must never be opened as automation
# sources even when an include names them explicitly.
_SENSITIVE_SUFFIXES = (".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".log")
_SENSITIVE_NAMES = ("home-assistant.log", "secrets")


class BoundedYamlLoader(HomeAssistantLoader):
    """SafeLoader variant with compose-time node and alias budgets.

    Untrusted YAML must not be able to exhaust memory through alias bombs or
    deeply nested documents. The budget counters live on the instance that
    PyYAML constructs for every load, so they are per-parse.
    """

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._nodes_composed = 0
        self._aliases_used = 0
        self._compose_depth = 0

    def compose_node(self, parent: yaml.Node, index: int) -> yaml.Node:
        # PyYAML's Composer resolves aliases inside compose_node; it does not
        # dispatch to a compose_alias hook (verified against PyYAML 6.0.3).
        if self.check_event(yaml.AliasEvent):
            self._aliases_used += 1
            if self._aliases_used > MAX_YAML_ALIASES:
                raise yaml.YAMLError(f"yaml document exceeds {MAX_YAML_ALIASES} aliases")
        self._nodes_composed += 1
        if self._nodes_composed > MAX_YAML_NODES:
            raise yaml.YAMLError(f"yaml document exceeds {MAX_YAML_NODES} nodes")
        if self._compose_depth > MAX_YAML_DEPTH:
            raise yaml.YAMLError(f"yaml document nesting exceeds {MAX_YAML_DEPTH} levels")
        self._compose_depth += 1
        try:
            return super().compose_node(parent, index)
        finally:
            self._compose_depth -= 1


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

    def exhausted(self) -> bool:
        """Whether the file budget is spent (traversal must stop early)."""
        return self.files_used >= MAX_SOURCE_FILES or self.bytes_used >= MAX_TOTAL_BYTES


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


def _is_sensitive_source_path(real_path: str) -> bool:
    """Whether a resolved path must never be opened as an automation source.

    Restricted classes: any hidden path component (``.storage``, ``.cloud``,
    ``.venv``, ...), credential databases, Home Assistant logs, secret
    stores, and backup trees. Legitimate automation sources never live in
    these locations.
    """
    parts = os.path.normpath(real_path).split(os.sep)
    for part in parts:
        if part.startswith("."):
            return True
        lowered = part.lower()
        if lowered.endswith(_SENSITIVE_SUFFIXES):
            return True
        if lowered in _SENSITIVE_NAMES or lowered.startswith("home-assistant.log"):
            return True
        if lowered.split(".", 1)[0] == "secrets":
            return True
    return False


def _open_bounded(
    real_path: str,
    config_root_real: str,
    budget: DiscoveryBudget,
) -> tuple[str | None, str, str | None]:
    """Open and read one candidate source file under hard bounds.

    Returns ``(text, status, detail)``. The status is one of the typed
    discovery statuses. Non-regular files, sensitive paths, symlink escapes
    (verified again on the opened file descriptor) and budget overruns are
    all explicit typed outcomes; no path silently degrades.
    """
    if _is_sensitive_source_path(real_path):
        return None, STATUS_UNSUPPORTED, "restricted configuration path"

    try:
        st = os.lstat(real_path)
    except FileNotFoundError:
        return None, STATUS_ABSENT, None
    except OSError as exc:
        return None, STATUS_UNREADABLE, str(exc)

    if not stat.S_ISREG(st.st_mode):
        return None, STATUS_UNSUPPORTED, "non-regular file"

    size = st.st_size
    if not budget.can_read_file(size):
        return None, STATUS_UNSUPPORTED, "source exceeds discovery budget"

    try:
        fd = os.open(real_path, os.O_RDONLY | getattr(os, "O_NOFOLLOW", 0))
    except FileNotFoundError:
        return None, STATUS_ABSENT, None
    except OSError as exc:
        return None, STATUS_UNREADABLE, str(exc)

    fd_open = True
    try:
        # Validate the acquired descriptor itself (TOCTOU swap defense) and
        # re-verify containment on the opened descriptor so a symlink swap
        # between realpath resolution and open cannot escape the root.
        fd_stat = os.fstat(fd)
        if not stat.S_ISREG(fd_stat.st_mode):
            return None, STATUS_UNSUPPORTED, "non-regular file"
        try:
            fd_path = os.path.realpath(f"/proc/self/fd/{fd}")
            if os.path.commonpath([config_root_real, fd_path]) != config_root_real:
                return None, STATUS_UNSUPPORTED, "opened file escaped the config root"
            if _is_sensitive_source_path(fd_path):
                return None, STATUS_UNSUPPORTED, "restricted configuration path"
        except (OSError, ValueError):
            # Platform without procfs: rely on O_NOFOLLOW and the pre-open
            # realpath check already performed by the caller.
            pass

        allowed = min(size, MAX_FILE_BYTES) + 1
        chunks: list[bytes] = []
        remaining = allowed
        with os.fdopen(fd, "rb", closefd=True) as fh:
            fd_open = False
            while remaining > 0:
                chunk = fh.read(min(remaining, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
        data = b"".join(chunks)
        if len(data) > size:
            return None, STATUS_UNSUPPORTED, "source changed during read"
        if len(data) > MAX_FILE_BYTES:
            return None, STATUS_UNSUPPORTED, "source exceeds max file bytes"
        budget.files_used += 1
        budget.bytes_used += len(data)
        try:
            return data.decode("utf-8"), STATUS_OK, None
        except UnicodeError as exc:
            return None, STATUS_MALFORMED, str(exc)
    finally:
        if fd_open:
            os.close(fd)


def _read_yaml_source(
    real_path: str,
    config_root_real: str,
    budget: DiscoveryBudget,
) -> tuple[Any | None, str, str | None]:
    """Read and parse one candidate YAML source with typed outcomes."""
    text, status, detail = _open_bounded(real_path, config_root_real, budget)
    if status != STATUS_OK:
        return None, status, detail
    assert text is not None  # nosec B101 - status contract above
    try:
        data = yaml.load(text, Loader=BoundedYamlLoader)  # nosec B506
    except yaml.YAMLError as exc:
        return None, STATUS_MALFORMED, str(exc)
    if data is None:
        return [], STATUS_OK, None
    if not isinstance(data, (dict, list)):
        return None, STATUS_MALFORMED, "top-level document is not a mapping or sequence"
    return data, STATUS_OK, None


def _note_unsupported(
    unsupported: list[dict[str, str]],
    reason: str,
    detail: str,
) -> None:
    """Append a diagnostic entry, capped so traversal noise stays bounded."""
    if len(unsupported) < MAX_UNSUPPORTED_ENTRIES:
        unsupported.append({"reason": reason, "detail": detail})


def _is_include_tag(value: Any, tags: frozenset[str]) -> bool:
    """Whether ``value`` is a HomeAssistantTag for one of ``tags``."""
    return isinstance(value, HomeAssistantTag) and value.tag in tags


def _walk_yaml_files(
    real_dir: str,
    config_root_real: str,
    budget: DiscoveryBudget,
    unsupported: list[dict[str, str]],
) -> tuple[list[str], bool]:
    """Recursively collect ``.yaml`` files under a directory, bounded.

    Home Assistant directory includes scan recursively and consider only the
    ``.yaml`` extension (``.yml`` is ignored). Directory traversal is
    contained to the configuration root (symlinked subtrees that escape are
    skipped with a typed diagnostic) and bounded by the entry budget.
    """
    collected: list[str] = []
    seen_dirs: set[str] = set()
    stack = [real_dir]
    complete = True
    while stack:
        current = stack.pop()
        real_current = os.path.realpath(current)
        if real_current in seen_dirs:
            continue
        seen_dirs.add(real_current)
        try:
            entries = sorted(os.listdir(current))
        except OSError:
            complete = False
            continue
        for entry in entries:
            path = os.path.join(current, entry)
            contained = _contained_real_path(config_root_real, path)
            if contained is None:
                _note_unsupported(unsupported, "path_escaped_or_cycle", entry)
                continue
            if len(collected) >= MAX_DIR_ENTRIES:
                budget.limits_hit.append(f"max_dir_entries({MAX_DIR_ENTRIES})")
                return collected, False
            try:
                st = os.lstat(contained)
            except OSError:
                continue
            if stat.S_ISDIR(st.st_mode):
                stack.append(contained)
            elif entry.endswith(".yaml") and stat.S_ISREG(st.st_mode):
                collected.append(contained)
    return sorted(set(collected)), complete


def _load_dir_family(
    real_dir: str,
    family: str,
    config_root_real: str,
    budget: DiscoveryBudget,
    chain: frozenset[str],
    unsupported: list[dict[str, str]],
) -> tuple[list[tuple[dict[str, Any], str]], dict[str, tuple[dict[str, Any], str]], bool]:
    """Load one directory per official Home Assistant include semantics.

    Documented semantics (splitting_configuration and packages docs):

    - ``include_dir_list``: each ``.yaml`` file contributes ONE list entry
      (in practice a single automation mapping per file); the walk is
      recursive and ordered alphanumerically.
    - ``include_dir_merge_list``: every file must contain a list; all lists
      are concatenated in file order.
    - ``include_dir_named``: each file contributes one mapping entry keyed by
      its filename (without extension) — the package name for packages.
    - ``include_dir_merge_named``: every file must contain a mapping; the
      documents are merged by their top-level keys.

    Record-level provenance always points at the exact originating file and
    is assigned before any merge, so merged content never adopts the last
    contributing file's path.
    """
    records: list[tuple[dict[str, Any], str]] = []
    package_map: dict[str, tuple[dict[str, Any], str]] = {}
    files, complete = _walk_yaml_files(real_dir, config_root_real, budget, unsupported)
    named = family in ("include_dir_named", "include_dir_merge_named")
    merge = family == "include_dir_merge_named"
    merged_named: dict[str, tuple[list[Any], list[str]]] = {}
    duplicate_keys = False

    for real_file in files:
        if real_file in chain:
            _note_unsupported(unsupported, "path_escaped_or_cycle", real_file)
            continue
        data, status, _detail = _read_yaml_source(real_file, config_root_real, budget)
        rel = _relative_to_config(config_root_real, real_file)
        stem = os.path.splitext(os.path.basename(rel))[0]
        if status == STATUS_ABSENT:
            continue
        if status != STATUS_OK:
            _note_unsupported(unsupported, f"dir_entry_{status}", entry_name(rel))
            complete = False
            continue
        if budget.exhausted():
            budget.limits_hit.append(f"max_source_files({MAX_SOURCE_FILES})")
            complete = False
            break
        if named:
            if not isinstance(data, dict):
                _note_unsupported(unsupported, "dir_entry_not_mapping", entry_name(rel))
                complete = False
                continue
            if family == "include_dir_named":
                if stem in package_map:
                    _note_unsupported(unsupported, "duplicate_named_filename", entry_name(rel))
                records.append((data, rel))
                package_map[stem] = (data, rel)
                continue
            for key, value in data.items():
                bucket = merged_named.setdefault(key, ([], []))
                bucket[0].append(value)
                bucket[1].append(rel)
            continue
        if family == "include_dir_list":
            if isinstance(data, dict):
                records.append((data, rel))
            else:
                _note_unsupported(unsupported, "dir_entry_not_single_mapping", entry_name(rel))
            continue
        # include_dir_merge_list
        if not isinstance(data, list):
            _note_unsupported(unsupported, "dir_entry_not_sequence", entry_name(rel))
            complete = False
            continue
        for entry_item in data:
            if isinstance(entry_item, dict):
                records.append((entry_item, rel))

    if family == "include_dir_merge_named":
        for key, (values, rels) in merged_named.items():
            if not merge and len(values) > 1:
                duplicate_keys = True
            combined: Any
            if all(isinstance(v, dict) for v in values):
                combined = {}
                for value in values:
                    combined = {**combined, **value}
            else:
                combined = [
                    item
                    for value in values
                    for item in (value if isinstance(value, list) else [value])
                ]
            for value, rel in zip(values, rels):
                for item in value if isinstance(value, list) else [value]:
                    if isinstance(item, dict):
                        records.append((item, rel))
            if isinstance(combined, dict) and combined:
                package_map[key] = (combined, rels[0])
    if duplicate_keys:
        _note_unsupported(unsupported, "duplicate_keys_non_merge_include", str(real_dir))
    return records, package_map, complete


def entry_name(rel_path: str) -> str:
    """Compact diagnostic label for a config-relative path."""
    return rel_path


def _resolve_automation_value(
    value: Any,
    config_root_real: str,
    budget: DiscoveryBudget,
    chain: frozenset[str],
    depth: int,
    unsupported: list[dict[str, str]],
    required_missing: list[str],
    inline_label: str,
) -> tuple[list[tuple[dict[str, Any], str]], list[dict[str, Any]], bool]:
    """Resolve one ``automation`` key value into per-file records.

    Returns ``(records, sources, complete)``. Each record pairs an automation
    mapping with the exact config-relative file that contributed it
    (``inline_label`` for values written directly in the containing file).
    ``complete`` is False when a required include was missing, unreadable,
    malformed, or escaped the root — such a source may have contained
    owners, so its absence is never verifiable absence.
    """
    records: list[tuple[dict[str, Any], str]] = []
    sources: list[dict[str, Any]] = []
    complete = True

    def _collect(raw: Any, file_path: str) -> None:
        if isinstance(raw, list):
            for entry in raw:
                if isinstance(entry, dict):
                    records.append((entry, file_path))
        elif isinstance(raw, dict):
            for entry in raw.values():
                if isinstance(entry, dict):
                    if _automation_id(entry) is None and _automation_alias(entry) is None:
                        _note_unsupported(
                            unsupported,
                            "automation_record_without_identity",
                            file_path,
                        )
                        continue
                    records.append((entry, file_path))

    if isinstance(value, (list, dict)):
        _collect(value, inline_label)
        return records, sources, complete

    if isinstance(value, HomeAssistantTag):
        if value.tag in _NEVER_RESOLVE_TAGS:
            unsupported.append(
                {"reason": "unresolvable_tag_in_automation_key", "detail": value.tag}
            )
            return records, sources, complete
        if depth >= MAX_INCLUDE_DEPTH:
            budget.limits_hit.append(f"max_include_depth({MAX_INCLUDE_DEPTH})")
            unsupported.append({"reason": "max_include_depth", "detail": value.value})
            return records, sources, False
        if value.tag in _INCLUDE_FILE_TAGS:
            real_file = _contained_real_path(
                config_root_real, os.path.join(config_root_real, value.value)
            )
            if real_file is None or real_file in chain:
                unsupported.append({"reason": "path_escaped_or_cycle", "detail": value.value})
                return records, sources, False
            data, status, _detail = _read_yaml_source(real_file, config_root_real, budget)
            rel = _relative_to_config(config_root_real, real_file)
            sources.append({"path": rel, "status": status})
            if status == STATUS_ABSENT:
                required_missing.append(rel)
                return records, sources, False
            if status != STATUS_OK:
                return records, sources, False
            _collect(data, rel)
            return records, sources, complete
        if value.tag in _INCLUDE_DIR_LIST_TAGS or value.tag in _INCLUDE_DIR_NAMED_TAGS:
            real_dir = _contained_real_path(
                config_root_real, os.path.join(config_root_real, value.value)
            )
            if real_dir is None or real_dir in chain:
                unsupported.append({"reason": "path_escaped_or_cycle", "detail": value.value})
                return records, sources, False
            family = value.tag
            dir_records, _package_map, dir_complete = _load_dir_family(
                real_dir, family, config_root_real, budget, chain, unsupported
            )
            sources.append(
                {
                    "path": _relative_to_config(config_root_real, real_dir),
                    "status": STATUS_OK,
                }
            )
            records.extend(dir_records)
            return records, sources, complete and dir_complete
        unsupported.append({"reason": "unsupported_include_tag", "detail": value.tag})
        return records, sources, False

    unsupported.append(
        {"reason": "unsupported_automation_value_type", "detail": type(value).__name__}
    )
    return records, sources, False


def _collect_package_automations(
    package_name: str,
    package: Any,
    package_file_real: str | None,
    package_file_rel: str,
    config_root_real: str,
    budget: DiscoveryBudget,
    chain: frozenset[str],
    depth: int,
    unsupported: list[dict[str, str]],
    required_missing: list[str],
) -> tuple[list[tuple[dict[str, Any], str]], list[dict[str, Any]], bool]:
    """Extract automation records from one package payload.

    ``package_file_real`` joins the include chain so a nested
    ``automation: !include`` cannot re-read the package's own file;
    ``package_file_rel`` is the provenance label for values written inline
    in that file.
    """
    if not isinstance(package, dict):
        unsupported.append({"reason": "package_not_a_mapping", "detail": package_name})
        return [], [], True
    if "automation" not in package:
        return [], [], True
    nested_chain = frozenset(set(chain) | {package_file_real}) if package_file_real else chain
    records, sources, complete = _resolve_automation_value(
        package["automation"],
        config_root_real,
        budget,
        nested_chain,
        depth + 1,
        unsupported,
        required_missing,
        package_file_rel,
    )
    for source in sources:
        source["package"] = package_name
    return records, sources, complete


def load_automation_catalog(config_path: str | None) -> dict[str, Any]:
    """Build the bounded automation source catalog for a config directory.

    The catalog records every contributing source with its status and
    provenance, all discovered automation records with per-record file
    provenance, and explicit coverage information including required
    missing includes. Missing or unreadable pieces are typed outcomes and
    are never silent absence.
    """
    catalog: dict[str, Any] = {
        "status": STATUS_OK,
        "sources": [],
        "items": [],
        "unsupported": [],
        "coverage": {
            "traversal_complete": True,
            "limits_hit": [],
            "required_missing": [],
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
    required_missing: list[str] = catalog["coverage"]["required_missing"]
    covered_real_paths: set[str] = set()

    def _status_rank() -> str:
        statuses = [str(s.get("status", STATUS_OK)) for s in catalog["sources"]]
        for candidate in (STATUS_MALFORMED, STATUS_UNREADABLE, STATUS_UNSUPPORTED):
            if candidate in statuses:
                return candidate
        if required_missing:
            return STATUS_PARTIAL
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
        data, status, _detail = _read_yaml_source(config_real, config_root_real, budget)
        catalog["sources"].append(
            {"type": "configuration", "path": "configuration.yaml", "status": status}
        )
        if status == STATUS_OK:
            configuration_data = data
            config_complete = True
            automation_keys: list[str] = []
            if isinstance(data, dict):
                # Home Assistant supports labeled automation sections such as
                # "automation ui:" and "automation manual:" alongside the
                # plain "automation:" key (splitting_configuration docs).
                automation_keys = sorted(
                    str(key)
                    for key in data
                    if str(key) == "automation" or str(key).startswith("automation ")
                )
                catalog["coverage"]["keys_considered"] = [
                    "automation* (labeled keys included)",
                    "homeassistant.packages",
                ]
                for automation_key in automation_keys:
                    config_value: Any = data[automation_key]
                    records, sources, key_complete = _resolve_automation_value(
                        config_value,
                        config_root_real,
                        budget,
                        frozenset({config_real}),
                        1,
                        unsupported,
                        required_missing,
                        "configuration.yaml",
                    )
                    for item, file_path in records:
                        catalog["items"].append(
                            {
                                "item": item,
                                "source_type": "automation_key",
                                "source_path": file_path or "configuration.yaml",
                                "package": None,
                            }
                        )
                    catalog["sources"].extend(sources)
                    for source in sources:
                        real_source = _contained_real_path(
                            config_root_real,
                            os.path.join(config_root_real, str(source["path"])),
                        )
                        if real_source is not None:
                            covered_real_paths.add(real_source)
                    config_complete = config_complete and key_complete

            if not config_complete:
                catalog["coverage"]["traversal_complete"] = False

    if isinstance(configuration_data, dict):
        homeassistant = configuration_data.get("homeassistant")
        packages: dict[str, Any] = {}
        # Per-package contributing file: name -> (real path or None, rel label).
        package_sources: dict[str, tuple[str | None, str]] = {}
        default_source: tuple[str | None, str] = (None, "configuration.yaml")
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
                    catalog["sources"].append(
                        {
                            "type": "packages_include",
                            "path": str(getattr(packages_value, "value", "")),
                            "status": STATUS_UNSUPPORTED,
                        }
                    )
                    catalog["coverage"]["traversal_complete"] = False
                else:
                    data, status, _detail = _read_yaml_source(real_file, config_root_real, budget)
                    rel = _relative_to_config(config_root_real, real_file)
                    catalog["sources"].append(
                        {"type": "packages_include", "path": rel, "status": status}
                    )
                    if status == STATUS_ABSENT:
                        required_missing.append(rel)
                        catalog["coverage"]["traversal_complete"] = False
                    elif status == STATUS_OK and isinstance(data, dict):
                        packages = data
                        default_source = (real_file, rel)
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
                    catalog["sources"].append(
                        {
                            "type": "packages_dir_include",
                            "path": str(getattr(packages_value, "value", "")),
                            "status": STATUS_UNSUPPORTED,
                        }
                    )
                    catalog["coverage"]["traversal_complete"] = False
                else:
                    _pkg_records, pkg_map, pkg_complete = _load_dir_family(
                        real_dir,
                        str(getattr(packages_value, "tag", "include_dir_named")),
                        config_root_real,
                        budget,
                        frozenset({config_real}) if config_real else frozenset(),
                        unsupported,
                    )
                    for pkg_key, (pkg_payload, pkg_rel) in pkg_map.items():
                        packages[pkg_key] = pkg_payload
                        pkg_real = _contained_real_path(
                            config_root_real, os.path.join(config_root_real, pkg_rel)
                        )
                        package_sources[pkg_key] = (pkg_real, pkg_rel)
                    catalog["sources"].append(
                        {
                            "type": "packages_dir_include",
                            "path": _relative_to_config(config_root_real, real_dir),
                            "status": STATUS_OK,
                        }
                    )
                    if not pkg_complete:
                        catalog["coverage"]["traversal_complete"] = False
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
            payload = packages[package_name]
            source_real, source_rel = package_sources.get(package_name, default_source)
            records, sources, complete = _collect_package_automations(
                package_name,
                payload,
                source_real,
                source_rel,
                config_root_real,
                budget,
                frozenset({config_real}) if config_real else frozenset(),
                1,
                unsupported,
                required_missing,
            )
            for item, file_path in records:
                catalog["items"].append(
                    {
                        "item": item,
                        "source_type": "package",
                        "source_path": file_path or source_rel,
                        "package": package_name,
                    }
                )
            catalog["sources"].extend(sources)
            if not complete:
                catalog["coverage"]["traversal_complete"] = False

    # --- root automations.yaml (default location) ---------------------------
    root_real = _contained_real_path(
        config_root_real, os.path.join(config_root_real, "automations.yaml")
    )
    if root_real is not None and root_real not in covered_real_paths:
        data, status, _detail = _read_yaml_source(root_real, config_root_real, budget)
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
    if budget.limits_hit or unsupported or required_missing:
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


def _match_entries(catalog: dict[str, Any], predicate: Any) -> list[int]:
    """Return catalog record indexes whose item satisfies ``predicate``."""
    return [
        index for index, entry in enumerate(catalog.get("items", [])) if predicate(entry["item"])
    ]


def _owner_entry(
    catalog: dict[str, Any],
    record_index: int,
    registry_entities: list[dict[str, Any]],
) -> dict[str, Any]:
    """Build the typed owner payload for one catalog record.

    Registry bindings are cardinality-checked: a YAML id matching several
    registry unique_id bindings is a conflict the caller must report, never
    a silent first-match.
    """
    entry = catalog["items"][record_index]
    item = entry["item"]
    yaml_id = _automation_id(item)
    alias = _automation_alias(item)
    unique_id = None
    entity_id = None
    registry_matches = 0
    registry_status = "registry_absent"
    if registry_entities:
        for entity in registry_entities:
            candidate_id = entity.get("entity_id", "")
            if not candidate_id.startswith("automation."):
                continue
            if yaml_id is not None and str(entity.get("unique_id", "")) == yaml_id:
                registry_matches += 1
                if registry_matches == 1:
                    unique_id = str(entity.get("unique_id", ""))
                    entity_id = candidate_id
        if registry_matches == 1:
            registry_status = "matched"
        elif registry_matches > 1:
            registry_status = "ambiguous"
        else:
            registry_status = "no_matching_registry_entry"
    return {
        "yaml_id": yaml_id,
        "unique_id": unique_id,
        "entity_id": entity_id,
        "registry_entity_count": registry_matches,
        "registry_status": registry_status,
        "alias": alias,
        "source_type": entry.get("source_type"),
        "source_path": entry.get("source_path"),
        "package": entry.get("package"),
        "record_index": record_index,
    }


def _registry_conflicts_for_alias(
    alias: str,
    yaml_id: str | None,
    registry_entities: list[dict[str, Any]],
) -> list[dict[str, Any]]:
    """Registry automation entities whose friendly name equals ``alias``.

    Returned as compact conflict candidates; an empty list means no
    contradiction between the YAML alias and registry names.
    """
    matches = []
    alias_lower = alias.lower()
    for entity in registry_entities:
        entity_id = entity.get("entity_id", "")
        if not entity_id.startswith("automation."):
            continue
        name = str(entity.get("name") or entity.get("original_name") or "")
        if name.lower() != alias_lower:
            continue
        if yaml_id is not None and str(entity.get("unique_id", "")) == yaml_id:
            continue
        matches.append({"entity_id": entity_id, "unique_id": str(entity.get("unique_id", ""))})
    return matches


def resolve_automation_owner(
    identifier: str,
    catalog: dict[str, Any],
    registry_entities: list[dict[str, Any]],
) -> dict[str, Any]:
    """Resolve one identifier to its exact automation owner record.

    Accepted selectors, in precedence order: full ``automation.<id>`` entity
    id, registry unique_id, YAML ``id``, unambiguous ``alias``. Ambiguous,
    conflicting, or cross-source-contradicting evidence yields a typed
    conflict with all candidates; no first-match selection and no slugging
    ever happens.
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
            if entity.get("entity_id", "") != identifier:
                continue
            unique_id = str(entity.get("unique_id", ""))
            matching_indexes = (
                _match_entries(
                    catalog,
                    lambda item: _automation_id(item) == unique_id and unique_id != "",
                )
                if unique_id
                else []
            )
            if len(matching_indexes) > 1:
                result["identity_status"] = "conflict"
                result["conflicts"].append(
                    {
                        "reason": "multiple_yaml_sources_share_registry_unique_id",
                        "unique_id": unique_id,
                        "candidates": [
                            _owner_entry(catalog, index, registry_entities)
                            for index in matching_indexes
                        ],
                    }
                )
                return result
            if len(matching_indexes) == 1:
                owner = _owner_entry(catalog, matching_indexes[0], registry_entities)
                if owner.get("registry_status") == "ambiguous":
                    result["identity_status"] = "conflict"
                    result["conflicts"].append(
                        {
                            "reason": "duplicate_registry_unique_id_binding",
                            "identifier": identifier,
                            "owner": owner,
                        }
                    )
                    return result
                # The explicitly requested entity id IS the identity; the
                # registry join must never replace it with a sibling entity.
                owner["entity_id"] = identifier
                result["identity_status"] = "resolved"
                result["owner"] = owner
                return result
            result["identity_status"] = "resolved"
            result["owner"] = {
                "yaml_id": None,
                "unique_id": unique_id or None,
                "entity_id": identifier,
                "registry_entity_count": 1,
                "registry_status": "matched",
                "alias": entity.get("name") or entity.get("original_name"),
                "source_type": "registry_only",
                "source_path": None,
                "package": None,
                "record_index": None,
            }
            return result
        result["identity_status"] = "unresolved"
        return result

    by_yaml_id = _match_entries(catalog, lambda item: _automation_id(item) == identifier)
    if len(by_yaml_id) > 1:
        result["selector_kind"] = "yaml_id"
        result["identity_status"] = "conflict"
        result["conflicts"].append(
            {
                "reason": "duplicate_yaml_id",
                "identifier": identifier,
                "candidates": [
                    _owner_entry(catalog, index, registry_entities) for index in by_yaml_id
                ],
            }
        )
        return result
    if len(by_yaml_id) == 1:
        result["selector_kind"] = "yaml_id"
        result["owner"] = _owner_entry(catalog, by_yaml_id[0], registry_entities)
        if result["owner"].get("registry_status") == "ambiguous":
            result["identity_status"] = "conflict"
            result["conflicts"].append(
                {
                    "reason": "duplicate_registry_unique_id_binding",
                    "identifier": identifier,
                    "owner": result["owner"],
                }
            )
            result["owner"] = None
            return result
        result["identity_status"] = "resolved"
        return result

    registry_unique_matches = [
        entity
        for entity in registry_entities
        if entity.get("entity_id", "").startswith("automation.")
        and str(entity.get("unique_id", "")) == identifier
    ]
    if len(registry_unique_matches) > 1:
        result["selector_kind"] = "registry_unique_id"
        result["identity_status"] = "conflict"
        result["conflicts"].append(
            {
                "reason": "duplicate_registry_unique_id",
                "identifier": identifier,
                "candidates": [
                    {
                        "entity_id": entity.get("entity_id", ""),
                        "unique_id": str(entity.get("unique_id", "")),
                    }
                    for entity in registry_unique_matches
                ],
            }
        )
        return result
    if len(registry_unique_matches) == 1:
        entity = registry_unique_matches[0]
        yaml_owner_indexes = _match_entries(
            catalog, lambda item: _automation_id(item) == identifier
        )
        result["selector_kind"] = "registry_unique_id"
        if len(yaml_owner_indexes) == 1:
            result["owner"] = _owner_entry(catalog, yaml_owner_indexes[0], registry_entities)
        else:
            result["owner"] = {
                "yaml_id": identifier,
                "unique_id": identifier,
                "entity_id": entity.get("entity_id", ""),
                "registry_entity_count": 1,
                "registry_status": "matched",
                "alias": entity.get("name") or entity.get("original_name"),
                "source_type": "registry_only",
                "source_path": None,
                "package": None,
                "record_index": None,
            }
        result["identity_status"] = "resolved"
        return result

    identifier_lower = identifier.lower()
    by_alias = _match_entries(
        catalog,
        lambda item: (
            (_automation_alias(item) or "").lower() == identifier_lower
            and _automation_alias(item) is not None
        ),
    )
    registry_alias_matches = [
        entity
        for entity in registry_entities
        if entity.get("entity_id", "").startswith("automation.")
        and (
            str(entity.get("name") or "").lower() == identifier_lower
            or str(entity.get("original_name") or "").lower() == identifier_lower
        )
    ]

    if len(by_alias) > 1:
        result["selector_kind"] = "alias"
        result["identity_status"] = "conflict"
        result["conflicts"].append(
            {
                "reason": "duplicate_alias",
                "identifier": identifier,
                "candidates": [
                    _owner_entry(catalog, index, registry_entities) for index in by_alias
                ],
            }
        )
        return result
    if len(by_alias) == 1:
        entry = catalog["items"][by_alias[0]]
        contradictions = _registry_conflicts_for_alias(
            identifier, _automation_id(entry["item"]), registry_entities
        )
        if contradictions:
            result["selector_kind"] = "alias"
            result["identity_status"] = "conflict"
            result["conflicts"].append(
                {
                    "reason": "registry_alias_contradiction",
                    "identifier": identifier,
                    "yaml_owner": _owner_entry(catalog, by_alias[0], registry_entities),
                    "candidates": contradictions,
                }
            )
            return result
        result["selector_kind"] = "alias"
        result["owner"] = _owner_entry(catalog, by_alias[0], registry_entities)
        if result["owner"].get("registry_status") == "ambiguous":
            result["identity_status"] = "conflict"
            result["conflicts"].append(
                {
                    "reason": "duplicate_registry_unique_id_binding",
                    "identifier": identifier,
                    "owner": result["owner"],
                }
            )
            result["owner"] = None
            return result
        result["identity_status"] = "resolved"
        return result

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
        unique_id = str(entity.get("unique_id", ""))
        # Join the registry unique_id back to a local source record when one
        # exists, so registry-alias resolution produces the same source
        # provenance as the other selectors (G2-F06).
        source_indexes = (
            _match_entries(
                catalog, lambda item: _automation_id(item) == unique_id and unique_id != ""
            )
            if unique_id
            else []
        )
        if len(source_indexes) > 1:
            result["selector_kind"] = "registry_alias"
            result["identity_status"] = "conflict"
            result["conflicts"].append(
                {
                    "reason": "multiple_yaml_sources_share_registry_unique_id",
                    "unique_id": unique_id,
                    "candidates": [
                        _owner_entry(catalog, index, registry_entities) for index in source_indexes
                    ],
                }
            )
            return result
        if len(source_indexes) == 1:
            owner = _owner_entry(catalog, source_indexes[0], registry_entities)
            owner["entity_id"] = entity.get("entity_id", "")
            result["selector_kind"] = "registry_alias"
            result["owner"] = owner
            result["identity_status"] = "resolved"
            return result
        result["selector_kind"] = "registry_alias"
        result["owner"] = {
            "yaml_id": None,
            "unique_id": unique_id or None,
            "entity_id": entity.get("entity_id", ""),
            "registry_entity_count": 1,
            "registry_status": "matched",
            "alias": entity.get("name") or entity.get("original_name"),
            "source_type": "registry_only",
            "source_path": None,
            "package": None,
            "record_index": None,
        }
        result["identity_status"] = "resolved"
        return result

    return result


def get_catalog_item(
    catalog: dict[str, Any],
    owner: dict[str, Any] | None,
) -> dict[str, Any] | None:
    """Return the raw YAML item for a resolved owner, or ``None``.

    Resolution is by exact record identity: the record index recorded at
    resolution time, with structured fallbacks. A registry-only owner (no
    local source) yields ``None`` by definition.
    """
    if not owner:
        return None
    items = catalog.get("items", [])
    record_index = owner.get("record_index")
    if isinstance(record_index, int) and 0 <= record_index < len(items):
        indexed: dict[str, Any] = items[record_index]["item"]
        return indexed

    source_path = owner.get("source_path")
    if source_path is None:
        return None
    yaml_id = owner.get("yaml_id")
    alias = owner.get("alias")
    for entry in items:
        if entry.get("source_path") != source_path:
            continue
        item: dict[str, Any] = entry["item"]
        if yaml_id is not None and _automation_id(item) == yaml_id:
            return item
        if yaml_id is None and alias is not None and _automation_alias(item) == alias:
            return item
    return None


def locate_item_span(
    config_path: str,
    source_path: str,
    yaml_id: str | None,
    alias: str | None,
) -> tuple[int, int] | None:
    """Locate the exact 1-based inclusive line span of one automation record.

    Uses parser node marks (``yaml.compose``) instead of textual scanning,
    so id prefix collisions (``42`` vs ``420``) and nested block boundaries
    cannot truncate or widen the span. Returns ``None`` when the record
    cannot be located in the parsed document.
    """
    full_path = os.path.join(os.path.realpath(config_path), source_path)
    try:
        with open(full_path, encoding="utf-8") as fh:
            document = yaml.compose(fh, Loader=BoundedYamlLoader)
    except (OSError, UnicodeError, yaml.YAMLError):
        return None

    sequences: list[yaml.SequenceNode] = []

    def _collect_sequences(node: yaml.Node, depth: int) -> None:
        """Gather automation sequences at the documented YAML locations."""
        if depth > 6:
            return
        if isinstance(node, yaml.SequenceNode):
            sequences.append(node)
            return
        if not isinstance(node, yaml.MappingNode):
            return
        for key_node, value_node in node.value:
            try:
                key_text = key_node.value
            except AttributeError:
                continue
            if key_text == "automation" and isinstance(value_node, yaml.SequenceNode):
                sequences.append(value_node)
            elif key_text == "homeassistant" and isinstance(value_node, yaml.MappingNode):
                for ha_key, ha_value in value_node.value:
                    try:
                        ha_key_text = ha_key.value
                    except AttributeError:
                        continue
                    if ha_key_text != "packages" or not isinstance(ha_value, yaml.MappingNode):
                        continue
                    for pkg_key_node, pkg_value in ha_value.value:
                        if isinstance(pkg_value, yaml.MappingNode):
                            _collect_sequences(pkg_value, depth + 1)

    _collect_sequences(document, 0)

    def _child_key(child: yaml.Node) -> str | None:
        if not isinstance(child, yaml.MappingNode):
            return None
        for key_node, value_node in child.value:
            try:
                key_text = key_node.value
            except AttributeError:
                continue
            if key_text in ("id", "alias") and isinstance(value_node, yaml.ScalarNode):
                return f"{key_text}={value_node.value}"
        return None

    wanted = set()
    if yaml_id is not None:
        wanted.add(f"id={yaml_id}")
    if alias is not None:
        wanted.add(f"alias={alias}")

    for sequence in sequences:
        for child in sequence.value:
            child_key = _child_key(child)
            if child_key is None or child_key not in wanted:
                continue
            start = child.start_mark.line + 1
            end = child.end_mark.line
            if end < start:
                end = start
            return start, end
    return None
