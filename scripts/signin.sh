# shellcheck shell=bash
# Shared by the scripts that use real AWS. Not run by itself. They start in the project folder.

readonly dir="$PWD/.lab"

stop() {
  echo "$(basename "$0" .sh): $*" >&2
  exit 1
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
