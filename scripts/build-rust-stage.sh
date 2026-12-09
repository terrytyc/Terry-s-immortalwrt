#!/usr/bin/env bash
set -euo pipefail

stage=${1:?Usage: build-rust-stage.sh llvm|configure|rust}
cd -- "${SOURCE_DIR:?Set SOURCE_DIR to the restored build tree}"
rust_target=package/feeds/packages/rust/host
host_triple=x86_64-unknown-linux-gnu

case "$stage" in
    llvm|configure) make -j"$(nproc)" "$rust_target/configure" V=s ;;
    rust) ;;
    *) printf 'Unknown Rust stage: %s\n' "$stage" >&2; exit 2 ;;
esac

shopt -s nullglob
rust_dirs=(build_dir/target-*/host/rustc-*-src)
if (( ${#rust_dirs[@]} != 1 )); then
    printf 'Expected exactly one prepared Rust source directory.\n' >&2
    exit 1
fi
rust_dir=${rust_dirs[0]}
test -f "$rust_dir/.configured"

if [[ "$stage" == configure ]]; then
    exit 0
fi

llvm="$rust_dir/build/$host_triple/llvm"
archive="${RUNNER_TEMP:?Set RUNNER_TEMP to the archive staging directory}/state.tar.zst"

if [[ "$stage" == llvm ]]; then
    (
        # This standalone bootstrap needs the same tools that OpenWrt exports to package builds.
        target_dirs=("$SOURCE_DIR"/staging_dir/target-*)
        cross_bins=("$SOURCE_DIR"/staging_dir/toolchain-*/bin)
        if (( ${#target_dirs[@]} != 1 || ${#cross_bins[@]} != 1 )); then
            printf 'Expected one restored target sysroot and cross-toolchain.\n' >&2
            exit 1
        fi
        export STAGING_DIR="${target_dirs[0]}"
        export STAGING_DIR_HOST="$SOURCE_DIR/staging_dir/host"
        export STAGING_DIR_HOSTPKG="$SOURCE_DIR/staging_dir/hostpkg"
        export PATH="$STAGING_DIR/host/bin:$STAGING_DIR_HOSTPKG/bin:${cross_bins[0]}:$STAGING_DIR_HOST/bin:$PATH"
        x86_64-openwrt-linux-musl-gcc --version
        x86_64-openwrt-linux-musl-g++ --version
        cd -- "$rust_dir"
        CARGO_HOME="$SOURCE_DIR/dl/cargo" python3 x.py --ci false \
            --build-dir "$PWD/build" build src/llvm-project
    )
fi

test -s "$llvm/.llvm-stamp"
test -f "$llvm/lib/cmake/llvm/LLVMConfig.cmake"
"$llvm/bin/llvm-config" --version

if [[ "$stage" == llvm ]]; then
    # Carry the installed LLVM and its bootstrap stamp, without the CMake object tree.
    tar --format=posix --exclude="$llvm/build" -cf - -- .terry-build-origin "$llvm" | zstd -T2 -3 -o "$archive"
    exit 0
fi

make -j"$(nproc)" "$rust_target/compile" V=s

rust_prefixes=(staging_dir/target-*/host/bin/rustc)
if (( ${#rust_prefixes[@]} != 1 )); then
    printf 'Expected exactly one installed host Rust compiler.\n' >&2
    exit 1
fi
rustc=${rust_prefixes[0]}
prefix=${rustc%/bin/rustc}
"$rustc" --version
"$prefix/bin/cargo" --version
for triple in "$host_triple" x86_64-unknown-linux-musl; do
    stdlib=$("$rustc" --print target-libdir --target "$triple")
    std_rlibs=("$stdlib"/libstd-*.rlib)
    if (( ${#std_rlibs[@]} == 0 )); then
        printf 'The installed Rust toolchain lacks std for %s.\n' "$triple" >&2
        exit 1
    fi
done

test -f "$rust_dir/.built"
test -f staging_dir/hostpkg/stamp/.rust_installed
prepared=("$rust_dir"/.prepared*)
if (( ${#prepared[@]} == 0 )); then
    printf 'The completed Rust build is missing its prepare stamp.\n' >&2
    exit 1
fi

tar --format=posix -cf - -- .terry-build-origin "$prefix" "${prepared[@]}" "$rust_dir/.configured" \
    "$rust_dir/.built" staging_dir/hostpkg/stamp/.rust_installed | zstd -T2 -3 -o "$archive"
