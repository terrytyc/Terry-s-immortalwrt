#!/usr/bin/env bash
# Runs once before compilation. Tests that need an installed rootfs stay in assembly.
set -euo pipefail
cd "$(dirname -- "$0")/.."
export BUSYBOX="${BUSYBOX:-busybox}"
for script in files/etc/uci-defaults/* files/etc/init.d/terry_* .agents/skills/terry-immortalwrt/restore/{etc/uci-defaults/*,etc/init.d/*,usr/libexec/*} \
              files/etc/board.d/* files/usr/sbin/terry-passwall-feed \
              files/lib/preinit/* files/lib/apk/commit_hooks.d/* scripts/check-guest-defaults.sh; do
    "$BUSYBOX" ash -n "$script"
done
for script in scripts/*.sh tests/*.sh; do
    bash -n "$script"
done
# Isolate environment variables, working directories and Python module caches.
for suite in tests/test_*.py; do
    echo "Checking $suite"
    # Discover the cases even when the file has no unittest.main() entry point.
    "${PYTHON:-python3}" -B -m unittest discover -s tests -p "${suite##*/}"
done
bash tests/stage-state.sh
for suite in tests/test_*.lua; do
    lua5.1 "$suite"
done
node tests/test_apk_plan.js
node tests/test_oaf_polling.js
node tests/test_onliner.js
node tests/test_terry_performance.js
