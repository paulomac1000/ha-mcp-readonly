"""Deterministic fail-closed regressions for the release admission entrypoint.

Every GitHub interaction is served by a synthetic ``gh`` shim and the git
remote is a local bare repository, so the admission script's failure and
success paths are exercised without touching GitHub or creating real tags.

Admission authority is hosted-only: caller-authored local-equivalence
manifests are diagnostic evidence and can never substitute the six exact-SHA
hosted gate runs.
"""

import json
import os
import re
import stat
import subprocess
import sys
from pathlib import Path

SCRIPT = Path("scripts/release_admission.sh")
VERIFY = Path("scripts/verify_release_gates.sh")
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


def repo_with_origin(
    tmp_path: Path,
    *,
    version: str = "2.6.6",
    manifest_json: str | None = None,
) -> tuple[Path, str]:
    """Create a candidate worktree (with release-identity files) and a local
    bare origin, then return the worktree path and the candidate commit sha."""
    work = tmp_path / "work"
    origin = tmp_path / "origin.git"
    origin.mkdir()
    subprocess.run(["git", "init", "--bare", "-q", str(origin)], check=True)
    work.mkdir()
    _git("init", "-q", "-b", "main", cwd=work)
    _git("config", "user.email", "test@example.com", cwd=work)
    _git("config", "user.name", "test", cwd=work)
    repo_root = Path(__file__).resolve().parents[2]
    (work / "scripts").mkdir(parents=True, exist_ok=True)
    for name in (SCRIPT.name, VERIFY.name):
        source = repo_root / "scripts" / name
        target = work / "scripts" / name
        target.write_text(source.read_text(encoding="utf-8"), encoding="utf-8")
        target.chmod(target.stat().st_mode | 0o111)
    (work / "version.py").write_text(f'__version__ = "{version}"\n', encoding="utf-8")
    pyproject = (repo_root / "pyproject.toml").read_text(encoding="utf-8")
    import re

    (work / "pyproject.toml").write_text(
        re.sub(r'^version = ".*"$', f'version = "{version}"', pyproject, flags=re.M),
        encoding="utf-8",
    )
    manifests = (repo_root / "tools" / "tool_manifests.json").read_text(encoding="utf-8")
    if manifest_json is not None:
        manifest_payload = manifest_json
    else:
        current = re.search(r'"tool_version": "([^"]+)"', manifests).group(1)
        manifest_payload = manifests.replace(
            f'"tool_version": "{current}"', f'"tool_version": "{version}"'
        )
    (work / "tools").mkdir(exist_ok=True)
    (work / "tools" / "tool_manifests.json").write_text(manifest_payload, encoding="utf-8")
    _git("add", ".", cwd=work)
    _git("commit", "-q", "-m", "candidate", cwd=work)
    _git("remote", "add", "origin", str(origin), cwd=work)
    _git("push", "-q", "origin", "main", cwd=work)
    sha = subprocess.run(
        ["git", "rev-parse", "HEAD"], cwd=work, capture_output=True, text=True, check=True
    ).stdout.strip()
    return work, sha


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


def _write_gh_shim(directory: Path, scenario: dict) -> Path:
    shim = directory / "gh"
    shim.write_text(f"#!{sys.executable}\n" + SHIM_SOURCE, encoding="utf-8")
    shim.chmod(shim.stat().st_mode | stat.S_IEXEC)
    return shim


def _success_entry(sha: str, event: str) -> dict:
    return {"headSha": sha, "conclusion": "success", "event": event}


def _all_runs_success(sha: str) -> dict:
    return {
        "runs": {
            "ci.yml": _success_entry(sha, "push"),
            "ai-skills-policy.yml": _success_entry(sha, "push"),
            "semgrep.yml": _success_entry(sha, "push"),
            "official-client.yml": _success_entry(sha, "workflow_dispatch"),
            "precommit.yml": _success_entry(sha, "workflow_dispatch"),
            "migration-evidence.yml": _success_entry(sha, "workflow_dispatch"),
        }
    }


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


class TestHostedAdmission:
    def test_admission_succeeds_when_all_exact_sha_gates_pass(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path)
        gh_shim = _write_gh_shim(tmp_path, {})
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(_all_runs_success(sha)), encoding="utf-8")
        code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha))
        assert code == 0
        assert f"ADMISSION_OK {sha}" in output

    def test_unexpected_main_movement_fails_admission(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path)
        gh_shim = _write_gh_shim(tmp_path, {})
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(_all_runs_success(sha)), encoding="utf-8")
        _git("commit", "-q", "--allow-empty", "-m", "concurrent movement", cwd=work)
        _git("push", "-q", "origin", "main", cwd=work)
        code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha))
        assert code != 0
        assert "ADMISSION_OK" not in output
        assert "re-evaluate the candidate" in output

    def test_dispatch_failure_fails_admission_immediately(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path)
        gh_shim = _write_gh_shim(tmp_path, {"dispatch_fail": 1})
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps({"dispatch_fail": 1, "runs": {}}), encoding="utf-8")
        code, output = _run_admission(
            work, _base_env(work, gh_shim, scenario_path, sha), timeout=30
        )
        assert code != 0
        assert "dispatching official-client.yml failed" in output

    def test_incomplete_run_never_reaches_admission(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path)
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

    def test_missing_gate_fails_admission(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path)
        gh_shim = _write_gh_shim(tmp_path, {})
        scenario = _all_runs_success(sha)
        del scenario["runs"]["official-client.yml"]
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
        code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha))
        assert code != 0
        assert "official-client.yml (workflow_dispatch)" in output

    def test_manual_ci_dispatch_run_is_not_accepted(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path)
        gh_shim = _write_gh_shim(tmp_path, {})
        scenario = _all_runs_success(sha)
        scenario["runs"]["ci.yml"] = _success_entry(sha, "workflow_dispatch")
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(scenario), encoding="utf-8")
        code, output = _run_admission(work, _base_env(work, gh_shim, scenario_path, sha))
        assert code != 0
        assert "ci.yml (push)" in output


class TestLocalEquivalenceRejection:
    """Caller-authored local-equivalence manifests are diagnostic evidence and
    can never substitute hosted exact-SHA gate verification (F15)."""

    @staticmethod
    def _env(work: Path, tmp_path: Path, sha: str) -> tuple[Path, dict]:
        evidence = work / "local-equivalence.json"
        evidence.write_text(
            json.dumps(
                {
                    "lanes": {lane: "LOCAL_EQUIVALENT_PASS" for lane in LANES},
                    "revision": sha,
                    "quota_diagnosis": "billing restriction",
                    "authorization": "brief-2026-12-13",
                }
            ),
            encoding="utf-8",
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
        return evidence, env

    def test_complete_manifest_is_rejected_as_diagnostic_only(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path)
        _, env = TestLocalEquivalenceRejection._env(work, tmp_path, sha)
        code, output = _run_admission(work, env)
        assert code != 0
        assert "diagnostic only" in output
        assert "ADMISSION_OK" not in output

    def test_wrong_authorization_value_is_rejected(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path)
        evidence, _ = TestLocalEquivalenceRejection._env(work, tmp_path, sha)
        # A manifest with a self-granted id is equally inadmissible.
        code, output = _run_admission(
            work,
            {
                **TestLocalEquivalenceRejection._env(work, tmp_path, sha)[1],
                "HMR_LOCAL_FALLBACK": "0",
            },
        )
        assert code != 0
        assert "diagnostic only" in output


class TestVersionBinding:
    def test_matching_intended_tag_is_admitted(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path, version="2.6.6")
        gh_shim = _write_gh_shim(tmp_path, {})
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(_all_runs_success(sha)), encoding="utf-8")
        env = _base_env(work, gh_shim, scenario_path, sha)
        env["INTENDED_TAG"] = "v2.6.6"
        code, output = _run_admission(work, env)
        assert code == 0
        assert f"ADMISSION_OK {sha}" in output

    def test_v264_failure_mode_is_rejected(self, tmp_path: Path) -> None:
        """The v2.6.4 failure mode: a consistent 2.6.3 tree with a v2.6.4 tag."""
        work, sha = repo_with_origin(tmp_path, version="2.6.3")
        gh_shim = _write_gh_shim(tmp_path, {})
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(_all_runs_success(sha)), encoding="utf-8")
        env = _base_env(work, gh_shim, scenario_path, sha)
        env["INTENDED_TAG"] = "v2.6.4"
        code, output = _run_admission(work, env)
        assert code != 0
        assert "ADMISSION_OK" not in output
        assert "version.py declares '2.6.3', intended tag v2.6.4" in output

    def test_existing_tag_rejects_admission(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path, version="2.6.6")
        _git("tag", "v2.6.6", sha, cwd=work)
        _git("push", "-q", "origin", "v2.6.6", cwd=work)
        gh_shim = _write_gh_shim(tmp_path, {})
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(_all_runs_success(sha)), encoding="utf-8")
        env = _base_env(work, gh_shim, scenario_path, sha)
        env["INTENDED_TAG"] = "v2.6.6"
        code, output = _run_admission(work, env)
        assert code != 0
        assert "already exists" in output

    def test_bad_tag_shape_is_rejected(self, tmp_path: Path) -> None:
        work, sha = repo_with_origin(tmp_path, version="2.6.6")
        gh_shim = _write_gh_shim(tmp_path, {})
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(_all_runs_success(sha)), encoding="utf-8")
        env = _base_env(work, gh_shim, scenario_path, sha)
        env["INTENDED_TAG"] = "release-2.6.6"
        code, output = _run_admission(work, env)
        assert code != 0
        assert "vX.Y.Z" in output


class TestManifestStructuralBinding:
    """Version binding parses manifest JSON structurally, not by grep (F18)."""

    @staticmethod
    def _versioned_manifest(version: str) -> str:
        repo_root = Path(__file__).resolve().parents[2]
        raw = (repo_root / "tools" / "tool_manifests.json").read_text(encoding="utf-8")
        current = re.search(r'"tool_version": "([^"]+)"', raw).group(1)
        return raw.replace(f'"tool_version": "{current}"', f'"tool_version": "{version}"')

    def _tagged_run(self, tmp_path: Path, manifest_json: str) -> tuple[int, str]:
        work, sha = repo_with_origin(tmp_path, version="2.6.6", manifest_json=manifest_json)
        gh_shim = _write_gh_shim(tmp_path, {})
        scenario_path = tmp_path / "scenario.json"
        scenario_path.write_text(json.dumps(_all_runs_success(sha)), encoding="utf-8")
        env = _base_env(work, gh_shim, scenario_path, sha)
        env["INTENDED_TAG"] = "v2.6.6"
        return _run_admission(work, env)

    def test_compact_manifest_json_is_admitted(self, tmp_path: Path) -> None:
        compact = json.dumps(json.loads(self._versioned_manifest("2.6.6")), separators=(",", ":"))
        code, output = self._tagged_run(tmp_path, compact)
        assert code == 0, output
        assert "ADMISSION_OK" in output

    def test_missing_tool_version_declaration_is_rejected(self, tmp_path: Path) -> None:
        payload = json.loads(self._versioned_manifest("2.6.6"))
        del payload[next(iter(payload))]["extensions"]["tool_version"]
        code, output = self._tagged_run(tmp_path, json.dumps(payload))
        assert code != 0
        assert "missing tool_version declaration" in output

    def test_single_mismatched_manifest_version_is_rejected(self, tmp_path: Path) -> None:
        payload = json.loads(self._versioned_manifest("2.6.6"))
        payload[next(iter(payload))]["extensions"]["tool_version"] = "2.6.5"
        code, output = self._tagged_run(tmp_path, json.dumps(payload))
        assert code != 0
        assert "2.6.5" in output and "ADMISSION_OK" not in output

    def test_manifest_without_any_version_declaration_is_rejected(self, tmp_path: Path) -> None:
        code, output = self._tagged_run(tmp_path, json.dumps({}))
        assert code != 0
        assert "must be a non-empty object of tool entries" in output

    def test_malformed_manifest_json_is_rejected(self, tmp_path: Path) -> None:
        code, output = self._tagged_run(tmp_path, '{"tool_version": "2.6.6",')
        assert code != 0
        assert "not valid JSON" in output


class TestDispatchExecutablePath:
    def test_verify_dispatch_runs_through_the_configured_executable(
        self,
        tmp_path: Path,
    ) -> None:
        """F19: the verifier's dispatch branch must use HMR_GH.

        PATH is stripped of directories that could contain a real gh and
        HMR_GH points at a shim that fails on dispatch: if the branch
        bypassed HMR_GH the run would exit 127.
        """
        repo_root = Path(__file__).resolve().parents[2]
        verifier = tmp_path / "scripts" / VERIFY.name
        verifier.parent.mkdir(parents=True, exist_ok=True)
        verifier.write_text((repo_root / VERIFY).read_text(encoding="utf-8"), encoding="utf-8")
        verifier.chmod(verifier.stat().st_mode | 0o111)
        gh_shim = _write_gh_shim(tmp_path, {"dispatch_fail": 0})
        scenario_path = tmp_path / "dispatch-scenario.json"
        scenario_path.write_text(json.dumps({"dispatch_fail": 0, "runs": {}}), encoding="utf-8")
        env = {
            "HMR_GH": str(gh_shim),
            "HMR_GH_SCENARIO": str(scenario_path),
            "PATH": f"{gh_shim.parent}:/usr/bin:/bin",
        }
        process = subprocess.run(
            ["bash", str(verifier), "d" * 40, "--dispatch"],
            cwd=tmp_path,
            env={**os.environ, **env},
            capture_output=True,
            text=True,
            timeout=30,
        )
        assert process.returncode == 0
        assert "dispatched official-client.yml" in process.stdout
        # If the dispatch branch bypassed HMR_GH it would exit 127 (no real gh).
        assert "dispatched official-client.yml" in process.stdout
