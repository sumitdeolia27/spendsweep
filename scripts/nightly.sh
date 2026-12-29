#!/usr/bin/env bash
# Lets the nightly scan on GitHub read your REAL AWS account, without a stored key. It is free.
# Usage: ./scripts/nightly.sh on | arn | email | off
#   on     show the plan, ask, then trust the main branch of this GitHub repo
#   arn    print the scanner role, to put into the repo's secret (see docs/nightly.md)
#   email  ask for your Gmail address and app password, send a test, then save both on GitHub
#   off    stop trusting GitHub
set -euo pipefail
cd "$(dirname "$0")/.."
# shellcheck source=scripts/signin.sh
source scripts/signin.sh

# subject: this repo's main branch, the way GitHub signs it (SPEC.md, appendix D)
subject() {
  local repo ids
  repo="$(git remote get-url origin | sed -E 's#^.*github\.com[:/]##; s#\.git$##')"
  ids="$(curl -fsS "https://api.github.com/repos/$repo" | jq -er '"\(.owner.id) \(.id)"')" \
    || stop "cannot read $repo on GitHub; it must be public"
  echo "repo:${repo%/*}@${ids% *}/${repo#*/}@${ids#* }:ref:refs/heads/main"
}

# The trust is in the scanner role, so that role changes too.
change_roles() {
  tf roles init -input=false >/dev/null
  tf roles plan -input=false -out="$dir/roles.tfplan"
  if [[ "${1:-}" == ask ]]; then
    ask "Add this trust to the scanner role?"
  fi
  tf roles apply -input=false "$dir/roles.tfplan"
  rm -f "$dir/roles.tfplan"
}

ask() {
  local answer
  read -r -p "$1 Type yes: " answer
  [[ "$answer" == yes ]] || stop "stopped here"
}

# The password goes from your keyboard to Gmail and to GitHub's secrets. No file ever holds it.
set_up_email() {
  local address password
  read -r -p "Your Gmail address: " address
  [[ "$address" == ?*@?*.?* ]] || stop "that is not an email address"
  read -r -s -p "The app password (it stays hidden): " password
  echo
  password="${password//[^a-z]/}" # Google shows it in groups, with spaces between them
  ((${#password} == 16)) || stop "an app password has 16 letters. It is not your normal password"
  SPENDSWEEP_SMTP_URL="smtps://$(printf %s "$address" | jq -sRr @uri):$password@smtp.gmail.com"
  export SPENDSWEEP_SMTP_URL SPENDSWEEP_EMAIL_TO="$address"
  env -u SPENDSWEEP_SLACK_WEBHOOK uv run --no-sync python - <<'PYTHON' \
    || stop "nothing was saved. Make a new app password and try again"
import sys
from spendsweep.notify import NotifyError, send
try:
    print(send("This is a test. The nightly scan will write to this address."))
except NotifyError as error:
    sys.exit(f"nightly: {error}")
PYTHON
  gh secret set SPENDSWEEP_SMTP_URL <<<"$SPENDSWEEP_SMTP_URL"
  gh secret set SPENDSWEEP_EMAIL_TO <<<"$address"
  echo "nightly: saved on GitHub. Look for the test message in your inbox."
}

case "${1:-}" in
  on)
    sign_in
    trusted="$(subject)"
    tf oidc init -input=false >/dev/null
    tf oidc plan -input=false -var "subject=$trusted" -out="$dir/oidc.tfplan"
    echo
    echo "Only this may sign in, and only to read: $trusted"
    ask "Let AWS accept GitHub's sign-in?"
    tf oidc apply -input=false "$dir/oidc.tfplan"
    rm -f "$dir/oidc.tfplan"
    change_roles ask
    echo "nightly: AWS is ready. Next: docs/nightly.md, step 2"
    ;;
  arn)
    sign_in
    tf roles output -raw scanner_role_arn
    ;;
  email)
    set_up_email
    ;;
  off)
    sign_in
    tf oidc init -input=false >/dev/null
    tf oidc destroy -input=false -auto-approve -var "subject=$(subject)"
    change_roles
    echo "nightly: GitHub can no longer sign in"
    ;;
  *)
    echo "usage: $0 on | arn | email | off" >&2
    exit 2
    ;;
esac
