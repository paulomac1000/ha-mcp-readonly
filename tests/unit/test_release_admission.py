"""Deterministic fail-closed regressions for the release admission entrypoint.

Every GitHub interaction is served by a synthetic ``gh`` shim and the git
remote is a local bare repository, so the tests exercise the admission script's
failure and success paths without touching GitHub or creating real tags.
"""

import json
import os
import stat
import subprocess
from pathlib import Path

SCRIPT = Path("scripts/release_admission.sh")
FULL_SHA = "d" * 40
LANES = [
    "ci.yml",
    "ai-skills-policy.yml",
    "semgrep.yml",
    "official-client.yml",
    "precommit.yml",
    "migration-evidence.yml",
]


def _git(*args: str, cwd: Path) -> None:
    subprocess.run(["git", *args], cwd=cwd, check=True, capture_output=True)


def repo_with_origin(tmp_path: Path) -> Path:
    work = tmp_path / "work"
    origin = tmp_path / "origin.git"
    origin.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    _git("config", "user.email", "test@example.com", cwd=work)
    _git("config", "user.name", "test", cwd=work)
    (work / "file.txt").write_text("candidate\n", encoding="utf-8")
    _git("add", ".", cwd=work)
    _git("commit", "-q", "-m", "candidate", cwd=work)
    _git("remote", "add", "origin", str(origin), cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)
    # Copy the scripts into the candidate worktree so the admission script can
    # invoke its sibling verifier by relative path.
    repo_root = Path(__file__).resolve().parents[2]
    for relative in ("scripts/release_admission.sh", "scripts/verify_release_gates.sh"):
        source = repo_root / relative
        target = work / relative
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        target.chmod(target.stat().st_mode | 0o111)
    return work


def _write_gh_shim(directory: Path, scenario: dict) -> Path:
    """Create a synthetic gh CLI that serves the scenario's run data."""
    shim = directory / "gh"
    shim.write_text(SHIM_SOURCE, encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    return shim


SHIM_SOURCE = """#!/usr/bin/env python3
import json, os, re, sys

args = sys.argv[1:]
with open(os.environ["HMR_GH_SCENARIO"], encoding="utf-8") as handle:
    scenario = json.load(handle)

if args[:2] == ["repo", "view"]:
    print(json.dumps({"nameWithOwner": "owner/repo"}))
    raise SystemExit(0)
if args[:2] == ["workflow", "run"]:
    raise SystemExit(scenario.get("dispatch_fail", 0))
if args[0] == "run":
    workflow = args[args.index("--workflow") + 1]
    entry = scenario.get("runs", {}).get(workflow)
    entries = [] if entry is None else [entry]
    if "--jq" in args:
        expr = args[args.index("--jq") + 1]
        sha_match = re.search(r'headSha=="([^"]+)"', expr)
        event_match = re.search(r'event=="([^"]+)"', expr)
        sha = sha_match.group(1) if sha_match else ""
        event = event_match.group(1) if event_match else None
        count = sum(
            1
            for item in entries
            if item.get("headSha") == sha
            and item.get("conclusion") == "success"
            and (event is None or item.get("event") == event)
        )
        print(str(count))
    else:
        print(json.dumps(entries))
    raise SystemExit(0)
raise SystemExit(2)
"""


def _success_entry(sha: str, event: str) -> dict:
    return {"headSha": sha, "conclusion": "success", "event": event}


def _run_admission(work: Path, env: dict, *, timeout: int = 60) -> tuple[int, str]:
    process = subprocess.run(
        ["bash", str(SCRIPT)],
        cwd=work,
        env={**os.environ, **env},
        capture_output=True,
        text=True,
        timeout=timeout,
    )
    return process.returncode, process.stdout + process.stderr


def _base_env(work: Path, gh_shim: Path, scenario_path: Path, sha: str) -> dict:
    return {
        "EXPECTED_SHA": sha,
        "HMR_GH": str(gh_shim),
        "HMR_GH_SCENARIO": str(scenario_path),
        "RELEASE_ADMISSION_WAIT_SECONDS": "3",
        "RELEASE_ADMISSION_POLL_SECONDS": "1",
    }


def _all_runs_success(sha: str) -> dict:
    runs = {
        "ci.yml": _success_entry(sha, "push"),
        "ai-skills-policy.yml": _success_entry(sha, "push"),
        "semgrep.yml": _success_entry(sha, "push"),
        "official-client.yml": _success_entry(sha, "workflow_dispatch"),
        "precommit.yml": _success_entry(sha, "workflow_dispatch"),
        "migration-evidence.yml": _success_entry(sha, "workflow_dispatch"),
    }
    return {"runs": runs}


def test_admission_succeeds_when_all_exact_sha_gates_pass(tmp_path: Path) -> None:
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(_all_runs_success(sha)), encoding="utf-8")
    code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha))
    assert code == 0
    assert f"ADMISSION_OK {sha}" in output


def test_unexpected_main_movement_fails_admission(tmp_path: Path) -> None:
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    _git("commit", "-q", "--allow-empty", "-m", "concurrent movement", cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(_all_runs_success(sha)), encoding="utf-8")
    code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha))
    assert code != 0
    assert "ADMISSION_OK" not in output
    assert "re-evaluate the candidate" in output


def test_dispatch_failure_fails_admission_immediately(tmp_path: Path) -> None:
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    gh_shim = _write_gh_shim(tmp_path, {"dispatch_fail": 1})
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps({"dispatch_fail": 1, "runs": {}}), encoding="utf-8")
    code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha), timeout=30)
    assert code != 0
    assert "dispatching official-client.yml failed" in output
    assert "ADMISSION_OK" not in output


def test_incomplete_run_never_reaches_admission(tmp_path: Path) -> None:
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario = _all_runs_success(sha)
    scenario["runs"]["migration-evidence.yml"] = {
        "headSha": sha,
        "conclusion": None,
        "event": "workflow_dispatch",
    }
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
    code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha))
    assert code != 0
    assert "ADMISSION_FAILED" in output
    assert "ADMISSION_OK" not in output


def test_missing_gate_fails_admission(tmp_path: Path) -> None:
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario = _all_runs_success(sha)
    del scenario["runs"]["official-client.yml"]
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
    code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha))
    print("DEBUG", code, output[:500])
    assert code != 0
    assert "official-client.yml (workflow_dispatch)" in output


def test_manual_ci_dispatch_run_is_not_accepted(tmp_path: Path) -> None:
    """A cheap manual ci.yml dispatch must not substitute the full push run."""
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario = _all_runs_success(sha)
    scenario["runs"]["ci.yml"] = _success_entry(sha, "workflow_dispatch")
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
    code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha))
    assert code != 0
    assert "ci.yml (push)" in output


def _write_local_evidence(
    work: Path, lanes: dict, *, revision: str, authorization: str = "brief-2026-12-13"
) -> Path:
    manifest = {
        "lanes": lanes,
        "revision": revision,
        "quota_diagnosis": "GitHub Actions billing restriction confirmed",
        "authorization": authorization,
    }
    evidence = work / "local-equivalence.json"
    evidence.write_text(json.dumps(manifest), encoding="utf-8")
    return evidence


def test_local_equivalence_fallback_admits_with_authorization(tmp_path: Path) -> None:
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    evidence = _write_local_evidence(
        work, {lane: "LOCAL_EQUIVALENT_PASS" for lane in LANES}, revision=sha
    )
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps({"runs": {}}), encoding="utf-8")
    env = _base_env(work, gh_shim, scenario_path, sha)
    env.update(
        {
            "HMR_LOCAL_FALLBACK": "brief-2026-12-13",
            "RELEASE_ADMISSION_LOCAL_EVIDENCE": str(evidence),
        }
    )
    code, output = _run_admission(work, env)
    assert code == 0
    assert f"ADMISSION_OK_LOCAL_EQUIVALENT {sha}" in output


def test_local_fallback_without_complete_lanes_fails(tmp_path: Path) -> None:
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    lanes = {lane: "LOCAL_EQUIVALENT_PASS" for lane in LANES}
    lanes["ci.yml"] = "FAIL"
    evidence = _write_local_evidence(work, lanes, revision=sha)
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps({"runs": {}}), encoding="utf-8")
    env = _base_env(work, gh_shim, scenario_path, sha)
    env.update(
        {
            "HMR_LOCAL_FALLBACK": "brief-2026-12-13",
            "RELEASE_ADMISSION_LOCAL_EVIDENCE": str(evidence),
        }
    )
    code, output = _run_admission(work, env)
    assert code != 0
    assert "ADMISSION_OK" not in output


def test_fallback_with_wrong_authorization_value_fails(tmp_path: Path) -> None:
    """A nonempty but unrecognized HMR_LOCAL_FALLBACK value must not admit."""
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    evidence = _write_local_evidence(
        work, {lane: "LOCAL_EQUIVALENT_PASS" for lane in LANES}, revision=sha
    )
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps({"runs": {}}), encoding="utf-8")
    env = _base_env(work, gh_shim, scenario_path, sha)
    env.update(
        {
            "HMR_LOCAL_FALLBACK": "0",
            "RELEASE_ADMISSION_LOCAL_EVIDENCE": str(evidence),
        }
    )
    code, output = _run_admission(work, env)
    assert code != 0
    assert "ADMISSION_OK" not in output


def test_local_evidence_bound_to_a_stale_revision_is_rejected(tmp_path: Path) -> None:
    """Evidence prepared for an earlier commit must not admit a later one."""
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    stale = "0" * 40
    evidence = _write_local_evidence(
        work,
        {lane: "LOCAL_EQUIVALENT_PASS" for lane in LANES},
        revision=stale,
    )
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps({"runs": {}}), encoding="utf-8")
    env = _base_env(work, gh_shim, scenario_path, sha)
    env.update(
        {
            "HMR_LOCAL_FALLBACK": "brief-2026-12-13",
            "RELEASE_ADMISSION_LOCAL_EVIDENCE": str(evidence),
        }
    )
    code, output = _run_admission(work, env)
    assert code != 0
    assert "does not match" in output
    assert "ADMISSION_OK" not in output


def test_local_fallback_without_authorization_fails(tmp_path: Path) -> None:
    work = repo_with_origin(tmp_path)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    evidence = _write_local_evidence(
        work,
        {lane: "LOCAL_EQUIVALENT_PASS" for lane in LANES},
        revision=sha,
        authorization="self-granted",
    )
    gh_shim = _write_gh_shim(tmp_path, {})
    scenario_path = tmp_path / "scenario.json"
    scenario_path.write_text(json.dumps({"runs": {}}), encoding="utf-8")
    env = _base_env(work, gh_shim, scenario_path, sha)
    env.update({"RELEASE_ADMISSION_LOCAL_EVIDENCE": str(evidence)})
    code, output = _run_admission(work, env)
    assert code != 0
    assert "ADMISSION_OK" not in output
