#!/usr/bin/env bash
unset ID_RSA
set -euo pipefail

if (( EUID == 0 )); then
  packages=(busybox bsdextrautils lua5.1 libarchive-tools openssl python3-cryptography zstd)
  command -v ssh >/dev/null || packages+=(openssh-client)
  command -v jq >/dev/null || packages+=(jq)
  command -v node >/dev/null || packages+=(nodejs)
  apt-get -o Acquire::Retries=3 update -qq
  apt-get -o Acquire::Retries=3 install -y --no-upgrade --no-install-recommends "${packages[@]}"
  exit 0
fi

# Codex Cloud's unprivileged Debian 13 image already has the shared libraries.
bin="$HOME/.local/bin"
export PATH="$bin:$PATH"
missing=()
for tool in busybox lua5.1 luac5.1 bsdtar bsdcpio bsdcat hexdump column; do
  command -v "$tool" >/dev/null || missing+=("$tool")
done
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
fetch "dists/trixie/$index" Packages.xz
echo "$digest  Packages.xz" | sha256sum -c -
python3 - >packages <<'PY'
import lzma
from itertools import takewhile

wanted = {"busybox", "bsdextrautils", "lua5.1", "libarchive-tools"}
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
for tool in "${missing[@]}"; do
  src="root/usr/bin/$tool"
  [[ -x "$src" ]] || src="root/bin/$tool"
  if [[ ! -e "$bin/$tool" && ! -L "$bin/$tool" ]]; then
    install -m 755 "$src" "$bin/$tool"
  fi
  command -v "$tool" >/dev/null
done
echo 'For subsequent tasks, include $HOME/.local/bin in PATH.'
