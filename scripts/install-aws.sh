#!/usr/bin/env bash
# Installs Terraform and the AWS CLI for you alone, in ~/.local. If unzip is missing, it is
# installed with apt, which asks for your password.
# Each download must match its checksum before it is used. The one of the AWS CLI was taken from a
# file whose signature by AWS (key A6310ACC4672475C) was checked.
set -euo pipefail

readonly bin="$HOME/.local/bin"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# get NAME URL SHA256
get() {
  curl -fsSL -o "$work/$1.zip" "$2"
  echo "$3  $work/$1.zip" | sha256sum --check --quiet
  unzip -q "$work/$1.zip" -d "$work/$1"
}

if [[ "$(uname -m)" != x86_64 ]]; then
  echo "install-aws: only for x86_64" >&2
  exit 1
fi
command -v unzip >/dev/null || sudo apt-get install -y unzip
mkdir -p "$bin"
get terraform https://releases.hashicorp.com/terraform/1.17.3/terraform_1.17.3_linux_amd64.zip \
  c020da3e2b9e6ab1484119034bfe4233aa2b1669fc10e2455edded020ccd0510
install -m 755 "$work/terraform/terraform" "$bin/terraform"
echo "installed terraform"
get aws https://awscli.amazonaws.com/awscli-exe-linux-x86_64-2.44.9.zip \
  a3284927f97774184de34af867452165dcd6382fdfce8a01fb9759acfbad08b7
"$work/aws/aws/install" --install-dir "$HOME/.local/aws-cli" --bin-dir "$bin" --update >/dev/null
echo "installed aws"
