#!/usr/bin/env bash
# Installs Node into ~/.local/node, to build the dashboard. No password needed.
# The download must match its published checksum before it is used.
set -euo pipefail

readonly version=v24.24.0
readonly sum=e18f625c59096773a08eabc889e41a9b44a265478ca3ad36441b66f8216dde17
readonly name="node-$version-linux-x64"
work="$(mktemp -d)"
trap 'rm -rf "$work"' EXIT

if [[ "$(uname -m)" != x86_64 ]]; then
  echo "install-node: only for x86_64" >&2
  exit 1
fi
curl -fsSL -o "$work/node.tar.xz" "https://nodejs.org/dist/$version/$name.tar.xz"
echo "$sum  $work/node.tar.xz" | sha256sum --check --quiet
tar -xJf "$work/node.tar.xz" -C "$work"
mkdir -p "$HOME/.local/bin"
rm -rf "$HOME/.local/node"
mv "$work/$name" "$HOME/.local/node"
ln -sf "$HOME/.local/node/bin/"{node,npm,npx} "$HOME/.local/bin/"
echo "installed node $version"
