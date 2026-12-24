#!/usr/bin/env bash
set -euo pipefail

project=$(cd -- "$(dirname -- "${BASH_SOURCE[0]}")/.." && pwd)
cd -- "${1:?Usage: configure-firmware.sh SOURCE-DIR}"
test -f include/toplevel.mk
test -f feeds/luci/luci.mk

# Include the prepare hook and its implementation in the package checkpoint inputs.
python3 "$project/scripts/ucode_uloop.py" --install package/utils/ucode

# Rust's matching LLVM CI archive can expire. Build the bundled LLVM for x86 instead.
rust_recipe=feeds/packages/lang/rust/Makefile
if grep -Fq -- '--set=llvm.download-ci-llvm=true' "$rust_recipe"; then
    sed -i 's/--set=llvm\.download-ci-llvm=true/--set=llvm.download-ci-llvm=false --set=llvm.targets=X86 --set=llvm.link-jobs=1/' "$rust_recipe"
fi

custom_packages="$PWD/package/terry"
mkdir -p -- "$custom_packages"
scratch=$(mktemp -d)
trap 'rm -rf -- "$scratch"' EXIT

if [[ -f .terry-third-party-releases.json ]]; then
    release_action=sources
else
    release_action=resolve
fi
python3 "$project/scripts/third-party-releases.py" "$release_action" "$PWD" > "$scratch/releases.tsv"
while IFS=$'\t' read -r name repository ref expected; do
    git init -q "$scratch/$name"
    git -C "$scratch/$name" fetch -q --depth=1 "https://github.com/$repository.git" "$ref"
    if [[ $(git -C "$scratch/$name" rev-parse 'FETCH_HEAD^{commit}') != "$expected" ]]; then
        printf 'Release tag changed since resolution: %s %s\n' "$repository" "$ref" >&2
        exit 1
    fi
    git -C "$scratch/$name" archive "$expected" | tar -xf - -C "$scratch/$name"
    printf '%s https://github.com/%s %s %s\n' "$name" "$repository" "$ref" "$expected" >> .terry-source-versions
done < "$scratch/releases.tsv"
python3 "$project/scripts/core_releases.py" prepare "$PWD"
test -s "$scratch/pushbot/Makefile" && test -s "$scratch/pushbot/po/zh_Hans/pushbot.po" || {
    echo 'Expected the PushBot source recipe and Simplified Chinese translation in its release.' >&2
    exit 1
}
cat .terry-source-versions

# Use one provider for each package name from the specified upstreams.
rm -f -- package/feeds/packages/open-app-filter \
    package/feeds/packages/pushbot-bark-crypto \
    package/feeds/packages/adguardhome \
    package/feeds/luci/luci-app-appfilter \
    package/feeds/luci/luci-app-adguardhome
grep -Fxq 'PKG_NAME:=luci-app-adguardhome-manager' "$scratch/adguardhome/luci-app-adguardhome/Makefile"
for recipe in \
    adguardhome/luci-app-adguardhome \
    oaf/luci-app-oaf oaf/oaf oaf/open-app-filter; do
    test -f "$scratch/$recipe/Makefile"
    cp -a -- "$scratch/$recipe" "$custom_packages/"
done
for recipe in luci-app-pushbot pushbot-bark-crypto; do
    source_dir="$scratch/${recipe#luci-app-}"
    test -s "$source_dir/Makefile"
    mkdir -p -- "$custom_packages/$recipe"
    git -C "$source_dir" archive FETCH_HEAD | tar -xf - -C "$custom_packages/$recipe"
done

install -D -m 0644 "$project/files/etc/board.d/98-terry-network" files/etc/board.d/98-terry-network
install -D -m 0644 "$project/files/lib/preinit/81-terry-network" files/lib/preinit/81-terry-network
install -D -m 0644 "$project/files/etc/uci-defaults/98-terry-gpt" files/etc/uci-defaults/98-terry-gpt
install -D -m 0644 "$project/files/etc/uci-defaults/zz-terry-luci-ucode" files/etc/uci-defaults/zz-terry-luci-ucode
install -D -m 0644 "$project/files/etc/uci-defaults/zz-terry-network-defaults" files/etc/uci-defaults/zz-terry-network-defaults

# Copy only the public controls and views, never the local PPPoE provisioning file.
for path in etc/config/terry_performance usr/libexec/terry-net-shape \
    usr/share/terry-luci/uhttpd.uc \
    usr/lib/lua/luci/terry_oaf_rates.lua usr/lib/lua/luci/terry_oaf_traffic.lua \
    usr/libexec/terry-oaf-rates usr/share/terry-oaf/rates.nft \
    usr/share/luci/menu.d/terry-onliner.json usr/share/rpcd/acl.d/terry-onliner.json \
    www/luci-static/resources/tools/terryhosts.js \
    www/luci-static/resources/view/status/terry-onliner.js \
    usr/share/luci/menu.d/luci-app-terry-performance.json \
    usr/share/rpcd/acl.d/luci-app-terry-performance.json \
    www/luci-static/resources/view/network/terry-performance.js; do
    install -D -m 0644 "$project/files/$path" "files/$path"
done
for path in etc/init.d/terry_performance etc/init.d/terry_oaf_rates etc/init.d/terry_nlbwmon \
    usr/libexec/terry-net-performance \
    usr/libexec/rpcd/luci.terry_performance; do
    install -D -m 0755 "$project/files/$path" "files/$path"
done

# Load the BBR module without overriding the kernel's default congestion control.
bbr_sysctl=package/kernel/linux/files/sysctl-tcp-bbr.conf
if [[ -f $bbr_sysctl ]]; then
    sed -i '/^net\.ipv4\.tcp_congestion_control=bbr$/d' "$bbr_sysctl"
fi

# Intel i801 can register the iTCO device. Probe it before the boot-time watchdog driver.
sed -i 's/i2c_defaults,$(I2C_I801_MODULES),59)/i2c_defaults,$(I2C_I801_MODULES),49,1)/' \
    package/kernel/linux/modules/i2c.mk

# Keep the stable official URL as the Chinese defaults' fallback; retain an explicitly configured mirror.
sed -i 's|apk_mirror="https://mirrors.vsean.net/openwrt"|apk_mirror="https://downloads.immortalwrt.org"|' \
    package/emortal/default-settings/files/99-default-settings-chinese

# Only the factory password database is edited. Sysupgrade restores the user's saved /etc/shadow.
factory_shadow=package/base-files/files/etc/shadow
sed -i 's/^root:[^:]*:/root::/' "$factory_shadow"
grep -q '^root::' "$factory_shadow"

os_release=package/base-files/files/usr/lib/os-release
openwrt_release=package/base-files/files/etc/openwrt_release
sed -i -e 's/^PRETTY_NAME="%D %V"$/PRETTY_NAME="%D %V by Terry"/' "$os_release"
sed -i -e "s/^DISTRIB_DESCRIPTION='%D %V %C'$/DISTRIB_DESCRIPTION='%D %V by Terry'/" "$openwrt_release"
grep -Fxq 'PRETTY_NAME="%D %V by Terry"' "$os_release"
grep -Fxq "DISTRIB_DESCRIPTION='%D %V by Terry'" "$openwrt_release"

release_tag=$(git describe --tags --exact-match HEAD)
[[ $release_tag =~ ^v([0-9]+\.[0-9]+\.[0-9]+)$ ]] || { echo 'Expected a stable ImmortalWrt release tag.' >&2; exit 1; }
release=${BASH_REMATCH[1]}

# Keep this feed separate from customfeeds.list, which can be restored after flashing.
install -D -m 0644 "$project/scripts/openwrt-passwall-build.pub" files/etc/apk/keys/openwrt-passwall-build.pem
install -d files/etc/apk/repositories.d
manager_key="$scratch/adguardhome/keys/public-key.pem"
echo "c9ce1f37a110ad98e2e6f67a4a4a4c6473919286cddb0790d0c8692d2f43a525  $manager_key" | sha256sum -c -
install -m 0644 "$manager_key" files/etc/apk/keys/terrytyc-adguardhome.pem
printf '%s\n' '@terrytyc https://terrytyc.github.io/luci-app-adguardhome/packages/packages.adb' \
    > files/etc/apk/repositories.d/terrytyc-adguardhome.list
printf 'https://master.dl.sourceforge.net/project/openwrt-passwall-build/releases/packages-%s/x86_64/passwall2/packages.adb\n' \
    "${release%.*}" > files/etc/apk/repositories.d/passwall2.list

seed="$scratch/x86-64.config"
cp -- "$project/configs/x86-64.config" "$seed"
printf 'CONFIG_VERSION_NUMBER="%s"\nCONFIG_VERSION_REPO="https://downloads.immortalwrt.org/releases/%s"\n' \
    "$release" "$release" >> "$seed"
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
