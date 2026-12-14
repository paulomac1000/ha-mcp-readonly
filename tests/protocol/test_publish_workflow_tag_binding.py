"""Behavioral regressions for the publish workflow tag-version binding.

Protocol suite placement: this module executes the rendered release
workflow's version-binding block with real ``bash`` and ``python3``
processes against isolated synthetic release trees, so the shell/data
handling and actual exit behavior are verified rather than only the
embedded Python syntax. Real subprocess execution belongs here (matching
``test_release_smoke_binding.py``), not in the dependency-isolated unit
suite. The release tag must reach the script as environment data and never
as interpolated shell source, and the subprocess environment carries only
PATH/HOME plus the tag under test, so unrelated credentials are never
exposed.
"""

from __future__ import annotations

import json
import subprocess
import tempfile
from pathlib import Path

import yaml

WORKFLOW = Path(".github/workflows/publish.yml")
STEP_NAME = "Test exact release source and build wheel"
_BIND_BLOCK_END = "python -m pip install"


def _rendered_bind_block() -> tuple[str, str | None]:
    """Return the rendered bind block and the step's if-condition, if any."""
    doc = yaml.safe_load(WORKFLOW.read_text(encoding="utf-8"))
    step = None
    for job in doc["jobs"].values():
        if not isinstance(job, dict):
            continue
        for candidate in job.get("steps", []):
            if candidate.get("name") == STEP_NAME:
                step = candidate
                break
    assert step is not None, "bind step missing from publish workflow"
    assert "${{ steps.revision.outputs.tag }}" not in step["run"], (
        "the release tag must not be interpolated into executable shell source"
    )
    assert step.get("env", {}).get("RELEASE_TAG") == "${{ steps.revision.outputs.tag }}", (
        "the release tag must travel through the environment as data"
    )
    run = step["run"]
    end = run.index(_BIND_BLOCK_END)
    block = run[:end]
    assert "set -euo pipefail" in block, "the bind block must fail closed"
    return block, step.get("if")


def _sandbox(root: Path, *, version: str = "2.6.6", manifests: dict | None = None) -> Path:
    root.mkdir(parents=True, exist_ok=True)
    (root / "tools").mkdir(exist_ok=True)
    (root / "version.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    (root / "pyproject.toml").write_text(
        f'[project]\nname = "fixture"\nversion = "{version}"\n', encoding="utf-8"
    )
    payload = (
        manifests
        if manifests is not None
        else {"fixture_tool": {"extensions": {"tool_version": version}}}
    )
    (root / "tools" / "tool_manifests.json").write_text(json.dumps(payload), encoding="utf-8")
    return root


def _run_block(block: str, sandbox: Path, release_tag: str) -> subprocess.CompletedProcess[str]:
    script_path = sandbox / "bind_block.sh"
    script_path.write_text(block, encoding="utf-8")
    import os

    # Minimal environment: the active interpreter stays selected through
    # PATH, but unrelated credentials (HA tokens, registry secrets) from the
    # calling session are never exposed to the subprocess.
    return subprocess.run(
        ["bash", script_path.name],
        cwd=sandbox,
        env={
            "PATH": os.environ.get("PATH", "/usr/bin:/bin:/usr/local/bin"),
            "HOME": os.environ.get("HOME", "/tmp"),
            "RELEASE_TAG": release_tag,
        },
        capture_output=True,
        text=True,
        timeout=60,
    )


def test_step_guards_sha_only_publication_by_condition_and_data() -> None:
    block, _ = _rendered_bind_block()
    assert 'if [[ -z "$RELEASE_TAG" ]]' in block, (
        "SHA-only publication must keep the explicit empty-tag skip branch"
    )
    sandbox = Path(tempfile.mkdtemp(prefix="hmr-bind-shaonly-"))
    result = _run_block(block, sandbox, "")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "SHA-only publication" in result.stdout


def test_correct_version_tag_is_accepted(tmp_path: Path) -> None:
    block, _ = _rendered_bind_block()
    result = _run_block(block, _sandbox(tmp_path / "ok"), "v2.6.6")
    assert result.returncode == 0, result.stdout + result.stderr


def test_incorrect_version_is_rejected(tmp_path: Path) -> None:
    block, _ = _rendered_bind_block()
    result = _run_block(block, _sandbox(tmp_path / "wrong", version="2.6.5"), "v2.6.6")
    assert result.returncode != 0
    assert "version.py" in result.stdout + result.stderr


def test_malformed_tag_is_rejected(tmp_path: Path) -> None:
    block, _ = _rendered_bind_block()
    result = _run_block(block, _sandbox(tmp_path / "malformed"), "v1.2")
    assert result.returncode != 0
    assert "refusing to bind" in result.stdout + result.stderr


def test_untrusted_tag_characters_stay_inert(tmp_path: Path) -> None:
    block, _ = _rendered_bind_block()
    sandbox = _sandbox(tmp_path / "hostile")
    canary = sandbox / "injected.txt"
    hostile = "v$(printf INJECTED>" + canary.name + ")"
    result = _run_block(block, sandbox, hostile)
    assert result.returncode != 0
    assert "refusing to bind" in result.stdout + result.stderr
    assert not canary.exists(), "command substitution in the tag must never execute"
    assert "INJECTED" not in result.stdout + result.stderr


def test_missing_manifest_version_declaration_is_rejected(tmp_path: Path) -> None:
    block, _ = _rendered_bind_block()
    manifests = {"fixture_tool": {"extensions": {}}}
    result = _run_block(block, _sandbox(tmp_path / "missing", manifests=manifests), "v2.6.6")
    assert result.returncode != 0
    assert "missing tool_version declaration" in result.stdout + result.stderr


def test_mismatched_manifest_version_is_rejected(tmp_path: Path) -> None:
    block, _ = _rendered_bind_block()
    manifests = {
        "fixture_tool": {"extensions": {"tool_version": "2.6.6"}},
        "other_tool": {"extensions": {"tool_version": "2.6.5"}},
    }
    result = _run_block(block, _sandbox(tmp_path / "mismatch", manifests=manifests), "v2.6.6")
    assert result.returncode != 0
    assert "2.6.5" in result.stdout + result.stderr
