#!/usr/bin/env bash
# Waste and look-alikes on REAL AWS, in your own account. It costs money until `down`.
# Usage: ./scripts/lab.sh up | status | report | env | down
#   up       show the plan and the cost, ask, then build
#   status   list everything that exists; prints nothing when all is gone
#   report   scan, compare with what was planted, write docs/accuracy.md
#   env      print the lines that point `spendsweep` at the lab
#   down     delete everything, also backups and restored disks, then prove it
# Settings: LAB_COSTLY=true adds a NAT gateway and a load balancer.
set -euo pipefail
cd "$(dirname "$0")/.."

readonly dir="$PWD/.lab"
readonly settings="$dir/spendsweep.toml"

stop() {
  echo "lab: $*" >&2
  exit 1
}

use_lab() {
  export SPENDSWEEP_CONFIG="$settings" SPENDSWEEP_DB="$dir/lab.db"
}

lab_py() {
  uv run --no-sync python scripts/lab.py "$@"
}

# Terraform cannot read an `aws login` session itself, so it asks the AWS CLI for the keys.
# https://docs.aws.amazon.com/cli/latest/userguide/cli-configure-sign-in.html
tf() {
  local part="$1"
  shift
  AWS_CONFIG_FILE="$dir/aws-config" AWS_PROFILE=lab AWS_SDK_LOAD_CONFIG=1 \
    terraform -chdir="infra/$part" "$@"
}

sign_in() {
  local arn
  if [[ -n "${AWS_ENDPOINT_URL:-}" ]]; then
    stop "AWS_ENDPOINT_URL is set, so this is not real AWS. Unset it first."
  fi
  export AWS_REGION=ap-south-1 AWS_PAGER=""
  arn="$(aws sts get-caller-identity --query Arn --output text)" || stop "run 'aws login' first"
  [[ "$arn" != *:root ]] || stop "you are signed in as root. Use an IAM user: see docs/lab.md"
  mkdir -p "$dir"
  cat >"$dir/aws-config" <<CONFIG
[profile lab]
region = ap-south-1
credential_process = env AWS_CONFIG_FILE="${AWS_CONFIG_FILE:-$HOME/.aws/config}" aws configure export-credentials --profile ${AWS_PROFILE:-default} --format process
CONFIG
}

# The lab settings, with this account and its two roles instead of the mock's
write_settings() {
  local account scanner fixer
  account="$(tf roles output -raw account_id)"
  scanner="$(tf roles output -raw scanner_role_arn)"
  fixer="$(tf roles output -raw fixer_role_arn)"
  sed "s|^allowed_account_ids = .*|allowed_account_ids = [\"$account\"]\nscanner_role_arn = \"$scanner\"\nfixer_role_arn = \"$fixer\"|" \
    spendsweep.lab.toml >"$settings"
}

case "${1:-}" in
  up)
    sign_in
    for part in roles lab; do
      tf "$part" init -input=false >/dev/null
    done
    tf roles plan -input=false -out="$dir/roles.tfplan"
    tf lab plan -input=false -var "enable_costly=${LAB_COSTLY:-false}" -out="$dir/lab.tfplan"
    echo
    echo "Cost with 18% GST: about ₹4 an hour, ₹13 for three hours, ₹100 a day, ₹3,100 a month."
    if [[ "${LAB_COSTLY:-false}" == true ]]; then
      echo "The NAT gateway and the load balancer add about ₹10 an hour."
    fi
    echo "It costs money until you run: bash scripts/lab.sh down"
    read -r -p "Build this in your real AWS account? Type yes: " answer
    [[ "$answer" == yes ]] || stop "nothing was built"
    trap 'echo "lab: stopped halfway. Run: bash scripts/lab.sh down" >&2' ERR
    tf roles apply -input=false "$dir/roles.tfplan"
    write_settings
    tf lab apply -input=false "$dir/lab.tfplan"
    rm -f "$dir/roles.tfplan" "$dir/lab.tfplan"
    lab_py plant
    echo
    echo "Built at $(date '+%H:%M %Z'). Wait until $(date -d '+75 minutes' '+%H:%M %Z'), then: make lab-report"
    echo "Do not sign in to the idle server before that. Start-up work and SSH count as activity."
    ;;
  status)
    sign_in
    lab_py status
    ;;
  report)
    sign_in
    use_lab
    [[ -f "$settings" ]] || stop "no lab yet; run: bash scripts/lab.sh up"
    code=0
    uv run --no-sync spendsweep scan --format json --output "$dir/scan.json" || code=$?
    ((code == 0 || code == 3)) || exit "$code" # 3: a check failed, and the report says which
    uv run --no-sync spendsweep show
    tf lab output -json planted >"$dir/planted.json"
    lab_py report "$dir/planted.json" "$dir/scan.json"
    ;;
  env)
    use_lab
    printf 'export %s=%q\n' SPENDSWEEP_CONFIG "$SPENDSWEEP_CONFIG" SPENDSWEEP_DB "$SPENDSWEEP_DB"
    ;;
  down)
    sign_in
    lab_py remember
    tf lab init -input=false >/dev/null
    tf lab destroy -input=false -auto-approve
    lab_py clean
    echo "lab: nothing is left. The two roles stay; they are free."
    ;;
  *)
    echo "usage: $0 up | status | report | env | down" >&2
    exit 2
    ;;
esac
