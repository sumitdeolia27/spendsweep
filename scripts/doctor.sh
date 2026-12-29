#!/usr/bin/env bash
# Checks the tools SpendSweep needs. Exits 1 if one needed now is missing.
# Usage: ./scripts/doctor.sh [PHASE]     PHASE is 0 to 9, default 0
set -euo pipefail

phase="${1:-0}"
if [[ ! "$phase" =~ ^[0-9]$ ]]; then
  echo "usage: $0 [PHASE]   (0 to 9)" >&2
  exit 2
fi

missing=0

# check NAME NEEDED_FROM_PHASE MINIMUM_VERSION COMMAND...
check() {
  local name="$1" from="$2" minimum="$3" output version status note=""
  shift 3

  if output="$("$@" 2>/dev/null)" && [[ "$output" =~ [0-9]+(\.[0-9]+)+ ]]; then
    version="${BASH_REMATCH[0]}"
    if [[ "$(printf '%s\n' "$minimum" "$version" | sort -V | head -n 1)" == "$minimum" ]]; then
      status="OK"
    else
      status="MISSING"
      note="need $minimum or newer"
    fi
  else
    version="-"
    status="MISSING"
  fi

  if [[ "$status" == "MISSING" ]]; then
    if ((from <= phase)); then
      missing=1
    else
      note="${note:+$note, }not needed until Phase $from"
    fi
  fi
  printf '%-8s %-10s %-10s %s\n' "$status" "$name" "$version" "$note"
}

check git       0 2.28 git --version
check make      0 4.0  make --version
check curl      0 7.0  curl --version
check uv        0 0.5  uv --version
check python    0 3.13 uv python find --show-version 3.13
check node      0 24.0 node --version
check sqlite3   2 3.35 sqlite3 --version
check jq        4 1.6  jq --version
check docker    4 24.0 docker --version
check kind      4 0.20 kind version
check kubectl   4 1.27 kubectl version --client
check unzip     6 6.0  unzip -v
check terraform 6 1.5  terraform version
check aws       6 2.32 aws --version

exit "$missing"
