#!/usr/bin/env bash
set -euo pipefail

source_dir=${1:?Expected the freshly configured source directory}
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd -- "$source_dir"
[[ -s .config && -s .terry-source-versions ]] || { echo 'Missing resolved checkpoint inputs.' >&2; exit 1; }

# Git tree entries include paths, modes and blob identities, but no untracked local credentials.
inputs=(
    configs files scripts/prepare-source.sh scripts/configure-firmware.sh scripts/build-rust-stage.sh
    scripts/checkpoint-key.sh scripts/restore-base-checkpoint.sh scripts/rebind-checkpoint.sh
    .github/actions/runner-setup .github/actions/save-state .github/actions/restore-state
    .github/workflows/toolchain.yml .github/workflows/rust.yml
)
{
    printf 'checkpoint-v1\0%s\0%s\0%s\0%s\0' "${RUNNER_OS:-}" "${RUNNER_ARCH:-}" "${ImageOS:-}" "${ImageVersion:-}"
    # This first-boot file is refreshed from the new tree on every restore.
    git -C "$project" ls-tree --full-tree -rz HEAD -- "${inputs[@]}" |
        while IFS= read -r -d '' entry; do
            if [[ ${entry#*$'\t'} != files/etc/uci-defaults/zz-terry-network-defaults ]]; then
                printf '%s\0' "$entry"
            fi
        done || exit 1
    b2sum -l 256 -- .config .terry-source-versions
} | b2sum -l 256 | cut -d ' ' -f 1
