#!/usr/bin/env bash
set -euo pipefail

source_dir=${SOURCE_DIR:?Expected the prepared ImmortalWrt source directory}
df -h "$source_dir"
shopt -s nullglob
target_stamps=("$source_dir"/staging_dir/target-*/stamp)
(( ${#target_stamps[@]} == 1 ))
# This prerequisite includes the package cleanup step and writes the completion stamp used by image assembly.
make -C "$source_dir" -j"$(nproc)" "${target_stamps[0]}/.package_compile" V=s
