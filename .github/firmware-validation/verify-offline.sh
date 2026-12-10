#!/usr/bin/env bash
# Call from the project checkout. Both loop devices and both mounts are read-only.
set +x
set -euo pipefail
umask 077
image=$(realpath "$1")
manifest=$(realpath "$2")
project=$(pwd)
work=$(mktemp -d)
bootdev=''
rootdev=''
cleanup() {
  if mountpoint -q "$work/boot"; then sudo umount "$work/boot"; fi
  if mountpoint -q "$work/root"; then sudo umount "$work/root"; fi
  if [[ -n "$rootdev" ]]; then sudo losetup -d "$rootdev"; fi
  if [[ -n "$bootdev" ]]; then sudo losetup -d "$bootdev"; fi
  rm -f -- "$work/geometry" "$work/fsck-log" "$work/fsck-copy" "$work/fsck-repair-log"
  rmdir "$work/boot" "$work/root" "$work" 2>/dev/null || :
}
trap cleanup EXIT
mkdir "$work/boot" "$work/root"
python3 - "$image" "$work/geometry" <<'PY'
import os, struct, sys, uuid, zlib
from pathlib import Path
with open(sys.argv[1], 'rb') as f:
    size = os.fstat(f.fileno()).st_size
    mbr, header = f.read(512), bytearray(f.read(512))
    assert mbr[510:512] == b'\x55\xaa' and header[:8] == b'EFI PART', 'primary GPT signature'
    length, crc = struct.unpack_from('<II', header, 12)
    assert 92 <= length <= 512, 'GPT header length'
    header[16:20] = b'\0' * 4
    assert zlib.crc32(header[:length]) == crc, 'GPT header CRC'
    lba, count, width, crc = struct.unpack_from('<QIII', header, 72)
    assert lba >= 2 and 2 <= count <= 1024 and 128 <= width <= 4096, 'GPT entry table'
    f.seek(lba * 512)
    entries = f.read(count * width)
    assert zlib.crc32(entries) == crc, 'GPT partition table CRC'
    def part(i, expected_mib):
        entry = entries[i * width:(i + 1) * width]
        first, last = struct.unpack_from('<QQ', entry, 32)
        assert any(entry[:16]) and last >= first and last * 512 < size, 'GPT entry bounds'
        length = (last - first + 1) * 512
        assert length == expected_mib * 1024**2, 'unexpected partition size'
        return first * 512, length, uuid.UUID(bytes_le=entry[16:32])
    bo, bl, _ = part(0, 500)
    ro, rl, guid = part(1, 8192)
    assert bo + bl <= ro and ro + rl <= size, 'partition overlap or truncated image'
    Path(sys.argv[2]).write_text(f'{bo} {bl} {ro} {rl} {guid}\n')
    print('PASS primary GPT header and entries CRC, 500 MiB boot and 8192 MiB root')
PY
read -r boot_offset boot_size root_offset root_size root_guid < "$work/geometry"
bootdev=$(sudo losetup --find --show --read-only --offset "$boot_offset" --sizelimit "$boot_size" "$image")
rootdev=$(sudo losetup --find --show --read-only --offset "$root_offset" --sizelimit "$root_size" "$image")
[[ $(sudo blkid -s TYPE -o value "$bootdev") == vfat ]]
[[ $(sudo blkid -s TYPE -o value "$rootdev") == ext4 ]]
failed=0
if sudo e2fsck -f -n "$rootdev" > "$work/fsck-log" 2>&1; then
  echo 'PASS read-only full ext4 filesystem check'
else
  echo 'FAIL read-only full ext4 filesystem check'
  # Only the diagnostic codes/counters are needed; absolute guest paths stay private.
  grep -Ei 'error|uncorrect|warning|inconsisten|bitmap|wrong|free.*count' "$work/fsck-log" | head -12 || :
  failed=1
  sudo dd if="$rootdev" bs=4M status=none | dd of="$work/fsck-copy" bs=4M iflag=fullblock conv=sparse status=none
  repaired=0
  e2fsck -fy "$work/fsck-copy" > "$work/fsck-repair-log" 2>&1 || repaired=$?
  if ((repaired == 1)) && e2fsck -fn "$work/fsck-copy" >> "$work/fsck-repair-log" 2>&1; then
    echo 'PASS disposable copy passes full ext4 check after metadata repair'
  fi
fi
sudo mount -t ext4 -o ro,noload,nosuid,nodev,noexec "$rootdev" "$work/root"
sudo mount -t vfat -o ro,nosuid,nodev,noexec "$bootdev" "$work/boot"

if [[ -n ${PPPOE_PROVISIONING_SCRIPT:-} ]] && printf '%s\n' "$PPPOE_PROVISIONING_SCRIPT" | sudo cmp -s - "$work/root/etc/uci-defaults/99-terry-pppoe-local"; then
  echo 'PASS embedded PPPoE provisioning file equals the Actions Secret byte for byte'
else
  echo 'FAIL embedded PPPoE provisioning file differs from the Actions Secret or the Secret is unavailable'
  failed=1
fi
unset PPPOE_PROVISIONING_SCRIPT

sudo python3 - "$work/boot" "$work/root" "$manifest" "$project" "$root_guid" <<'PY' || failed=1
import re, struct, sys
from pathlib import Path
boot, root, manifest, project = map(Path, sys.argv[1:5])
guid = sys.argv[5]
failures = []
def check(ok, name):
    print(('PASS ' if ok else 'FAIL ') + name)
    if not ok:
        failures.append(name)
def read(path):
    return path.read_bytes() if path.is_file() else b''
def text(path):
    return read(path).decode(errors='replace')
efi = read(boot / 'efi/boot/bootx64.efi')
pe = struct.unpack_from('<I', efi, 60)[0] if len(efi) >= 64 else 0
check(pe > 0 and pe + 94 <= len(efi) and efi[:2] == b'MZ' and efi[pe:pe+4] == b'PE\0\0'
      and struct.unpack_from('<H', efi, pe+4)[0] == 0x8664
      and struct.unpack_from('<H', efi, pe+24+68)[0] == 10, 'x86-64 UEFI application present')
kernel = read(boot / 'boot/vmlinuz')
check(len(kernel) > 1_000_000 and kernel[514:518] == b'HdrS', 'Linux bzImage on EFI boot filesystem')
grub = text(boot / 'boot/grub/grub.cfg').lower()
check('vmlinuz' in grub and 'root=partuuid=' + guid.lower() in grub, 'GRUB loads kernel using actual GPT root partition UUID')
osrel = text(root / 'usr/lib/os-release')
release = text(root / 'etc/openwrt_release')
check('PRETTY_NAME="ImmortalWrt 25.12.2 by Terry"' in osrel and 'VERSION_ID="25.12.2"' in osrel
      and "DISTRIB_DESCRIPTION='ImmortalWrt 25.12.2 by Terry'" in release, 'release 25.12.2 and by Terry signature')
for rel in ('etc/board.d/98-terry-network', 'etc/uci-defaults/98-terry-network-defaults'):
    expected = read(project / 'files' / rel)
    check(bool(expected) and expected == read(root / rel), 'original first-boot file matches project: ' + rel)
declared = set(re.findall(r'^CONFIG_PACKAGE_(.+)=y$', text(project / 'configs/x86-64.config'), re.M))
manifest_pkgs = dict(re.findall(r'^(\S+) - (\S+)$', text(manifest), re.M))
db_bytes = read(root / 'lib/apk/db/installed') or read(root / 'usr/lib/apk/db/installed')
installed = {}
for stanza in db_bytes.decode(errors='replace').split('\n\n'):
    fields = dict(re.findall(r'^(P|V):([^\n]+)$', stanza, re.M))
    if 'P' in fields and 'V' in fields:
        installed[fields['P']] = fields['V']
check(bool(manifest_pkgs) and installed == manifest_pkgs, f'installed APK database agrees with all {len(manifest_pkgs)} manifest versions ({len(installed)} installed)')
check(bool(declared) and declared <= set(installed), f'all {len(declared)} explicitly selected packages installed')
if declared - set(installed):
    print('MISSING:', ' '.join(sorted(declared - set(installed))))
excluded = set('luci-app-lanspeed lanspeedd lanspeedd-bpf luci-theme-kucat'.split())
check(excluded.isdisjoint(installed), 'project package exclusions')
for pkg, version in {'luci-app-adguardhome':'3.3.0-r3', 'luci-app-onliner':'1.0-r1',
                     'luci-app-oaf':'7.0-r2', 'luci-app-pushbot':'6.01-r26',
                     'kmod-oaf':'6.12.103-r1'}.items():
    check(installed.get(pkg) == version, f'{pkg} {version}')
for pkg in ('luci-i18n-adguardhome-zh-cn','luci-i18n-oaf-zh-cn','luci-i18n-pushbot-zh-cn','appfilter'):
    check(pkg in installed, f'{pkg} included')
repos_dir = root / 'etc/apk/repositories.d'
repos = [line.strip() for path in [root / 'etc/apk/repositories', *repos_dir.glob('*.list')] if path.is_file()
         for line in text(path).splitlines() if line.strip() and not line.strip().startswith('#')]
base = 'https://downloads.immortalwrt.org/releases/25.12.2/'
check(bool(repos) and all(x.startswith(base) and x.endswith('/packages.adb') for x in repos), f'all {len(repos)} factory APK indexes use the official stable release')
check(any('/targets/x86/64/' in x for x in repos) and any('/packages/x86_64/' in x for x in repos), 'target and package feed architecture')
sys.exit(bool(failures))
PY
sudo bash "$project/.github/firmware-validation/verify-apk.sh" "$work/root" || failed=1
exit "$failed"
