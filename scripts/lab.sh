#!/usr/bin/env bash
# Waste and look-alikes on REAL AWS, in your own account. It costs money until `down`.
# Usage: ./scripts/lab.sh up | record | status | report | env | down | roles-down
#   up       show the plan and the cost, ask, then build
#   record   save the inventory again, if `up` was killed before it could; `down` needs it
#   status   list everything that exists; prints nothing when all is gone
#   report   scan, compare with what was planted, write docs/accuracy.md
#   env      print the lines that point `spendsweep` at the lab
#   down     delete everything, also backups and restored disks, then prove it
#   roles-down  delete the two roles too, after `down` and `nightly.sh off`
# Settings: LAB_COSTLY=true adds a NAT gateway and a load balancer.
set -euo pipefail
cd "$(dirname "$0")/.."

# shellcheck source=scripts/signin.sh
source scripts/signin.sh

readonly settings="$dir/spendsweep.toml"

# No lab yet, or an older one that Terraform has deleted. A lost state is not proof.
nothing_built() {
  local state=infra/lab/terraform.tfstate
  if [[ -e "$state" ]]; then
    [[ "$(jq '.resources | length' "$state")" == 0 ]]
  else
    [[ ! -e "$settings" ]]
  fi
}

lab_identity() {
  local current saved
  current="$(aws sts get-caller-identity --query Account --output text)"
  [[ "$current" =~ ^[0-9]{12}$ ]] || stop "invalid AWS account"
  if [[ ! -e "$dir/identity" ]]; then
    if [[ "$1" != up ]] || ! nothing_built; then
      stop "missing lab identity; review existing resources manually"
    fi
    if [[ -e "$settings" ]]; then
      echo "An older lab was here. Terraform has nothing left of it, but look in EC2 for snapshots"
      echo "tagged project=spendsweep-lab or spendsweep-backup-of. This script leaves them alone."
    fi
    (umask 077; set -C; printf '%s %s\n' "$current" "$(tr -d '-' </proc/sys/kernel/random/uuid)" >"$dir/identity")
  fi
  read -r saved TF_VAR_lab_id <"$dir/identity"
  [[ "$current" == "$saved" && "$TF_VAR_lab_id" =~ ^[a-f0-9]{32}$ ]] ||
    stop "wrong AWS account or invalid lab identity"
  export TF_VAR_expected_account="$saved" TF_VAR_lab_id
}

use_lab() {
  export SPENDSWEEP_CONFIG="$settings" SPENDSWEEP_DB="$dir/lab.db"
}

lab_py() {
  uv run --no-sync python scripts/lab.py "$@"
}

# The lab settings, with this account and its two roles instead of the mock's
write_settings() {
  local account scanner fixer
  account="$(tf roles output -raw account_id)"
  scanner="$(tf roles output -raw scanner_role_arn)"
  fixer="$(tf roles output -raw fixer_role_arn)"
  sed "/^fixer_role_arn = /d; s|^allowed_account_ids = .*|allowed_account_ids = [\"$account\"]\nscanner_role_arn = \"$scanner\"\nfixer_role_arn = \"$fixer\"|" \
    spendsweep.lab.toml >"$settings"
}

case "${1:-}" in
  up)
    sign_in
    lab_identity up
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
    tf roles apply -input=false "$dir/roles.tfplan"
    write_settings
    trap 'echo "lab: stopped halfway. Run: bash scripts/lab.sh down" >&2' ERR
    code=0
    tf lab apply -input=false "$dir/lab.tfplan" || code=$?
    # Also after a failed build: `down` deletes only what is in this inventory.
    tf lab show -json | lab_py record
    if ((code != 0)); then
      stop "Terraform stopped halfway, and what it built costs money. Run: bash scripts/lab.sh down"
    fi
    rm -f "$dir/roles.tfplan" "$dir/lab.tfplan"
    tf lab output -json planted >"$dir/planted.json"
    lab_py plant
    echo
    echo "Built at $(date '+%H:%M %Z'). Wait until $(date -d '+75 minutes' '+%H:%M %Z'), then: make lab-report"
    echo "Do not sign in to the idle server before that. Start-up work and SSH count as activity."
    ;;
  record)
    sign_in
    lab_identity record
    tf lab show -json | lab_py record
    echo "lab: inventory saved. Compare it with the AWS console, then run: bash scripts/lab.sh down"
    ;;
  status)
    sign_in
    lab_identity status
    lab_py status
    ;;
  report)
    sign_in
    lab_identity report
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
    lab_identity down
    tf lab init -input=false >/dev/null
    plan="$dir/destroy.tfplan"
    tf lab plan -destroy -input=false -out="$plan"
    tf lab show -json "$plan" | lab_py preview
    read -r -p "Type destroy $TF_VAR_expected_account $TF_VAR_lab_id to apply this plan: " answer
    [[ "$answer" == "destroy $TF_VAR_expected_account $TF_VAR_lab_id" ]] || stop "cancelled"
    tf lab apply -input=false "$plan"
    lab_py clean
    rm -f "$plan"
    echo "lab: nothing is left. The two roles stay; they are free."
    ;;
  roles-down)
    sign_in
    for part in oidc lab; do # both use the roles
      state="infra/$part/terraform.tfstate"
      if [[ -f "$state" && "$(jq '.resources | length' "$state")" != 0 ]]; then
        stop "$part still exists; run 'make nightly-off' and 'make lab-down' first"
      fi
    done
    tf roles init -input=false >/dev/null
    [[ "$(tf roles output -raw account_id)" == "$(aws sts get-caller-identity --query Account --output text)" ]] ||
      stop "the active account differs from the roles inventory"
    tf roles destroy
    ;;
  *)
    echo "usage: $0 up | record | status | report | env | down | roles-down" >&2
    exit 2
    ;;
esac
