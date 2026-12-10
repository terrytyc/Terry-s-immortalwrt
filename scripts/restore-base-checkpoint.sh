#!/usr/bin/env bash
set -euo pipefail

archive=${1:?Expected a downloaded checkpoint archive}
[[ -s $archive && -d $SOURCE_DIR && $CACHE_KEY =~ ^[0-9a-f]{64}$ ]]
work=$(mktemp -d -- "$(dirname "$SOURCE_DIR")/restore.XXXXXXXX")
cleanup() {
    # Some upstream source/cache directories are read-only.
    chmod -R u+w -- "$work" 2>/dev/null || true
    rm -rf -- "$work"
}
trap cleanup EXIT
tree="$work/tree"
mkdir "$tree"
tar --zstd -xf "$archive" -C "$tree"
printf '%s\n' "$SOURCE_DIR" "$PRIOR_SHA" "$PRIOR_RUN_ID" | cmp -s - "$tree/.terry-build-origin"
if [[ $LEGACY != true ]]; then
    printf '%s\n' "$CACHE_KEY" | cmp -s - "$tree/.terry-checkpoint-key"
fi
for file in .config .terry-source-versions; do
    if ! cmp -s -- "$SOURCE_DIR/$file" "$tree/$file"; then
        echo "Checkpoint differs from the freshly resolved $file; compiling from source."
        exit 1
    fi
done
test ! -e "$tree/files/etc/uci-defaults/99-terry-pppoe-local"
shopt -s nullglob
compilers=("$tree"/staging_dir/toolchain-*/bin/x86_64-openwrt-linux-musl-gcc)
(( ${#compilers[@]} == 1 ))
"${compilers[0]}" --version >/dev/null

# The first-boot network policy is applied at image assembly, after the cached build stages.
overlay=files/etc/uci-defaults/zz-terry-network-defaults
[[ -f "$SOURCE_DIR/$overlay" && ! -L "$SOURCE_DIR/$overlay" ]]
[[ $(realpath -m -- "$tree/$overlay") == "$(realpath -- "$tree")/$overlay" ]]
install -D -T -m 0644 -- "$SOURCE_DIR/$overlay" "$tree/$overlay"

# Swap only after all checks pass, on the same filesystem and at the original build path.
mv -- "$SOURCE_DIR" "$work/fresh"
if ! mv -- "$tree" "$SOURCE_DIR"; then
    mv -- "$work/fresh" "$SOURCE_DIR"
    exit 1
fi
echo "基础工具链与内核已复用，来源运行 $PRIOR_RUN_ID。" >> "$GITHUB_STEP_SUMMARY"
