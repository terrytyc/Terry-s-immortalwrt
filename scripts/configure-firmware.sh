#!/usr/bin/env bash
set -euo pipefail

project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd -- "${1:?Usage: configure-firmware.sh SOURCE-DIR}"
test -f include/toplevel.mk
test -f feeds/luci/luci.mk

# Rust's matching LLVM CI archive can expire. Build the bundled LLVM for x86 instead.
rust_recipe=feeds/packages/lang/rust/Makefile
if grep -Fq -- '--set=llvm.download-ci-llvm=true' "$rust_recipe"; then
    sed -i 's/--set=llvm\.download-ci-llvm=true/--set=llvm.download-ci-llvm=false --set=llvm.targets=X86 --set=llvm.link-jobs=1/' "$rust_recipe"
fi

custom_packages="$PWD/package/terry"
mkdir -p -- "$custom_packages"
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT

fetch_package() {
    local name=$1 repository=$2 revision=$3
    git init -q "$scratch/$name"
    git -C "$scratch/$name" fetch -q --depth=1 "https://github.com/$repository.git" "$revision"
    git -C "$scratch/$name" archive FETCH_HEAD | tar -xf - -C "$scratch/$name"
    printf '%s %s %s\n' "$name" "$repository" "$revision"
}

fetch_package adguardhome terrytyc/luci-app-adguardhome ef97199186e43750d288398d5d541dd0b87cd594
fetch_package oaf destan19/OpenAppFilter 0814b87f57181ef238b9a21604c999e98de73cf2
fetch_package onliner danchexiaoyang/luci-app-onliner ac5fa96fa0d9fa01738692a86c74d58eb73b11f0
fetch_package pushbot zzsj0928/luci-app-pushbot c8c78508501226ed02ad3ddc255defd592991332

# Use one provider for each package name from the specified upstreams.
rm -f -- package/feeds/packages/open-app-filter \
    package/feeds/luci/luci-app-appfilter \
    package/feeds/luci/luci-app-adguardhome
for recipe in \
    adguardhome/luci-app-adguardhome \
    oaf/luci-app-oaf oaf/oaf oaf/open-app-filter \
    onliner/luci-app-onliner; do
    test -f "$scratch/$recipe/Makefile"
    cp -a -- "$scratch/$recipe" "$custom_packages/"
done
mkdir -p -- "$custom_packages/luci-app-pushbot"
git -C "$scratch/pushbot" archive FETCH_HEAD | tar -xf - -C "$custom_packages/luci-app-pushbot"

install -D -m 0644 "$project/files/etc/board.d/98-terry-network" files/etc/board.d/98-terry-network
install -D -m 0644 "$project/files/etc/uci-defaults/98-terry-network-defaults" files/etc/uci-defaults/98-terry-network-defaults

os_release=package/base-files/files/usr/lib/os-release
openwrt_release=package/base-files/files/etc/openwrt_release
sed -i -e 's/^PRETTY_NAME="%D %V"$/PRETTY_NAME="%D %V by Terry"/' "$os_release"
sed -i -e "s/^DISTRIB_DESCRIPTION='%D %V %C'$/DISTRIB_DESCRIPTION='%D %V by Terry'/" "$openwrt_release"
grep -Fxq 'PRETTY_NAME="%D %V by Terry"' "$os_release"
grep -Fxq "DISTRIB_DESCRIPTION='%D %V by Terry'" "$openwrt_release"

seed="$project/configs/x86-64.config"
cp -- "$seed" .config
make defconfig

while IFS= read -r setting; do
    case "$setting" in
        CONFIG_*)
            if ! grep -Fxq -- "$setting" .config; then
                printf 'Required option missing after defconfig: %s\n' "$setting" >&2
                exit 1
            fi
            ;;
        '# CONFIG_'*' is not set')
            symbol=${setting#'# '}
            symbol=${symbol%' is not set'}
            if grep -Eq "^${symbol}=[ym]$" .config; then
                printf 'Unexpected option enabled after defconfig: %s\n' "$symbol" >&2
                exit 1
            fi
            ;;
    esac
done < "$seed"

if grep -Eq '^CONFIG_PACKAGE_(luci-app-lanspeed|lanspeedd|lanspeedd-bpf|luci-theme-kucat)=[ym]$' .config; then
    printf 'An excluded package was selected by a dependency.\n' >&2
    exit 1
fi
