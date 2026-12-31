#!/usr/bin/env bash
# Proves that the plan check refuses for the right reasons. A crash or a broken file is no proof.
# Usage: ./scripts/plan-test.sh CAREFUL_PLAN WASTEFUL_PLAN   (both from examples/terraform)
set -euo pipefail

if (($# != 2)); then
  echo "usage: $0 CAREFUL_PLAN WASTEFUL_PLAN" >&2
  exit 2
fi
export FAIL_OVER=50 REQUIRE_TAGS=project ALLOW_UNPRICED=false
unset GITHUB_STEP_SUMMARY # the action itself has already written there

# expect FILE CODE LINE...: this exact exit code, and a report line that starts with each LINE
expect() {
  local file="$1" wanted="$2" code=0 output line
  shift 2
  output="$(PLAN="$file" bash "$(dirname "$0")/plan-check.sh")" || code=$?
  if ((code != wanted)); then
    echo "$output"
    echo "plan-test: $file gave exit code $code, not $wanted" >&2
    exit 1
  fi
  for line in "$@"; do
    if ! grep -q "^$line" <<<"$output"; then
      echo "$output"
      echo "plan-test: $file: no line starts with '$line'" >&2
      exit 1
    fi
  done
}

expect "$1" 0 "0 problems\."
expect "$2" 1 "5 problems\." \
  "PLAN-001  aws_ebs_volume\.data " "PLAN-001  aws_instance\.web " \
  "PLAN-002  aws_ebs_volume\.data " "PLAN-002  aws_eip\.web " "PLAN-002  aws_instance\.web "
echo "plan-test: OK"
