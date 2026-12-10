#!/bin/sh
ports=$1
release=$2
failed=0
check() {
    name=$1
    shift
    if "$@" >/dev/null 2>&1; then return; fi
    printf '\nTERRY_FAIL %s\n' "$name"
    failed=1
}
eq() { [ "$(uci -q get "$1")" = "$2" ]; }
bridge_ports() {
    set -- /sys/class/net/eth[0-9]*; [ "$#" -eq "$ports" ] || return 1
    set -- /sys/class/net/br-lan/brif/*; [ "$#" -eq "$((ports - 1))" ] || return 1
    i=1
    while [ "$i" -lt "$ports" ]; do
        [ -e "/sys/class/net/br-lan/brif/eth$i" ] || return 1
        i=$((i + 1))
    done
}
no_v6() { [ "$(cat "/proc/sys/net/ipv6/conf/$1/disable_ipv6")" = 1 ] && ! ip -6 addr show dev "$1" | grep -q 'inet6 '; }
official_feeds() {
    urls=$(grep -hsE '^[[:space:]]*https?://' /etc/apk/repositories /etc/apk/repositories.d/*.list)
    [ -n "$urls" ] || return 1
    for url in $urls; do
        case "$url" in "https://downloads.immortalwrt.org/releases/$release/"*/packages.adb) ;; *) return 1 ;; esac
    done
}
# netifd, the firewall and dnsmasq start asynchronously after UCI defaults have run.
for i in $(seq 1 90); do
    if [ -d /sys/class/net/br-lan/brif ] && pidof dnsmasq >/dev/null && pidof uhttpd >/dev/null && nft list table inet fw4 >/dev/null 2>&1; then break; fi
    sleep 1
done
check uefi test -d /sys/firmware/efi
check signature grep -Fx "PRETTY_NAME=\"ImmortalWrt $release by Terry\"" /etc/os-release
check official-stable-apk official_feeds
check initial-network-applied test ! -e /etc/.terry-network-pending
check lan-members bridge_ports
check lan-address sh -c "ip -4 addr show br-lan | grep -q 'inet 192\\.168\\.1\\.254/24'"
check wan-port eq network.wan.device eth0
check wan-protocol eq network.wan.proto pppoe
check wan-credentials sh -c '[ -n "$(uci -q get network.wan.username)" ] && [ -n "$(uci -q get network.wan.password)" ]'
if [ "$3" = 1 ]; then
    if command -v sha256sum >/dev/null; then echo SHA_OK; else echo SHA_MISSING; fi
    sample=$(printf '%s\0%s' 'a' 'b' | sha256sum)
    if [ "${sample%% *}" = 59b271ae1bbcb1d31d41929817f4b16fb439eb4f31520b5ad1d5ce98920a7138 ]; then echo HASH_SAMPLE_OK; else echo HASH_SAMPLE_BAD; fi
    digest=$(printf '%s\0%s' "$(uci -q get network.wan.username)" "$(uci -q get network.wan.password)" | sha256sum)
    printf '\nTERRY_WAN_DIGEST %s\n' "${digest%% *}"
fi
check lan-ipv6 no_v6 br-lan
check wan-ipv6 no_v6 eth0
check wan6-absent sh -c '! uci -q get network.wan6'
check ra eq dhcp.lan.ra disabled
check dhcpv6 eq dhcp.lan.dhcpv6 disabled
check ndp eq dhcp.lan.ndp disabled
check dhcp-start eq dhcp.lan.start 100
check dhcp-count eq dhcp.lan.limit 100
check dhcp-lease eq dhcp.lan.leasetime 24h
check dhcp-authoritative eq 'dhcp.@dnsmasq[0].authoritative' 1
check dhcp-sequential eq 'dhcp.@dnsmasq[0].sequential_ip' 1
check lan-dns eq 'dhcp.@dnsmasq[0].interface' lan
check dns-local-service eq 'dhcp.@dnsmasq[0].localservice' 1
check dns-domain eq 'dhcp.@dnsmasq[0].domain' lan
check dns-local eq 'dhcp.@dnsmasq[0].local' /lan/
check dns-rebind eq 'dhcp.@dnsmasq[0].rebind_protection' 0
check dns-cache grep -hsx 'cache-size=0' /var/etc/dnsmasq.conf.*
check packet-steering eq network.globals.packet_steering 2
check fullcone eq 'firewall.@defaults[0].fullcone' 1
check software-offload eq 'firewall.@defaults[0].flow_offloading' 0
check hardware-offload eq 'firewall.@defaults[0].flow_offloading_hw' 0
check firewall nft list table inet fw4
check luci pidof uhttpd
check tmpfs awk '$2=="/tmp" && $3=="tmpfs" {found=1} END {exit !found}' /proc/mounts
exit "$failed"
