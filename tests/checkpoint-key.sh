#!/usr/bin/env bash
set -euo pipefail

project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
fixture=$(mktemp -d)
trap 'rm -rf -- "$fixture"' EXIT
cd -- "$fixture"
git init -q
git config core.autocrlf false
git config user.name "Checkpoint test"
git config user.email "test@example.invalid"
mkdir -p scripts configs source files/etc/uci-defaults
cp "$project/scripts/checkpoint-key.sh" scripts/
printf 'CONFIG_TARGET_x86=y\n' > configs/x86-64.config
cp configs/x86-64.config source/.config
printf 'test repo v1\n' > source/.terry-source-versions
overlay=files/etc/uci-defaults/zz-terry-network-defaults
echo original > "$overlay"
git add scripts configs "$overlay"
git commit -qm initial
key() { "$BASH" scripts/checkpoint-key.sh "$fixture/source"; }

initial=$(key)
[[ $initial =~ ^[0-9a-f]{64}$ && $(key) == "$initial" ]]
printf 'delivery name change\n' > scripts/collect-firmware.sh
git add scripts/collect-firmware.sh
git commit -qm delivery
printf 'local fixture only\n' > files/etc/uci-defaults/99-terry-pppoe-local
[[ $(key) == "$initial" ]]
[[ $(ImageVersion="different-${ImageVersion:-}" key) != "$initial" ]]

printf 'test repo v2\n' > source/.terry-source-versions
[[ $(key) != "$initial" ]]
printf 'test repo v1\n' > source/.terry-source-versions
printf 'CONFIG_TARGET_x86_64=y\n' >> source/.config
[[ $(key) != "$initial" ]]
cp configs/x86-64.config source/.config
printf 'CONFIG_NEW=y\n' >> configs/x86-64.config
git add configs/x86-64.config
git commit -qm seed
[[ $(key) != "$initial" ]]
with_seed=$(key)
echo updated > "$overlay"
git add "$overlay"
git commit -qm runtime-policy
[[ $(key) == "$with_seed" ]]
echo other > "$overlay-extra"
git add "$overlay-extra"
git commit -qm other-overlay
[[ $(key) != "$with_seed" ]]
rm source/.config
if key >/dev/null 2>&1; then exit 1; fi
echo 'Sources, configuration, runner and other overlays affect the key; delivery, local credentials and the refreshed network policy preserve it.'
