"""
Edge-branch tests for tools/automation_sources.py (issue #106, gen-4 layout).

Lower-level than the invariant suite: budgets, restricted paths, include
family semantics through `load_automation_catalog` and the bounded reader.
"""

import os
import pathlib
import tempfile

import pytest

from tools.automation_sources import (
    MAX_SOURCE_FILES,
    STATUS_MALFORMED,
    STATUS_OK,
    STATUS_UNSUPPORTED,
    DiscoveryBudget,
    _is_sensitive_source_path,
    _note_unsupported,
    _open_bounded,
    _read_yaml_source,
    load_automation_catalog,
    registry_automation_entities,
    resolve_automation_owner,
)


def test_registry_automation_entities_none_config():
    assert registry_automation_entities(None) == []


def test_discovery_budget_branches():
    budget = DiscoveryBudget()
    for _ in range(MAX_SOURCE_FILES):
        assert budget.charge_attempt() is True
    # The Nth of N admitted file stays collected; only a FURTHER read fails.
    assert budget.exhausted() is False
    assert budget.charge_attempt() is False
    budget2 = DiscoveryBudget()
    assert budget2.charge_bytes(2 * 1024 * 1024) is False
    assert any("max_file_bytes" in hit for hit in budget2.limits_hit)
    budget3 = DiscoveryBudget()
    budget3.bytes_used = 2 * 1024 * 1024
    assert budget3.charge_bytes(1) is False
    assert any("max_total_bytes" in hit for hit in budget3.limits_hit)


def test_sensitive_paths_relative_to_root(tmp_path):
    root = str(tmp_path / "config")
    assert _is_sensitive_source_path(root, root + "/.storage/core.entity_registry") is True
    assert _is_sensitive_source_path(root, root + "/home-assistant_v2.db") is True
    assert _is_sensitive_source_path(root, root + "/secrets.yaml") is True
    assert _is_sensitive_source_path(root, root + "/home-assistant.log.1") is True
    # A hidden ROOT itself is legitimate (standard ~/.homeassistant layout).
    hidden_root = str(tmp_path / ".homeassistant")
    assert _is_sensitive_source_path(hidden_root, hidden_root + "/automations.yaml") is False
    assert _is_sensitive_source_path(root, root + "/automations.yaml") is False


def test_open_bounded_non_regular_file(tmp_path):
    if os.name != "posix":
        pytest.skip("requires posix fifos")
    target = tmp_path / "pipe.yaml"
    os.mkfifo(target)
    text, status, detail = _open_bounded(str(target), str(tmp_path), DiscoveryBudget())
    assert text is None
    assert status == STATUS_UNSUPPORTED
    assert detail == "non-regular file"


def test_open_bounded_broken_symlink_is_absent(tmp_path):
    if os.name != "posix":
        pytest.skip("requires posix symlinks")
    (tmp_path / "broken.yaml").symlink_to(tmp_path / "missing_target.yaml")
    text, status, _detail = _open_bounded(
        str(tmp_path / "broken.yaml"), str(tmp_path), DiscoveryBudget()
    )
    # lstat succeeds on the symlink; non-regular -> unsupported (typed, not absent).
    assert text is None
    assert status == STATUS_UNSUPPORTED


def test_open_bounded_oversize_file_is_unsupported(tmp_path):
    big = tmp_path / "big.yaml"
    big.write_bytes(b"- id: '1'\n" + b"# pad\n" * (1024 * 1024 // 6))
    text, status, detail = _open_bounded(str(big), str(tmp_path), DiscoveryBudget())
    assert text is None
    assert status == STATUS_UNSUPPORTED


def test_read_yaml_source_unicode_error_is_malformed(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"- id: '1'\n  alias: '\xff\xfe'\n")
    data, status, _detail = _read_yaml_source(str(bad), str(tmp_path), DiscoveryBudget())
    assert data is None
    assert status == STATUS_MALFORMED


def test_read_yaml_source_scalar_document_is_malformed(tmp_path):
    scalar = tmp_path / "scalar.yaml"
    scalar.write_text("42\n", encoding="utf-8")
    data, status, _detail = _read_yaml_source(str(scalar), str(tmp_path), DiscoveryBudget())
    assert data is None
    assert status == STATUS_MALFORMED


def test_yaml_alias_bomb_hits_alias_budget():
    """A VALID YAML alias bomb must hit the alias budget (compose_node hook)."""
    lines = ["a0: &x0 v"] + [f"a{i}: &x{i} [*x{i - 1}, *x{i - 1}]" for i in range(1, 400)]
    inner = ",".join(f"[*x{i}]" for i in range(0, 400))
    lines.append("z: [" + inner + "," + inner + "," + inner + "]")
    tmp = pathlib.Path(tempfile.mkdtemp())
    bomb = tmp / "bomb.yaml"
    bomb.write_text("\n".join(lines), encoding="utf-8")
    _data, status, detail = _read_yaml_source(str(bomb), str(tmp), DiscoveryBudget())
    assert status == STATUS_MALFORMED
    assert "aliases" in str(detail)


def test_yaml_depth_bomb_hits_depth_budget():
    tmp = pathlib.Path(tempfile.mkdtemp())
    deep = tmp / "deep.yaml"
    deep.write_text("[" * 300 + "]" * 300, encoding="utf-8")
    _data, status, detail = _read_yaml_source(str(deep), str(tmp), DiscoveryBudget())
    assert status == STATUS_MALFORMED
    assert "nesting" in str(detail)


def test_yaml_merge_key_is_rejected():
    tmp = pathlib.Path(tempfile.mkdtemp())
    merge = tmp / "merge.yaml"
    merge.write_text("base: &b\n  trigger: []\nwork:\n  <<: *b\n  alias: 'M'\n", encoding="utf-8")
    _data, status, detail = _read_yaml_source(str(merge), str(tmp), DiscoveryBudget())
    assert status == STATUS_MALFORMED
    assert "merge" in str(detail)


def test_yaml_duplicate_key_is_rejected():
    tmp = pathlib.Path(tempfile.mkdtemp())
    dup = tmp / "dup.yaml"
    dup.write_text("automation:\n  - id: '1'\nautomation:\n  - id: '2'\n", encoding="utf-8")
    _data, status, detail = _read_yaml_source(str(dup), str(tmp), DiscoveryBudget())
    assert status == STATUS_MALFORMED
    assert "duplicate" in str(detail)


def test_note_unsupported_cap():
    entries: list[dict[str, str]] = []
    for _ in range(64):
        _note_unsupported(entries, "reason", "detail")
    assert len(entries) <= 32


def test_load_dir_unreadable_directory(tmp_path):
    not_a_dir = tmp_path / "file.yaml"
    not_a_dir.write_text("", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "automation: !include_dir_list not_a_dir\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["coverage"]["traversal_complete"] is False


def test_dir_merge_named_shallow_update_last_wins(tmp_path):
    """include_dir_merge_named merges TOP-LEVEL dicts; last file wins per key."""
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include_dir_merge_named pkgs\n", encoding="utf-8"
    )
    pkg_dir = tmp_path / "pkgs"
    pkg_dir.mkdir()
    (pkg_dir / "a.yaml").write_text(
        "heating:\n  automation:\n    - id: 'h_old'\n      alias: 'Old'\n", encoding="utf-8"
    )
    (pkg_dir / "b.yaml").write_text(
        "heating:\n  automation:\n    - id: 'h_new'\n      alias: 'New'\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == STATUS_OK
    # Shallow update: b.yaml's `heating` value REPLACES a.yaml's entirely, so
    # only h_new exists and its provenance is pkgs/b.yaml (G3-F03).
    ids = [
        entry["item"].get("id") for entry in catalog["items"] if entry.get("package") == "heating"
    ]
    assert ids == ["h_new"], catalog["items"]
    assert all(
        entry["source_path"] == "pkgs/b.yaml"
        for entry in catalog["items"]
        if entry.get("package") == "heating"
    )


def test_dir_named_duplicate_stem_across_dirs_is_typed(tmp_path):
    """HA requires globally unique filenames for named includes."""
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include_dir_named pkgs\n", encoding="utf-8"
    )
    (tmp_path / "pkgs" / "sub").mkdir(parents=True)
    (tmp_path / "pkgs" / "sub" / "pump.yaml").write_text(
        "automation:\n  - id: 'p1'\n    alias: 'P1'\n", encoding="utf-8"
    )
    (tmp_path / "pkgs" / "pump.yaml").write_text(
        "automation:\n  - id: 'p2'\n    alias: 'P2'\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["coverage"]["traversal_complete"] is False
    assert any(entry.get("reason") == "duplicate_named_stem" for entry in catalog["unsupported"])


def test_catalog_packages_include_missing_is_required_missing(tmp_path):
    (tmp_path / "automations.yaml").write_text("", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include missing_pkgs.yaml\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == "partial"
    assert catalog["coverage"]["required_missing"] == ["missing_pkgs.yaml"]
    assert catalog["coverage"]["traversal_complete"] is False


def test_catalog_packages_include_malformed(tmp_path):
    (tmp_path / "automations.yaml").write_text("", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include broken_pkgs.yaml\n", encoding="utf-8"
    )
    (tmp_path / "broken_pkgs.yaml").write_text(": : :\n", encoding="utf-8")
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == STATUS_MALFORMED
    assert catalog["coverage"]["traversal_complete"] is False


def test_catalog_packages_include_escape(tmp_path):
    (tmp_path / "automations.yaml").write_text("", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include ../escape_pkgs.yaml\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == STATUS_UNSUPPORTED
    assert catalog["coverage"]["traversal_complete"] is False


def test_catalog_packages_dir_include_escape(tmp_path):
    (tmp_path / "automations.yaml").write_text("", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include_dir_named ../esc_pkgs\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == STATUS_UNSUPPORTED
    assert catalog["coverage"]["traversal_complete"] is False


def test_resolve_entity_id_double_prefix_rejected(tmp_path):
    catalog = load_automation_catalog(str(tmp_path))
    result = resolve_automation_owner("automation.automation.x", catalog, [])
    assert result.identity_status.value == "invalid_identifier"


def test_labeled_automation_sections_are_discovered(tmp_path):
    """Labeled keys (automation ui:/manual:) resolve with provenance (G3-F03)."""
    (tmp_path / "configuration.yaml").write_text(
        "automation ui:\n  - id: 'u1'\n    alias: 'UI One'\n"
        "automation manual:\n  - id: 'm1'\n    alias: 'Manual One'\n",
        encoding="utf-8",
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert len(catalog["items"]) == 2
    assert all(entry["source_type"] == "automation_key" for entry in catalog["items"])


def test_parent_homeassistant_include_resolves_packages(tmp_path):
    """``homeassistant: !include ha.yaml`` keeps packages reachable (G3-F02)."""
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant: !include ha.yaml\n", encoding="utf-8"
    )
    (tmp_path / "ha.yaml").write_text(
        "packages:\n  pump:\n    automation:\n      - id: 'p1'\n        alias: 'P1'\n",
        encoding="utf-8",
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert len(catalog["items"]) == 1
    assert catalog["items"][0]["item"]["id"] == "p1"


def test_per_key_package_include(tmp_path):
    """``packages: heating: !include heating.yaml`` is documented HA (G3-F02)."""
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages:\n    heating: !include heating.yaml\n",
        encoding="utf-8",
    )
    (tmp_path / "heating.yaml").write_text(
        "automation:\n  - id: 'h1'\n    alias: 'HP'\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert len(catalog["items"]) == 1
    assert catalog["items"][0]["package"] == "heating"
    assert catalog["items"][0]["source_path"] == "heating.yaml"


def test_single_mapping_section_is_one_record(tmp_path):
    """A section mapping is ONE automation (Core automation/config.py)."""
    (tmp_path / "configuration.yaml").write_text(
        "automation:\n"
        "  id: 'hall'\n"
        "  alias: 'Hall'\n"
        "  trigger:\n"
        "    platform: state\n"
        "    entity_id: binary_sensor.hall\n"
        "  action:\n"
        "    service: light.turn_on\n",
        encoding="utf-8",
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert len(catalog["items"]) == 1
    assert catalog["items"][0]["item"]["id"] == "hall"


def test_include_inside_list_entry_is_followed(tmp_path):
    """``- !include x.yaml`` inside a list resolves to that record (G3-F02)."""
    (tmp_path / "configuration.yaml").write_text(
        "automation: !include index.yaml\n", encoding="utf-8"
    )
    (tmp_path / "index.yaml").write_text("- !include hallway.yaml\n", encoding="utf-8")
    (tmp_path / "hallway.yaml").write_text("id: 'hallway'\nalias: 'Hallway'\n", encoding="utf-8")
    catalog = load_automation_catalog(str(tmp_path))
    assert len(catalog["items"]) == 1
    assert catalog["items"][0]["source_path"] == "hallway.yaml"


def test_include_paths_resolve_against_containing_file(tmp_path):
    """Nested includes resolve against their own directory (MM7I8KGt)."""
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include packages/index.yaml\n", encoding="utf-8"
    )
    (tmp_path / "packages").mkdir(parents=True, exist_ok=True)
    (tmp_path / "packages" / "index.yaml").write_text(
        "pump:\n  automation: !include pump.yaml\n", encoding="utf-8"
    )
    (tmp_path / "packages" / "pump.yaml").write_text(
        "- id: 'pu1'\n  alias: 'RP'\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert len(catalog["items"]) == 1
    assert catalog["items"][0]["source_path"] == os.path.join("packages", "pump.yaml")


class TestDirectoryEnumerationCharging:
    """The entry budget bounds enumeration itself, not only processing (G4-F05)."""

    def test_enumeration_stops_at_entry_budget(self, tmp_path, monkeypatch):
        import tools.automation_sources as src

        (tmp_path / "configuration.yaml").write_text(
            "automation: !include_dir_list pkgs/\n",
            encoding="utf-8",
        )
        pkg_dir = tmp_path / "pkgs"
        pkg_dir.mkdir()
        for i in range(8):
            (pkg_dir / f"auto_{i}.yaml").write_text(
                "- id: 'x'\n  alias: 'X'\n",
                encoding="utf-8",
            )
        monkeypatch.setattr(src, "MAX_DIR_ENTRIES", 5)
        catalog = src.load_automation_catalog(str(tmp_path))
        assert catalog["coverage"]["traversal_complete"] is False
        assert any("max_dir_entries" in hit for hit in catalog["coverage"]["limits_hit"])


class TestGen6SourceQualification:
    """G5-F05/F06/F09: typed gaps for restricted dirs, bad registry rows, bad payloads."""

    def test_restricted_directory_marks_coverage_incomplete(self, tmp_path):
        import tools.automation_sources as src

        (tmp_path / "configuration.yaml").write_text(
            "automation: !include_dir_list pkgs/\n", encoding="utf-8"
        )
        pkg_dir = tmp_path / "pkgs"
        pkg_dir.mkdir()
        (pkg_dir / "ok.yaml").write_text("- id: 'ok'\n  alias: 'Ok'\n", encoding="utf-8")
        # A directory matching the application security policy (a .db
        # component, not an HA-native dotfile skip) must not fabricate
        # complete coverage.
        restricted = pkg_dir / "cache.db"
        restricted.mkdir()
        (restricted / "hidden.yaml").write_text(
            "- id: 'hidden'\n  alias: 'Hidden'\n", encoding="utf-8"
        )
        catalog = src.load_automation_catalog(str(tmp_path))
        assert catalog["coverage"]["traversal_complete"] is False
        assert any("restricted_directory" in str(u) for u in catalog["unsupported"])

    def test_registry_invalid_identifiers_count_as_malformed(self, tmp_path):
        import json

        import tools.automation_sources as src

        registry = tmp_path / ".storage" / "core.entity_registry"
        registry.parent.mkdir(parents=True, exist_ok=True)
        registry.write_text(
            json.dumps(
                {
                    "data": {
                        "entities": [
                            {"entity_id": "light.office", "unique_id": "x"},
                            {"entity_id": "automation.bad__id", "unique_id": "u1"},
                            {"entity_id": "automation.good", "unique_id": "   "},
                            {"entity_id": "automation.valid", "unique_id": "v1"},
                        ]
                    }
                }
            ),
            encoding="utf-8",
        )
        rows, status, malformed = src.registry_snapshot(str(tmp_path))
        assert status == "ok"
        assert malformed == 2
        assert [r["entity_id"] for r in rows] == ["automation.valid"]

    def test_package_merge_named_non_mapping_is_typed(self, tmp_path):
        import tools.automation_sources as src

        (tmp_path / "configuration.yaml").write_text(
            "homeassistant:\n  packages: !include_dir_merge_named packages/\n",
            encoding="utf-8",
        )
        pkg_dir = tmp_path / "packages"
        pkg_dir.mkdir()
        (pkg_dir / "bad.yaml").write_text("- id: 'not_a_mapping'\n", encoding="utf-8")
        catalog = src.load_automation_catalog(str(tmp_path))
        assert catalog["coverage"]["traversal_complete"] is False
        assert any("package_not_a_mapping" in str(u) for u in catalog["unsupported"])


class TestRestrictedStartingDirectory:
    """G6-F06: an explicitly referenced restricted directory is refused."""

    def test_dot_storage_start_dir_is_typed_refusal(self, tmp_path):
        import tools.automation_sources as src

        (tmp_path / "configuration.yaml").write_text(
            "automation: !include_dir_merge_list .storage\n",
            encoding="utf-8",
        )
        storage = tmp_path / ".storage"
        storage.mkdir()
        (storage / "auto.yaml").write_text("- id: 'x'\n  alias: 'X'\n", encoding="utf-8")
        catalog = src.load_automation_catalog(str(tmp_path))
        assert catalog["items"] == []
        assert catalog["coverage"]["traversal_complete"] is False
        assert any("restricted_directory" in str(u) for u in catalog["unsupported"])


class TestRootRelativeInclude:
    """G7-F06: a root-relative directory include remains admissible."""

    def test_root_dot_include_is_not_restricted(self, tmp_path):
        import tools.automation_sources as src

        (tmp_path / "configuration.yaml").write_text(
            "automation: !include_dir_list .\n", encoding="utf-8"
        )
        # include_dir_list takes ONE automation MAPPING per file.
        (tmp_path / "one.yaml").write_text("id: 'one'\nalias: 'One'\n", encoding="utf-8")
        catalog = src.load_automation_catalog(str(tmp_path))
        # G7-F06 main thesis: a root-relative include is ADMISSIBLE — the
        # root itself is not classified restricted. configuration.yaml is
        # also captured by the "." scan and typed unsupported as a
        # non-automation document, so traversal incompleteness is expected.
        assert not any("restricted_directory" in str(u) for u in catalog["unsupported"])
        assert any(entry.get("item", {}).get("alias") == "One" for entry in catalog["items"])


class TestFileAdmissionSafety:
    """§4B: descriptor containment boundary under degraded platforms."""

    def _config(self, tmp_path):
        (tmp_path / "configuration.yaml").write_text(
            "automation: !include automations.yaml\n", encoding="utf-8"
        )
        (tmp_path / "automations.yaml").write_text("- id: 'a'\n  alias: 'A'\n", encoding="utf-8")

    def test_procfs_unavailable_fail_closed_refusal(self, tmp_path, monkeypatch):
        """§3B: no descriptor containment -> typed refusal, zero bytes read.

        Pathname observations are not proof of the acquired descriptor's
        identity; the degraded branch must fail closed even for an
        otherwise-valid contained file.
        """
        import os as _os

        import tools.automation_sources as src

        self._config(tmp_path)
        real_exists = _os.path.exists

        def fake_exists(p, *a, **k):
            if isinstance(p, str) and p.startswith("/proc/self/fd/"):
                return False
            return real_exists(p)

        monkeypatch.setattr(src.os.path, "exists", fake_exists)
        catalog = src.load_automation_catalog(str(tmp_path))
        assert catalog["items"] == [], catalog["items"]
        assert catalog["coverage"]["traversal_complete"] is False
        assert any("descriptor containment" in str(u) for u in catalog["unsupported"]), catalog[
            "unsupported"
        ]

    def test_procfs_unavailable_intermediate_symlink_typed_refusal(self, tmp_path, monkeypatch):
        import os as _os

        import tools.automation_sources as src

        self._config(tmp_path)
        # Symlink whose REAL target hides behind a sensitive dot-component:
        # even with the link resolved, the real path carries a restricted
        # component and must be refused (fail-closed).
        real_dir = tmp_path / ".storage_vault" / "pkgs"
        real_dir.mkdir(parents=True)
        (real_dir / "one.yaml").write_text("id: 'one'\nalias: 'One'\n", encoding="utf-8")
        linked = tmp_path / "linked"
        linked.symlink_to(real_dir)
        (tmp_path / "configuration.yaml").write_text(
            "automation: !include_dir_list linked/\n", encoding="utf-8"
        )
        real_exists = _os.path.exists

        def fake_exists(p, *a, **k):
            if isinstance(p, str) and p.startswith("/proc/self/fd/"):
                return False
            return real_exists(p)

        monkeypatch.setattr(src.os.path, "exists", fake_exists)
        catalog = src.load_automation_catalog(str(tmp_path))
        # §3B: with procfs unavailable the root admission fails closed
        # BEFORE any pathname-based component walk — the typed descriptor-
        # containment gap travels (the sensitive symlink target is never
        # read either way).
        assert catalog["items"] == []
        assert catalog["coverage"]["traversal_complete"] is False
        assert any(
            "descriptor containment cannot be verified" in str(u) for u in catalog["unsupported"]
        ), catalog["unsupported"]

    def test_growth_between_admission_and_read_detected(self, tmp_path, monkeypatch):
        import stat as _stat
        import types

        import tools.automation_sources as src

        self._config(tmp_path)
        real_stat = src.os.lstat

        def small_fake_lstat(path, *a, **k):
            st = real_stat(path)
            if str(path).endswith("automations.yaml"):
                fake = types.SimpleNamespace()
                fake.st_mode = _stat.S_IFREG | 0o644
                fake.st_size = 8
                return fake
            return st

        monkeypatch.setattr(src.os, "lstat", small_fake_lstat)
        catalog = src.load_automation_catalog(str(tmp_path))
        # The truncated read must NOT be admitted as a complete source.
        assert catalog["status"] != "ok"
        assert catalog["items"] == []
        assert catalog["unsupported"], catalog["unsupported"]


class TestPackageIncludeFamilies:
    """§3C: include_dir_named vs include_dir_merge_named semantics."""

    def _named(self, tmp_path):
        (tmp_path / "configuration.yaml").write_text(
            "homeassistant:\n  packages: !include_dir_named packages/\n",
            encoding="utf-8",
        )
        pkg_dir = tmp_path / "packages"
        pkg_dir.mkdir()
        (pkg_dir / "security.yaml").write_text(
            "automation:\n  - id: 'named_lock'\n    alias: 'Named Lock'\n",
            encoding="utf-8",
        )

    def _merge_named(self, tmp_path):
        (tmp_path / "configuration.yaml").write_text(
            "homeassistant:\n  packages: !include_dir_merge_named packages/\n",
            encoding="utf-8",
        )
        pkg_dir = tmp_path / "packages"
        pkg_dir.mkdir()
        (pkg_dir / "packs.yaml").write_text(
            "security:\n  automation:\n    - id: 'merged_lock'\n      alias: 'Merged Lock'\n",
            encoding="utf-8",
        )

    def test_named_package_filename_is_package_name(self, tmp_path):
        import tools.automation_sources as src

        self._named(tmp_path)
        catalog = src.load_automation_catalog(str(tmp_path))
        assert catalog["status"] == "ok", catalog["unsupported"]
        item = [i for i in catalog["items"] if i["item"].get("alias") == "Named Lock"][0]
        assert item["package"] == "security"
        assert item["source_type"] == "package"
        assert item["source_path"] == "packages/security.yaml"

    def test_merge_named_package_key_is_package_name(self, tmp_path):
        import tools.automation_sources as src

        self._merge_named(tmp_path)
        catalog = src.load_automation_catalog(str(tmp_path))
        assert catalog["status"] == "ok", catalog["unsupported"]
        item = [i for i in catalog["items"] if i["item"].get("alias") == "Merged Lock"][0]
        assert item["package"] == "security"
        assert item["source_type"] == "package"
        assert item["source_path"] == "packages/packs.yaml"

    def test_merge_named_invalid_payload_is_typed_gap(self, tmp_path):
        """A top-level automation LIST under merge_named is NOT a package."""
        import tools.automation_sources as src

        (tmp_path / "configuration.yaml").write_text(
            "homeassistant:\n  packages: !include_dir_merge_named packages/\n",
            encoding="utf-8",
        )
        pkg_dir = tmp_path / "packages"
        pkg_dir.mkdir()
        (pkg_dir / "wrong.yaml").write_text(
            "automation:\n  - id: 'never_owner'\n    alias: 'Never Owner'\n",
            encoding="utf-8",
        )
        catalog = src.load_automation_catalog(str(tmp_path))
        assert catalog["items"] == [], catalog["items"]
        assert any("package_not_a_mapping" in str(u) for u in catalog["unsupported"]), catalog[
            "unsupported"
        ]


class TestAggregateConstructionBudget:
    """§5: the constructed-entry budget is DISCOVERY-WIDE, not per record."""

    def _fixture(self, tmp_path):
        (tmp_path / "configuration.yaml").write_text(
            "automation: !include automations.yaml\n", encoding="utf-8"
        )
        recs = []
        for i in range(6):
            pad = ", ".join(f"k{j}: 1" for j in range(30))
            recs.append(
                f"- id: 'r{i}'\n  alias: 'R{i}'\n  trigger: []\n  action: []\n  data: {{{pad}}}\n"
            )
        (tmp_path / "automations.yaml").write_text("".join(recs), encoding="utf-8")

    def test_aggregate_bound_trips_and_types_incomplete(self, tmp_path, monkeypatch):
        import tools.automation_sources as src

        self._fixture(tmp_path)
        monkeypatch.setattr(src, "MAX_CONSTRUCT_ENTRIES", 100)
        catalog = src.load_automation_catalog(str(tmp_path))
        assert catalog["coverage"]["traversal_complete"] is False
        assert any(
            "max_construct_entries" in str(hit) for hit in catalog["coverage"]["limits_hit"]
        ), catalog["coverage"]["limits_hit"]
        assert any("exceeds 100 constructed entries" in str(u) for u in catalog["unsupported"]), (
            catalog["unsupported"]
        )
