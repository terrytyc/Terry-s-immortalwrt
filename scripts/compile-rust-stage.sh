#!/usr/bin/env bash
set -euo pipefail

make -C "${SOURCE_DIR:?}" -j"$(nproc)" package/feeds/packages/rust/host/compile V=s
