#!/usr/bin/env bash
# Ubuntu x86_64 runner: sudo bash verify-apk.sh /path/to/read-only-factory-root
set +x
set -euo pipefail
umask 077
die() { echo "FAIL $*" >&2; exit 1; }
[[ $EUID == 0 && $# -ge 1 ]] || die 'expected root and a read-only mounted factory root'
root=$(realpath -- "$1")
[[ $root != / && -d $root/tmp && ! -L $root/tmp ]] || die 'invalid factory root'
[[ ,$(findmnt -n -o VFS-OPTIONS -T "$root"), == *,ro,* ]] || die 'factory root must already be read-only'
if [[ ${2:-} != --mount-namespace ]]; then
  exec unshare --mount --propagation private -- bash "$0" "$root" --mount-namespace
fi

view=$(mktemp -d)
cleanup() {
  if mountpoint -q "$view/tmp"; then umount "$view/tmp"; fi
  if mountpoint -q "$view"; then umount "$view"; fi
  rmdir -- "$view"
}
trap cleanup EXIT
mount --bind "$root" "$view"
mount -o remount,bind,ro,exec,nodev,nosuid "$view"
mount -t tmpfs -o size=32m,mode=1777,noexec,nodev,nosuid tmpfs "$view/tmp"
scratch=$view/tmp/apk-check
mkdir -p "$scratch/empty-keys" "$scratch/fetched"
release=25.12.2
base="https://downloads.immortalwrt.org/releases/$release"
download() {
  curl --disable --fail --silent --show-error --proto '=https' --retry 2 \
    --connect-timeout 10 --max-time 60 --output "$2" "$1" || die "source download failed: $1"
  [[ -s $2 ]] || die "source returned an empty file: $1"
}
download "$base/targets/x86/64/profiles.json" "$scratch/profiles.json"

python3 - "$view" "$scratch" "$release" "$base" <<'PY'
import json, re, sys
from pathlib import Path

root, scratch = map(Path, sys.argv[1:3])
release, base = sys.argv[3:5]
def check(ok, reason):
    if not ok:
        sys.exit("FAIL " + reason)

paths = [root / "etc/apk/repositories", *sorted((root / "etc/apk/repositories.d").glob("*.list"))]
configured = [s.strip() for path in paths if path.is_file() for s in path.read_text().splitlines()
              if s.strip() and not s.lstrip().startswith("#")]
indexes = {"target": f"{base}/targets/x86/64/packages/packages.adb"}
indexes.update({name: f"{base}/packages/x86_64/{name}/packages.adb"
                for name in ("base", "luci", "packages", "routing", "telephony")})
official = json.loads((scratch / "profiles.json").read_bytes())
check(official["version_number"] == release and official["arch_packages"] == "x86_64",
      "official profile release or architecture differs")
kernel = official["linux_kernel"]
official_version = f'{kernel["version"]}~{kernel["vermagic"]}-r{kernel["release"]}'
official_kmods = f'{base}/targets/x86/64/kmods/{kernel["version"]}-{kernel["release"]}-{kernel["vermagic"]}/packages.adb'
if official_kmods in configured:
    indexes["kmods"] = official_kmods
check(len(configured) == len(indexes) and set(configured) == set(indexes.values()),
      "configured indexes differ from the six official stable indexes and optional matching official kmods feed")
(scratch / "feeds").write_text("".join(f"{name} {url}\n" for name, url in indexes.items()))

db = next(p for p in (root / "lib/apk/db/installed", root / "usr/lib/apk/db/installed") if p.is_file())
records = [dict(re.findall(r"^(P|V|D):([^\n]+)$", s, re.M)) for s in db.read_text(errors="replace").split("\n\n")]
actual = next((p.get("V") for p in records if p.get("P") == "kernel"), None)
check(actual and re.fullmatch(r"[0-9.]+~[0-9a-f]{32}-r[0-9]+", actual), "invalid installed kernel package ABI")
deps = [d for p in records if p.get("P", "").startswith("kmod-") for d in p.get("D", "").split() if d.startswith("kernel=")]
check(deps and all(d == "kernel=" + actual for d in deps), "installed kmod packages disagree with factory kernel package ABI")
print(f"PASS {len(deps)} installed kmod kernel dependencies match kernel {actual}")
if actual == official_version:
    print(f"PASS official x86/64 kernel ABI matches {official_version}; official kmods feed configured: {'kmods' in indexes}")
else:
    print(f"LIMIT official extra kmods require {official_version}; this firmware uses {actual}")
    check("kmods" not in indexes, "configured official kmods index has incompatible ABI")
PY

apk=""
for path in /usr/bin/apk /sbin/apk /usr/sbin/apk /bin/apk; do
  if [[ -x "$view$path" ]]; then apk=$path; break; fi
done
[[ -n $apk ]] || die 'missing factory apk executable'
factory_apk() { unshare --net -- chroot "$view" "$apk" "$@"; }
factory_apk --version

while read -r name url; do
  mkdir "$scratch/$name"
  download "$url" "$scratch/$name/packages.adb"
  factory_apk --keys-dir /etc/apk/keys verify "/tmp/apk-check/$name/packages.adb" || die "factory signature verification failed: $name"
done < "$scratch/feeds"
if factory_apk --keys-dir /tmp/apk-check/empty-keys verify /tmp/apk-check/base/packages.adb > "$scratch/no-key.log" 2>&1; then
  die 'empty keyring unexpectedly trusted the official index'
fi
grep -Eiq 'untrusted|no trusted' "$scratch/no-key.log" || die 'negative control did not report an untrusted signature'
echo 'PASS official indexes trusted by factory keyring and rejected with an empty keyring'

# OpenWrt signs the repository index. apk fetch authenticates the package against that signed index.
printf '%s\n' 'file:///tmp/apk-check/base/packages.adb' > "$scratch/local-repositories"
opts=(--no-network --no-cache --repositories-file /tmp/apk-check/local-repositories --keys-dir /etc/apk/keys)
selected=$(factory_apk "${opts[@]}" fetch --simulate --url apk-openssl)
filename=$(basename -- "$selected")
[[ $filename =~ ^apk-openssl-[0-9][A-Za-z0-9.+_~-]*\.apk$ ]] || die 'could not identify apk-openssl from authenticated base index'
download "$base/packages/x86_64/base/$filename" "$scratch/base/$filename"
factory_apk "${opts[@]}" fetch --output /tmp/apk-check/fetched apk-openssl || die 'package failed authentication against signed base index'
cmp "$scratch/base/$filename" "$scratch/fetched/$filename" || die 'authenticated package output differs'
echo "PASS factory apk authenticated $filename against the signed stable base index"
