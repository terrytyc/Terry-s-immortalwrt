#!/usr/bin/env bash
# Check the exact compressed delivery, then boot disposable snapshots of those bytes.
set -euo pipefail
project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
image=${1:?Expected compressed UEFI firmware}
manifest=${2:?Expected APK manifest}
release=${3:?Expected stable release number}
microcode=${4:?Expected the prepared Intel microcode directory}
geodata=${5:?Expected the verified PassWall Geo data directory}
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
# An older overlay could ship a core outside the APK database. debugfs also
# exits successfully for missing files, so check the actual lookup result.
for file in /usr/bin/AdGuardHome /usr/libexec/agh-manager/AdGuardHome /etc/luci-app-adguardhome-core/active \
    /usr/share/passwall/rules/chnroute.nft /usr/share/passwall/rules/chnroute6.nft \
    /etc/terry-restore.bin /etc/terry-restore.pending /etc/uci-defaults/98-terry-restore \
    /etc/init.d/terry_restore /etc/rc.d/S99terry_restore /usr/libexec/terry-restore-early \
    /usr/libexec/terry-restore-files /usr/libexec/terry-restore-worker; do
    metadata=$(sudo env LC_ALL=C debugfs -R "stat $file" "$loop" 2>&1)
    grep -Fq "$file: File not found by ext2_lookup" <<< "$metadata" || {
        echo "Cannot confirm absence of $file in the public image" >&2
        exit 1
    }
done
mkdir -p "$work/usr/bin"
sudo debugfs -R "dump -p /usr/bin/apk $work/usr/bin/apk" "$loop"
test -x "$work/usr/bin/apk"
# Verify the exact first-boot file even on manual builds with form values.
# Silent comparison keeps all values out of CI logs.
provision=/etc/uci-defaults/99-terry-pppoe-local
sudo debugfs -R "cat $provision" "$loop" | cmp -s - "$SOURCE_DIR/files$provision"
metadata=$(sudo env LC_ALL=C debugfs -R "stat $provision" "$loop")
grep -Eq 'Type: +regular +Mode: +0600 ' <<< "$metadata"
grep -Eq '^User: +0 +Group: +0 .*Size: +4096$' <<< "$metadata"
grep -Eq '^Links: +1 ' <<< "$metadata"
# Check the factory database before even the first disposable boot.
# Only the loop device requires sudo. The runner owns the two output files.
# shellcheck disable=SC2024
sudo debugfs -R "cat /etc/apk/world" "$loop" > "$work/world"
# shellcheck disable=SC2024
sudo debugfs -R "cat /lib/apk/db/installed" "$loop" > "$work/installed"
python3 "$project/scripts/passwall_pair.py" "${SOURCE_DIR:?}" --verify "$work/world" "$work/installed"
sudo debugfs -R "dump -p /usr/bin/xray $work/usr/bin/xray" "$loop"
test -x "$work/usr/bin/xray"
python3 "$project/scripts/core_releases.py" verify "${SOURCE_DIR:?}" "$work"
for name in geoip.dat geosite.dat; do
    test -s "$geodata/$name"
    sudo debugfs -R "cat /usr/share/v2ray/$name" "$loop" | cmp - "$geodata/$name"
done
for name in chnroute chnroute6 gfwlist chnlist; do
    test -s "$geodata/rules/$name"
    sudo debugfs -R "cat /usr/share/passwall/rules/$name" "$loop" | cmp - "$geodata/rules/$name"
done
sudo debugfs -R "cat /usr/share/terry-passwall/packages.adb" "$loop" | cmp - "$SOURCE_DIR/.terry-passwall-luci.adb"
sudo debugfs -R "cat /usr/share/terry-passwall/online.list" "$loop" | cmp - "$SOURCE_DIR/files/etc/apk/repositories.d/passwall.list"
# Check the delivered files even when compiled packages came from a checkpoint.
for file in etc/apk/keys/terrytyc-adguardhome.pem etc/apk/keys/openwrt-passwall-build.pem \
    etc/apk/repositories.d/passwall.list; do
    sudo debugfs -R "cat /$file" "$loop" | cmp - "$SOURCE_DIR/files/$file"
done
for file in www/luci-static/resources/view/status/terry-onliner.js \
    etc/apk/repositories.d/terrytyc-adguardhome.list \
    etc/init.d/terry_nlbwmon \
    lib/apk/commit_hooks.d/95-terry-luci usr/libexec/terry-luci-fixes usr/share/terry-oaf/bark-check.uc \
    usr/share/terry-oaf/wan-axis.lua usr/share/terry-luci/dispatcher.lua \
    usr/sbin/terry-passwall-feed usr/share/terry-luci/package-manager.lua usr/share/terry-luci/apk-url.sh \
    usr/share/terry-luci/uhttpd.uc etc/uci-defaults/zz-terry-luci-ucode \
    etc/init.d/terry_oaf_rates usr/libexec/terry-oaf-rates \
    usr/lib/lua/luci/terry_oaf_rates.lua usr/lib/lua/luci/terry_oaf_traffic.lua \
    usr/share/terry-oaf/rates.nft; do
    sudo debugfs -R "cat /$file" "$loop" | cmp - "$project/files/$file"
done
if [[ -n ${RUNNER_TEMP:-} ]]; then
    cp "$work/installed" "$RUNNER_TEMP/terry-apk-installed"
    test -s "$RUNNER_TEMP/terry-apk-installed"
fi
sudo losetup -d "$loop"
loop=
/usr/bin/python3 "$project/scripts/verify-first-boot.py" "$work/disk.img" "$release"
if [[ -z ${PPPOE_EXPECTED_FILE:-} ]]; then
    # The original guests have exited. Free the extracted disk before opening
    # the delivery helper's temporary partitions and injected boot disk.
    rm -- "$work/disk.img"
    /usr/bin/python3 "$project/scripts/verify-first-boot.py" "$image" "$release" --inject
fi
