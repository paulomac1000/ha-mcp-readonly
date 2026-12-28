"""
Bounded, deterministic discovery of Home Assistant automation sources.

One canonical mechanism shared by automation code, batch, usage, entity
lookup, file-location and blueprint-resolution tools. It discovers automation
records across the documented Home Assistant configuration layouts and
returns raw OBSERVATIONS (records, sources, coverage, typed gaps). Identity
qualification lives in :mod:`tools.automation_resolution`.

Guarantees:
- traversal is recursive, ``.yaml``-only, bounded by entries/files/bytes/
  depth/edges, and contained to the configuration root (symlinks re-checked
  on the opened descriptor);
- hidden files/directories and ``secrets.yaml`` are skipped exactly like the
  Home Assistant loader skips them, so skipping them is COMPLETE coverage;
- restricted paths are never opened; reads are charged before opening and
  growth is detected without an uncharged extra read;
- include resolution follows the documented HA semantics per position,
  relative to the containing file, with records bound to their exact node
  marks; unsupported shapes invalidate coverage instead of vanishing;
- ``!secret`` / ``!input`` / ``!env_var`` / ``!file`` values stay inert
  placeholders; nothing is ever resolved, decoded or expanded.
"""

from __future__ import annotations

import io
import logging
import os
import stat
from dataclasses import dataclass, field
from typing import Any

import yaml

from tools.utils import load_registry, load_registry_with_status, validate_entity_id
from tools.yaml_utils import HomeAssistantLoader, HomeAssistantTag

_logger = logging.getLogger(__name__)

# Source discovery statuses (public, consumed by every tool).
STATUS_OK = "ok"
STATUS_ABSENT = "absent"
STATUS_UNREADABLE = "unreadable"
STATUS_MALFORMED = "malformed"
STATUS_UNSUPPORTED = "unsupported"
STATUS_PARTIAL = "partial"

SOURCE_ERROR_STATUSES = (STATUS_MALFORMED, STATUS_UNREADABLE, STATUS_UNSUPPORTED)

# Structural positions in a configuration document.
_POS_ROOT = "root"
_POS_PACKAGES = "homeassistant.packages"
_POS_PACKAGE_BODY = "package"
_POS_AUTOMATION_SECTION = "automation_section"
_POS_AUTOMATION_ENTRY = "automation_entry"

# Home Assistant include families (loader.py).
_DIR_LIST = "include_dir_list"
_DIR_MERGE_LIST = "include_dir_merge_list"
_DIR_NAMED = "include_dir_named"
_DIR_MERGE_NAMED = "include_dir_merge_named"

_TAG_INCLUDE = "!include"
_YAML_MERGE_TAG = "tag:yaml.org,2002:merge"

_NEVER_RESOLVE_TAGS = frozenset({"secret", "env_var", "file", "input"})

# Traversal budgets. Every bound is charged BEFORE the work it bounds.
MAX_INCLUDE_EDGES = 8
MAX_SOURCE_FILES = 64
MAX_TOTAL_BYTES = 2 * 1024 * 1024
MAX_FILE_BYTES = 1 * 1024 * 1024
MAX_DIR_ENTRIES = 256
MAX_DIR_DEPTH = 16
MAX_YAML_NODES = 50_000
MAX_YAML_ALIASES = 1_000
MAX_YAML_DEPTH = 64
MAX_CONSTRUCT_ENTRIES = 20_000
MAX_SCALAR_BYTES = 256 * 1024
MAX_DIAGNOSTICS = 32
MAX_RESPONSE_BYTES = 128 * 1024

_SECRET_FILE_NAME = "secrets.yaml"


class SourceBudgetError(Exception):
    """Raised internally when a bounded operation exceeds its budget."""


@dataclass
class DiscoveryBudget:
    """Mutable budget counters shared across one catalog build."""

    attempts: int = 0
    bytes_used: int = 0
    entries_visited: int = 0
    include_edges: int = 0
    constructed_entries: int = 0

    def charge_constructed(self, n: int) -> bool:
        """Charge n constructed entries DISCOVERY-WIDE (aggregate bound).

        Returns False when the cumulative constructed-entry budget is
        exceeded — the caller must treat the whole catalog as typed
        unsupported/incomplete rather than admitting a partial record.
        """
        self.constructed_entries += n
        if self.constructed_entries > MAX_CONSTRUCT_ENTRIES:
            self.limits_hit.append(f"max_construct_entries({MAX_CONSTRUCT_ENTRIES})")
            return False
        return True

    limits_hit: list[str] = field(default_factory=list)

    def charge_attempt(self) -> bool:
        """Charge one file attempt. Returns False when the budget is spent."""
        if self.attempts >= MAX_SOURCE_FILES:
            self.limits_hit.append(f"max_source_files({MAX_SOURCE_FILES})")
            return False
        self.attempts += 1
        return True

    def charge_bytes(self, size: int) -> bool:
        """Charge byte usage. Returns False when either byte bound is exceeded."""
        if size > MAX_FILE_BYTES:
            self.limits_hit.append(f"max_file_bytes({MAX_FILE_BYTES})")
            return False
        if self.bytes_used + size > MAX_TOTAL_BYTES:
            self.limits_hit.append(f"max_total_bytes({MAX_TOTAL_BYTES})")
            return False
        self.bytes_used += size
        return True

    def charge_entry(self) -> bool:
        """Charge one visited directory entry. False when the walk is spent."""
        self.entries_visited += 1
        if self.entries_visited > MAX_DIR_ENTRIES:
            self.limits_hit.append(f"max_dir_entries({MAX_DIR_ENTRIES})")
            return False
        return True

    def exhausted(self) -> bool:
        # Strictly greater: a file charged as the Nth of N allowed reads was
        # admitted and must be collected (G3-F14).
        return self.attempts > MAX_SOURCE_FILES or self.bytes_used > MAX_TOTAL_BYTES


def _contained_real_path(config_root_real: str, target: str) -> str | None:
    """Resolve ``target`` and keep it strictly inside the config root."""
    candidate = os.path.realpath(target)
    try:
        if os.path.commonpath([config_root_real, candidate]) != config_root_real:
            return None
    except ValueError:
        return None
    return candidate


def _relative_to_config(config_root_real: str, real_path: str) -> str:
    """Best-effort config-relative path for response payloads."""
    try:
        return os.path.relpath(real_path, config_root_real)
    except ValueError:
        return real_path


def _is_sensitive_source_path(config_root_real: str, real_path: str) -> bool:
    """Whether the path is restricted RELATIVE to the configuration root.

    Checks only components below the root: a legitimate root named
    ``.homeassistant`` must not reject every source, while ``.storage``,
    hidden files, databases, logs and secret stores inside the root must
    never be opened.
    """
    try:
        relative = os.path.relpath(real_path, config_root_real)
    except ValueError:
        return True
    # G7-F06: the configuration root itself is never restricted — only
    # components BELOW it can be. A root-relative directory include (".")
    # must remain admissible.
    if relative == ".":
        return False
    parts = relative.split(os.sep)
    for part in parts:
        if part.startswith("."):
            return True
        lowered = part.lower()
        if lowered.endswith((".db", ".db-wal", ".db-shm", ".sqlite", ".sqlite3", ".log")):
            return True
        if lowered == _SECRET_FILE_NAME or lowered.startswith("home-assistant.log"):
            return True
    return False


def _note_unsupported(unsupported: list[dict[str, str]], reason: str, detail: str) -> None:
    """Append a diagnostic entry, capped so traversal noise stays bounded."""
    if len(unsupported) < MAX_DIAGNOSTICS:
        unsupported.append({"reason": reason, "detail": detail[:300]})


def _is_include_tag(node: Any, tags: frozenset[str]) -> bool:
    """Whether a composed node is a scalar with one of the given HA tags."""
    return isinstance(node, yaml.ScalarNode) and node.tag in tags


def _is_include(node: Any) -> bool:
    return isinstance(node, yaml.ScalarNode) and node.tag == _TAG_INCLUDE


class BoundedYamlLoader(HomeAssistantLoader):
    """Composer-level budgets: node count, alias count, nesting depth."""

    def __init__(self, stream: Any) -> None:
        super().__init__(stream)
        self._nodes_composed = 0
        self._aliases_used = 0
        self._compose_depth = 0

    def compose_node(self, parent: yaml.Node, index: int) -> yaml.Node:
        # PyYAML resolves aliases inside compose_node; there is no
        # compose_alias hook (verified against PyYAML 6.0.3).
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
class SourceDoc:
    """One parsed source file: its node tree, identity and text snapshot."""

    node: yaml.Node | None
    real_path: str
    rel_path: str
    lines: list[str]
    spans: dict[int, tuple[int, int]]
    text: str


def _compose_budgeted(text: str) -> yaml.Node | None:
    """Compose the already-admitted text snapshot (single-read admission).

    G4-F02: composition consumes exactly the bytes returned by
    ``_open_bounded`` — never a second filesystem open, so the parsed node
    tree cannot diverge from the admitted snapshot (TOCTOU, span integrity).
    Node and alias budgets still apply through ``BoundedYamlLoader``.
    """
    return yaml.compose(io.StringIO(text), Loader=BoundedYamlLoader)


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
    if _is_sensitive_source_path(config_root_real, real_path):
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
    if not budget.charge_attempt():
        return None, STATUS_UNSUPPORTED, "file attempt budget exhausted"
    if not budget.charge_bytes(size):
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
            fd_link = f"/proc/self/fd/{fd}"
            # §3B: descriptor containment is verified ONLY through the
            # procfs descriptor link. Without it, NO pathname observation
            # proves the identity or containment of the ACQUIRED descriptor
            # (controlled experiment: pathname checks and size comparison
            # passed while the descriptor referred to a file outside the
            # root; O_NOFOLLOW guards only the final component). Fail
            # closed with an accurate typed source gap — the read is
            # refused on every platform that cannot descriptor-verify.
            if not os.path.exists(fd_link):
                return (
                    None,
                    STATUS_UNSUPPORTED,
                    "descriptor containment cannot be verified on this platform",
                )
            try:
                fd_path = os.path.realpath(fd_link)
                if os.path.commonpath([config_root_real, fd_path]) != config_root_real:
                    return None, STATUS_UNSUPPORTED, "opened file escaped the config root"
                if _is_sensitive_source_path(config_root_real, fd_path):
                    return None, STATUS_UNSUPPORTED, "restricted configuration path"
            except (OSError, ValueError) as exc:
                # §3B: a containment-verification FAILURE must never
                # silently fall through to reading.
                return None, STATUS_UNSUPPORTED, f"descriptor containment check failed: {exc}"
        except (OSError, ValueError) as exc:
            return None, STATUS_UNREADABLE, f"descriptor link probe failed: {exc}"

        allowed = min(size, MAX_FILE_BYTES) + 1
        chunks: list[bytes] = []
        remaining = allowed
        post_size: int | None = None
        with os.fdopen(fd, "rb", closefd=True) as fh:
            fd_open = False
            while remaining > 0:
                chunk = fh.read(min(remaining, 65536))
                if not chunk:
                    break
                chunks.append(chunk)
                remaining -= len(chunk)
            # Fix (CodeRabbit minor, gen-9 reconcile): re-verify the size ON
            # the OPENED descriptor before closing it. A larger replacement
            # after the pre-open lstat would otherwise produce a truncated-
            # but-valid STATUS_OK read.
            post_size = os.fstat(fh.fileno()).st_size
        data = b"".join(chunks)
        # G14-F04: over-read is checked FIRST — a sentinel byte returned
        # while fstat matches the admitted size is a changed source, not a
        # truncation; the reason must name the actual violation.
        if len(data) > size:
            return None, STATUS_UNSUPPORTED, "source changed during read"
        if post_size is not None and post_size != size:
            return None, STATUS_UNSUPPORTED, "source changed during read"
        if len(data) != min(size, MAX_FILE_BYTES):
            return None, STATUS_UNSUPPORTED, "source read truncated before admitted size"
        if len(data) > MAX_FILE_BYTES:
            return None, STATUS_UNSUPPORTED, "source exceeds max file bytes"
        try:
            return data.decode("utf-8"), STATUS_OK, None
        except UnicodeError as exc:
            return None, STATUS_MALFORMED, str(exc)
    finally:
        if fd_open:
            os.close(fd)


def construct_document_bounded(text: str) -> Any:
    """Compose and bounded-construct an admitted text snapshot (G4-F11).

    Consumers that must parse configuration YAML (e.g. blueprint resolution)
    reuse the admission chain: the text is composed directly — no second
    filesystem read (G4-F02) — and constructed under the hard construction
    budgets. Raises ``yaml.YAMLError`` on malformed or over-budget documents.
    """
    node = _compose_budgeted(text)
    if node is None:
        return None
    loader = HomeAssistantLoader(io.StringIO(text))
    spans: dict[int, tuple[int, int]] = {}
    return _construct_with_loader(loader, node, spans)


def _parse_source_doc(
    real_path: str,
    config_root_real: str,
    budget: DiscoveryBudget,
    rel_path: str,
) -> tuple[SourceDoc | None, str, str | None]:
    """Admit, read, compose and construct one source file. Typed outcomes."""
    text, status, detail = _open_bounded(real_path, config_root_real, budget)
    if status != STATUS_OK or text is None:
        return None, status, detail
    try:
        node = _compose_budgeted(text)
    except yaml.YAMLError as exc:
        return None, STATUS_MALFORMED, str(exc)
    doc = SourceDoc(
        node=node,
        real_path=real_path,
        rel_path=rel_path,
        lines=text.splitlines(keepends=True),
        spans={},
        text=text,
    )
    return doc, STATUS_OK, None


def _record_loader(doc: SourceDoc) -> HomeAssistantLoader:
    """A constructor-state-initialized loader bound to the file snapshot.

    PyYAML's ``construct_object`` requires constructor state initialised by
    ``__init__``; the stream is not read for node-based construction, but it
    must be a real text stream for the base class contract.
    """

    return HomeAssistantLoader(io.StringIO(doc.text))


def _construct_document_from_text(doc: SourceDoc, spans: dict[int, tuple[int, int]]) -> Any:
    """Construct the document from its own composed node snapshot."""
    if doc.node is None:
        return []
    loader = _record_loader(doc)
    return _construct_with_loader(loader, doc.node, spans)


def _read_yaml_source(
    real_path: str,
    config_root_real: str,
    budget: DiscoveryBudget,
) -> tuple[Any | None, str, str | None]:
    """Compatibility primitive: admit and construct one file's document."""
    doc, status, detail = _parse_source_doc(real_path, config_root_real, budget, "")
    if status != STATUS_OK:
        return None, status, detail
    assert doc is not None  # nosec B101 - status contract above
    try:
        data = _construct_document_from_text(doc, {})
    except (yaml.YAMLError, SourceBudgetError) as exc:
        return None, STATUS_MALFORMED, str(exc)
    if not isinstance(data, (dict, list)):
        return None, STATUS_MALFORMED, "top-level document is not a mapping or sequence"
    return data, STATUS_OK, None


def _construct_with_loader(
    loader: Any,
    node: yaml.Node,
    spans: dict[int, tuple[int, int]],
    _depth: int = 0,
    _active: set[int] | None = None,
    _entries: list[int] | None = None,
    budget: DiscoveryBudget | None = None,
) -> Any:
    """Bounded construction from a composed node snapshot.

    Bounds: nesting depth, constructed entries (charged before insertion),
    merge keys, duplicate keys, recursive anchors and oversized scalars are
    all rejected as malformed. Mapping line spans are recorded for exact
    location binding (G3-F04/F05: one bounded constructor, marks bound to the
    same parse that produced the data).
    """
    if _entries is None:
        _entries = [0]

    from collections.abc import Callable

    def _charge_local(n: int) -> bool:
        _entries[0] += n
        if _entries[0] > MAX_CONSTRUCT_ENTRIES:
            _entries[0] = MAX_CONSTRUCT_ENTRIES + 1
            return False
        return True

    charge: Callable[[int], bool] = (
        (lambda n: budget.charge_constructed(n))
        if budget is not None
        else (lambda n: _charge_local(n))
    )

    if _active is None:
        _active = set()
    if _depth > MAX_YAML_DEPTH:
        raise yaml.YAMLError(f"yaml document nesting exceeds {MAX_YAML_DEPTH} levels")
    if isinstance(node, yaml.ScalarNode):
        if not charge(1):
            raise yaml.YAMLError(
                f"yaml document exceeds {MAX_CONSTRUCT_ENTRIES} constructed entries"
            )
        if len(node.value.encode("utf-8", "replace")) > MAX_SCALAR_BYTES:
            raise yaml.YAMLError("yaml scalar exceeds the size budget")
        try:
            return loader.construct_object(node, deep=False)
        except yaml.YAMLError:
            raise
        except Exception as exc:
            raise yaml.YAMLError(str(exc)) from exc
    if isinstance(node, yaml.SequenceNode):
        if not charge(len(node.value)):
            raise yaml.YAMLError(
                f"yaml document exceeds {MAX_CONSTRUCT_ENTRIES} constructed entries"
            )
        items: list[Any] = []
        for child in node.value:
            if id(child) in _active:
                raise yaml.YAMLError("recursive yaml anchor")
            _active.add(id(child))
            try:
                items.append(
                    _construct_with_loader(
                        loader, child, spans, _depth + 1, _active, _entries, budget
                    )
                )
            finally:
                _active.discard(id(child))
        return items
    if isinstance(node, yaml.MappingNode):
        if not charge(len(node.value)):
            raise yaml.YAMLError(
                f"yaml document exceeds {MAX_CONSTRUCT_ENTRIES} constructed entries"
            )
        result: dict[Any, Any] = {}
        start = node.start_mark.line + 1
        end = node.end_mark.line
        if node.end_mark.column > 0:
            end += 1
        spans[id(result)] = (max(start, 1), max(end, start))
        seen_keys: set[str] = set()
        for key_node, value_node in node.value:
            if key_node.tag == _YAML_MERGE_TAG:
                raise yaml.YAMLError("yaml merge keys are not supported")
            key: Any
            if isinstance(key_node, yaml.ScalarNode):
                try:
                    key = loader.construct_object(key_node, deep=False)
                except Exception as exc:
                    raise yaml.YAMLError(str(exc)) from exc
            else:
                raise yaml.YAMLError("non-scalar mapping key")
            key_id = str(key)
            if key_id in seen_keys:
                raise yaml.YAMLError(f"duplicate yaml key {key_id!r}")
            seen_keys.add(key_id)
            if id(value_node) in _active:
                raise yaml.YAMLError("recursive yaml anchor")
            _active.add(id(value_node))
            try:
                result[key] = _construct_with_loader(
                    loader, value_node, spans, _depth + 1, _active, _entries, budget
                )
            finally:
                _active.discard(id(value_node))
        return result
    raise yaml.YAMLError("unsupported yaml node type")


def _mapping_pairs(node: yaml.Node | None) -> list[tuple[yaml.Node, yaml.Node]]:
    if isinstance(node, yaml.MappingNode):
        return list(node.value)
    return []


def _scalar_text(node: yaml.Node | None) -> str | None:
    if isinstance(node, yaml.ScalarNode):
        value: str | None = node.value
        return value
    return None


def _child_mapping(node: yaml.Node | None, key_text: str) -> yaml.Node | None:
    for key_node, value_node in _mapping_pairs(node):
        if _scalar_text(key_node) == key_text:
            return value_node
    return None


def _automation_key_items(
    node: yaml.Node | None,
) -> list[tuple[str, yaml.Node]]:
    """Root-level automation sections: plain and labeled (``automation ui:``)."""
    items = []
    for key_node, value_node in _mapping_pairs(node):
        key_text = _scalar_text(key_node)
        if key_text is None:
            continue
        if key_text == "automation" or key_text.startswith("automation "):
            items.append((key_text, value_node))
    return items


@dataclass
class _WalkState:
    """Shared, bounded traversal state for one catalog build."""

    config_root_real: str
    budget: DiscoveryBudget
    unsupported: list[dict[str, str]]
    required_missing: list[str]
    docs: dict[str, SourceDoc]
    covered: set[str]
    records: list[dict[str, Any]]
    source_entries: list[dict[str, Any]]
    record_cursor: int = 0
    coverage_incomplete: bool = False
    source_statuses: list[str] = field(default_factory=list)


def _read_doc(
    real_path: str,
    state: _WalkState,
    required: bool,
    position: str,
) -> SourceDoc | None:
    """Admit one source file into the shared doc cache (budgeted, typed)."""
    doc, status, _detail = _parse_source_doc(real_path, state.config_root_real, state.budget, "")
    state.source_statuses.append(status)
    rel = _relative_to_config(state.config_root_real, real_path)
    if status == STATUS_OK and doc is not None:
        doc.rel_path = rel
        state.docs[real_path] = doc
        return doc
    if status == STATUS_ABSENT:
        if required:
            state.required_missing.append(rel)
            _note_unsupported(state.unsupported, "missing_required_include", f"{position}: {rel}")
        return None
    reason = f"{position}_{status}"
    _note_unsupported(state.unsupported, reason, f"{position}: {rel}")
    if required:
        state.required_missing.append(rel)
    return None


def _resolve_include_target(
    node: yaml.Node,
    containing: SourceDoc,
    state: _WalkState,
    chain: frozenset[str],
    position: str,
) -> SourceDoc | None:
    """Resolve one ``!include`` node relative to its containing file (bounded)."""
    if state.budget.include_edges >= MAX_INCLUDE_EDGES:
        state.budget.limits_hit.append(f"max_include_edges({MAX_INCLUDE_EDGES})")
        _note_unsupported(state.unsupported, "max_include_depth", position)
        return None
    state.budget.include_edges += 1
    target = _scalar_text(node)
    if target is None:
        _note_unsupported(state.unsupported, "invalid_include_target", position)
        return None
    if os.path.isabs(target):
        _note_unsupported(state.unsupported, "absolute_include_path", position)
        return None
    base_dir = os.path.dirname(containing.real_path)
    real_target = _contained_real_path(state.config_root_real, os.path.join(base_dir, target))
    if real_target is None or real_target in chain:
        _note_unsupported(state.unsupported, "path_escaped_or_cycle", f"{position}: {target}")
        return None
    doc = _read_doc(real_target, state, required=True, position=position)
    if doc is not None:
        # An include-admitted file is an active source: the unreferenced
        # root-file fallback must not read it a second time (G3-F01/F12).
        state.covered.add(real_target)
    return doc


def _walk_yaml_dir(
    real_dir: str,
    state: _WalkState,
    chain: frozenset[str],
    position: str,
) -> list[tuple[str, SourceDoc]]:
    """Recursively collect admitted ``.yaml`` docs, HA rules applied.

    Skips dotfiles/dot-directories and ``secrets.yaml`` (the HA loader skips
    them too, so skipping is complete coverage). G4-F05: every directory
    entry is charged to the budget DURING enumeration, before retention, so
    the budget bounds the enumeration itself and not only the processing
    afterwards; the bounded admitted set is sorted after collection. Stems
    are not identity here — stem-keyed families enforce their own collision
    semantics at their dispatch position (G4-F10).
    """
    collected: list[tuple[str, SourceDoc]] = []
    seen_dirs: set[str] = set()
    stack = [(real_dir, 0)]
    while stack:
        current, depth = stack.pop()
        real_current = os.path.realpath(current)
        if real_current in seen_dirs:
            continue
        seen_dirs.add(real_current)
        # G6-F06: directory containment and restricted-path admission apply
        # at EVERY traversal entry — including the explicitly configured
        # starting directory (e.g. `automation: !include_dir_merge_list
        # .storage`) — before any scandir enumeration opens it.
        if _contained_real_path(state.config_root_real, real_current) is None:
            _note_unsupported(state.unsupported, "path_escaped_or_cycle", f"{position}: {current}")
            state.coverage_incomplete = True
            continue
        if _is_sensitive_source_path(state.config_root_real, real_current):
            _note_unsupported(
                state.unsupported,
                "restricted_directory",
                f"{position}: {os.path.basename(real_current) or real_current}",
            )
            state.coverage_incomplete = True
            continue
        admitted: list[tuple[str, str, bool, bool]] = []
        try:
            with os.scandir(current) as it:
                while True:
                    try:
                        entry = next(it)
                    except StopIteration:
                        break
                    # G4-F05: charge during enumeration, before retention.
                    if not state.budget.charge_entry():
                        state.budget.limits_hit.append(f"max_dir_entries({MAX_DIR_ENTRIES})")
                        state.coverage_incomplete = True
                        break
                    name = entry.name
                    if name.startswith(".") or name == _SECRET_FILE_NAME:
                        continue
                    admitted.append(
                        (
                            name,
                            entry.path,
                            entry.is_dir(follow_symlinks=False),
                            entry.is_file(follow_symlinks=False),
                        )
                    )
        except OSError:
            state.coverage_incomplete = True
            _note_unsupported(state.unsupported, "unreadable_directory", position)
            continue
        admitted.sort(key=lambda item: item[0])
        for name, entry_path, is_dir, is_file in admitted:
            contained = _contained_real_path(state.config_root_real, entry_path)
            if contained is None:
                _note_unsupported(state.unsupported, "path_escaped_or_cycle", f"{position}: {name}")
                state.coverage_incomplete = True
                continue
            if is_dir:
                # G4-F05/G5-F05: the full restricted-path policy applies
                # before descent. Unlike HA-native skips (dot entries and
                # secrets.yaml, which the HA loader skips too), an
                # application-security refusal is NOT complete coverage: the
                # directory may hold active configuration we refused to
                # read, so it is typed unsupported and marks coverage
                # incomplete without opening the restricted content.
                if _is_sensitive_source_path(state.config_root_real, contained):
                    _note_unsupported(
                        state.unsupported,
                        "restricted_directory",
                        f"{position}: {name}",
                    )
                    state.coverage_incomplete = True
                    continue
                if depth < MAX_DIR_DEPTH:
                    stack.append((contained, depth + 1))
                else:
                    state.budget.limits_hit.append(f"max_dir_depth({MAX_DIR_DEPTH})")
                    state.coverage_incomplete = True
                continue
            if not name.endswith(".yaml"):
                continue
            if not is_file:
                _note_unsupported(state.unsupported, "non_regular_file", f"{position}: {name}")
                state.coverage_incomplete = True
                continue
            doc = _read_doc(contained, state, required=True, position=position)
            if doc is None:
                continue
            if state.budget.exhausted():
                state.budget.limits_hit.append(f"max_source_files({MAX_SOURCE_FILES})")
                state.coverage_incomplete = True
                return collected
            collected.append((doc.rel_path, doc))
    return collected


def _records_from_document(
    doc: SourceDoc,
    key_predicate: Any,
    state: _WalkState,
    provenance: dict[str, Any],
) -> None:
    """Append automation records found in one document's node snapshot."""
    node = doc.node
    if node is None:
        return
    loader = HomeAssistantLoader.__new__(HomeAssistantLoader)
    spans = doc.spans
    if isinstance(node, yaml.SequenceNode):
        _collect_sequence_records(loader, node, doc, key_predicate, state, provenance, spans)
        return
    if isinstance(node, yaml.MappingNode):
        _collect_mapping_records(
            loader, node, doc, key_predicate, state, provenance, spans, top_level=True
        )
        return
    _note_unsupported(state.unsupported, "unsupported_document_shape", doc.rel_path)
    state.coverage_incomplete = True


def _collect_sequence_records(
    loader: Any,
    seq: yaml.SequenceNode,
    doc: SourceDoc,
    key_predicate: Any,
    state: _WalkState,
    provenance: dict[str, Any],
    spans: dict[int, tuple[int, int]],
    depth: int = 0,
) -> None:
    """Collect record mappings from one automation section list node."""
    if depth > MAX_INCLUDE_EDGES:
        state.coverage_incomplete = True
        return
    for child in seq.value:
        if isinstance(child, yaml.ScalarNode) and child.tag == _TAG_INCLUDE:
            included = _resolve_include_target(
                child, doc, state, frozenset({doc.real_path}), "automation_entry"
            )
            if included is None:
                state.coverage_incomplete = True
                continue
            included_node = included.node
            if included_node is None:
                continue
            if isinstance(included_node, yaml.MappingNode):
                _emit_record(loader, included_node, included, state, provenance, included.spans)
            elif isinstance(included_node, yaml.SequenceNode):
                _collect_sequence_records(
                    loader,
                    included_node,
                    included,
                    key_predicate,
                    state,
                    provenance,
                    included.spans,
                    depth + 1,
                )
            else:
                _note_unsupported(state.unsupported, "unsupported_include_shape", included.rel_path)
                state.coverage_incomplete = True
            continue
        if isinstance(child, yaml.ScalarNode) and child.tag in _NEVER_RESOLVE_TAGS:
            _note_unsupported(
                state.unsupported, "unresolvable_tag_in_list", f"{doc.rel_path}: {child.tag}"
            )
            state.coverage_incomplete = True
            continue
        if isinstance(child, yaml.MappingNode):
            _emit_record(loader, child, doc, state, provenance, spans)
            continue
        _note_unsupported(state.unsupported, "unsupported_automation_entry", doc.rel_path)
        state.coverage_incomplete = True


def _collect_mapping_records(
    loader: Any,
    mapping: yaml.MappingNode,
    doc: SourceDoc,
    key_predicate: Any,
    state: _WalkState,
    provenance: dict[str, Any],
    spans: dict[int, tuple[int, int]],
    top_level: bool,
    depth: int = 0,
) -> None:
    """Collect records from a mapping-shaped source.

    A mapping is a SINGLE automation when it carries automation-defining keys
    (``id``/``alias``/``trigger``/...); otherwise it is a map of named
    automations and each value is inspected. Core treats a section mapping as
    one automation (automation/config.py), so key-value flattening would
    fabricate phantom records from trigger/action payloads.
    """
    defining = {"id", "alias", "trigger", "action", "condition", "mode", "use_blueprint"}
    keys = {_scalar_text(k) for k, _v in mapping.value}
    if keys & defining or not top_level:
        _emit_record(loader, mapping, doc, state, provenance, spans)
        return
    # A structural mapping: recurse into automation-labeled sections only.
    for key_node, value_node in mapping.value:
        key_text = _scalar_text(key_node)
        if key_text is not None and key_predicate(key_text):
            _walk_automation_section(
                value_node, doc, state, frozenset({doc.real_path}), provenance, depth + 1
            )


def _emit_record(
    loader: Any,
    mapping_node: yaml.MappingNode,
    doc: SourceDoc,
    state: _WalkState,
    provenance: dict[str, Any],
    spans: dict[int, tuple[int, int]],
) -> None:
    """Construct one bounded record and append it to the state's output."""
    item_spans: dict[int, tuple[int, int]] = {}
    try:
        # §5: construction charges the DISCOVERY-WIDE aggregate counter —
        # each record no longer gets a fresh per-call allowance.
        item = _construct_with_loader(
            _record_loader(doc), mapping_node, item_spans, budget=state.budget
        )
    except yaml.YAMLError as exc:
        _note_unsupported(state.unsupported, "malformed_record", f"{doc.rel_path}: {exc}")
        state.coverage_incomplete = True
        return
    span = spans.get(id(mapping_node)) or item_spans.get(id(item))
    state.records.append(
        {
            "item": item,
            "source_type": provenance.get("source_type", "root_file"),
            # Exact provenance: the document whose node actually holds this
            # record (include targets live in the included file).
            "source_path": doc.rel_path,
            "package": provenance.get("package"),
            "config_key": provenance.get("config_key"),
            "span": span,
            "referenced": provenance.get("referenced", True),
            "record_index": state.record_cursor,
        }
    )
    state.record_cursor += 1


def _walk_automation_section(
    node: yaml.Node | None,
    containing: SourceDoc,
    state: _WalkState,
    chain: frozenset[str],
    provenance: dict[str, Any],
    depth: int,
) -> None:
    """Resolve one automation section per the documented HA positions."""
    if depth > MAX_INCLUDE_EDGES:
        state.coverage_incomplete = True
        return
    if node is None:
        return
    if isinstance(node, yaml.ScalarNode):
        if node.tag == _TAG_INCLUDE:
            included = _resolve_include_target(
                node,
                containing,
                state,
                frozenset({containing.real_path, *chain}),
                "automation_section",
            )
            if included is None:
                state.coverage_incomplete = True
                return
            _walk_automation_section(
                included.node,
                included,
                state,
                frozenset({included.real_path, *chain}),
                provenance,
                depth + 1,
            )
            return
        if isinstance(node, HomeAssistantTag) or node.tag in _NEVER_RESOLVE_TAGS:
            _note_unsupported(
                state.unsupported, "unresolvable_tag_in_automation_key", str(node.tag)
            )
            state.coverage_incomplete = True
            return
        section_tag = str(node.tag).lstrip("!")
        if section_tag in (_DIR_LIST, _DIR_MERGE_LIST):
            base_dir = os.path.dirname(containing.real_path)
            real_dir = _contained_real_path(
                state.config_root_real, os.path.join(base_dir, str(node.value))
            )
            if real_dir is None:
                _note_unsupported(state.unsupported, "path_escaped_or_cycle", "section dir")
                state.coverage_incomplete = True
                return
            for _rel, doc in _walk_yaml_dir(real_dir, state, frozenset(), section_tag):
                if doc.node is None:
                    continue
                if section_tag == _DIR_LIST:
                    if isinstance(doc.node, yaml.MappingNode):
                        _emit_record(
                            _record_loader(doc), doc.node, doc, state, provenance, doc.spans
                        )
                    else:
                        _note_unsupported(state.unsupported, "unsupported_dir_entry", doc.rel_path)
                        state.coverage_incomplete = True
                else:
                    if isinstance(doc.node, yaml.SequenceNode):
                        _collect_sequence_records(
                            _record_loader(doc),
                            doc.node,
                            doc,
                            _is_automation_key,
                            state,
                            provenance,
                            doc.spans,
                        )
                    else:
                        _note_unsupported(state.unsupported, "unsupported_dir_entry", doc.rel_path)
                        state.coverage_incomplete = True
            return
        if isinstance(node, HomeAssistantTag) or node.tag in _NEVER_RESOLVE_TAGS:
            _note_unsupported(
                state.unsupported, "unresolvable_tag_in_automation_key", str(node.tag)
            )
            state.coverage_incomplete = True
            return
        _note_unsupported(state.unsupported, "unsupported_automation_value_type", "scalar")
        state.coverage_incomplete = True
        return
    if isinstance(node, yaml.SequenceNode):
        _collect_sequence_records(
            _record_loader(containing),
            node,
            containing,
            _is_automation_key,
            state,
            provenance,
            containing.spans,
            depth,
        )
        return
    if isinstance(node, yaml.MappingNode):
        # A section mapping is ONE automation (Core automation/config.py).
        _emit_record(
            _record_loader(containing), node, containing, state, provenance, containing.spans
        )
        return
    _note_unsupported(state.unsupported, "unsupported_automation_value_type", "node")
    state.coverage_incomplete = True


def _is_automation_key(key_text: str) -> bool:
    return key_text == "automation" or key_text.startswith("automation ")


def _walk_document_automation_sections(
    doc: SourceDoc,
    state: _WalkState,
    provenance: dict[str, Any],
    depth: int,
    chain: frozenset[str],
) -> None:
    """Discover automation sections (plain and labeled) inside one document."""
    if doc.node is None:
        return
    for key_text, value_node in _automation_key_items(doc.node):
        section_provenance = dict(provenance)
        section_provenance["config_key"] = key_text
        _walk_automation_section(value_node, doc, state, chain, section_provenance, depth + 1)


def load_automation_catalog(config_path: str | None) -> dict[str, Any]:
    """Build the bounded automation catalog: observations plus coverage."""
    catalog: dict[str, Any] = {
        "status": STATUS_OK,
        "sources": [],
        "items": [],
        "unsupported": [],
        "coverage": {
            "traversal_complete": True,
            "limits_hit": [],
            "required_missing": [],
            "keys_considered": [
                "automation* (labeled keys included)",
                "homeassistant.packages",
            ],
        },
        "errors": [],
        "records": [],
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
    covered: set[str] = set()
    state = _WalkState(
        config_root_real=config_root_real,
        budget=budget,
        unsupported=unsupported,
        required_missing=required_missing,
        docs={},
        covered=covered,
        records=catalog["items"],
        source_entries=catalog["sources"],
    )

    # --- configuration.yaml -------------------------------------------------
    config_real = _contained_real_path(
        config_root_real, os.path.join(config_root_real, "configuration.yaml")
    )
    configuration_doc: SourceDoc | None = None
    if config_real is None:
        catalog["sources"].append(
            {
                "type": "configuration",
                "path": "configuration.yaml",
                "status": STATUS_UNSUPPORTED,
                "referenced": True,
            }
        )
        _note_unsupported(unsupported, "path_escaped_or_cycle", "configuration.yaml")
        state.coverage_incomplete = True
    else:
        doc, status, _detail = _parse_source_doc(
            config_real, config_root_real, budget, "configuration.yaml"
        )
        catalog["sources"].append(
            {"type": "configuration", "path": "configuration.yaml", "status": status}
        )
        if status == STATUS_ABSENT:
            pass
        elif status != STATUS_OK or doc is None:
            # §3B: the root admission refusal carries its typed detail into
            # the public unsupported evidence (same boundary as _read_doc).
            _note_unsupported(
                unsupported,
                f"configuration_{status}",
                f"configuration.yaml: {_detail or 'admission refused'}",
            )
            state.coverage_incomplete = True
        else:
            doc.rel_path = "configuration.yaml"
            state.docs[config_real] = doc
            configuration_doc = doc
            if doc.node is not None and not isinstance(doc.node, yaml.MappingNode):
                _note_unsupported(unsupported, "configuration_not_a_mapping", "configuration.yaml")
                state.coverage_incomplete = True
            else:
                _walk_document_automation_sections(
                    doc,
                    state,
                    {"source_type": "automation_key"},
                    1,
                    frozenset({config_real}),
                )
                for item in state.records:
                    if item.get("source_type") == "automation_key":
                        source_path = item.get("source_path") or "configuration.yaml"
                        real_source = _contained_real_path(
                            config_root_real, os.path.join(config_root_real, source_path)
                        )
                        if real_source is not None:
                            covered.add(real_source)

    # --- homeassistant / packages ------------------------------------------
    if configuration_doc is not None and configuration_doc.node is not None:
        _walk_homeassistant(
            configuration_doc,
            state,
            frozenset({config_real} if config_real else set()),
            covered,
        )

    # --- root automations.yaml fallback -------------------------------------
    root_real = _contained_real_path(
        config_root_real, os.path.join(config_root_real, "automations.yaml")
    )
    if root_real is not None and root_real not in covered:
        doc, status, _detail = _parse_source_doc(
            root_real, config_root_real, budget, "automations.yaml"
        )
        unreferenced = configuration_doc is not None
        catalog["sources"].append(
            {
                "type": "root_file",
                "path": "automations.yaml",
                "status": status,
                "referenced": not unreferenced,
            }
        )
        if status == STATUS_OK and doc is not None:
            doc.rel_path = "automations.yaml"
            _records_from_document(
                doc,
                _is_automation_key,
                state,
                {
                    "source_type": "root_file",
                    "source_path": "automations.yaml",
                    "referenced": not unreferenced,
                },
            )
        elif status != STATUS_ABSENT:
            state.coverage_incomplete = True
    elif root_real is None:
        catalog["sources"].append(
            {
                "type": "root_file",
                "path": "automations.yaml",
                "status": STATUS_UNSUPPORTED,
            }
        )
        _note_unsupported(unsupported, "path_escaped_or_cycle", "automations.yaml")

    catalog["coverage"]["limits_hit"] = sorted(set(budget.limits_hit))
    if budget.limits_hit or unsupported or required_missing or state.coverage_incomplete:
        catalog["coverage"]["traversal_complete"] = False
    catalog["status"] = _status_rank(
        catalog["sources"],
        required_missing,
        catalog["coverage"],
        getattr(state, "source_statuses", []),
    )
    return catalog


def _status_rank(
    sources: list[dict[str, Any]],
    required_missing: list[str],
    coverage: dict[str, Any],
    extra_statuses: list[str] | None = None,
) -> str:
    statuses = [str(s.get("status", STATUS_OK)) for s in sources]
    if extra_statuses:
        statuses.extend(extra_statuses)
    for candidate in (STATUS_MALFORMED, STATUS_UNREADABLE, STATUS_UNSUPPORTED):
        if candidate in statuses:
            return candidate
    if required_missing or coverage.get("traversal_complete") is False:
        return STATUS_PARTIAL
    if statuses and all(s == STATUS_ABSENT for s in statuses):
        return STATUS_ABSENT
    return STATUS_OK


def _walk_homeassistant(
    config_doc: SourceDoc,
    state: _WalkState,
    chain: frozenset[str],
    covered: set[str],
) -> None:
    """Resolve the ``homeassistant`` subtree, including parent-level includes."""
    node = config_doc.node
    if node is None:
        return
    homeassistant_node = _child_mapping(node, "homeassistant")
    if homeassistant_node is None:
        homeassistant_node = _child_value(node, "homeassistant")
    if homeassistant_node is None:
        return
    if isinstance(homeassistant_node, yaml.ScalarNode) and _is_include(homeassistant_node):
        included = _resolve_include_target(
            homeassistant_node,
            config_doc,
            state,
            chain,
            "homeassistant",
        )
        if included is None:
            state.coverage_incomplete = True
            return
        homeassistant_node = included.node
        chain = frozenset({included.real_path, *chain})
        ha_container = included
    else:
        ha_container = config_doc
    if homeassistant_node is None or not isinstance(homeassistant_node, yaml.MappingNode):
        _note_unsupported(state.unsupported, "unsupported_homeassistant_shape", "homeassistant")
        state.coverage_incomplete = True
        return
    packages_node = _child_value(homeassistant_node, "packages")
    if packages_node is None:
        return
    _walk_packages(packages_node, ha_container, state, chain, covered)


def _child_value(node: yaml.Node, key_text: str) -> yaml.Node | None:
    for key_node, value_node in _mapping_pairs(node):
        if _scalar_text(key_node) == key_text:
            return value_node
    return None


def _walk_packages(
    packages_node: yaml.Node,
    containing: SourceDoc,
    state: _WalkState,
    chain: frozenset[str],
    covered: set[str],
) -> None:
    """Resolve the ``packages`` value per its documented forms.

    ``containing`` is the document whose node holds ``packages``; include
    targets inside it resolve against that file's directory.
    """
    if isinstance(packages_node, yaml.MappingNode):
        for key_node, value_node in packages_node.value:
            package_name = _scalar_text(key_node) or "unnamed_package"
            _walk_package_value(
                value_node, package_name, containing, state, chain, covered, depth=1
            )
        return
    if isinstance(packages_node, yaml.ScalarNode) and _is_include(packages_node):
        included = _resolve_include_target(packages_node, containing, state, chain, "packages")
        if included is None:
            expected_rel = os.path.normpath(
                os.path.join(
                    os.path.dirname(containing.rel_path),
                    str(_scalar_text(packages_node)),
                )
            )
            if expected_rel in state.required_missing:
                # A required include that is simply absent may be created
                # later: partial coverage, not an unsupported layout.
                state.coverage_incomplete = True
                return
            state.source_entries.append(
                {
                    "type": "packages_include",
                    "path": str(_scalar_text(packages_node)),
                    "status": STATUS_UNSUPPORTED,
                }
            )
            state.source_statuses.append(STATUS_UNSUPPORTED)
            state.coverage_incomplete = True
            return
        _walk_packages(
            included.node, included, state, frozenset({included.real_path, *chain}), covered
        )
        return
    if (
        isinstance(packages_node, yaml.ScalarNode)
        and _scalar_text(packages_node)
        and str(getattr(packages_node, "tag", "")).lstrip("!") in (_DIR_NAMED, _DIR_MERGE_NAMED)
    ):
        # G4-F10: normalize the include-family identity ONCE — the raw tag
        # carries the leading "!", the family constants do not.
        tag = str(getattr(packages_node, "tag", "")).lstrip("!")
        base_dir = os.path.dirname(containing.real_path)
        real_dir = _contained_real_path(
            state.config_root_real, os.path.join(base_dir, str(_scalar_text(packages_node)))
        )
        if real_dir is None:
            state.source_entries.append(
                {
                    "type": "packages_dir_include",
                    "path": str(_scalar_text(packages_node)),
                    "status": STATUS_UNSUPPORTED,
                }
            )
            state.source_statuses.append(STATUS_UNSUPPORTED)
            _note_unsupported(state.unsupported, "path_escaped_or_cycle", "packages dir")
            state.coverage_incomplete = True
            return
        collected = _walk_yaml_dir(real_dir, state, chain, "packages")
        if tag == _DIR_NAMED:
            seen: dict[str, SourceDoc] = {}
            for rel, doc in collected:
                stem = os.path.splitext(os.path.basename(rel))[0]
                if stem in seen:
                    _note_unsupported(
                        state.unsupported, "duplicate_named_stem", f"packages: {stem}"
                    )
                    state.coverage_incomplete = True
                    continue
                seen[stem] = doc
                _walk_package_value(
                    doc.node, stem, doc, state, frozenset({doc.real_path, *chain}), covered, 1
                )
            return
        # HA shallow-updates with os.walk order (unspecified across dirs);
        # a global order is not HA semantics, so cross-directory collisions
        # for the same top-level key are unsupported instead of guessed.
        key_dirs: dict[str, set[str]] = {}
        winners: dict[str, tuple[SourceDoc, yaml.Node | None]] = {}
        for rel, doc in collected:
            if doc.node is None or not isinstance(doc.node, yaml.MappingNode):
                # G5-F09: an incompatible payload is typed evidence, never
                # indistinguishable from an examined-but-empty source.
                _note_unsupported(
                    state.unsupported,
                    "package_not_a_mapping",
                    f"packages: {os.path.basename(doc.rel_path)}",
                )
                state.coverage_incomplete = True
                continue
            for key_node, value_node in doc.node.value:
                key_text = _scalar_text(key_node)
                if key_text is None:
                    continue
                key_dirs.setdefault(key_text, set()).add(os.path.dirname(doc.real_path))
                winners[key_text] = (doc, value_node)
        for key_text, dirs in key_dirs.items():
            if len(dirs) > 1:
                _note_unsupported(
                    state.unsupported,
                    "cross_directory_key_collision",
                    f"packages: {key_text}",
                )
                state.coverage_incomplete = True
        for key_text in sorted(winners):
            winner_doc, winner_node = winners[key_text]
            # §3C: include_dir_merge_named packages provide PACKAGE-NAME
            # KEYS whose values are the domain configuration (e.g.
            # `security: {automation: [...]}`). The top-level `automation`
            # key inside a FILE belongs to the include_dir_named family,
            # not here. A non-mapping value under a package key is typed
            # as an invalid package payload — never silently promoted to a
            # valid configured owner.
            _walk_package_value(
                winner_node,
                key_text,
                winner_doc,
                state,
                frozenset({winner_doc.real_path, *chain}),
                covered,
                1,
            )
        return
    _note_unsupported(
        state.unsupported,
        "unsupported_packages_include_form",
        str(getattr(packages_node, "tag", type(packages_node).__name__)),
    )
    state.source_entries.append(
        {
            "type": "packages_include",
            "path": "configuration.yaml",
            "status": STATUS_UNSUPPORTED,
        }
    )
    state.source_statuses.append(STATUS_UNSUPPORTED)
    state.coverage_incomplete = True


def _walk_package_value(
    value_node: yaml.Node | None,
    package_name: str,
    containing: SourceDoc,
    state: _WalkState,
    chain: frozenset[str],
    covered: set[str],
    depth: int,
) -> None:
    """Resolve one package payload (mapping or a chain of includes)."""
    if depth > MAX_INCLUDE_EDGES:
        state.coverage_incomplete = True
        return
    if value_node is None:
        return
    if isinstance(value_node, yaml.ScalarNode) and _is_include(value_node):
        included = _resolve_include_target(
            value_node, containing, state, frozenset({containing.real_path, *chain}), "package"
        )
        if included is None:
            state.coverage_incomplete = True
            return
        # G4-F10: the included document may itself be another include —
        # recurse through the chain (bounded by depth) instead of requiring
        # a mapping at this position.
        _walk_package_value(
            included.node,
            package_name,
            included,
            state,
            frozenset({included.real_path, *chain}),
            covered,
            depth + 1,
        )
        return
    if isinstance(value_node, yaml.MappingNode):
        _walk_package_payload(
            _doc_from_node(containing, value_node, package_name),
            package_name,
            state,
            chain,
            covered,
            depth,
        )
        return
    _note_unsupported(state.unsupported, "package_not_a_mapping", package_name)
    state.coverage_incomplete = True


def _doc_from_node(containing: SourceDoc, node: yaml.MappingNode, package_name: str) -> SourceDoc:
    """Wrap an inline mapping node as a virtual document of its container."""
    spans = getattr(containing, "spans", {})
    return SourceDoc(
        node=node,
        real_path=containing.real_path,
        rel_path=containing.rel_path,
        lines=containing.lines,
        spans=spans,
        text=containing.text,
    )


def _walk_package_payload(
    doc: SourceDoc,
    package_name: str,
    state: _WalkState,
    chain: frozenset[str],
    covered: set[str],
    depth: int,
) -> None:
    if doc.node is None or not isinstance(doc.node, yaml.MappingNode):
        _note_unsupported(state.unsupported, "package_not_a_mapping", package_name)
        state.coverage_incomplete = True
        return
    for key_node, value_node in doc.node.value:
        key_text = _scalar_text(key_node)
        if key_text is not None and _is_automation_key(key_text):
            _walk_automation_section(
                value_node,
                doc,
                state,
                chain,
                {
                    "source_type": "package",
                    "source_path": doc.rel_path,
                    "package": package_name,
                },
                depth + 1,
            )
    real = doc.real_path
    if real:
        covered.add(real)


def registry_automation_entities(config_path: str | None) -> list[dict[str, Any]]:
    """Compatibility: load automation-domain entities from the registry."""
    if not config_path:
        return []
    payload = load_registry("core.entity_registry", config_path)
    entities = payload.get("data", {}).get("entities", []) if payload else []
    return [
        entry
        for entry in entities
        if isinstance(entry, dict) and str(entry.get("entity_id", "")).startswith("automation.")
    ]


def registry_snapshot(config_path: str | None) -> tuple[list[dict[str, Any]], str, int]:
    """Load automation registry entities with typed availability and validity.

    Returns ``(rows, status, malformed_rows)``. A structurally malformed
    registry or malformed rows are typed evidence gaps (G3-F12), never a
    silently empty available source.
    """
    if not config_path:
        return [], "absent", 0
    payload, readable = load_registry_with_status("core.entity_registry", config_path)
    if not readable:
        return [], "unreadable", 0
    if not getattr(payload, "present", True):
        return [], "absent", 0
    data = payload.get("data")
    if not isinstance(data, dict):
        return [], "unreadable", 0
    entities = data.get("entities")
    if not isinstance(entities, list):
        return [], "unreadable", 0
    rows: list[dict[str, Any]] = []
    malformed = 0
    for entry in entities:
        if not isinstance(entry, dict):
            malformed += 1
            continue
        entity_id = entry.get("entity_id")
        if not isinstance(entity_id, str):
            malformed += 1
            continue
        if not entity_id.startswith("automation."):
            # G4-F06: other domains are irrelevant to automation evidence —
            # neither candidates nor malformed gaps.
            continue
        # G5-F06: full identifier validation at ingestion — the prefix check
        # alone let structurally invalid rows stay outside the malformed
        # count while the registry was treated as conclusive.
        try:
            validate_entity_id(entity_id)
        except ValueError:
            malformed += 1
            continue
        unique_id = entry.get("unique_id")
        if not isinstance(unique_id, str) or not unique_id.strip():
            # G4-F06/G5-F06: an automation row without a usable unique_id is
            # malformed evidence, never silently accepted.
            malformed += 1
            continue
        rows.append(entry)
    return rows, "ok", malformed


# Backward-compatible alias used by earlier integrations.
registry_snapshot_typed = registry_snapshot


def resolve_automation_owner(
    identifier: str,
    catalog: dict[str, Any],
    registry_rows: list[dict[str, Any]],
    registry_read: str = "ok",
    registry_malformed_rows: int = 0,
    runtime_states: list[dict[str, Any]] | None = None,
    runtime_coverage: str = "not_queried",
) -> Any:
    """Resolve one selector through the central contract.

    ``runtime_coverage`` uses the consumer vocabulary: ``complete``,
    ``unavailable`` or ``not_queried`` (mapped to PARTIAL — a non-enumerated
    runtime plane can never support a verified absence).

    Thin adapter: builds typed observations from the catalog evidence and
    delegates to :func:`tools.automation_resolution.resolve`, whose outcome
    is the only authority for identity, coverage and claim qualification.
    """
    from tools.automation_resolution import (
        Coverage as _Coverage,
    )
    from tools.automation_resolution import (
        Gap as _Gap,
    )
    from tools.automation_resolution import (
        GapKind as _GapKind,
    )
    from tools.automation_resolution import (  # local import: no cycle
        Observations as _Observations,
    )
    from tools.automation_resolution import (
        Plane as _Plane,
    )
    from tools.automation_resolution import (
        Read as _Read,
    )
    from tools.automation_resolution import (
        RegistryRow as _RegistryRow,
    )
    from tools.automation_resolution import (
        RuntimeState as _RuntimeState,
    )
    from tools.automation_resolution import (
        Source as _Source,
    )
    from tools.automation_resolution import (
        YamlRecord as _YamlRecord,
    )
    from tools.automation_resolution import (
        resolve as _contract_resolve,
    )

    sources = tuple(
        _Source(
            type=str(s.get("type", "")),
            path=str(s.get("path", "")),
            package=s.get("package"),
            status=_Read(str(s.get("status", "ok"))),
            referenced=bool(s.get("referenced", True)),
        )
        for s in catalog.get("sources", [])
    )
    records = tuple(
        _YamlRecord(
            source_path=str(entry.get("source_path") or ""),
            package=entry.get("package"),
            source_type=str(entry.get("source_type") or ""),
            record_index=int(entry.get("record_index", index)),
            yaml_id=_str_or_none(entry.get("item", {}).get("id")),
            alias=_str_or_none(entry.get("item", {}).get("alias")),
            item=entry.get("item", {}),
            span=entry.get("span"),
            referenced=bool(entry.get("referenced", True)),
        )
        for index, entry in enumerate(catalog.get("items", []))
    )
    rows = tuple(
        _RegistryRow(
            entity_id=str(row.get("entity_id", "")),
            unique_id=str(row.get("unique_id", "")),
            name=row.get("name") if isinstance(row.get("name"), str) else None,
            original_name=(
                row.get("original_name") if isinstance(row.get("original_name"), str) else None
            ),
            row_index=index,
        )
        for index, row in enumerate(registry_rows)
        if isinstance(row, dict)
    )
    states = tuple(
        _RuntimeState(
            entity_id=str(s.get("entity_id", "")),
            state=str(s.get("state", "")),
            friendly_name=(
                s.get("attributes", {}).get("friendly_name")
                if isinstance(s.get("attributes"), dict)
                and isinstance(s["attributes"].get("friendly_name"), str)
                else None
            ),
            last_triggered=(
                s.get("attributes", {}).get("last_triggered")
                if isinstance(s.get("attributes"), dict)
                and isinstance(s["attributes"].get("last_triggered"), str)
                else None
            ),
        )
        for s in (runtime_states or [])
        if isinstance(s, dict) and isinstance(s.get("entity_id"), str)
    )
    gaps: list[_Gap] = []
    coverage = catalog.get("coverage", {})
    for missing in coverage.get("required_missing", []):
        gaps.append(_Gap(_Plane.SOURCE, _GapKind.REQUIRED_MISSING, str(missing), ""))
    for limit in coverage.get("limits_hit", []):
        gaps.append(_Gap(_Plane.SOURCE, _GapKind.LIMIT, str(limit), ""))
    for entry in catalog.get("unsupported", [])[:32]:
        gaps.append(
            _Gap(
                _Plane.SOURCE,
                _GapKind.UNSUPPORTED,
                entry.get("reason"),
                str(entry.get("detail", "")),
            )
        )
    if registry_read == "unreadable":
        gaps.append(
            _Gap(_Plane.REGISTRY, _GapKind.READ_FAILURE, "core.entity_registry", "unreadable")
        )
    # G7-F09: align with the tool adapter — malformed registry rows are
    # typed evidence gaps here too, so equivalent input cannot produce
    # divergent observations from the two adapters.
    if registry_malformed_rows:
        gaps.append(
            _Gap(
                _Plane.REGISTRY,
                _GapKind.MALFORMED_ROW,
                "core.entity_registry",
                f"{registry_malformed_rows} malformed rows",
            )
        )
    if runtime_coverage == "unavailable":
        gaps.append(_Gap(_Plane.RUNTIME, _GapKind.READ_FAILURE, "/api/states", "fetch failed"))
    traversal_complete = bool(coverage.get("traversal_complete", False))
    status = str(catalog.get("status", STATUS_OK))
    if status in (STATUS_MALFORMED, STATUS_UNREADABLE):
        source_coverage = _Coverage.UNAVAILABLE
    elif traversal_complete and status not in SOURCE_ERROR_STATUSES:
        source_coverage = _Coverage.COMPLETE
    else:
        source_coverage = _Coverage.PARTIAL
    if status == STATUS_MALFORMED:
        gaps.append(_Gap(_Plane.SOURCE, _GapKind.READ_FAILURE, "sources", "malformed"))
    observations = _Observations(
        sources=sources,
        records=records,
        registry_rows=rows,
        registry_read=_Read(registry_read),
        registry_malformed_rows=registry_malformed_rows,
        runtime_states=states,
        runtime_coverage=(
            _Coverage.COMPLETE
            if runtime_coverage == "complete"
            else _Coverage.UNAVAILABLE
            if runtime_coverage == "unavailable"
            else _Coverage.PARTIAL
        ),
        source_coverage=source_coverage,
        gaps=tuple(gaps),
    )
    return _contract_resolve(identifier, observations)


def _str_or_none(value: Any) -> str | None:
    if isinstance(value, (str, int, float)) and not isinstance(value, bool):
        text = str(value)
        return text or None
    return None
