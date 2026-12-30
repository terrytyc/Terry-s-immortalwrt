#!/usr/bin/env bash
set -euo pipefail

source_dir=${SOURCE_DIR:?Expected the prepared ImmortalWrt source directory}
df -h "$source_dir"
shopt -s nullglob
target_stamps=("$source_dir"/staging_dir/target-*/stamp)
(( ${#target_stamps[@]} == 1 ))
if jq -e '.standalone | length > 0' "$source_dir/.terry-package-inputs.json" >/dev/null &&
   [[ ! -x "$source_dir/staging_dir/host/bin/apk" || ! -x "$source_dir/staging_dir/host/bin/usign" ]]; then
    make -C "$source_dir" -j"$(nproc)" package/system/apk/host/compile package/system/usign/host/compile V=s
fi
# Keep the normal .package_compile cleanup and completion stamp. Only omit
# verified leaf targets from the recursive make's default compile directory list.
python3 "$(dirname -- "$0")/prefer-stable-apks.py" --compile "$source_dir"
