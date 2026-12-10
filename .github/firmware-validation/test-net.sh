#!/usr/bin/env bash
set -Eeuo pipefail
trap 'printf "FAIL client fixture line %s status %s\n" "$LINENO" "$?" >&2' ERR

# All generated devices are local to this disposable VM test. Neither LAN
# bridge has a host address, an uplink or a connection to the other bridge.
state=/var/tmp/terry-fw-lan-probe
gateway=192.168.1.254

setup() {
    test "$(id -u)" = 0
    for name in ttywan0 ttylan1 ttylan2 ttybr1 ttybr2 ttyvp1 ttyvp2 ttyclient1 ttyclient2; do
        if ip link show dev "$name" >/dev/null 2>&1; then
            printf 'Test device already exists: %s\n' "$name" >&2
            return 1
        fi
    done
    for i in 1 2; do
        if [[ -e /run/netns/ttyns$i ]]; then
            printf 'Test namespace ttyns%s already exists\n' "$i" >&2
            return 1
        fi
    done
    mkdir -m 700 "$state"
    local owner=${SUDO_USER:-$(id -un)}
    for tap in ttywan0 ttylan1 ttylan2; do
        ip tuntap add dev "$tap" mode tap user "$owner"
        sysctl -qw "net.ipv6.conf.$tap.disable_ipv6=1"
        ip link set dev "$tap" up
    done
    for i in 1 2; do
        ip netns add "ttyns$i"
        ip link add "ttybr$i" type bridge stp_state 0 forward_delay 0
        sysctl -qw "net.ipv6.conf.ttybr$i.disable_ipv6=1"
        ip link add "ttyvp$i" type veth peer name "ttyclient$i"
        sysctl -qw "net.ipv6.conf.ttyvp$i.disable_ipv6=1"
        ip link set "ttyclient$i" netns "ttyns$i"
        ip -n "ttyns$i" link set "ttyclient$i" address "02:ce:00:00:00:0$i"
        ip netns exec "ttyns$i" sysctl -qw "net.ipv6.conf.ttyclient$i.disable_ipv6=1"
        ip -n "ttyns$i" link set lo up
        ip -n "ttyns$i" link set "ttyclient$i" up
        ip link set "ttybr$i" up
        ip link set "ttylan$i" master "ttybr$i"
        ip link set "ttyvp$i" master "ttybr$i"
        ip link set "ttyvp$i" up
        # Docker can drop bridged IP traffic on a hosted runner. Limit this
        # exception to frames staying inside this fixture's one LAN segment.
        if command -v iptables >/dev/null; then
            iptables -w -I FORWARD 1 -i "ttybr$i" -o "ttybr$i" -j ACCEPT
        fi
    done
    cat >"$state/lease-hook" <<'HOOK'
#!/bin/sh
case "$1" in
  bound|renew)
    printf '%s\n' "$ip" "$lease" "$subnet" "$router" "$dns" "$domain" > "/var/tmp/terry-fw-lan-probe/lease-$interface"
    ;;
esac
HOOK
    chmod 700 "$state/lease-hook"
    if ! "$state/lease-hook" deconfig; then
        findmnt -n -o TARGET,OPTIONS -T "$state/lease-hook"; return 1
    fi
    echo 'PASS isolated topology prepared'
}

cleanup() {
    if [[ ! -d "$state" ]]; then return; fi
    for i in 1 2; do
        if command -v iptables >/dev/null; then
            iptables -w -D FORWARD -i "ttybr$i" -o "ttybr$i" -j ACCEPT 2>/dev/null || :
        fi
        ip netns del "ttyns$i" 2>/dev/null || :
        ip link del "ttyvp$i" 2>/dev/null || :
        ip link del "ttybr$i" 2>/dev/null || :
    done
    for tap in ttywan0 ttylan1 ttylan2; do ip tuntap del dev "$tap" mode tap 2>/dev/null || :; done
    rm -rf -- /var/tmp/terry-fw-lan-probe
}

passed() { printf 'PASS %s\n' "$*"; }
failed() { printf 'FAIL %s\n' "$*" >&2; failures=$((failures + 1)); }
check() {
    local test_name=$1 value=$2 expected=$3
    if [[ "$value" == "$expected" ]]; then passed "$test_name = $expected"; else failed "$test_name expected $expected, got ${value:-<empty>}"; fi
}

test_clients() {
    local count=$1 failures=0 i ns iface offer expected host ip lease subnet routers servers domain configured
    local -a actual_ips=()
    local client=(udhcpc)
    if ! command -v udhcpc >/dev/null; then client=(busybox udhcpc); fi
    if [[ ! -x "$state/lease-hook" ]]; then
        echo 'FAIL DHCP client lease callback is missing or inaccessible'; return 1
    fi
    for ((i=1; i<=count; i++)); do
        ns="ttyns$i"; iface="ttyclient$i"; host="terry-probe$i"; expected="192.168.1.$((99+i))"; offer="$state/lease-$iface"
        rm -f -- "$offer"
        if ip netns exec "$ns" timeout 48 "${client[@]}" -f -q -n -t 9 -T 4 -i "$iface" -p "$state/$iface.pid" \
            -x "hostname:$host" -O domain -s "$state/lease-hook" >"$state/$iface.log" 2>&1 && [[ -s "$offer" ]]; then
            mapfile -t fields <"$offer"
            ip=${fields[0]:-}; lease=${fields[1]:-}; subnet=${fields[2]:-}
            routers=${fields[3]:-}; servers=${fields[4]:-}; domain=${fields[5]:-}
            check "$iface DHCP address" "$ip" "$expected"
            check "$iface DHCP lease seconds" "$lease" 86400
            check "$iface DHCP netmask" "$subnet" 255.255.255.0
            check "$iface DHCP router" "$routers" "$gateway"
            check "$iface DHCP DNS" "$servers" "$gateway"
            check "$iface DHCP search domain" "$domain" lan
            if [[ "$ip" =~ ^192\.168\.1\.[0-9]{1,3}$ ]]; then configured=$ip; else configured="192.168.1.$((220+i))"; fi
        else
            failed "$iface did not complete DHCP DORA within 48 seconds"
            configured="192.168.1.$((220+i))"
        fi
        actual_ips[$i]="$configured"
        ip -n "$ns" addr replace "$configured/24" dev "$iface"
        local answer=''
        for _ in 1 2 3; do
            answer=$(ip netns exec "$ns" dig +time=3 +tries=1 +short "@$gateway" "$host.lan." A 2>/dev/null) || :
            [[ "$answer" == "$configured" ]] && break
            sleep 1
        done
        check "$iface LAN DNS $host.lan" "$answer" "$configured"
    done
    if ((count == 2)); then
        ip -n ttyns1 route replace default via "$gateway" dev ttyclient1
        if ip netns exec ttyns1 ping -c 2 -W 3 -w 9 198.18.0.1 >/dev/null; then
            passed 'LAN client reached isolated PPPoE peer through WAN forwarding and NAT'
        else
            failed 'LAN client did not reach isolated PPPoE gateway'
        fi
        if ip netns exec ttyns1 ping -c 2 -W 3 -w 9 "${actual_ips[2]}" >/dev/null; then
            passed 'guest bridged traffic from eth1 client to eth2 client'
        else
            failed 'no client-to-client forwarding across the two guest LAN ports'
        fi
    fi
    local code=''
    for _ in 1 2 3; do
        code=$(ip netns exec ttyns1 curl --noproxy '*' --proto '=http,https' --proto-redir '=http,https' \
            --location --max-redirs 5 --insecure --silent --connect-timeout 5 --max-time 25 \
            -o "$state/luci.html" -w '%{http_code}' "http://$gateway/cgi-bin/luci/") || :
        [[ "$code" == 200 || "$code" == 403 ]] && break
        sleep 2
    done
    if [[ "$code" == 403 ]] && grep -qi 'luci_password' "$state/luci.html"; then
        passed 'LAN LuCI returned its login form with HTTP 403 to an unauthenticated client'
    else
        check 'LAN LuCI HTTP status after redirects' "$code" 200
    fi
    if [[ -s "$state/luci.html" ]] && grep -Eiq 'LuCI|/luci-static/|/cgi-bin/luci' "$state/luci.html"; then
        passed 'LAN page contains LuCI assets or application links'
    else
        failed 'LAN response missing LuCI content'
    fi
    (( failures == 0 ))
}

test_login() {
    local base="http://$gateway/cgi-bin/luci" endpoint code
    local client=(ip netns exec ttyns1 curl --noproxy '*' --silent --show-error --insecure
        --location --max-redirs 5 --connect-timeout 5 --max-time 25
        --proto '=http,https' --proto-redir '=http,https')
    endpoint=$("${client[@]}" -o /dev/null -w '%{url_effective}' "$base/")
    base=${endpoint%%/cgi-bin/luci*}/cgi-bin/luci
    "${client[@]}" --no-location --cookie-jar "$state/cookies" -o "$state/login.html" \
        --data-urlencode 'luci_username=root' --data-urlencode 'luci_password=Terry-Disposable-VM-Test-Only-9Qx' "$base/admin/status/overview"
    grep -Eq '[[:space:]]sysauth[^[:space:]]*[[:space:]]' "$state/cookies" || { echo 'FAIL LuCI did not issue an authenticated cookie'; return 1; }
    code=$("${client[@]}" --cookie "$state/cookies" -o "$state/status.html" -w '%{http_code}' "$base/admin/status/overview")
    if [[ "$code" != 200 ]] || grep -qi 'name="luci_password"' "$state/status.html"; then
        echo "FAIL authenticated LuCI status page (HTTP $code)"; return 1
    fi
    passed 'authenticated LuCI login and status page from LAN'
    "${client[@]}" --cookie "$state/cookies" -o "$state/pushbot.json" "$base/admin/services/pushbot/detect_pkgmgr"
    "${client[@]}" --cookie "$state/cookies" -o "$state/onliner.json" "$base/admin/status/onliner/onliner?status=1"
    python3 - "$state" <<'PY'
import json, sys
from pathlib import Path
state = Path(sys.argv[1])
def read(name):
    try:
        result = json.loads((state / (name + ".json")).read_bytes())
        return result if isinstance(result, dict) else {}
    except (ValueError, OSError):
        return {}
pkgmgr = read("pushbot").get("pkgmgr") == "apk"
clients = read("onliner").get("onlines")
listed = isinstance(clients, list)
visible = listed and "02:ce:00:00:00:01" in json.dumps(clients).lower()
for ok, label in [(pkgmgr, "PushBot detected APK through its authenticated LuCI endpoint"),
                  (listed, "Onliner returned its client list through LuCI"),
                  (visible, "Onliner identified the test LAN client")]:
    print(("PASS " if ok else "FAIL ") + label)
sys.exit(not (pkgmgr and listed and visible))
PY
}

case "${1:-}" in
    setup) setup ;;
    run) test_clients 2 ;;
    run2) test_clients 1 ;;
    login) test_login ;;
    cleanup) cleanup ;;
    *) echo 'Usage: test-net.sh setup|run|run2|cleanup' >&2; exit 2 ;;
esac
