#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

cd -- "${SOURCE_DIR:?}"
mode=${1:?Expected configure or llvm}
[[ $mode == llvm || $mode == configure ]]
make -j"$(nproc)" package/feeds/packages/rust/host/configure V=s
[[ $mode == llvm ]] || exit 0

rust_trees=(build_dir/target-*/host/rustc-*-src)
targets=("$SOURCE_DIR"/staging_dir/target-*)
cross_bins=("$SOURCE_DIR"/staging_dir/toolchain-*/bin)
(( ${#rust_trees[@]} == 1 && ${#targets[@]} == 1 && ${#cross_bins[@]} == 1 ))
export STAGING_DIR="${targets[0]}"
export STAGING_DIR_HOST="$SOURCE_DIR/staging_dir/host"
export STAGING_DIR_HOSTPKG="$SOURCE_DIR/staging_dir/hostpkg"
export PATH="$STAGING_DIR/host/bin:$STAGING_DIR_HOSTPKG/bin:${cross_bins[0]}:$STAGING_DIR_HOST/bin:$PATH"
x86_64-openwrt-linux-musl-gcc --version
x86_64-openwrt-linux-musl-g++ --version
cd -- "${rust_trees[0]}"
CARGO_HOME="$SOURCE_DIR/dl/cargo" python3 x.py --ci false --build-dir "$PWD/build" build src/llvm-project
