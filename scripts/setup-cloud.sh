#!/usr/bin/env bash
unset ID_RSA VPS_SSH VPS_SSH_PASSPHRASE GH_DEBUG
set -euo pipefail

# Limit the maintainer email to this project's checkout. Do not change
# global settings, forks or the identity used by other projects.
project=$(cd "$(dirname "$0")/.." && pwd)
if [[ $(git -C "$project" remote get-url origin 2>/dev/null || :) =~ ^(https://github\.com/|git@github\.com:)terrytyc/Terry-s-immortalwrt(\.git)?$ ]]; then
  git -C "$project" config --local user.email '62924565+terrytyc@users.noreply.github.com'
fi

if (( EUID == 0 )); then
  packages=(age busybox bsdextrautils e2fsprogs lua5.1 libarchive-tools openssl python3-cryptography python3-yaml zstd)
  command -v ssh >/dev/null || packages+=(openssh-client)
  command -v jq >/dev/null || packages+=(jq)
  command -v node >/dev/null || packages+=(nodejs)
  apt-get -o Acquire::Retries=3 update -qq
  apt-get -o Acquire::Retries=3 install -y --no-upgrade --no-install-recommends "${packages[@]}"
  exit 0
fi

# Install missing tools under the unprivileged Cloud user's home directory.
bin="$HOME/.local/bin"
export PATH="$bin:$PATH"
missing=()
for tool in age busybox lua5.1 luac5.1 bsdtar bsdcpio bsdcat hexdump column debugfs e2fsck mke2fs; do
  command -v "$tool" >/dev/null || missing+=("$tool")
done
# Both the system test interpreter and the isolated upload helper need PyYAML.
yaml_dir="$HOME/.local/lib/terry-pyyaml"
check_yaml() {
  local python
  for python in /usr/bin/python3 python3; do
    "$python" -IB -c 'import sys; sys.path.append(sys.argv[1]); import yaml' "$yaml_dir" || return 1
  done
}
check_yaml 2>/dev/null || missing+=(python3-yaml)
(( ${#missing[@]} )) || exit 0
grep -qx 'VERSION_CODENAME=trixie' /etc/os-release && [[ $(dpkg --print-architecture) == amd64 ]] ||
  { echo "Unprivileged setup requires Debian 13 amd64" >&2; exit 1; }

tmp=$(mktemp -d)
trap 'rm -rf -- "$tmp"' EXIT
cd "$tmp"
fetch() { curl -fsSL --retry 3 --proto '=https' "https://deb.debian.org/debian/$1" -o "$2"; }
fetch dists/trixie/InRelease InRelease
sqv --keyring /usr/share/keyrings/debian-archive-keyring.gpg --cleartext InRelease --output=verified
index=main/binary-amd64/Packages.xz
digest=$(awk -v file="$index" 'length($1)==64 && $3==file {print $1}' verified)
[[ "$digest" =~ ^[0-9a-f]{64}$ ]]
fetch "dists/trixie/main/binary-amd64/by-hash/SHA256/$digest" Packages.xz ||
  fetch "dists/trixie/$index" Packages.xz
echo "$digest  Packages.xz" | sha256sum -c -
python3 - "${missing[@]}" >packages <<'PY'
import lzma
import sys
from itertools import takewhile

ext4 = {"debugfs", "e2fsck", "mke2fs"}
missing = set(sys.argv[1:])
wanted = missing & {"age", "python3-yaml"}
if missing - ext4 - wanted:
    wanted.update({"busybox", "bsdextrautils", "lua5.1", "libarchive-tools"})
if missing & ext4:
    wanted.update({"e2fsprogs", "libext2fs2t64", "libss2"})
with lzma.open("Packages.xz", "rt") as stream:
    for line in stream:
        if line.startswith("Package: ") and (name := line.split()[1]) in wanted:
            fields = dict(row.strip().split(": ", 1) for row in takewhile(str.strip, stream)
                          if row.startswith(("Filename: ", "SHA256: ")))
            print(fields["Filename"], fields["SHA256"])
            wanted.remove(name)
            if not wanted:
                break
if wanted:
    raise SystemExit(f"Missing packages: {sorted(wanted)}")
PY
while read -r file hash; do
  fetch "$file" package.deb
  echo "$hash  package.deb" | sha256sum -c -
  dpkg-deb -x package.deb root
done <packages
mkdir -p "$bin"
if [[ -x root/usr/sbin/debugfs ]]; then
  # Keep Debian's private libraries local to these three programs. The upload
  # helper starts them with an empty environment except for PATH and locale.
  lib="$HOME/.local/lib/terry-e2fsprogs"
  mkdir -p "$lib"
  install -m 644 root/usr/lib/x86_64-linux-gnu/{libe2p,libext2fs,libss}.so.2 root/etc/mke2fs.conf "$lib/"
  install -m 755 root/usr/sbin/{debugfs,e2fsck,mke2fs} "$lib/"
  cat >ext4-tool <<'SH'
#!/bin/sh
lib=${0%/*}/../lib/terry-e2fsprogs
export LD_LIBRARY_PATH="$lib" MKE2FS_CONFIG="$lib/mke2fs.conf"
exec "$lib/${0##*/}" "$@"
SH
fi
for tool in "${missing[@]}"; do
  src="root/usr/bin/$tool"
  [[ -x "$src" ]] || src="root/bin/$tool"
  case "$tool" in
    debugfs|e2fsck|mke2fs) src=ext4-tool ;;
    python3-yaml)
      mkdir -p "$yaml_dir/yaml"
      install -m 644 root/usr/lib/python3/dist-packages/yaml/*.py "$yaml_dir/yaml/"
      check_yaml
      continue ;;
  esac
  if [[ ! -e "$bin/$tool" && ! -L "$bin/$tool" ]]; then
    install -m 755 "$src" "$bin/$tool"
  fi
  command -v "$tool" >/dev/null
done
echo 'For subsequent tasks, include $HOME/.local/bin in PATH.'
