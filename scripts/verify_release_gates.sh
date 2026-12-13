#!/usr/bin/env bash
# Verify every mandatory workflow produced a successful run for one exact commit.
#
# Usage:
#   scripts/verify_release_gates.sh <sha>              # verify, fail on any gap
#   scripts/verify_release_gates.sh <sha> --dispatch   # dispatch the PR-only gates
#
# The verify mode requires a successful run whose headSha is exactly <sha> for
# every mandatory workflow, including the push-triggered CI, AI Skills policy
# and Semgrep Security Scan runs.
set -euo pipefail

if [[ $# -lt 1 || $# -gt 2 ]]; then
  echo "usage: $0 <sha> [--dispatch]" >&2
  exit 2
fi
sha="$1"
mode="${2:-}"
if [[ -n "$mode" && "$mode" != "--dispatch" ]]; then
  echo "usage: $0 <sha> [--dispatch]" >&2
  exit 2
fi

repo="$(gh repo view --json nameWithOwner -q .nameWithOwner)"
required=(
  ci.yml
  ai-skills-policy.yml
  semgrep.yml
  official-client.yml
  precommit.yml
  migration-evidence.yml
)
dispatch_only=(official-client.yml precommit.yml migration-evidence.yml)

if [[ "$mode" == "--dispatch" ]]; then
  for workflow in "${dispatch_only[@]}"; do
    gh workflow run "$workflow" --ref main
    echo "dispatched $workflow"
  done
  echo "wait for completion, then run: $0 $sha"
  exit 0
fi

missing=()
for workflow in "${required[@]}"; do
  successes="$(
    gh run list --repo "$repo" --commit "$sha" --workflow "$workflow" --limit 10 \
      --json headSha,conclusion \
      --jq "[.[] | select(.headSha==\"$sha\" and .conclusion==\"success\")] | length"
  )"
  if [[ "$successes" == "0" ]]; then
    missing+=("$workflow")
  fi
done

if (( ${#missing[@]} > 0 )); then
  echo "MISSING successful exact-SHA runs for $sha:" >&2
  printf '  %s\n' "${missing[@]}" >&2
  exit 1
fi
echo "all mandatory workflows succeeded for $sha"
