#!/bin/bash
# Oracle: replace the buggy tree with the reference fixed tree from the public v1.0.0 release.
set -euo pipefail

tmp="$(mktemp -d)"
curl -fsSL -o "$tmp/asset.tar" "{{ASSET_URL}}"
echo "{{ASSET_SHA256}}  $tmp/asset.tar" | sha256sum -c -
tar -xf "$tmp/asset.tar" -C "$tmp"
echo "{{FIXED_SHA256}}  $tmp/fixed.tar.gz" | sha256sum -c -

cd /workspace/repo
find . -mindepth 1 -maxdepth 1 ! -name .git -exec rm -rf {} +
tar -xzf "$tmp/fixed.tar.gz" -C /workspace/repo
rm -rf "$tmp"
echo "Applied reference fix {{FIXED_REVISION}}"
