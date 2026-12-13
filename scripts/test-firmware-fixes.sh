#!/usr/bin/env bash
# Runs once before compilation. Tests that need an installed rootfs stay in assembly.
set -euo pipefail
cd "$(dirname -- "$0")/.."
export BUSYBOX="${BUSYBOX:-$(command -v busybox)}"
for script in files/etc/uci-defaults/* files/etc/init.d/terry_* scripts/check-guest-defaults.sh; do
    "$BUSYBOX" ash -n "$script"
done
for suite in firstboot_network provision_pppoe normalize_image_gpt nlbwmon_boot \
             luci_patch_files luci_fixes patch_nlbwmon patch_package_manager \
             terry_performance prefer_stable_apks third_party_releases; do
    echo "Checking $suite"
    python3 -B "tests/test_$suite.py"
done
lua5.1 tests/test_luci_fixes.lua
node tests/test_onliner.js
node tests/test_terry_performance.js
