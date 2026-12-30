#!/usr/bin/env bash
set -euo pipefail
exec python3 "$(dirname -- "$0")/checkpoint-inputs.py" "${1:?Expected a freshly configured ImmortalWrt checkout}"
