#!/usr/bin/env bash
# Check the exact compressed delivery, then boot disposable snapshots of those bytes.
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
image=${1:?Expected compressed UEFI firmware}
manifest=${2:?Expected APK manifest}
release=${3:?Expected stable release number}
microcode=${4:?Expected the prepared Intel microcode directory}
[[ $release =~ ^[0-9]+\.[0-9]+\.[0-9]+$ ]]
umask 077
work=$(mktemp -d)
loop=
cleanup() {
    if [[ -n $loop ]]; then sudo losetup -d "$loop"; fi
    rm -rf -- "$work"
}
trap cleanup EXIT
set +e
gzip -dcq -- "$image" | dd of="$work/disk.img" bs=1M iflag=fullblock conv=sparse status=none
status=("${PIPESTATUS[@]}")
set -e
# OpenWrt may append metadata after the validated gzip stream (gzip status 2).
(( (status[0] == 0 || status[0] == 2) && status[1] == 0 ))
python3 - "$work/disk.img" "$manifest" "$project/configs/x86-64.config" > "$work/root-partition" <<'PY'
import os, re, struct, sys, zlib
from pathlib import Path

disk, manifest, config = map(Path, sys.argv[1:])
installed = {line.split(" - ", 1)[0] for line in manifest.read_text().splitlines() if " - " in line}
seed = config.read_text()
selected = set(re.findall(r"^CONFIG_PACKAGE_(.+)=y$", seed, re.M))
excluded = set(re.findall(r"^# CONFIG_PACKAGE_(.+) is not set$", seed, re.M))
if not selected or selected - installed:
    sys.exit("Missing selected packages: " + ", ".join(sorted(selected - installed)))
if excluded & installed:
    sys.exit("Excluded packages found in the image: " + ", ".join(sorted(excluded & installed)))
with disk.open("rb") as f:
    f.seek(512)
    header = bytearray(f.read(512))
    if header[:8] != b"EFI PART":
        sys.exit("Missing primary GPT")
    length, crc = struct.unpack_from("<II", header, 12)
    header[16:20] = bytes(4)
    if not 92 <= length <= 512 or zlib.crc32(header[:length]) != crc:
        sys.exit("Invalid primary GPT checksum")
    lba, count, width, crc = struct.unpack_from("<QIII", header, 72)
    if not (2 <= count <= 1024 and 128 <= width <= 4096):
        sys.exit("Invalid GPT entry table")
    f.seek(lba * 512)
    table = f.read(count * width)
    if len(table) != count * width or zlib.crc32(table) != crc:
        sys.exit("Invalid GPT partition table checksum")
    size = os.fstat(f.fileno()).st_size
    previous = lba * 512 + len(table)
    for index, mib in enumerate((500, 8192)):
        first, last = struct.unpack_from("<QQ", table, index * width + 32)
        offset, length = first * 512, (last - first + 1) * 512
        if offset < previous or length != mib * 1024**2 or offset + length > size:
            sys.exit(f"Unexpected bounds for partition {index+1}")
        previous = offset + length
        if index == 0:
            boot_offset = offset
    print(boot_offset, offset, length)
PY
read -r boot_offset offset length < "$work/root-partition"
mcopy -i "$work/disk.img@@$boot_offset" ::/boot/grub/grub.cfg ::/boot/intel-ucode.img ::/boot/intel-ucode.license "$work/"
python3 "$project/scripts/intel-microcode.py" verify "$microcode" "$work"
loop=$(sudo losetup --read-only --find --show --offset "$offset" --sizelimit "$length" "$work/disk.img")
[[ $(sudo blkid -s TYPE -o value "$loop") == ext4 ]]
sudo e2fsck -fn "$loop"
# Recover the actual files and modes from the read-only delivery, not the staging tree.
mkdir -p "$work/usr/bin" "$work/usr/libexec/agh-manager"
for command in usr/libexec/agh-manager/AdGuardHome usr/bin/xray; do
    sudo debugfs -R "dump -p /$command $work/$command" "$loop"
    test -x "$work/$command"
done
# debugfs dump does not preserve the link count. Validate the actual ext4
# metadata before copying the private receipt into the runner's 0700 directory.
for entry in usr/libexec/agh-manager:0755 usr/libexec/agh-manager/AdGuardHome:0755 \
    etc/luci-app-adguardhome-core:0700 etc/luci-app-adguardhome-core/active:0600; do
    file=${entry%:*}
    mode=${entry##*:}
    metadata=$(sudo debugfs -R "stat /$file" "$loop")
    grep -Eq 'User: +0 +Group: +0 ' <<< "$metadata"
    if [[ $file == usr/libexec/agh-manager || $mode == 0700 ]]; then
        grep -Eq "Type: directory +Mode: +$mode " <<< "$metadata"
    else
        grep -Eq "Type: regular +Mode: +$mode " <<< "$metadata"
        grep -Eq '^Links: +1 ' <<< "$metadata"
    fi
done
mkdir -m 0700 "$work/etc" "$work/etc/luci-app-adguardhome-core"
# shellcheck disable=SC2024
sudo debugfs -R 'cat /etc/luci-app-adguardhome-core/active' "$loop" > "$work/etc/luci-app-adguardhome-core/active"
python3 "$project/scripts/core_releases.py" verify "${SOURCE_DIR:?}" "$work"
# Check the delivered files even when compiled packages came from a checkpoint.
for file in www/luci-static/resources/view/status/terry-onliner.js \
    etc/init.d/terry_nlbwmon \
    lib/apk/commit_hooks.d/95-terry-luci usr/libexec/terry-luci-fixes usr/share/terry-oaf/bark-check.uc \
    usr/share/terry-oaf/wan-axis.lua usr/share/terry-luci/dispatcher.lua \
    usr/share/terry-luci/package-manager.lua usr/share/terry-luci/apk-url.sh \
    usr/share/terry-luci/uhttpd.uc etc/uci-defaults/zz-terry-luci-ucode \
    etc/init.d/terry_oaf_rates usr/libexec/terry-oaf-rates \
    usr/lib/lua/luci/terry_oaf_rates.lua usr/lib/lua/luci/terry_oaf_traffic.lua \
    usr/share/terry-oaf/rates.nft; do
    sudo debugfs -R "cat /$file" "$loop" | cmp - "$project/files/$file"
done
if [[ -n ${RUNNER_TEMP:-} ]]; then
    # The runner owns the proof file. Only reading the loop device requires sudo.
    # shellcheck disable=SC2024
    sudo debugfs -R 'cat /lib/apk/db/installed' "$loop" > "$RUNNER_TEMP/terry-apk-installed"
    test -s "$RUNNER_TEMP/terry-apk-installed"
fi
sudo losetup -d "$loop"
loop=
/usr/bin/python3 "$project/scripts/verify-first-boot.py" "$work/disk.img" "$release"
