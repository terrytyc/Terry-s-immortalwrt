#!/usr/bin/env bash
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
export SOURCE_DIR="$fixture/fresh" PRIOR_SHA=abc PRIOR_RUN_ID=123 LEGACY=false
export GITHUB_STEP_SUMMARY="$fixture/summary"
export CACHE_KEY=aaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaaa
tree="$fixture/previous"
mkdir -p "$SOURCE_DIR" "$tree/staging_dir/toolchain-test/bin"
printf '%s\n' "$SOURCE_DIR" "$PRIOR_SHA" "$PRIOR_RUN_ID" > "$tree/.terry-build-origin"
echo "$CACHE_KEY" > "$tree/.terry-checkpoint-key"
printf '#!/bin/sh\nexit 0\n' > "$tree/staging_dir/toolchain-test/bin/x86_64-openwrt-linux-musl-gcc"
chmod +x "$tree/staging_dir/toolchain-test/bin/x86_64-openwrt-linux-musl-gcc"
echo old > "$tree/.config"
echo unchanged > "$tree/.terry-source-versions"
cp "$tree/.terry-source-versions" "$SOURCE_DIR/"
touch "$SOURCE_DIR/fresh-only"
tar --zstd -cf "$fixture/state.tar.zst" -C "$tree" .
restore() { "$BASH" "$project/scripts/restore-base-checkpoint.sh" "$fixture/state.tar.zst"; }

echo new > "$SOURCE_DIR/.config"
if restore; then exit 1; fi
test -f "$SOURCE_DIR/fresh-only"
cp "$tree/.config" "$SOURCE_DIR/"
echo newer > "$SOURCE_DIR/.terry-source-versions"
if restore; then exit 1; fi
test -f "$SOURCE_DIR/fresh-only"
cp "$tree/.terry-source-versions" "$SOURCE_DIR/"
if PRIOR_RUN_ID=999 restore; then exit 1; fi
test -f "$SOURCE_DIR/fresh-only"
restore
test ! -e "$SOURCE_DIR/fresh-only"
test -s "$SOURCE_DIR/.terry-build-origin"
