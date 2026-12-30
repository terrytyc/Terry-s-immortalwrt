#!/usr/bin/env bash
set -euo pipefail

# OpenWrt fetches the sources required by prepare. Package sources are fetched on their own runner.
make -C "${SOURCE_DIR:?}" -j"$(nproc)" prepare V=s
