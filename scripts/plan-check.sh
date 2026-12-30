#!/usr/bin/env bash
# What action.yml runs: the plan check, shown in the log and in the summary of the run.
set -euo pipefail

project="$(cd "$(dirname "$0")/.." && pwd)"
args=()
[[ -z "${FAIL_OVER:-}" ]] || args+=("--fail-over=$FAIL_OVER")
read -ra tags <<<"${REQUIRE_TAGS:-}"
for tag in "${tags[@]}"; do args+=("--require-tag=$tag"); done
[[ "${ALLOW_UNPRICED:-false}" != true ]] || args+=(--allow-unpriced)

report="$(mktemp)"
trap 'rm -f "$report"' EXIT
code=0
uv run --quiet --project "$project" --locked --no-dev \
  spendsweep plan "${args[@]}" -- "$PLAN" >"$report" 2>&1 || code=$?
cat "$report"
if [[ -n "${GITHUB_STEP_SUMMARY:-}" ]]; then
  { echo '```text'; cat "$report"; echo '```'; } >>"$GITHUB_STEP_SUMMARY"
fi
exit "$code"
