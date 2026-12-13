#!/usr/bin/env bash
# Fail-closed release admission for one exact reviewed revision.
#
# Usage:
#   EXPECTED_SHA=<sha> scripts/release_admission.sh
#
# The script performs, in order, and stops at the first failure:
#   1. git fetch of origin/main and tags (a failed fetch aborts admission)
#   2. exact comparison of origin/main against EXPECTED_SHA
#   3. dispatch of the pull-request-only gates against main
#   4. bounded wait, then verification that every mandatory workflow has a
#      successful run whose headSha and trigger match this exact revision
#
# Only on full success does it print "ADMISSION_OK <sha>". Tag creation is a
# separate, explicit step that must run after this script exits zero.
#
# Conditional local-equivalence fallback (operator-authorized, quota path):
#   HMR_LOCAL_FALLBACK=brief-2026-12-13
#   RELEASE_ADMISSION_LOCAL_EVIDENCE=<dir>/local-equivalence.json
#   RELEASE_ADMISSION_WAIT_SECONDS=900   (bounded hosted wait)
#
# The evidence manifest must contain all six lanes mapped to
# LOCAL_EQUIVALENT_PASS, a quota diagnosis, and the authorizing decision id.
set -euo pipefail
trap 'echo "ADMISSION_FAILED: unexpected error at ${0##*/}:${LINENO}" >&2' ERR

EXPECTED_SHA="${EXPECTED_SHA:?set EXPECTED_SHA to the reviewed squash-merge commit}"
GH_BIN="${HMR_GH:-gh}"
WAIT_SECONDS="${RELEASE_ADMISSION_WAIT_SECONDS:-900}"
LOCAL_FALLBACK_AUTH="${HMR_LOCAL_FALLBACK:-}"
LOCAL_EVIDENCE="${RELEASE_ADMISSION_LOCAL_EVIDENCE:-}"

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

required=(ci.yml ai-skills-policy.yml semgrep.yml official-client.yml precommit.yml migration-evidence.yml)
dispatch_only=(official-client.yml precommit.yml migration-evidence.yml)

ADMISSION_AUTHORIZATION_ID="brief-2026-12-13"
if [[ "$LOCAL_FALLBACK_AUTH" == "$ADMISSION_AUTHORIZATION_ID" && -n "$LOCAL_EVIDENCE" ]]; then
  # Operator-authorized local-equivalence path: hosted gates may be missing
  # only when a complete evidence manifest covers every lane.
  evidence="$LOCAL_EVIDENCE"
  [[ -f "$evidence" ]] || { echo "ADMISSION_FAILED: local evidence manifest not found: $evidence" >&2; exit 1; }
  manifest_revision="$(python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get('revision',''))" "$evidence")"
  if [[ "$manifest_revision" != "$MAIN_SHA" ]]; then
    echo "ADMISSION_FAILED: local evidence revision $manifest_revision does not match $MAIN_SHA" >&2
    exit 1
  fi
  for workflow in "${required[@]}"; do
    verdict="$(python3 - "$workflow" "$evidence" <<'PY'
import json, sys
workflow, path = sys.argv[1], sys.argv[2]
with open(path, encoding="utf-8") as handle:
    manifest = json.load(handle)
lanes = manifest.get("lanes", {})
verdict = lanes.get(workflow)
print(verdict if isinstance(verdict, str) else "")
PY
)"
    if [[ "$verdict" != "LOCAL_EQUIVALENT_PASS" ]]; then
      echo "ADMISSION_FAILED: local lane $workflow is not LOCAL_EQUIVALENT_PASS" >&2
      exit 1
    fi
  done
  manifest_authorization="$(python3 -c "import json,sys;print(json.load(open(sys.argv[1])).get('authorization',''))" "$evidence")"
  if [[ "$manifest_authorization" != "$ADMISSION_AUTHORIZATION_ID" ]]; then
    echo "ADMISSION_FAILED: local evidence authorization '$manifest_authorization' is not the admitted decision id" >&2
    exit 1
  fi
  manifest_quota="$(python3 -c "import json,sys;print('set' if json.load(open(sys.argv[1])).get('quota_diagnosis') else '')" "$evidence")"
  if [[ -z "$manifest_quota" ]]; then
    echo "ADMISSION_FAILED: local evidence requires a quota diagnosis" >&2
    exit 1
  fi
  echo "ADMISSION_OK_LOCAL_EQUIVALENT $MAIN_SHA"
  exit 0
fi

# 3) Dispatch the pull-request-only gates against main.
for workflow in "${dispatch_only[@]}"; do
  if ! "$GH_BIN" workflow run "$workflow" --ref main; then
    echo "ADMISSION_FAILED: dispatching $workflow failed" >&2
    exit 1
  fi
done

# 4) Bounded wait, then fail-closed verification of all six exact-SHA runs.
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
