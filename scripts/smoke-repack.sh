#!/usr/bin/env bash
set -euo pipefail
umask 077
image="$RUNNER_TEMP/delivery/immortalwrt-25.12.2-x86-64-generic-ext4-combined-efi.img.gz"
printf '%s  %s\n' b0d4aac379874cb4e4dc8c7a9bd3ab5862e5e5bdb6576eaedd16b5ade8181a86 "$image" | sha256sum --check -
raw="$RUNNER_TEMP/router.img"
set +e
gzip -dcq -- "$image" | dd of="$raw" bs=1M iflag=fullblock conv=sparse status=none
exit_codes=("${PIPESTATUS[@]}")
set -e
(( (exit_codes[0] == 0 || exit_codes[0] == 2) && exit_codes[1] == 0 ))

read -r offset length < <(python3 - "$raw" <<'PY'
import struct, sys
with open(sys.argv[1], "rb") as image:
    image.seek(512)
    header=image.read(512)
    assert header[:8] == b"EFI PART"
    start, count, stride = struct.unpack_from("<QII", header, 72)
    assert count >= 2 and 128 <= stride <= 4096
    image.seek(start * 512 + stride + 32)
    a,b=struct.unpack("<QQ", image.read(16))
    assert b >= a and (b+1-a)*512 == 8192*1024**2
    print(a*512, (b+1-a)*512)
PY
)
loop=$(sudo losetup --find --show --offset "$offset" --sizelimit "$length" "$raw")
root=$(mktemp -d)
cleanup() {
    if mountpoint -q "$root"; then sudo umount "$root"; fi
    sudo losetup -d "$loop"
    rmdir "$root"
}
trap cleanup EXIT
[[ $(sudo blkid -s TYPE -o value "$loop") == ext4 ]]
status=0
sudo e2fsck -fy "$loop" || status=$?
(( status <= 1 ))
sudo mount -t ext4 -o nodev,noexec,nosuid "$loop" "$root"
sudo sed -i 's/^root:[^:]*:/root::/' "$root/etc/shadow"
sudo awk -F: '$1 == "root" {found = $2 == ""} END {exit !found}' "$root/etc/shadow"
sudo rm -- "$root/etc/uci-defaults/98-terry-network-defaults" "$root/etc/uci-defaults/99-terry-pppoe-local"
for path in etc/board.d/98-terry-network lib/preinit/81-terry-network etc/uci-defaults/zz-terry-network-defaults; do
    sudo install -Dm 0644 "files/$path" "$root/$path"
done
defaults="$root/etc/uci-defaults/99-default-settings-chinese"
sudo sed -i 's|apk_mirror="https://mirrors.vsean.net/openwrt"|apk_mirror="https://downloads.immortalwrt.org"|' "$defaults"
sudo grep -Fq 'apk_mirror="https://downloads.immortalwrt.org"' "$defaults"
export GITHUB_EVENT_PATH="$RUNNER_TEMP/synthetic-form.json" PPPOE_EXPECTED_FILE="$RUNNER_TEMP/private-expected"
python3 - <<'PY'
import json, os
from pathlib import Path
fields = json.loads(os.environ["PPPOE_CREDENTIALS"])
Path(os.environ["GITHUB_EVENT_PATH"]).write_text(json.dumps({"inputs": {
    "pppoe_username": fields["username"], "pppoe_password": fields["password"]}}))
PY
sudo --preserve-env=GITHUB_EVENT_PATH,PPPOE_EXPECTED_FILE python3 scripts/provision-pppoe.py "$root/etc/uci-defaults/99-terry-pppoe-local"
rm -- "$GITHUB_EVENT_PATH"
sudo test -s "$PPPOE_EXPECTED_FILE"
# Restore these factory scripts on the saved-configuration simulation after setting the custom password.
sudo cp -a "$root/etc/uci-defaults" "$root/usr/share/terry-smoke-uci-defaults"
sudo umount "$root"
sudo e2fsck -fn "$loop"
