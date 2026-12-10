#!/usr/bin/env bash
set -euo pipefail
shopt -s nullglob

stage=${1:?Expected rust or llvm}
[[ $stage == rust || $stage == llvm ]]
work="${RUNNER_TEMP:?}/prior-$stage"
archive="$work/state.tar.zst"
tree="$work/tree"
mkdir -- "$tree"
tar --zstd --quoting-style=literal -tf "$archive" > "$work/members"
tar --zstd -xf "$archive" -C "$tree"
cd -- "$tree"
printf '%s\n' "$SOURCE_DIR" "$PRIOR_SHA" "$PRIOR_RUN_ID" | cmp -s - .terry-build-origin
[[ ! -e files/etc/uci-defaults/99-terry-pppoe-local ]]

dirs=(build_dir/target-*/host/rustc-*-src)
(( ${#dirs[@]} == 1 ))
if [[ $stage == rust ]]; then
    prefixes=(staging_dir/target-*/host)
    (( ${#prefixes[@]} == 1 ))
    prefix=${prefixes[0]}
    test -x "$prefix/bin/rustc"
    test -x "$prefix/bin/cargo"
    test -f staging_dir/hostpkg/stamp/.rust_installed
    test -f "${dirs[0]}/.built"
    test -f "${dirs[0]}/.configured"
    prepared=("${dirs[0]}"/.prepared*)
    (( ${#prepared[@]} > 0 ))
    for triple in x86_64-unknown-linux-gnu x86_64-unknown-linux-musl; do
        libraries=("$prefix/lib/rustlib/$triple/lib"/libstd-*.rlib)
        (( ${#libraries[@]} > 0 ))
    done
else
    llvm="${dirs[0]}/build/x86_64-unknown-linux-gnu/llvm"
    test -s "$llvm/.llvm-stamp"
    test -x "$llvm/bin/llvm-config"
    test -f "$llvm/lib/cmake/llvm/LLVMConfig.cmake"
fi

rm -- "$archive"
printf '%s\n' "$SOURCE_DIR" "$GITHUB_SHA" "$GITHUB_RUN_ID" > .terry-build-origin
# Repack exactly the original members; synthetic parent directory entries can
# change the base toolchain's directory timestamps on the next restore.
tar --format=posix --no-recursion --verbatim-files-from -cf - -T "$work/members" \
    | zstd -T2 -3 -o "$work/rebound.tar.zst"
mv -- "$work/rebound.tar.zst" "$RUNNER_TEMP/state.tar.zst"
cd -- "$RUNNER_TEMP"
chmod -R u+w -- "$work"
rm -rf -- "$work"
printf 'Reused %s from run %s, attempt %s.\n\n' "$stage" "$PRIOR_RUN_ID" "$PRIOR_ATTEMPT" >> "$GITHUB_STEP_SUMMARY"
