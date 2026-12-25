"""Direct edge-branch tests for tools/automation_sources.py (issue #106)."""

import os
import pathlib
import tempfile

import pytest

from tools.automation_sources import (
    MAX_DIR_ENTRIES,
    MAX_SOURCE_FILES,
    MAX_UNSUPPORTED_ENTRIES,
    STATUS_MALFORMED,
    STATUS_OK,
    STATUS_UNSUPPORTED,
    DiscoveryBudget,
    _collect_package_automations,
    _is_sensitive_source_path,
    _load_dir_family,
    _note_unsupported,
    _open_bounded,
    _read_yaml_source,
    _resolve_automation_value,
    load_automation_catalog,
    registry_automation_entities,
    resolve_automation_owner,
)


def test_registry_automation_entities_none_config():
    assert registry_automation_entities(None) == []


def test_discovery_budget_branches():
    budget = DiscoveryBudget()
    budget.files_used = MAX_SOURCE_FILES
    assert budget.can_read_file(1) is False
    assert budget.exhausted() is True
    budget2 = DiscoveryBudget()
    assert budget2.can_read_file(2 * 1024 * 1024) is False
    budget3 = DiscoveryBudget()
    budget3.bytes_used = 2 * 1024 * 1024
    assert budget3.can_read_file(1) is False
    assert "max_total_bytes" in budget3.limits_hit[0]


def test_sensitive_paths():
    assert _is_sensitive_source_path("/config/.storage/core.entity_registry") is True
    assert _is_sensitive_source_path("/config/home-assistant_v2.db") is True
    assert _is_sensitive_source_path("/config/secrets.yaml") is True
    assert _is_sensitive_source_path("/config/home-assistant.log.1") is True
    assert _is_sensitive_source_path("/config/automations.yaml") is False


def test_open_bounded_non_regular_file(tmp_path):
    target = tmp_path / "pipe.yaml"
    if os.name != "posix":
        pytest.skip("posix only")
    os.mkfifo(target)
    root = str(tmp_path)
    text, status, detail = _open_bounded(
        str(target), str(pathlib.Path(root).resolve()), DiscoveryBudget()
    )
    assert text is None
    assert status == STATUS_UNSUPPORTED
    assert detail == "non-regular file"


def test_open_bounded_broken_symlink_is_absent(tmp_path):
    if os.name != "posix":
        pytest.skip("posix only")
    root = tmp_path.resolve()
    (tmp_path / "broken.yaml").symlink_to(tmp_path / "missing_target.yaml")
    text, status, detail = _open_bounded(
        str(tmp_path / "broken.yaml"), str(root), DiscoveryBudget()
    )
    assert text is None
    assert status == STATUS_UNSUPPORTED
    assert detail == "non-regular file"


def test_open_bounded_oversize_file_is_unsupported(tmp_path):
    root = tmp_path.resolve()
    big = tmp_path / "big.yaml"
    big.write_bytes(b"- id: '1'\n" + b"# pad\n" * (1024 * 1024 // 6))
    text, status, detail = _open_bounded(str(big), str(root), DiscoveryBudget())
    assert text is None
    assert status == STATUS_UNSUPPORTED
    assert "budget" in str(detail) or "max file bytes" in str(detail)


def test_read_yaml_source_unicode_error_is_malformed(tmp_path):
    bad = tmp_path / "bad.yaml"
    bad.write_bytes(b"- id: '1'\n  alias: '\xff\xfe'\n")
    data, status, _detail = _read_yaml_source(str(bad), str(tmp_path.resolve()), DiscoveryBudget())
    assert data is None
    assert status == STATUS_MALFORMED


def test_read_yaml_source_scalar_document_is_malformed(tmp_path):
    scalar = tmp_path / "scalar.yaml"
    scalar.write_text("42\n", encoding="utf-8")
    data, status, _detail = _read_yaml_source(
        str(scalar), str(tmp_path.resolve()), DiscoveryBudget()
    )
    assert data is None
    assert status == STATUS_MALFORMED


def test_yaml_alias_bomb_is_bounded():
    """A valid YAML alias bomb must hit the alias budget (PyYAML compose_node)."""
    lines = ["a0: &x0 v"] + [f"a{i}: &x{i} [*x{i - 1}, *x{i - 1}]" for i in range(1, 400)]
    inner = ",".join(f"[*x{i}]" for i in range(0, 400))
    lines.append("z: [" + inner + "," + inner + "," + inner + "]")
    tmp = pathlib.Path(tempfile.mkdtemp())
    bomb = tmp / "bomb.yaml"
    bomb.write_text("\n".join(lines), encoding="utf-8")
    _data, status, detail = _read_yaml_source(str(bomb), str(tmp.resolve()), DiscoveryBudget())
    assert status == STATUS_MALFORMED
    assert "aliases" in str(detail)


def test_yaml_depth_bomb_is_bounded():
    """Deeply nested documents hit the parser depth budget."""
    tmp = pathlib.Path(tempfile.mkdtemp())
    deep = tmp / "deep.yaml"
    deep.write_text("[" * 300 + "]" * 300, encoding="utf-8")
    _data, status, detail = _read_yaml_source(str(deep), str(tmp.resolve()), DiscoveryBudget())
    assert status == STATUS_MALFORMED
    assert "nesting" in str(detail)


def test_note_unsupported_cap():
    entries: list[dict[str, str]] = []
    for _ in range(MAX_UNSUPPORTED_ENTRIES + 5):
        _note_unsupported(entries, "reason", "detail")
    assert len(entries) == MAX_UNSUPPORTED_ENTRIES


def test_load_dir_family_unreadable_directory(tmp_path):
    not_a_dir = tmp_path / "file.yaml"
    not_a_dir.write_text("- []\n", encoding="utf-8")
    records, package_map, complete = _load_dir_family(
        str(not_a_dir), "list", str(tmp_path.resolve()), DiscoveryBudget(), frozenset(), []
    )
    assert records == []
    assert package_map == {}
    assert complete is False


def test_load_dir_family_merge_named_merges_same_key(tmp_path):
    root = tmp_path.resolve()
    pkg_dir = tmp_path / "pkgs"
    pkg_dir.mkdir()
    (pkg_dir / "a.yaml").write_text("pump:\n  id: '1'\n  extra_a: 1\n", encoding="utf-8")
    (pkg_dir / "b.yaml").write_text("pump:\n  id: '1'\n  extra_b: 2\n", encoding="utf-8")
    records, package_map, complete = _load_dir_family(
        str(pkg_dir), "include_dir_merge_named", str(root), DiscoveryBudget(), frozenset(), []
    )
    assert complete is True
    assert "pump" in package_map
    payload = package_map["pump"][0]
    assert payload.get("extra_a") == 1 and payload.get("extra_b") == 2
    assert package_map["pump"][1] == "pkgs/a.yaml"


def test_load_dir_family_merge_named_list_ids(tmp_path):
    root = tmp_path.resolve()
    pkg_dir = tmp_path / "pkgs2"
    pkg_dir.mkdir()
    (pkg_dir / "a.yaml").write_text("pump:\n  - id: '9'\n", encoding="utf-8")
    (pkg_dir / "b.yaml").write_text("pump:\n  - id: '8'\n", encoding="utf-8")
    records, package_map, complete = _load_dir_family(
        str(pkg_dir), "include_dir_merge_named", str(root), DiscoveryBudget(), frozenset(), []
    )
    assert complete is True
    assert sorted(r[0].get("id") for r in records) == ["8", "9"]
    # List-valued documents do not form a package payload mapping.
    assert "pump" not in package_map


def test_load_dir_family_merge_named_merges_lists(tmp_path):
    root = tmp_path.resolve()
    pkg_dir = tmp_path / "pkgs"
    pkg_dir.mkdir()
    (pkg_dir / "a.yaml").write_text("pump:\n  - id: '1'\n", encoding="utf-8")
    (pkg_dir / "b.yaml").write_text("pump:\n  - id: '2'\n", encoding="utf-8")
    records, _package_map, complete = _load_dir_family(
        str(pkg_dir), "include_dir_merge_named", str(root), DiscoveryBudget(), frozenset(), []
    )
    assert complete is True
    assert sorted(r[0].get("id") for r in records) == ["1", "2"]


def test_load_dir_named_duplicate_filename_across_subdirs(tmp_path):
    """HA requires globally unique filenames for named dir includes; collide typed."""
    root = tmp_path.resolve()
    autos = tmp_path / "autos"
    (autos / "sub").mkdir(parents=True)
    (autos / "door.yaml").write_text('id: "d1"\nalias: "Door A"\n', encoding="utf-8")
    (autos / "sub" / "door.yaml").write_text('id: "d2"\nalias: "Door B"\n', encoding="utf-8")
    unsupported: list[dict[str, str]] = []
    records, package_map, _complete = _load_dir_family(
        str(autos), "include_dir_named", str(root), DiscoveryBudget(), frozenset(), unsupported
    )
    assert len(records) == 2
    assert "door" in package_map
    assert any(e["reason"] == "duplicate_named_filename" for e in unsupported)


def test_load_dir_named_filename_is_identity(tmp_path):
    """include_dir_named: the FILENAME keys the entry (HA docs), one doc per file."""
    root = tmp_path.resolve()
    autos = tmp_path / "autos"
    autos.mkdir()
    (autos / "door_alert.yaml").write_text('id: "n1"\nalias: "Named One"\n', encoding="utf-8")
    records, package_map, _complete = _load_dir_family(
        str(autos), "include_dir_named", str(root), DiscoveryBudget(), frozenset(), []
    )
    assert [r[0].get("id") for r in records] == ["n1"]
    assert records[0][1] == "autos/door_alert.yaml"
    assert "door_alert" in package_map


def test_load_dir_family_entry_kinds(tmp_path):
    root = tmp_path.resolve()
    autos = tmp_path / "autos"
    autos.mkdir()
    (autos / "list.yaml").write_text('- id: "1"\n  alias: "One"\n', encoding="utf-8")
    (autos / "mapping.yaml").write_text('labeled:\n  id: "2"\n  alias: "Two"\n', encoding="utf-8")
    (autos / "ignored.txt").write_text("nope", encoding="utf-8")
    (autos / "broken.yaml").write_text(": : :\n", encoding="utf-8")
    unsupported: list[dict[str, str]] = []
    records, _package_map, complete = _load_dir_family(
        str(autos), "list", str(root), DiscoveryBudget(), frozenset(), unsupported
    )
    assert complete is False
    assert [r[0].get("id") for r in records] == ["1"]
    assert any(e["reason"] == "dir_entry_malformed" for e in unsupported)


def test_load_dir_named_list_documents_are_one_entry(tmp_path):
    """include_dir_named treats each document as the entry keyed by filename."""
    root = tmp_path.resolve()
    autos = tmp_path / "autos"
    autos.mkdir()
    (autos / "group.yaml").write_text(
        'labeled:\n  - id: "n1"\n    alias: "Named List"\n',
        encoding="utf-8",
    )
    records, package_map, _complete = _load_dir_family(
        str(autos), "include_dir_named", str(root), DiscoveryBudget(), frozenset(), []
    )
    assert "group" in package_map
    assert package_map["group"][1] == "autos/group.yaml"


def test_load_dir_family_max_dir_entries(tmp_path, monkeypatch):
    root = tmp_path.resolve()
    autos = tmp_path / "autos"
    autos.mkdir()
    for i in range(MAX_DIR_ENTRIES + 10):
        (autos / f"f{i}.yaml").write_text(f'- id: "{i}"\n', encoding="utf-8")
    unsupported: list[dict[str, str]] = []
    _records, _package_map, complete = _load_dir_family(
        str(autos), "list", str(root), DiscoveryBudget(), frozenset(), unsupported
    )
    assert complete is False


def test_load_dir_family_budget_break(tmp_path):
    root = tmp_path.resolve()
    autos = tmp_path / "autos"
    autos.mkdir()
    for i in range(4):
        (autos / f"f{i}.yaml").write_text(f'- id: "{i}"\n', encoding="utf-8")
    budget = DiscoveryBudget()
    budget.files_used = MAX_SOURCE_FILES - 1
    unsupported: list[dict[str, str]] = []
    records, _package_map, complete = _load_dir_family(
        str(autos), "list", str(root), budget, frozenset(), unsupported
    )
    assert complete is False
    assert len(records) <= 2


def test_load_dir_family_cycle_entry_skipped(tmp_path):
    root = tmp_path.resolve()
    autos = tmp_path / "autos"
    autos.mkdir()
    target = autos / "self.yaml"
    target.write_text('- id: "1"\n  alias: "Self"\n', encoding="utf-8")
    unsupported: list[dict[str, str]] = []
    records, _package_map, _complete = _load_dir_family(
        str(autos),
        "list",
        str(root),
        DiscoveryBudget(),
        frozenset({str(target.resolve())}),
        unsupported,
    )
    assert records == []
    assert any(e["reason"] == "path_escaped_or_cycle" for e in unsupported)


def test_resolve_automation_value_unresolvable_tag(tmp_path):
    from tools.yaml_utils import HomeAssistantTag

    unsupported: list[dict[str, str]] = []
    records, _sources, complete = _resolve_automation_value(
        HomeAssistantTag("secret", "x"),
        str(tmp_path.resolve()),
        DiscoveryBudget(),
        frozenset(),
        1,
        unsupported,
        [],
        "configuration.yaml",
    )
    assert records == []
    assert complete is True
    assert unsupported[0]["reason"] == "unresolvable_tag_in_automation_key"


def test_resolve_automation_value_unknown_tag(tmp_path):
    from tools.yaml_utils import HomeAssistantTag

    unsupported: list[dict[str, str]] = []
    records, _sources, complete = _resolve_automation_value(
        HomeAssistantTag("mystery_tag", "x"),
        str(tmp_path.resolve()),
        DiscoveryBudget(),
        frozenset(),
        1,
        unsupported,
        [],
        "configuration.yaml",
    )
    assert records == []
    assert complete is False
    assert unsupported[0]["reason"] == "unsupported_include_tag"


def test_resolve_automation_value_non_mapping(tmp_path):
    unsupported: list[dict[str, str]] = []
    records, _sources, complete = _resolve_automation_value(
        42,
        str(tmp_path.resolve()),
        DiscoveryBudget(),
        frozenset(),
        1,
        unsupported,
        [],
        "configuration.yaml",
    )
    assert records == []
    assert complete is False
    assert unsupported[0]["reason"] == "unsupported_automation_value_type"


def test_resolve_automation_value_max_depth(tmp_path):
    from tools.yaml_utils import HomeAssistantTag

    unsupported: list[dict[str, str]] = []
    records, _sources, complete = _resolve_automation_value(
        HomeAssistantTag("include", "autos.yaml"),
        str(tmp_path.resolve()),
        DiscoveryBudget(),
        frozenset(),
        99,
        unsupported,
        [],
        "configuration.yaml",
    )
    assert complete is False
    assert unsupported[0]["reason"] == "max_include_depth"


def test_resolve_automation_value_include_escape(tmp_path):
    from tools.yaml_utils import HomeAssistantTag

    unsupported: list[dict[str, str]] = []
    records, _sources, complete = _resolve_automation_value(
        HomeAssistantTag("include", "../../etc/passwd"),
        str(tmp_path.resolve()),
        DiscoveryBudget(),
        frozenset(),
        1,
        unsupported,
        [],
        "configuration.yaml",
    )
    assert records == []
    assert complete is False
    assert unsupported[0]["reason"] == "path_escaped_or_cycle"


def test_collect_package_automations_edge_cases():
    unsupported: list[dict[str, str]] = []
    records, _sources, complete = _collect_package_automations(
        "bad",
        "not-a-mapping",
        None,
        "configuration.yaml",
        "",
        DiscoveryBudget(),
        frozenset(),
        1,
        unsupported,
        [],
    )
    assert records == []
    assert complete is True
    assert unsupported[0]["reason"] == "package_not_a_mapping"
    records2, _s2, complete2 = _collect_package_automations(
        "empty",
        {"light": []},
        None,
        "configuration.yaml",
        "",
        DiscoveryBudget(),
        frozenset(),
        1,
        [],
        [],
    )
    assert records2 == []
    assert complete2 is True


def test_collect_package_automations_inline_provenance(tmp_path):
    unsupported: list[dict[str, str]] = []
    records, _sources, complete = _collect_package_automations(
        "p",
        {"automation": [{"id": "1", "alias": "A"}]},
        None,
        "configuration.yaml",
        str(tmp_path),
        DiscoveryBudget(),
        frozenset(),
        1,
        unsupported,
        [],
    )
    assert complete is True
    assert [(r[0].get("id"), r[1]) for r in records] == [("1", "configuration.yaml")]


def test_load_automation_catalog_requires_config_path():
    for bad in (None, "", "   "):
        catalog = load_automation_catalog(bad)
        assert catalog["status"] == "absent"
        assert catalog["coverage"]["traversal_complete"] is False


def test_catalog_configuration_symlink_escape(tmp_path):
    if os.name != "posix":
        pytest.skip("posix only")
    root = tmp_path / "config"
    root.mkdir()
    outside = tmp_path / "outside.yaml"
    outside.write_text("automation: []\n", encoding="utf-8")
    (root / "configuration.yaml").symlink_to(outside)
    catalog = load_automation_catalog(str(root))
    assert catalog["status"] == STATUS_UNSUPPORTED
    assert catalog["coverage"]["traversal_complete"] is False


def test_catalog_packages_include_missing_is_required_missing(tmp_path):
    (tmp_path / "automations.yaml").write_text("- []\n", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include missing_pkgs.yaml\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == "partial"
    assert catalog["coverage"]["required_missing"] == ["missing_pkgs.yaml"]
    assert catalog["coverage"]["traversal_complete"] is False


def test_catalog_packages_include_malformed(tmp_path):
    (tmp_path / "automations.yaml").write_text("- []\n", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include broken_pkgs.yaml\n", encoding="utf-8"
    )
    (tmp_path / "broken_pkgs.yaml").write_text(": : :\n", encoding="utf-8")
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == STATUS_MALFORMED
    assert catalog["coverage"]["traversal_complete"] is False


def test_catalog_packages_include_escape(tmp_path):
    (tmp_path / "automations.yaml").write_text("- []\n", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include ../escape_pkgs.yaml\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == STATUS_UNSUPPORTED
    assert catalog["coverage"]["traversal_complete"] is False


def test_catalog_packages_dir_named(tmp_path):
    from tools.automation_sources import STATUS_OK

    (tmp_path / "automations.yaml").write_text("- []\n", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include_dir_named pkgs\n", encoding="utf-8"
    )
    pkg_dir = tmp_path / "pkgs"
    pkg_dir.mkdir()
    (pkg_dir / "pump.yaml").write_text(
        'automation:\n  - id: "pp9"\n    alias: "Dir Pack Pump"\n',
        encoding="utf-8",
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == STATUS_OK
    assert len(catalog["items"]) == 1
    assert catalog["items"][0]["item"]["id"] == "pp9"
    assert catalog["items"][0]["source_path"] == "pkgs/pump.yaml"
    assert catalog["items"][0]["package"] == "pump"


def test_catalog_packages_dir_include_escape(tmp_path):
    (tmp_path / "automations.yaml").write_text("- []\n", encoding="utf-8")
    (tmp_path / "configuration.yaml").write_text(
        "homeassistant:\n  packages: !include_dir_named ../esc_pkgs\n", encoding="utf-8"
    )
    catalog = load_automation_catalog(str(tmp_path))
    assert catalog["status"] == STATUS_UNSUPPORTED
    assert catalog["coverage"]["traversal_complete"] is False


def test_resolve_entity_id_double_prefix_and_invalid():
    catalog = load_automation_catalog("")
    for bad in ("automation.", "automation.automation.x"):
        result = resolve_automation_owner(bad, catalog, [])
        assert result["identity_status"] == "invalid_identifier"


def test_open_bounded_procfs_missing_is_tolerated(tmp_path, monkeypatch):
    """When /proc/self/fd verification is unavailable the pre-open checks hold."""
    root = tmp_path.resolve()
    good = tmp_path / "good.yaml"
    good.write_text('- id: "1"\n', encoding="utf-8")

    import tools.automation_sources as mod

    real_realpath = mod.os.path.realpath

    def fake_realpath(path, **kwargs):
        if isinstance(path, str) and path.startswith("/proc/self/fd/"):
            raise OSError("no procfs")
        return real_realpath(path, **kwargs)

    monkeypatch.setattr(mod.os.path, "realpath", fake_realpath)
    text, status, _detail = _open_bounded(str(good), str(root), DiscoveryBudget())
    assert status == STATUS_OK
    assert text is not None
