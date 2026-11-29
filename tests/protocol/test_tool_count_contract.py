"""The declared expected tool count mirrors the canonical catalog of this revision.

``.github/ci-cd-config.yaml`` declares ``expected_tools`` once. Workflows read
that declaration from the selected revision instead of copying a literal, and
these tests keep the declaration tied to the manifests and the registered
catalog so drift fails here rather than at release time.
"""

import json
import os
import re
import subprocess
import sys
from collections.abc import Iterator
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[2]
SCRIPT = ROOT / "scripts" / "expected_tool_count.py"
HARDCODED_COUNT = re.compile(r"(?:get_tool_count\(\)|len\(tools\))\s*==\s*\d+")


def _script(root: Path) -> subprocess.CompletedProcess[str]:
    """Run the declaration reader against one revision root."""
    return subprocess.run(
        [sys.executable, str(SCRIPT), "--root", str(root)],
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )


def _registered_tool_count(*, dev_tools: bool) -> int:
    """Count the tools the server registers in a fresh interpreter for one profile."""
    env = {
        key: value
        for key, value in os.environ.items()
        if not key.startswith(("HA_", "MCP_", "REST_API", "HEALTH_", "RUN_TESTS"))
    }
    env.update({"MCP_DEV_TOOLS_ENABLED": "1" if dev_tools else "0", "HA_CONFIG_PATH": "/tmp"})
    completed = subprocess.run(
        [sys.executable, "-c", "import server; print(server.get_tool_count())"],
        cwd=ROOT,
        env=env,
        capture_output=True,
        text=True,
        timeout=180,
        check=True,
    )
    return int(completed.stdout.strip().splitlines()[-1])


@pytest.fixture(scope="module")
def registered_counts() -> tuple[int, int]:
    """Production (dev tools off) and supported (dev tools on) catalog sizes."""
    return _registered_tool_count(dev_tools=False), _registered_tool_count(dev_tools=True)


def test_declaration_is_the_production_catalog(registered_counts: tuple[int, int]) -> None:
    production, _supported = registered_counts
    completed = _script(ROOT)
    assert completed.returncode == 0, completed.stderr
    # The expectation comes from the checked-out declaration, never from the
    # running server, so a built image is compared against an independent value.
    assert int(completed.stdout.strip()) == production


def test_manifests_are_the_full_supported_catalog(registered_counts: tuple[int, int]) -> None:
    production, supported = registered_counts
    manifests = json.loads((ROOT / "tools" / "tool_manifests.json").read_text(encoding="utf-8"))
    assert len(manifests) == supported
    # Developer-only tools are governed by the same manifest contract.
    assert production < supported


def test_workflows_read_the_declaration_instead_of_a_literal() -> None:
    workflows: Iterator[Path] = sorted((ROOT / ".github" / "workflows").glob("*.yml"))
    assert workflows
    for workflow in workflows:
        text = workflow.read_text(encoding="utf-8")
        assert not HARDCODED_COUNT.search(text), f"{workflow.name} hardcodes the tool count"
    ci = (ROOT / ".github" / "workflows" / "ci.yml").read_text(encoding="utf-8")
    # CI always runs the workflows of the revision under test, so it can use the script.
    assert "scripts/expected_tool_count.py" in ci


def test_script_defaults_to_its_own_revision_root() -> None:
    # CI reads the declaration from an unrelated working directory (the wheel smoke
    # step runs from /tmp); the default root must not depend on the caller's cwd.
    completed = subprocess.run(
        [sys.executable, str(SCRIPT)], cwd="/tmp", capture_output=True, text=True, timeout=30
    )
    assert completed.returncode == 0, completed.stderr
    declared = int(
        re.search(
            r"^expected_tools:\s*(\d+)\s*$",
            (ROOT / ".github" / "ci-cd-config.yaml").read_text(encoding="utf-8"),
            re.MULTILINE,
        ).group(1)
    )
    assert int(completed.stdout.strip()) == declared


def test_publisher_reads_the_declaration_without_the_revision_scripts() -> None:
    # A manual release checks out an ancestor that may predate the reader script,
    # so the publisher must understand the declaration on its own.
    workflow = yaml.safe_load(
        (ROOT / ".github" / "workflows" / "publish.yml").read_text(encoding="utf-8")
    )
    commands = "\n".join(
        step.get("run", "") for step in workflow["jobs"]["validate-build"]["steps"]
    )
    assert "expected_tool_count.py" not in commands
    smoke = next(
        step["run"]
        for step in workflow["jobs"]["validate-build"]["steps"]
        if step.get("name") == "Smoke quarantined candidate on every published platform"
    )
    assert "ci-cd-config.yaml" in smoke
    assert "expected_tools" in smoke


def test_script_reads_the_selected_revision_declaration(tmp_path: Path) -> None:
    # A historical revision that declared 145 tools must stay releasable as itself.
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "ci-cd-config.yaml").write_text(
        "is_mcp: true\nexpected_tools: 145  # historical release\n", encoding="utf-8"
    )
    completed = _script(tmp_path)
    assert completed.returncode == 0, completed.stderr
    assert completed.stdout.strip() == "145"


@pytest.mark.parametrize(
    "declaration",
    ["is_mcp: true\n", "expected_tools: many\n", "expected_tools: 0\n"],
)
def test_script_refuses_a_missing_or_malformed_declaration(
    tmp_path: Path, declaration: str
) -> None:
    (tmp_path / ".github").mkdir()
    (tmp_path / ".github" / "ci-cd-config.yaml").write_text(declaration, encoding="utf-8")
    completed = _script(tmp_path)
    assert completed.returncode != 0
    assert "expected_tools" in completed.stderr
