#!/usr/bin/env bash
# Fail-closed release admission for one exact reviewed revision.
#
# Usage:
#   EXPECTED_SHA=<sha> [INTENDED_TAG=vX.Y.Z] scripts/release_admission.sh
#
# The script performs, in order, and stops at the first failure:
#   1. git fetch of origin/main and tags (a failed fetch aborts admission)
#   2. exact comparison of origin/main against EXPECTED_SHA
#   3. when INTENDED_TAG is provided: source version binding — version.py,
#      pyproject.toml and every capability manifest at EXPECTED_SHA must
#      declare exactly the version the intended tag names, and the tag must
#      not already exist locally or on origin
#   4. dispatch of the pull-request-only gates against main
#   5. bounded wait, then verification that every mandatory workflow has a
#      successful run whose headSha and trigger match this exact revision
#
# Only on full success does it print "ADMISSION_OK <sha>". Tag creation is a
# separate, explicit step that must run after this script exits zero.
#
# Local-equivalent validation is DIAGNOSTIC ONLY: it may be produced and
# retained when GitHub Actions is unavailable, but this script never admits a
# release from caller-authored manifests — hosted exact-SHA gate verification
# is the only admission authority. Missing hosted gates leave the release
# blocked until they can run.
set -euo pipefail
trap 'echo "ADMISSION_FAILED: unexpected error at ${0##*/}:${LINENO}" >&2' ERR

EXPECTED_SHA="${EXPECTED_SHA:?set EXPECTED_SHA to the reviewed squash-merge commit}"
INTENDED_TAG="${INTENDED_TAG:-}"
GH_BIN="${HMR_GH:-gh}"
WAIT_SECONDS="${RELEASE_ADMISSION_WAIT_SECONDS:-900}"
if [[ -n "${HMR_LOCAL_FALLBACK:-}" || -n "${RELEASE_ADMISSION_LOCAL_EVIDENCE:-}" ]]; then
  echo "ADMISSION_FAILED: caller-authored local-equivalence manifests are diagnostic only and cannot substitute hosted exact-SHA gate verification" >&2
  exit 1
fi

repo="$(cd "$(dirname "$0")/.." && pwd)"
cd "$repo"
git rev-parse --verify "$EXPECTED_SHA^{commit}" >/dev/null \
  || { echo "ADMISSION_FAILED: EXPECTED_SHA is not a commit in this repository" >&2; exit 1; }

# 1) A failed fetch must stop admission instead of comparing a stale ref.
if ! git fetch origin main --tags; then
  echo "ADMISSION_FAILED: git fetch origin main --tags failed" >&2
  exit 1
fi

# 2) Unexpected main movement invalidates the reviewed revision.
MAIN_SHA="$(git rev-parse origin/main)"
if [[ "$MAIN_SHA" != "$EXPECTED_SHA" ]]; then
  echo "ADMISSION_FAILED: origin/main is $MAIN_SHA, expected $EXPECTED_SHA; re-evaluate the candidate" >&2
  exit 1
fi

# 3) Version binding for version-tagged publication.
if [[ -n "$INTENDED_TAG" ]]; then
  [[ "$INTENDED_TAG" =~ ^v[0-9]+\.[0-9]+\.[0-9]+$ ]] \
    || { echo "ADMISSION_FAILED: INTENDED_TAG must be vX.Y.Z, got: $INTENDED_TAG" >&2; exit 1; }
  intended_version="${INTENDED_TAG#v}"
  if git rev-parse -q --verify "refs/tags/$INTENDED_TAG" >/dev/null; then
    echo "ADMISSION_FAILED: tag $INTENDED_TAG already exists locally; release tags are immutable" >&2
    exit 1
  fi
  lsremote_status=0
  git ls-remote --exit-code --tags origin "refs/tags/$INTENDED_TAG" > /tmp/admission-lsremote.$$ 2>&1 || lsremote_status=$?
  rm -f /tmp/admission-lsremote.$$
  if [[ $lsremote_status -ne 0 && $lsremote_status -ne 2 ]]; then
    echo "ADMISSION_FAILED: remote tag lookup failed (exit $lsremote_status); cannot establish tag absence" >&2
    exit 1
  fi
  if [[ $lsremote_status -eq 0 ]]; then
    echo "ADMISSION_FAILED: tag $INTENDED_TAG already exists on origin; release tags are immutable" >&2
    exit 1
  fi
  declared="$(git show "$EXPECTED_SHA:version.py" | python3 -c '
import ast, sys
tree = ast.parse(sys.stdin.read())
print(next(
    node.value.value
    for node in tree.body
    if isinstance(node, ast.Assign)
    and getattr(node.targets[0], "id", None) == "__version__"
))')"
  [[ "$declared" == "$intended_version" ]] \
    || { echo "ADMISSION_FAILED: version.py declares '$declared', intended tag $INTENDED_TAG" >&2; exit 1; }
  pyproject_declared="$(git show "$EXPECTED_SHA:pyproject.toml" | python3 -c '
import sys, tomllib
print(tomllib.load(sys.stdin.buffer)["project"]["version"])')"
  [[ "$pyproject_declared" == "$intended_version" ]] \
    || { echo "ADMISSION_FAILED: pyproject.toml declares '$pyproject_declared', intended tag $INTENDED_TAG" >&2; exit 1; }
  # Structural manifest binding: parse the capability manifest JSON and
  # require every tool_version declaration to equal the intended version.
  # Compact and pretty encodings are equivalent; missing fields, malformed
  # JSON and mismatched versions all reject admission.
  git show "$EXPECTED_SHA:tools/tool_manifests.json" | python3 -c '
import json
import sys

intended = sys.argv[1]
try:
    data = json.load(sys.stdin)
except ValueError as exc:
    sys.exit(f"ADMISSION_FAILED: capability manifest is not valid JSON: {exc}")
if not isinstance(data, dict) or not data:
    sys.exit("ADMISSION_FAILED: capability manifest must be a non-empty object of tool entries")
def declared_version(entry):
    extensions = entry.get("extensions") if isinstance(entry, dict) else None
    if isinstance(extensions, dict):
        return extensions.get("tool_version")
    return None

missing = sorted(name for name, entry in data.items() if declared_version(entry) is None)
if missing:
    sys.exit(
        "ADMISSION_FAILED: capability manifests missing tool_version declaration: "
        + ", ".join(missing[:5])
    )
mismatched = sorted(
    {str(v) for v in (declared_version(entry) for entry in data.values()) if v != intended}
)
if mismatched:
    sys.exit(
        f"ADMISSION_FAILED: capability manifests declare {mismatched}, "
        f"intended tag requires {intended}"
    )
' "$intended_version" || exit 1
fi

required=(ci.yml ai-skills-policy.yml semgrep.yml official-client.yml precommit.yml migration-evidence.yml)
dispatch_only=(official-client.yml precommit.yml migration-evidence.yml)

# 4) Dispatch the pull-request-only gates against main.
for workflow in "${dispatch_only[@]}"; do
  if ! "$GH_BIN" workflow run "$workflow" --ref main; then
    echo "ADMISSION_FAILED: dispatching $workflow failed" >&2
    exit 1
  fi
done

# 5) Bounded wait, then fail-closed verification of all six exact-SHA runs.
deadline=$((SECONDS + WAIT_SECONDS))
while true; do
  if out="$("$repo/scripts/verify_release_gates.sh" "$MAIN_SHA" 2>&1)"; then
    echo "ADMISSION_OK $MAIN_SHA"
    exit 0
  fi
  if (( SECONDS >= deadline )); then
    echo "ADMISSION_FAILED after ${WAIT_SECONDS}s: $out" >&2
    echo "ADMISSION_FAILED: tag creation is not permitted" >&2
    exit 1
  fi
  sleep "${RELEASE_ADMISSION_POLL_SECONDS:-20}"
done
