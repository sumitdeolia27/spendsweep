#!/usr/bin/env bash
# Installs kind and kubectl into ~/.local/bin, and jq with apt (which asks for your password).
# Each download must match its published checksum before it is used.
set -euo pipefail

readonly bin="$HOME/.local/bin"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

# get NAME URL SHA256
get() {
  curl -fsSL -o "$work/$1" "$2"
  echo "$3  $work/$1" | sha256sum --check --quiet
  mkdir -p "$bin"
  install -m 755 "$work/$1" "$bin/$1"
  echo "installed $1"
}

if [[ "$(uname -m)" != x86_64 ]]; then
  echo "install-kind: only for x86_64" >&2
  exit 1
fi
get kind https://github.com/kubernetes-sigs/kind/releases/download/v0.33.0/kind-linux-amd64 \
  aee6151561422756b764a4ae28e7f44cda5af5a9eead3cc9985112b1de8d8e0d
get kubectl https://dl.k8s.io/release/v1.38.0/bin/linux/amd64/kubectl \
  1926169e7cc6b4db41157ea544fb523ef2bf610602d2685839e5628fea9c6cdd
command -v jq >/dev/null || sudo apt-get install -y jq
