#!/usr/bin/env bash
set -euo pipefail
project=$(cd -- "$(dirname -- "$0")/.." && pwd)
temp=$(mktemp -d)
trap 'chmod -R u+w -- "$temp"; rm -rf -- "$temp"' EXIT
export RUNNER_TEMP="$temp" SOURCE_DIR="$temp/work/source" GITHUB_STEP_SUMMARY="$temp/summary"
export GITHUB_SHA GITHUB_RUN_ID=101 GITHUB_RUN_ATTEMPT=1 CACHE_KEY PRIOR_SHA PRIOR_RUN_ID PRIOR_ATTEMPT
GITHUB_SHA=$(printf 'a%.0s' {1..40})
CACHE_KEY=$(printf 'b%.0s' {1..64})
PRIOR_SHA=$GITHUB_SHA PRIOR_RUN_ID=$GITHUB_RUN_ID PRIOR_ATTEMPT=1
stage() { "$BASH" "$project/scripts/stage-state.sh" "$@"; }
mkdir -p "$SOURCE_DIR"
cd -- "$SOURCE_DIR"
git init -q
git -c user.name=test -c user.email=test@example.invalid commit -q --allow-empty -m fixture

mkdir -p files/etc/uci-defaults staging_dir/toolchain-test/bin build_dir/target-test/linux-x86_64/linux-6.12
printf 'release A\n' > .terry-source-versions
printf 'x86\n' > .config
printf '{}\n' > .terry-package-inputs.json
printf 'old WAN\n' > files/etc/uci-defaults/network
ln -s "$(type -P true)" staging_dir/toolchain-test/bin/x86_64-openwrt-linux-musl-gcc
for abi in .vermagic .config Module.symvers; do
    echo abi > "build_dir/target-test/linux-x86_64/linux-6.12/$abi"
done
mkdir dl
echo linux > dl/linux-6.12.tar.xz
stage pack toolchain
mv -- "$temp/state.tar.zst" "$temp/base.tar.zst"
printf 'release B\n' > .terry-source-versions
printf 'new WAN\n' > files/etc/uci-defaults/network
stage pack source
mv -- "$temp/state.tar.zst" "$temp/source.tar.zst"
source_mtime=$(stat -c %Y files/etc/uci-defaults/network)
[[ $source_mtime == "$(git log -1 --format=%ct HEAD)" ]]

cd -- "$temp"
mv "$SOURCE_DIR" "$temp/original"
stage apply source "$temp/source.tar.zst"
test ! -e "$SOURCE_DIR/staging_dir"
test ! -e "$SOURCE_DIR/dl"
[[ $(stat -c %Y "$SOURCE_DIR/files/etc/uci-defaults/network") == "$source_mtime" ]]
# Explicit incompatibility is the sole reason to rebuild after a probe.
rc=0
PRIOR_RUN_ID=999 stage probe toolchain "$temp/base.tar.zst" 2>/dev/null || rc=$?
[[ $rc == 65 ]]
rc=0
stage probe llvm "$temp/base.tar.zst" 2>/dev/null || rc=$?
[[ $rc == 65 ]]
# Neither extraction failures (including a full disk) nor marker read errors
# should be converted into a failed validation and trigger a compilation.
mkdir "$temp/stubs"
for command in tar cmp; do
    printf '#!/bin/sh\nexit 65\n' > "$temp/stubs/$command"
    chmod +x "$temp/stubs/$command"
    rc=0
    PATH="$temp/stubs:$PATH" stage probe toolchain "$temp/base.tar.zst" 2>/dev/null || rc=$?
    [[ $rc != 0 && $rc != 65 ]]
    rm -- "$temp/stubs/$command"
done
test ! -e "$SOURCE_DIR/build_dir"
stage probe toolchain "$temp/base.tar.zst"
test ! -e "$SOURCE_DIR/build_dir"
stage apply toolchain "$temp/base.tar.zst"
grep -qx 'release B' "$SOURCE_DIR/.terry-source-versions"
grep -qx 'new WAN' "$SOURCE_DIR/files/etc/uci-defaults/network"
grep -qx abi "$SOURCE_DIR/build_dir/target-test/linux-x86_64/linux-6.12/.vermagic"
if stage apply source "$temp/source.tar.zst"; then exit 1; fi
echo 'Current sources and overlay survive restoration of compatible compiler outputs.'
