#!/usr/bin/env bash
# Verify every mandatory workflow produced a successful run for one exact commit.
#
# Usage:
#   scripts/verify_release_gates.sh <sha>              # verify, fail on any gap
#   scripts/verify_release_gates.sh <sha> --dispatch   # dispatch the PR-only gates
#
# Each workflow is checked for the event that produces authoritative evidence:
# CI, AI Skills policy and Semgrep must be the push run (a manual ci.yml
# dispatch without full=true skips tests, wheel and containers), while the
# remaining gates are dispatched explicitly.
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

gh_bin="${HMR_GH:-gh}"
repo="$("$gh_bin" repo view --json nameWithOwner -q .nameWithOwner)"
declare -A required_event=(
  [ci.yml]=push
  [ai-skills-policy.yml]=push
  [semgrep.yml]=push
  [official-client.yml]=workflow_dispatch
  [precommit.yml]=workflow_dispatch
  [migration-evidence.yml]=workflow_dispatch
)
dispatch_only=(official-client.yml precommit.yml migration-evidence.yml)

if [[ "$mode" == "--dispatch" ]]; then
  for workflow in "${dispatch_only[@]}"; do
    "$gh_bin" workflow run "$workflow" --ref main
    echo "dispatched $workflow"
  done
  echo "wait for completion, then run: $0 $sha"
  exit 0
fi

missing=()
for workflow in "${!required_event[@]}"; do
  event="${required_event[$workflow]}"
  successes="$(
    "$gh_bin" run list --repo "$repo" --commit "$sha" --workflow "$workflow" --limit 20 \
      --json headSha,conclusion,event \
      --jq "[.[] | select(.headSha==\"$sha\" and .conclusion==\"success\" and .event==\"$event\")] | length"
  )"
  if [[ "$successes" == "0" ]]; then
    missing+=("$workflow ($event)")
  fi
done

if (( ${#missing[@]} > 0 )); then
  echo "MISSING successful exact-SHA runs for $sha:" >&2
  printf '  %s\n' "${missing[@]}" >&2
  exit 1
fi
echo "all mandatory workflows succeeded for $sha"
