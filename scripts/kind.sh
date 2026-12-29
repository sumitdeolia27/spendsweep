#!/usr/bin/env bash
# Runs SpendSweep in a small Kubernetes cluster on this machine. It scans the mock AWS only.
# Usage: ./scripts/kind.sh up | demo | test | down
set -euo pipefail
cd "$(dirname "$0")/.."

readonly cluster=spendsweep
readonly node="kindest/node:v1.37.0@sha256:a1ed56cfb0e7b93589bdf97c8cd566405a265939e3620fc4f5de89adff580ae5"

# Always this cluster, whatever kubectl points to at the moment.
k() { kubectl --context "kind-$cluster" --namespace spendsweep "$@"; }

need_cluster() {
  if ! kind get clusters 2>/dev/null | grep -x "$cluster" >/dev/null; then
    echo "kind: no cluster yet; run 'make kind-up' first" >&2
    exit 1
  fi
}

# finished JOB: waits up to 5 minutes, then prints Complete or Failed
finished() {
  local state
  for _ in $(seq 150); do
    state="$(k get job "$1" -o jsonpath='{.status.conditions[?(@.status=="True")].type}')"
    case "$state" in
      *Complete*) echo Complete && return ;;
      *Failed*) echo Failed && return ;;
    esac
    sleep 2
  done
  echo "still running"
}

# expect JOB STATE: shows what happened if the job ended in another way
expect() {
  local state
  state="$(finished "$1")"
  if [[ "$state" != "$2" ]]; then
    echo "kind: job $1 is '$state', not '$2'" >&2
    k get pods >&2
    k describe job "$1" >&2
    k logs "job/$1" --all-containers >&2 || true
    exit 1
  fi
}

# The mock forgets on a restart, and its idle-server metrics are only fresh for a few hours.
fresh_waste() {
  k delete job plant-waste --ignore-not-found --wait >/dev/null
  k rollout restart deployment/mock-aws >/dev/null
  k rollout status deployment/mock-aws --timeout=300s
  kubectl kustomize deploy/k8s | k apply -f - >/dev/null
  expect plant-waste Complete
}

# scans: how many scans the database holds, read by a job with the same storage
scans() {
  local name
  name="count-$(date +%s)"
  k create job "$name" --from=cronjob/spendsweep-nightly --dry-run=client -o json \
    | jq '.spec.template.spec.containers[0] |= (.command = ["python", "-c",
        "import sqlite3; print(sqlite3.connect(\"/data/spendsweep.db\").execute(\"SELECT count(*) FROM scans\").fetchone()[0])"]
        | del(.args))' | k apply -f - >/dev/null
  expect "$name" Complete
  k logs "job/$name"
  k delete job "$name" >/dev/null
}

scan_now() {
  job="try-$(date +%s)"
  k create job "$job" --from=cronjob/spendsweep-nightly >/dev/null
  expect "$job" Complete
}

up() {
  bash scripts/image.sh build
  if ! kind get clusters 2>/dev/null | grep -x "$cluster" >/dev/null; then
    kind create cluster --name "$cluster" --image "$node" --wait 180s
  fi
  kind load docker-image spendsweep:dev spendsweep-mock:dev --name "$cluster"
  kubectl --context "kind-$cluster" apply -f deploy/k8s/namespace.yaml
  k create secret generic spendsweep-env --dry-run=client -o yaml \
    --from-literal=AWS_ACCESS_KEY_ID=testing --from-literal=AWS_SECRET_ACCESS_KEY=testing \
    --from-literal=AWS_SESSION_TOKEN=testing | k apply -f -
  # A finished Job cannot be changed, only made again.
  k delete job plant-waste --ignore-not-found --wait
  kubectl kustomize deploy/k8s | k apply -f -
  fresh_waste
  echo
  echo "The cluster is ready and scans every night at 02:00. Try it now: make kind-demo"
}

demo() {
  local count
  fresh_waste
  scan_now
  k logs "job/$job"
  count="$(scans)"
  echo
  echo "Scans in the database: $count"
}

# The checks for Phase 4 in SPEC.md
test_cluster() {
  local before after pods output
  fresh_waste
  scan_now
  output="$(k logs "job/$job")"
  echo "$output"
  [[ "$output" == *"8 problems, up to \$72.84 a month. 8 of 8 checks ran."* ]]
  before="$(scans)"
  scan_now
  after="$(scans)"
  echo "scans before and after a second run: $before, $after"
  ((after == before + 1))

  # A scan without one permission is partial: exit 3, a failed job, no second try.
  job="partial-$(date +%s)"
  k create job "$job" --from=cronjob/spendsweep-nightly --dry-run=client -o json \
    | jq '.spec.template.spec.containers[0] |= (.image = "spendsweep-mock:dev"
        | .command = ["python", "scripts/without.py", "DescribeAddresses"])' \
    | k apply -f - >/dev/null
  expect "$job" Failed
  pods="$(k get pods -l "job-name=$job" -o json)"
  echo "partial scan: $(jq '.items | length' <<<"$pods") pod, exit code $(
    jq '.items[0].status.containerStatuses[0].state.terminated.exitCode' <<<"$pods"
  )"
  jq -e '(.items | length) == 1
    and .items[0].status.containerStatuses[0].state.terminated.exitCode == 3' <<<"$pods" >/dev/null
  (($(scans) == after + 1))
  echo "kind: OK"
}

case "${1:-}" in
  up) up ;;
  demo)
    need_cluster
    demo
    ;;
  test)
    need_cluster
    test_cluster
    ;;
  down) kind delete cluster --name "$cluster" ;;
  *)
    echo "usage: $0 up | demo | test | down" >&2
    exit 2
    ;;
esac
