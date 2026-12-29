#!/usr/bin/env bash
# Runs the mock AWS (moto) on this machine.
# Usage: ./scripts/mock.sh up | down | demo | dashboard
set -euo pipefail
cd "$(dirname "$0")/.."

readonly dir=".mock"
readonly pid_file="$dir/pid"

# Without this, about 1,350 built-in snapshots would look like yours.
export MOTO_EC2_LOAD_DEFAULT_AMIS=false

# use_mock PORT NAME: the mock starts empty, so its database does too
use_mock() {
  export AWS_ENDPOINT_URL="http://127.0.0.1:$1"
  export AWS_ACCESS_KEY_ID=testing AWS_SECRET_ACCESS_KEY=testing AWS_SESSION_TOKEN=testing
  export SPENDSWEEP_CONFIG="$PWD/spendsweep.lab.toml" SPENDSWEEP_DB="$PWD/$dir/$2.db"
  rm -f "$SPENDSWEEP_DB"
  unset AWS_PROFILE
}

# start PORT: leaves the process ID in $server
start() {
  mkdir -p "$dir"
  if curl -s -o /dev/null "http://127.0.0.1:$1/"; then
    echo "mock: port $1 is already in use" >&2
    exit 1
  fi
  nohup .venv/bin/moto_server -H 127.0.0.1 -p "$1" >"$dir/server.log" 2>&1 </dev/null &
  server=$!
  for _ in $(seq 60); do
    if curl -sf -o /dev/null "http://127.0.0.1:$1/moto-api/"; then return; fi
    sleep 0.5
  done
  kill "$server" 2>/dev/null || true
  echo "mock: did not start, see $dir/server.log" >&2
  exit 1
}

running() {
  local command
  [[ -f "$pid_file" ]] || return 1
  command="$(ps -p "$(<"$pid_file")" -o args= 2>/dev/null)" || return 1
  [[ "$command" == *moto_server* ]]
}

case "${1:-}" in
  up)
    if running; then
      echo "mock: already running; run 'make mock-down' first" >&2
      exit 1
    fi
    start 5000
    echo "$server" >"$pid_file"
    use_mock 5000 spendsweep
    uv run --no-sync python scripts/seed_mock.py
    echo
    echo "The mock is running. Paste these lines, then try: uv run spendsweep scan"
    echo
    for name in AWS_ENDPOINT_URL AWS_ACCESS_KEY_ID AWS_SECRET_ACCESS_KEY AWS_SESSION_TOKEN \
      SPENDSWEEP_CONFIG SPENDSWEEP_DB; do
      printf 'export %s=%q\n' "$name" "${!name}"
    done
    ;;
  down)
    if running; then
      kill "$(<"$pid_file")"
      echo "mock: stopped"
    else
      echo "mock: not running"
    fi
    rm -f "$pid_file"
    ;;
  demo)
    start 5001 # not 5000, so a mock you started yourself is left alone
    trap 'kill "$server" 2>/dev/null || true' EXIT
    use_mock 5001 demo
    uv run --no-sync python scripts/seed_mock.py
    echo
    uv run --no-sync spendsweep scan
    ;;
  dashboard)
    start 5002
    trap 'kill "$server" 2>/dev/null || true' EXIT
    use_mock 5002 dashboard
    uv run --no-sync python scripts/seed_mock.py >/dev/null
    uv run --no-sync spendsweep scan >/dev/null
    uv run --no-sync spendsweep serve
    ;;
  *)
    echo "usage: $0 up | down | demo | dashboard" >&2
    exit 2
    ;;
esac
