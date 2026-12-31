#!/bin/sh
# Serial retries may enqueue the same command twice on a slow guest.
mkdir /tmp/terry-check-started 2>/dev/null || exit 1
printf '\nTERRY_START\n'
ports=$1
release=$2
failed=0
check() {
    name=$1
    shift
    printf '\nTERRY_CHECK %s\n' "$name"
    if "$@" >/dev/null 2>&1; then return; fi
    printf '\nTERRY_FAIL %s\n' "$name"
    failed=1
}
eq() { [ "$(uci -q get "$1")" = "$2" ]; }
passwall_geodata() {
    local dir
    dir=$(uci -q get 'passwall.@global_rules[0].v2ray_location_asset') || return 1
    [ "$dir" = /usr/share/v2ray/ ] && [ -s "${dir}geoip.dat" ] && [ -s "${dir}geosite.dat" ] || return 1
    [ "$ports" = 2 ] || return 0
    # Exercise the installed generator inside this disposable guest. Use
    # only synthetic settings and Xray's config test, never start a proxy.
    (
        cache=$(mktemp -d /tmp/terry-geo.XXXXXX) || exit 1
        trap 'rm -rf "$cache"' EXIT
        export XRAY_LOCATION_ASSET="$cache/geodata"
        mkdir "$XRAY_LOCATION_ASSET" || exit 1
        ln -s "$dir/geoip.dat" "$dir/geosite.dat" "$XRAY_LOCATION_ASSET/" || exit 1
        for fake in 0 1; do
            timeout 15 lua - "$cache" "$fake" > "$cache/check.json" <<'LUA' || exit 1
local cache, fake = arg[1], arg[2] == "1"
arg = {} -- disable the generator's CLI entry point
local api = require "luci.passwall.api"
api.CACHE_PATH = cache
api.uci_get_c = function(section)
    if section == "sample" then
        return { [".name"]="sample", [".type"]="nodes", type="Xray", protocol="vless",
            address="192.0.2.1", port="443", transport="raw", stream_security="tls",
            tls_serverName="proxy.example.invalid", uuid="00000000-0000-4000-8000-000000000001" }
    end
end
local xray = require "luci.passwall.util_xray"
local doh = "https://dns.example.invalid/dns-query"
local raw = xray.gen_config({flag="test", node="sample", no_run="1", redir_port="10400",
    dns_listen_port="10530", remote_dns_query_strategy="UseIPv4",
    remote_dns_doh=doh .. ",192.0.2.2", remote_dns_fake=fake and "1" or nil})
local config = assert(api.jsonc.parse(raw))
local proxy, remote, synthetic
for _, out in ipairs(config.outbounds) do
    if out.protocol == "vless" then proxy = out.tag end
end
for _, server in ipairs(config.dns.servers) do
    if server.address == doh then
        assert(not remote and (not server.port or tonumber(server.port) == 443))
        remote = server.tag or config.dns.tag
    end
    if server.address == "fakedns" then synthetic = true end
end
-- Xray picks the first matching rule. nil means the synthetic TCP/443
-- request cannot be classified offline. Xray still validates the config.
assert(type(proxy) == "string" and proxy ~= "" and type(remote) == "string" and remote ~= "")
local function includes443(ports)
    if type(ports) == "number" then return ports == 443 end
    if type(ports) ~= "string" then return nil end
    local result = false
    for item in ports:gmatch("[^,]+") do
        local first, last = item:match("^%s*(%d+)%s*%-%s*(%d+)%s*$")
        first = tonumber(first or item:match("^%s*(%d+)%s*$"))
        last = tonumber(last) or first
        if not first or last < first or last > 65535 then
            result = nil -- e.g. an env: reference; another item can still match
        elseif first <= 443 and 443 <= last then
            return true
        end
    end
    return result
end
local known = {inboundTag=true, ruleTag=true, type=true, network=true, port=true, outboundTag=true}
local function matches(rule)
    if rule.inboundTag and type(rule.inboundTag) ~= "table" then return nil end
    if rule.inboundTag and #rule.inboundTag > 0 then
        local found = false
        for _, tag in ipairs(rule.inboundTag) do
            if tag == remote then found = true end
        end
        if not found then return false end
    end
    if rule.network and rule.network ~= "" then
        local network = rule.network
        if type(network) == "table" then network = table.concat(network, ",") end
        if type(network) ~= "string" then return nil end
        network = network:gsub("%s", "")
        if network == "udp" then return false end
        if network ~= "tcp" and network ~= "tcp,udp" and network ~= "udp,tcp" then return nil end
    end
    if rule.port then
        local match = includes443(rule.port)
        if not match then return match end
    end
    for key in pairs(rule) do if not known[key] then return nil end end
    return true
end
-- An earlier conditional rule and the first guaranteed match are all
-- possible destinations. Without a guaranteed match Xray uses outbound 1.
if config.routing == nil then config.routing = {} end
if config.routing.rules == nil then config.routing.rules = {} end
local rules = config.routing.rules
local fallback = config.outbounds[1].tag or ""
local possible_proxy, possible_other = false, false
local function consider(tag)
    if not tag then -- e.g. a balancer with a runtime choice of outbounds
        possible_proxy, possible_other = true, true
    elseif tag == proxy then
        possible_proxy = true
    else
        possible_other = true
    end
end
for _, rule in ipairs(rules) do
    local matched = matches(rule)
    if matched then
        fallback = rule.outboundTag
        break
    elseif matched == nil then
        consider(rule.outboundTag)
    end
end
consider(fallback)
assert(possible_proxy)
if possible_other then assert(io.open(cache .. "/doh-unknown", "w")):close() end
assert((synthetic == true) == fake and (config.fakedns ~= nil and #config.fakedns > 0) == fake)
-- Test common PassWall rules using the same Geo links as app.sh.
table.insert(rules, 1, {ip={"geoip:cn", "geoip:private"}, outboundTag="direct"})
table.insert(rules, 1, {domain={"geosite:cn", "geosite:geolocation-!cn"}, outboundTag=proxy})
print(api.jsonc.stringify(config))
if not fake then
    rules[1].domain = {"geosite:netflix", "geosite:disney"}
    local samples = assert(io.open(cache .. "/samples.json", "w"))
    samples:write(api.jsonc.stringify(config))
    samples:close()
end
LUA
            timeout 60 /usr/bin/xray run -test -format json -c "$cache/check.json" || exit 1
        done
        if [ -f "$cache/doh-unknown" ]; then
            printf '\nTERRY_WARN passwall-doh\n' >&3
        fi
        timeout 15 /usr/bin/xray run -test -format json -c "$cache/samples.json" ||
            printf '\nTERRY_WARN passwall-geosite-samples\n' >&3
    )
}
pushbot_bark_crypto() {
    # Offline probe: a two-byte payload plus a 16-byte GCM tag encodes to 24 characters.
    local reply iv ciphertext
    [ -x /usr/bin/pushbot-bark-crypto ] || return 1
    reply=$(printf '%s\n%s' '0123456789abcdef' '{}' | /usr/bin/pushbot-bark-crypto) || return 1
    iv=$(jsonfilter -s "$reply" -e '@.iv') || return 1
    ciphertext=$(jsonfilter -s "$reply" -e '@.ciphertext') || return 1
    printf '%s\n' "$iv" | grep -Eq '^[A-Za-z0-9_-]{12}$' &&
        printf '%s\n' "$ciphertext" | grep -Eq '^[A-Za-z0-9+/]{24}$'
}
uloop_task_probe() {
    # Check only the file held by the callback. Task pipe cleanup may finish later.
    timeout 10 ucode -e '
    import * as fs from "fs";
    import * as uloop from "uloop";
    uloop.init();
    gc("stop");
    let hits = 0;
    function probe() {
        let held = fs.open("/dev/null", "r");
        let path = "/proc/self/fd/" + held.fileno();
        if (fs.readlink(path) != "/dev/null") exit(2);
        let t = uloop.task(() => 42, (v) => {
            if (held && v == 42) hits++;
        }, () => null);
        if (!t) exit(3);
        for (let n = 0; n < 40 && !t.finished(); n++) uloop.run(50);
        if (!t.finished()) exit(4);
        return path;
    }
    let fd = probe();
    for (let n = 0; n < 25 && fs.readlink(fd); n++) uloop.run(10);
    if (hits != 1 || fs.readlink(fd)) exit(1);
    uloop.done();
    '
}
apk_plan_probe() (
    # The native helper returns the original status and plan to its JS parser.
    # Require the same interface on backports. Never run a real upgrade.
    sandbox=$(mktemp -d /tmp/terry-plan.XXXXXX) || exit 1
    trap 'rm -f "$sandbox/apk"; rmdir "$sandbox"' EXIT
    cat > "$sandbox/apk" <<'STUB'
#!/bin/sh
case "$*" in
    'query --fields all --format json --available --all-matches *')
        echo '[{"name":"demo","version":"2"}]'; exit 0 ;;
    '--no-progress --simulate upgrade --no-self-upgrade'|'--simulate --no-progress upgrade --no-self-upgrade')
        [ "$LC_ALL" = C ] || exit 9 ;;
    *) exit 9 ;;
esac
case "$sample" in
    conflict) echo 'ERROR: unable to select packages:'; exit 1 ;;
    missing) echo '(2/2) Upgrading demo (1 -> 2)'; echo 'OK: 1 MiB in 4 packages'; exit 0 ;;
esac
echo '(1/1) Upgrading demo@project (1 -> 2)'
echo '1 error; 1 MiB in 4 packages'
exit 1
STUB
    chmod 755 "$sandbox/apk" || exit 1
    PATH="$sandbox:$PATH"
    export PATH sample
    versions=$(/usr/libexec/package-manager-call list-available-versions) || exit 1
    [ "$(jsonfilter -s "$versions" -e '@[0].version')" = 2 ] || exit 1
    for sample in partial conflict missing; do
        result=$(/usr/libexec/package-manager-call list-upgradable) || exit 1
        code=$(jsonfilter -s "$result" -e '@.code') || exit 1
        plan=$(jsonfilter -s "$result" -e '@.stdout') || exit 1
        case "$sample:$code:$plan" in
            'partial:1:(1/1) Upgrading demo@project (1 -> 2)
1 error; 1 MiB in 4 packages'|'conflict:1:ERROR: unable to select packages:'|'missing:0:(2/2) Upgrading demo (1 -> 2)
OK: 1 MiB in 4 packages') continue ;;
            *) exit 1 ;;
        esac
    done
)
lan_bridge_section() {
    local i=0 section
    while eq "network.@device[$i]" device; do
        section="network.@device[$i]"
        if eq "$section.name" br-lan && eq "$section.type" bridge; then
            printf '%s\n' "$section"
            return
        fi
        i=$((i + 1))
    done
    return 1
}
bridge_ports() {
    local i port
    [ -d /sys/class/net/eth0 ] && [ -d /sys/class/net/br-lan/brif ] || return 1
    set -- /sys/class/net/eth[0-9]*; [ "$#" -eq "$ports" ] || return 1
    set -- /sys/class/net/br-lan/brif/*
    [ -e "$1" ] || shift
    [ "$#" -eq "$((ports - 1))" ] || return 1
    set -- $(uci -q get "$lan_bridge.ports")
    [ "$#" -eq "$((ports - 1))" ] || return 1
    for port do [ -d "/sys/class/net/br-lan/brif/$port" ] || return 1; done
    i=1
    while [ "$i" -lt "$ports" ]; do
        [ -e "/sys/class/net/br-lan/brif/eth$i" ] || return 1
        i=$((i + 1))
    done
}
no_v6() { [ "$(cat "/proc/sys/net/ipv6/conf/$1/disable_ipv6")" = 1 ] && ! ip -6 addr show dev "$1" | grep -q 'inet6 '; }
stable_feed_urls() {
    local dir=$1 arch=$2 base ui packages pw2 agh
    [ -n "$arch" ] || return 1
    base="https://master.dl.sourceforge.net/project/openwrt-passwall-build/releases/packages-${release%.*}/$arch"
    ui="$base/passwall_luci/packages.adb"
    packages="$base/passwall_packages/packages.adb"
    pw2="$base/passwall2/packages.adb"
    agh='https://terrytyc.github.io/luci-app-adguardhome/packages/packages.adb'
    [ "$(cat "$dir/repositories.d/passwall.list")" = "$(printf '%s\n' "@passwall $ui" "$packages" "$pw2")" ] || return 1
    [ ! -e "$dir/repositories.d/passwall2.list" ] || return 1
    [ "$(cat "$dir/repositories.d/terrytyc-adguardhome.list")" = "$agh" ] || return 1
    # Check the complete set too, including any duplicates in customfeeds.list.
    set -- "$dir"/repositories.d/*.list
    [ ! -f "$dir/repositories" ] || set -- "$@" "$dir/repositories"
    awk -v official="https://downloads.immortalwrt.org/releases/$release/" \
        -v ui="$ui" -v packages="$packages" -v pw2="$pw2" -v agh="$agh" '
        !NF || $1 ~ /^#/ { next }
        index($1, official) == 1 && $1 ~ /\/packages\.adb$/ { found=1; next }
        NF == 2 && $1 == "@passwall" && $2 == ui { seen[ui]++; next }
        NF == 1 && ($1 == packages || $1 == pw2 || $1 == agh) { seen[$1]++; next }
        { invalid=1 }
        END { exit !(found && !invalid && seen[ui]==1 && seen[packages]==1 && seen[pw2]==1 && seen[agh]==1) }
    ' "$@"
}
stable_feeds() {
    local dir=${1:-/etc/apk} arch
    arch=$(. /etc/openwrt_release && printf '%s' "$DISTRIB_ARCH") || return 1
    echo "c9ce1f37a110ad98e2e6f67a4a4a4c6473919286cddb0790d0c8692d2f43a525  $dir/keys/terrytyc-adguardhome.pem" | sha256sum -c - || return 1
    echo "52802b143489214e13b78f96599a147a638205cc22d9dd6d71229504e38ddc00  $dir/keys/openwrt-passwall-build.pem" | sha256sum -c - || return 1
    stable_feed_urls "$dir" "$arch"
}
adguardhome_manager() {
    local share=/usr/share/luci-app-adguardhome
    [ ! -e /usr/bin/AdGuardHome ] && [ ! -L /usr/bin/AdGuardHome ] &&
        [ -s "$share/bootstrap.tar.gz" ] &&
        [ -x /usr/libexec/agh-manager/AdGuardHome ] &&
        /bin/sh "$share/core-manager.sh" trusted &&
        ! pidof AdGuardHome >/dev/null 2>&1 || return 1
    [ -x /usr/bin/gpgv2 ] && [ -x /usr/bin/curl ] && [ -s /etc/ssl/certs/ca-certificates.crt ] &&
        [ -x /etc/init.d/AdGuardHome ] && eq aghmanager.config.enabled 0 &&
        [ -s /usr/share/luci-app-adguardhome/core-release.uc ] &&
        [ -f /etc/config/aghmanager ] && [ ! -e /etc/config/adguardhome ] || return 1
    awk '
        /^(luci-app-adguardhome-manager|luci-i18n-adguardhome-manager-zh-cn)([@=<>~]|$)/ {
            if (/[@=<>~]/ || ++seen[$0] != 1) exit 1
            count++
        }
        END { if (count != 2) exit 1 }
    ' /etc/apk/world
}
project_pins() {
    awk '
        BEGIN { main = "luci-app-passwall"; zh = "luci-i18n-passwall-zh-cn" }
        NR == FNR {
            if (/^P:/) pkg = substr($0, 3)
            if (/^V:/) version[pkg] = substr($0, 3)
            if (/^s:passwall$/) {
                if (pkg != main && pkg != zh) exit 1
                tagged[pkg]++
            }
            next
        }
        {
            pkg = $0
            sub(/[@=<>~].*$/, "", pkg)
            if (pkg == main || pkg == zh) {
                if (tagged[pkg] != 1 || $0 != pkg "@passwall") exit 1
            } else if (pkg ~ /^(appfilter|kmod-oaf|luci-app-oaf|luci-i18n-oaf-zh-cn)$/) {
                sub(/@[A-Za-z0-9_.+-]+/, "")
                if ($0 != pkg "=" version[pkg]) exit 1
            } else next
            if (++seen[pkg] != 1 || !version[pkg]) exit 1
            count++
        }
        END {
            base = version[main]
            if (count != 6 || !sub(/-r[0-9]+$/, "", base) ||
                base !~ /^[0-9]+[.][0-9]+[.][0-9]+$/ || base != version[zh]) exit 1
        }
    ' /lib/apk/db/installed /etc/apk/world
}
nlbwmon_ready() {
    local i
    /etc/init.d/terry_nlbwmon enabled && /etc/init.d/nlbwmon enabled || return 1
    for i in $(seq 1 15); do
        if [ -d /sys/module/nf_conntrack_netlink ] && pidof nlbwmon >/dev/null &&
            nlbw -c json 2>/dev/null | grep -q '"data"'; then
            return 0
        fi
        sleep 1
    done
    return 1
}
oaf_rates() {
    # The isolated guest has no PPPoE peer. Only require LAN counters and a fresh sample.
    /etc/init.d/terry_oaf_rates enabled || return 1
    local i
    for i in $(seq 1 15); do
        if nft list table bridge terry_oaf >/dev/null 2>&1 &&
            lua -e 'assert(require("luci.terry_oaf_rates").users({}))' 2>/dev/null; then
            return 0
        fi
        sleep 1
    done
    return 1
}
luci_repairs() {
    test -x /lib/apk/commit_hooks.d/95-terry-luci &&
        test -s /usr/share/terry-oaf/luci-fixes.json &&
        lua /usr/libexec/terry-luci-fixes --check
}
# Run only in the disposable two-port guest. The hook intentionally exits zero
# even if repair fails, so check the installed bytes and the second invocation.
luci_apk_post_commit() (
    target=$1
    hook=/lib/apk/commit_hooks.d/95-terry-luci
    work=$target.probe
    umask 077
    [ -f "$target" ] && [ ! -L "$target" ] && mkdir "$work" || exit 1
    trap 'if [ -f "$work/original" ]; then mv -f "$work/original" "$target" || exit 1; fi
          rm -f "$work/stale" "$work/repaired" && rmdir "$work" || exit 1' EXIT
    trap 'exit 1' HUP INT TERM
    # Only install a predecessor that round-trips to the exact shipped bytes.
    cp -p "$target" "$work/stale" || exit 1
    lua - "$target" >"$work/stale" <<'LUA'
local page = assert(io.open(arg[1], "rb"))
local text = assert(page:read("*a"))
page:close()
if arg[1]:match("/dispatcher%.uc$") then
    local fix = dofile("/usr/share/terry-luci/dispatcher.lua")
    assert(fix(text) == text)
    local stale, decl = text:gsub("(\n[ \t]*let ubus);\n", "%1 = connect();\n")
    local stock, call = stale:gsub("(\n[ \t]*http = _http;)\n[ \t]*ubus %?%?= connect%(%);", "%1")
    if decl ~= 1 or call ~= 1 then os.exit(79) end
    assert(stock ~= text and fix(stock) == text)
    assert(io.write(stock))
    return
end
local fit = dofile("/usr/share/terry-oaf/wan-axis.lua")
if fit(text) ~= text then os.exit(77) end
local stale
for start, options in text:gmatch("lineWan%s*%.%s*setOption%s*%(%s*()(%b{})") do
    local pos, grid = options:match([=[[%s,{]['"]?grid['"]?%s*:%s*()(%b{})]=])
    if grid then
        local old, left = grid:gsub([=[(['"]?left['"]?%s*:%s*)8(%s*[,}])]=], "%1'8%%'%2")
        local clipped, label = old:gsub([=[(['"]?containLabel['"]?%s*:%s*)true(%s*[,}])]=], "%1false%2")
        if left == 1 and label == 1 then
            if stale then os.exit(77) end
            local at = start + pos - 1
            stale = text:sub(1, at-1) .. clipped .. text:sub(at+#grid)
        end
    end
end
if not stale then os.exit(78) end
assert(stale ~= text and fit(stale) == text)
assert(io.write(stale))
LUA
    case $? in
        0) ;;
        77) printf '\nTERRY_SKIP luci-apk-post-commit unknown-or-ambiguous-layout\n' >&3; exit 0 ;;
        78) printf '\nTERRY_SKIP luci-apk-post-commit different-upstream-margins\n' >&3; exit 0 ;;
        79) printf '\nTERRY_SKIP luci-dispatcher-post-commit different-upstream-layout\n' >&3; exit 0 ;;
        *) exit 1 ;;
    esac
    mv "$target" "$work/original" && cp -p "$work/stale" "$target" || exit 1
    lua /usr/libexec/terry-luci-fixes --check
    [ "$?" = 1 ] && cmp -s "$work/stale" "$target" || exit 1
    # Unrelated installs must leave the predecessor alone. Reinstalling the
    # exact same bytes on a new inode must select its repair group.
    "$hook" pre-commit && "$hook" post-commit && cmp -s "$work/stale" "$target" &&
        "$hook" pre-commit && mv -f "$work/stale" "$target" &&
        "$hook" post-commit && cmp -s "$work/original" "$target" &&
        ln "$target" "$work/repaired" && "$hook" pre-commit && "$hook" post-commit &&
        [ "$target" -ef "$work/repaired" ] && cmp -s "$work/original" "$target" &&
        lua /usr/libexec/terry-luci-fixes --check || exit 1
    lua - "$work/original" "$target" <<'LUA'
local stat = require("nixio").fs.lstat
local a, b = stat(arg[1]), stat(arg[2])
assert(a.modedec == b.modedec and a.uid == b.uid and a.gid == b.gid)
LUA
)
oaf_traffic() {
    # Simulated samples exercise production logic without touching live state or requiring a peer.
    lua - <<'LUA'
local m = require "luci.terry_oaf_traffic"
local j = require "luci.jsonc"
local s = {version=1, days={}}
local t = os.time({year=2026, month=7, day=8, hour=23, min=59, sec=59})
local function take(dt, idx, up, down, boot)
    m.update(s, {name="pppoe-wan", idx=idx, upload=up, download=down}, t+dt, boot or "A")
    s = j.parse(j.stringify(s))
end
local a, b = "2026-07-08", "2026-07-09"
take(-3600, "8", 5000000000, 9000000000)
assert(s.days[a].up_bytes == 0 and s.days[a].down_bytes == 0)
take(-3598, "8", 5000000007, 9000000031)
assert(s.days[a].hours["22"].down_bytes == 15 and s.days[a].hours["23"].down_bytes == 16)
take(0, "8", 5000000010, 9000000040)
take(2, "8", 5000000021, 9000000071)
assert(s.days[a].up_bytes == 15 and s.days[a].down_bytes == 55)
assert(s.days[b].start == "00:00:00" and s.days[b].up_bytes == 6 and s.days[b].down_bytes == 16)
take(4, "9", 100, 200)
take(6, "9", 1, 0)
take(8, "9", 3, 4)
take(10, "9", 1000000, 2000000, "B")
assert(s.days[b].up_bytes == 108 and s.days[b].down_bytes == 220)
m.load = function() return s end
local hours = {date=t+1}
m.hourly(hours)
assert(#hours.hourly_traffic == 24 and hours.hourly_traffic[1].traffic.down_bytes == 220)
local history = {list={{date_str="2026-07-07",up_bytes=7,down_bytes=8},{date_str=a},{date_str=b,is_today=1}}}
m.history(history)
assert(not history.list[1].wan_start and history.total_bytes == 413 and history.wan_bytes == 328)
take(30*86400, "10", 0, 0, "B")
assert(not s.days[a] and s.days[b])
LUA
}
oaf_names() {
    lua - <<'LUA'
local rates = require "luci.terry_oaf_rates"
local util = require "luci.util"
function util.ubus(object)
    if object == "uci" then
        return {values={{mac={"02:00:00:00:00:01", "02-00-00-00-00-02"},name="NAS"}}}
    end
    return {dhcp_leases={
        {macaddr="02:00:00:00:00:03",hostname="active",expires=5},
        {macaddr="02:00:00:00:00:04",hostname="expired",expires=0}
    }}
end
local users = {{mac="02:00:00:00:00:01",nickname="Home"}, {mac="02:00:00:00:00:02"},
               {mac="02:00:00:00:00:03",hostname="*"}, {mac="02:00:00:00:00:04"}}
rates.names(users)
assert(users[1].nickname=="Home" and users[1].hostname=="NAS" and users[2].hostname=="NAS")
assert(users[3].hostname=="active" and users[4].hostname=="未命名 · 000004")
LUA
}
wireguard_idle() {
    local interfaces network rules
    interfaces=$(wg show interfaces) || return 1
    [ -z "$interfaces" ] || return 1
    network=$(uci -q show network) || return 1
    if printf '%s\n' "$network" | grep -Eq "^network\.[^.]+(\.proto='wireguard'|=wireguard_[[:alnum:]_]+)$"; then return 1; fi
    rules=$(nft list table inet fw4) || return 1
    ! printf '%s\n' "$rules" | grep -Eq 'udp dport 51820 .*accept'
}
performance_defaults() {
    local status
    /etc/init.d/terry_performance enabled &&
        test -s /usr/share/luci/menu.d/luci-app-terry-performance.json &&
        test -s /usr/share/rpcd/acl.d/luci-app-terry-performance.json &&
        test -s /www/luci-static/resources/view/network/terry-performance.js &&
        eq terry_performance.main.congestion cubic && eq terry_performance.main.qdisc fq_codel &&
        eq terry_performance.main.tcp_wmem 32 && eq terry_performance.main.tcp_rmem 32 &&
        eq terry_performance.main.wmem_max 32 && eq terry_performance.main.rmem_max 32 &&
        eq terry_performance.main.wmem_default max && eq terry_performance.main.rmem_default max &&
        eq terry_performance.main.shaper off && eq terry_performance.main.upload 110 &&
        eq terry_performance.main.download 0 || return 1
    status=$(ubus call luci.terry_performance status '{}') || return 1
    [ "$(jsonfilter -s "$status" -e '@.state')" = off ] &&
        [ "$(jsonfilter -s "$status" -e '@.congestion')" = cubic ] &&
        [ "$(jsonfilter -s "$status" -e '@.qdisc')" = fq_codel ] &&
        [ "$(jsonfilter -s "$status" -e '@.tcp_wmem')" = 33554432 ] &&
        [ "$(jsonfilter -s "$status" -e '@.tcp_rmem')" = 33554432 ] &&
        [ "$(jsonfilter -s "$status" -e '@.wmem_max')" = 33554432 ] &&
        [ "$(sysctl -n net.core.wmem_max)" = 33554432 ] &&
        [ "$(jsonfilter -s "$status" -e '@.wmem_default')" = "$(sysctl -n net.core.wmem_max)" ] &&
        [ "$(jsonfilter -s "$status" -e '@.rmem_max')" = 33554432 ] &&
        [ "$(sysctl -n net.core.rmem_max)" = 33554432 ] &&
        [ "$(jsonfilter -s "$status" -e '@.rmem_default')" = "$(sysctl -n net.core.rmem_max)" ] &&
        [ "$(sysctl -n net.core.wmem_default)" = "$(sysctl -n net.core.wmem_max)" ] &&
        [ "$(sysctl -n net.core.rmem_default)" = "$(sysctl -n net.core.rmem_max)" ] &&
        [ "$(awk '{print $3}' /proc/sys/net/ipv4/tcp_wmem)" = 33554432 ] &&
        [ "$(awk '{print $3}' /proc/sys/net/ipv4/tcp_rmem)" = 33554432 ] &&
        [ ! -e /sys/class/net/ifb-terry-net ] && [ ! -e /var/run/terry-net-shape.state ]
}
# Use a private UCI directory in the disposable guest. No changes to saved settings.
performance_buffers() (
    local work old_w old_r old_dw old_dr old_mw old_mr baseline
    work=$(mktemp -d /tmp/terry-buffers.XXXXXX) || exit 1
    trap 'rm -f "$work/terry_performance"; rmdir "$work"; /usr/libexec/terry-net-performance apply' EXIT
    old_w=$(sysctl -n net.ipv4.tcp_wmem) || exit 1
    old_r=$(sysctl -n net.ipv4.tcp_rmem) || exit 1
    old_mw=$(sysctl -n net.core.wmem_max) || exit 1
    old_mr=$(sysctl -n net.core.rmem_max) || exit 1
    old_dw=$(sysctl -n net.core.wmem_default) || exit 1
    old_dr=$(sysctl -n net.core.rmem_default) || exit 1
    baseline=$(cat /var/run/terry-performance.buffers) || exit 1
    sed -e "s/option tcp_wmem '32'/option tcp_wmem '8'/" \
        -e "s/option tcp_rmem '32'/option tcp_rmem '128'/" \
        -e "s/option wmem_default 'max'/option wmem_default '4096'/" \
        -e "s/option wmem_max '32'/option wmem_max '128'/" \
        -e "s/option rmem_max '32'/option rmem_max '16'/" \
        /etc/config/terry_performance > "$work/terry_performance" || exit 1
    UCI_CONFIG_DIR="$work" /usr/libexec/terry-net-performance apply || exit 1
    [ "$(sysctl -n net.core.wmem_max)" = 134217728 ] &&
        [ "$(sysctl -n net.core.rmem_max)" = 16777216 ] &&
        [ "$(sysctl -n net.core.wmem_default)" = 4194304 ] &&
        [ "$(sysctl -n net.core.rmem_default)" = 16777216 ] || exit 1
    [ "$(awk '{print $3}' /proc/sys/net/ipv4/tcp_wmem)" = 8388608 ] &&
        [ "$(awk '{print $3}' /proc/sys/net/ipv4/tcp_rmem)" = 134217728 ] || exit 1
    /usr/libexec/terry-net-performance apply &&
        [ "$(sysctl -n net.ipv4.tcp_wmem)" = "$old_w" ] &&
        [ "$(sysctl -n net.ipv4.tcp_rmem)" = "$old_r" ] &&
        [ "$(sysctl -n net.core.wmem_max)" = "$old_mw" ] &&
        [ "$(sysctl -n net.core.rmem_max)" = "$old_mr" ] &&
        [ "$(sysctl -n net.core.wmem_default)" = "$old_dw" ] &&
        [ "$(sysctl -n net.core.rmem_default)" = "$old_dr" ] &&
        [ "$(cat /var/run/terry-performance.buffers)" = "$baseline" ]
)
# Exercise tc on a disposable device in the isolated guest, never on its WAN or LAN.
performance_queues() (
    . /usr/libexec/terry-net-shape
    _shape_state=/tmp/terry-test-shape.state
    ip link add dev tperf-test type ifb || exit 1
    trap 'shape_clear; ip link del dev tperf-test' EXIT
    ip link set dev tperf-test up || exit 1
    for q in pfifo_fast fq codel sfq; do
        tc qdisc add dev tperf-test root handle 701: "$q" || exit 1
        tc qdisc del dev tperf-test root || exit 1
    done
    tc qdisc add dev tperf-test root handle 701: fq_codel || exit 1
    if shape_apply tperf-test cake 110 0; then exit 1; fi
    tc qdisc show dev tperf-test | grep -q 'fq_codel 701: root' || exit 1
    tc qdisc del dev tperf-test root || exit 1
    for mode in cake htb tbf; do
        shape_apply tperf-test "$mode" 110 250 || exit 1
        [ "$(shape_status)" = "tperf-test $mode 110 250" ] || exit 1
    done
    shape_clear && [ ! -e /sys/class/net/ifb-terry-net ] && [ ! -e "$_shape_state" ]
)
luci_request() {
    curl --noproxy '*' --silent --show-error --insecure --connect-timeout 3 --max-time 15 "$@"
}
luci_handler() {
    local pid map=/cgi-bin/luci=/usr/share/ucode/luci/uhttpd.uc
    [ -x /www/cgi-bin/luci ] && [ -s /usr/share/ucode/luci/uhttpd.uc ] || return 1
    [ "$(uci -q get uhttpd.main.ucode_prefix)" = "$map" ] || return 1
    for pid in $(pidof uhttpd); do
        grep -q '/uhttpd_ucode.so' "/proc/$pid/maps" &&
            tr '\000' '\n' < "/proc/$pid/cmdline" | grep -Fxq "${map#*=}" && return 0
    done
    return 1
}
luci_parallel() (
    # Exercise the ubus connection in several workers and check login isolation.
    base=$1
    jar=$2
    pids=
    for page in status/overview status/onliner services/oaf/dashboard services/oaf/users/list; do
        (
            code=$(luci_request -b "$jar" -o /dev/null -w '%{http_code}' "$base/admin/$page") &&
                [ "$code" = 200 ]
        ) &
        pids="$pids $!"
    done
    failed=0
    code=$(luci_request -o /dev/null -w '%{http_code}' "$base/admin/status/overview") || failed=1
    [ "$code" = 403 ] || failed=1
    for pid in $pids; do wait "$pid" || failed=1; done
    exit "$failed"
)
luci_empty_login() {
    local overview url code jar=/tmp/terry-luci-cookies
    overview=http://127.0.0.1/cgi-bin/luci/admin/status/overview
    url=$(luci_request -L --max-redirs 3 -o /dev/null -w '%{url_effective}' "$overview") || return 1
    code=$(luci_request -c "$jar" -o /dev/null -w '%{http_code}' --data 'luci_username=root&luci_password=' "$url") || return 1
    [ "$code" = 302 ] && grep -Eq '[[:space:]]sysauth[^[:space:]]*[[:space:]]' "$jar" || return 1
    code=$(luci_request -b "$jar" -o /dev/null -w '%{http_code}' "$url") || return 1
    [ "$code" = 200 ] || return 1
    code=$(luci_request -b "$jar" -o /dev/null -w '%{http_code}' \
        "${url%/admin/status/overview}/admin/network/terry-performance") || return 1
    [ "$code" = 200 ] || return 1
    code=$(luci_request -b "$jar" -o /tmp/terry-onliner-view -w '%{http_code}' \
        "${url%/admin/status/overview}/admin/status/onliner") || return 1
    [ "$code" = 200 ] && grep -Fq 'terry-onliner' /tmp/terry-onliner-view || return 1
    code=$(luci_request -b "$jar" -o /tmp/terry-oaf-view -w '%{http_code}' \
        "${url%/admin/status/overview}/admin/services/oaf/dashboard") || return 1
    [ "$code" = 200 ] && grep -Fq 'function fetchActiveUsers()' /tmp/terry-oaf-view || return 1
    grep -Fq 'function renderWanTraffic(' /tmp/terry-oaf-view || return 1
    code=$(luci_request -b "$jar" -o /tmp/terry-oaf-view -w '%{http_code}' \
        "${url%/admin/status/overview}/admin/services/oaf/users/list") || return 1
    [ "$code" = 200 ] && grep -Fq "toFixed(2) + ' MB/s'" /tmp/terry-oaf-view || return 1
    luci_parallel "${url%/admin/status/overview}" "$jar"
}
# Only the synthetic, disposable two-port guest ever saves these edits.
persistence_seed() {
    cat /proc/sys/kernel/random/boot_id > /etc/.terry-boot-probe &&
        uci -q set network.lan.ipaddr=192.0.2.254 &&
        uci -q set network.lan.netmask=255.255.255.0 &&
        uci -q set network.globals.packet_steering=1 &&
        uci -q set dhcp.lan.start=110 &&
        uci -q set 'firewall.@defaults[0].fullcone=0' &&
        uci -q set terry_performance.main.congestion=reno &&
        uci -q commit network && uci -q commit dhcp &&
        uci -q commit firewall && uci -q commit terry_performance
}
persistence_verify() {
    local previous current
    read -r previous < /etc/.terry-boot-probe &&
        read -r current < /proc/sys/kernel/random/boot_id &&
        [ -n "$previous" ] && [ -n "$current" ] && [ "$previous" != "$current" ]
}
check_wan() {
    check initial-network-applied test ! -e /etc/.terry-network-pending
    check initial-network-committed test ! -e /etc/.terry-network-pending.intent
    check wan-port eq network.wan.device eth0
    check wan-protocol eq network.wan.proto pppoe
    if [ "$1" = 1 ]; then
        check wan-credentials sh -c '[ -n "$(uci -q get network.wan.username)" ] && [ -n "$(uci -q get network.wan.password)" ]'
        expected=$(sed -n 's/^# TERRY_EXPECTED //p' "$0")
        check credential-verifier-input test "${#expected}" -eq 64
        digest=$({
            printf '%s' "$(uci -q get network.wan.username)"
            head -c 1 /dev/zero
            printf '%s' "$(uci -q get network.wan.password)"
        } | sha256sum)
        actual=${digest%% *}
        check credential-verifier-tool test "${#actual}" -eq 64
        check wan-credential-bytes test "$actual" = "$expected"
    else
        check wan-no-credentials sh -c '[ -z "$(uci -q get network.wan.username)" ] && [ -z "$(uci -q get network.wan.password)" ]'
    fi
}
# This guest boots only the synthetic two-port disk. Observe the production
# procd worker without starting it or applying any changes from the test.
restore_ready() {
    local i
    for i in $(seq 1 120); do
        [ ! -f "$pending/failed" ] || return 1
        if [ ! -e /etc/uci-defaults/98-terry-restore ] && [ ! -d "$pending" ]; then
            return 1
        fi
        if [ -f "$pending/running" ] &&
            logread -e terry-restore | grep -Eq 'terry-restore(\[[0-9]+\])?: network$'; then
            /etc/init.d/terry_restore running
            return $?
        fi
        sleep 2
    done
    return 1
}
restore_login() {
    local expected actual
    expected=$(sed -n 's/^# TERRY_LOGIN //p' "$0")
    [ "${#expected}" = 64 ] || return 1
    awk -F: '$1=="root" || $1=="boot_fixture" {
        if (++seen[$1] != 1 || $3 != "0") exit 1
    } END { if (!seen["root"] || !seen["boot_fixture"]) exit 1 }' /etc/passwd || return 1
    actual=$({
        awk -F: '$1=="root" || $1=="boot_fixture" { seen[$1]++; print $2 }
            END { if (seen["root"]!=1 || seen["boot_fixture"]!=1) exit 1 }' /etc/shadow &&
            cat /etc/dropbear/authorized_keys
    } | sha256sum)
    [ "${actual%% *}" = "$expected" ] && [ ! -e "$pending/admin" ] &&
        [ ! -e "$pending/admin_name" ] && [ ! -e "$pending/authorized_keys" ]
}
restore_still_offline() {
    local service
    [ ! -f "$pending/failed" ] && [ ! -e "$pending/ready" ] && [ -f "$pending/running" ] &&
        /etc/init.d/terry_restore running && eq aghmanager.config.enabled 0 &&
        eq acme.fixture.enabled 0 && eq acme.fixture.domains restore.example.invalid || return 1
    for service in uhttpd passwall; do
        [ -s "$pending/etc/config/$service" ] && uci -q export "$service" || return 1
        if uci -q get "$service.deferred_fixture"; then return 1; fi
    done
    [ "$(uci -q get 'passwall.@global[0].enabled')" != 1 ] &&
        ! pidof AdGuardHome xray sing-box sslocal &&
        ! logread -e terry-restore | grep -Eq 'terry-restore(\[[0-9]+\])?: (acme|adguardhome|passwall|reboot)$'
}
if [ "$4" = restore ]; then
    pending=/etc/terry-restore.pending
    check restore-profile sh -c '[ "$1" = 2 ] && [ "$2" = 1 ]' sh "$ports" "$3"
    check restore-configuration restore_ready
    check restore-login restore_login
    check restore-slot-consumed test ! -e /etc/terry-restore.bin
    check restore-early-consumed test ! -e /etc/uci-defaults/98-terry-restore
    check_wan "$3"
    check restore-bridge eq network.bridge.ports eth1
    check restore-lan eq network.lan.ipaddr 192.0.2.254
    check restore-dhcp eq dhcp.lan.start 113
    check restore-firewall eq 'firewall.@defaults[0].input' REJECT
    check restore-waiting-wan restore_still_offline
    printf '\nTERRY_DONE %s\n' "$failed"
    exit "$failed"
fi
# netifd, the firewall and dnsmasq start asynchronously after UCI defaults have run.
# dnsmasq can serve DNS before the LAN is ready for DHCP. Wait for its socket too.
wait_for_services() {
    local i
    for i in $(seq 1 90); do
        if [ ! -e /etc/.terry-network-pending ] && [ -d /sys/class/net/br-lan/brif ] &&
            pidof dnsmasq >/dev/null && pidof uhttpd >/dev/null &&
            nft list table inet fw4 >/dev/null 2>&1 && dnsmasq_dhcp; then
            return 0
        fi
        sleep 1
    done
    return 1
}
# Exercise only local services. The guest has no uplink or DHCP client.
dnsmasq_dhcp() {
    local sockets addresses pid config pool
    addresses=$(ip -4 addr show br-lan) || return 1
    printf '%s\n' "$addresses" | awk -v expected="$lan_net.254/24" '
        $1 == "inet" && $2 == expected { found = 1 }
        END { exit !found }
    ' || return 1
    sockets=$(ss -4 -lunp) || return 1
    # ss may include Netid. Only strip the LAN interface suffix, then
    # check the address as well (including the changed LAN on second boot).
    pid=$(printf '%s\n' "$sockets" | awk -v lan="$lan_net.254" '
        match($0, /"dnsmasq",pid=[0-9]+/) {
            owner = substr($0, RSTART, RLENGTH)
            sub(/^.*=/, "", owner)
            endpoint = $($1 == "udp" ? 5 : 4)
            sub(/%br-lan:67$/, ":67", endpoint)
            if (endpoint ~ /^(0\.0\.0\.0|\*):67$/ || endpoint == lan ":67") {
                print owner
                exit
            }
        }
    ') || return 1
    [ -n "$pid" ] || return 1
    # Follow the listening instance's -C file inside its procd jail. A stale
    # generated file, a DNS-only instance or UCI alone cannot prove the pool.
    config=$(tr '\000' '\n' < "/proc/$pid/cmdline" | awk '
        $0 == "-C" && getline > 0 && /^\/var\/etc\/dnsmasq\.conf\.[[:alnum:]_-]+$/ { print; exit }
    ') || return 1
    [ -n "$config" ] || return 1
    pool="dhcp-range=set:lan,$lan_net.$lan_first,$lan_net.$((lan_first + 99)),255.255.255.0,24h"
    awk -v pool="$pool" '
        $0 == "interface=br-lan" { lan = 1 }
        $0 == "except-interface=br-lan" || $0 == "no-dhcp-interface=br-lan" { disabled = 1 }
        /^dhcp-range=set:lan,/ { ranges++ }
        $0 == pool { found = 1 }
        END { exit !(lan && !disabled && ranges == 1 && found) }
    ' "/proc/$pid/root$config"
}
dnsmasq_dns() {
    local reply
    reply=$(timeout 5 drill @127.0.0.1 localhost. A) || return 1
    printf '%s\n' "$reply" | awk '
        $1 == "localhost." && $3 == "IN" && $4 == "A" && $5 == "127.0.0.1" { found=1 }
        END { exit !found }
    '
}
lan_net=192.168.1
lan_first=100
if [ "$5" = verify ]; then
    lan_net=192.0.2
    lan_first=110
fi
check service-startup wait_for_services
check uefi test -d /sys/firmware/efi
check signature grep -Fx "PRETTY_NAME=\"ImmortalWrt $release by Terry\"" /etc/os-release
# The injection and optional persistence checks run only on a disposable disk.
# The three guests booting the release always exercise the entire suite.
if [ "$4" = injected ]; then
    check injection-profile sh -c '[ "$1" = 2 ] && [ "$2" = 1 ]' sh "$ports" "$3"
    check_wan "$3"
    case "$5" in
        seed)
            if [ "$failed" = 0 ]; then check persistence-seed persistence_seed; fi
            ;;
        verify)
            check persistence-verify persistence_verify
            check persistence-lan eq network.lan.ipaddr 192.0.2.254
            check persistence-lan-live sh -c "ip -4 addr show br-lan | grep -Fq 'inet 192.0.2.254/24'"
            check persistence-steering eq network.globals.packet_steering 1
            check persistence-dhcp eq dhcp.lan.start 110
            check persistence-firewall eq 'firewall.@defaults[0].fullcone' 0
            check persistence-performance eq terry_performance.main.congestion reno
            check persistence-performance-live grep -qx reno /proc/sys/net/ipv4/tcp_congestion_control
            check persistence-feeds stable_feeds
            check persistence-pins project_pins
            check persistence-geoip test -s /usr/share/v2ray/geoip.dat
            check persistence-geosite test -s /usr/share/v2ray/geosite.dat
            check persistence-dnsmasq dnsmasq_dhcp
            check persistence-dns dnsmasq_dns
            ;;
        '') ;;
        *) check persistence-profile false ;;
    esac
    printf '\nTERRY_DONE %s\n' "$failed"
    exit "$failed"
fi
check stable-apk-feeds stable_feeds
check passwall-recovery-online sh -c '[ "$(/usr/sbin/terry-passwall-feed status)" = online ]'
check passwall-recovery-signature apk --no-network verify /usr/share/terry-passwall/packages.adb
if [ "$ports" = 2 ]; then
    # This guest uses a disposable snapshot without an uplink. Restore online
    # even if a previous check failed, before exercising the other services.
    check passwall-recovery-switch /usr/sbin/terry-passwall-feed offline
    check passwall-recovery-offline sh -c '[ "$(/usr/sbin/terry-passwall-feed status)" = offline ]'
    check passwall-recovery-restore /usr/sbin/terry-passwall-feed online
    check passwall-recovery-list cmp -s /usr/share/terry-passwall/online.list /etc/apk/repositories.d/passwall.list
fi
check passwall-geodata passwall_geodata 3>&1
for name in chnroute chnroute6 gfwlist chnlist; do
    check "passwall-$name" test -s "/usr/share/passwall/rules/$name"
done
check adguardhome-manager adguardhome_manager
check project-version-locks project_pins
check luci-apk-repairs luci_repairs
check pushbot-bark-crypto pushbot_bark_crypto
if [ "$ports" = 2 ]; then
    check luci-apk-post-commit luci_apk_post_commit /usr/lib/lua/luci/view/oaf/dashboard.htm 3>&1
    check luci-dispatcher-post-commit luci_apk_post_commit /usr/share/ucode/luci/dispatcher.uc 3>&1
fi
check oaf-live-rates oaf_rates
check oaf-wan-accounting oaf_traffic
check oaf-device-names oaf_names
check onliner-view test -s /www/luci-static/resources/view/status/terry-onliner.js
check onliner-reservations test -s /www/luci-static/resources/tools/terryhosts.js
check onliner-acl test -s /usr/share/rpcd/acl.d/terry-onliner.json
check onliner-no-legacy-controller test ! -e /usr/lib/lua/luci/controller/onliner.lua
check nlbwmon-aliases grep -Fq 'terryhosts.reservations()' /www/luci-static/resources/view/nlbw/display.js
check nlbwmon-startup nlbwmon_ready
check package-manager-call test -x /usr/libexec/package-manager-call
check package-manager-plan grep -Eq '^[[:blank:]]*list-upgradable[[:blank:]]*\)' /usr/libexec/package-manager-call
check package-manager-plan-status apk_plan_probe
check uloop-task-callback-release uloop_task_probe
check package-manager-url grep -Fq 'apk:add:*://*)' /usr/libexec/package-manager-call
check package-manager-shell sh -n /usr/libexec/package-manager-call
check package-manager-curl command -v curl
for tool in ethtool ss tcpdump drill htop fstrim sslocal; do
    check "tool-$tool" command -v "$tool"
done
check ethtool-driver ethtool -i eth0
check restore-time-event grep -q '/var/state/dnsmasqsec' /etc/hotplug.d/ntp/25-dnsmasqsec
check restore-adg-probe grep -q install_check /etc/init.d/AdGuardHome
check restore-passwall-ready grep -q '_ready.lock' /etc/init.d/passwall
check restore-passwall-config grep -Fq '/global.json' /usr/share/passwall/app.sh
for tool in openssl jsonfilter timeout sha256sum tar; do
    check "restore-$tool" command -v "$tool"
done
for script in /etc/init.d/acme /etc/init.d/passwall; do
    check "restore-${script##*/}" test -x "$script"
done
check gpt-once test ! -e /etc/uci-defaults/98-terry-gpt
if [ "$ports" = 4 ]; then
    check gpt-expanded test -e /root/gpt-before-first-boot/verified
else
    check gpt-unchanged test ! -e /root/gpt-before-first-boot
fi
check wireguard-idle wireguard_idle
check i915-guc-firmware test -s /lib/firmware/i915/tgl_guc_70.bin
check i915-huc-firmware test -s /lib/firmware/i915/tgl_huc.bin
check i801-early-load grep -qx i2c-i801 /etc/modules-boot.d/49-i2c-i801
check itco-early-load grep -qx iTCO_wdt /etc/modules-boot.d/50-itco-wdt
check bbr-available grep -qw bbr /proc/sys/net/ipv4/tcp_available_congestion_control
check tcp-default-cubic grep -qx cubic /proc/sys/net/ipv4/tcp_congestion_control
check default-qdisc grep -qx fq_codel /proc/sys/net/core/default_qdisc
check performance-defaults performance_defaults
if [ "$ports" = 2 ]; then
    check performance-buffers performance_buffers
    check performance-queues performance_queues
    check performance-cleanup performance_defaults
fi
lan_bridge=$(lan_bridge_section)
check lan-bridge test -n "$lan_bridge"
check lan-device eq network.lan.device br-lan
check lan-protocol eq network.lan.proto static
check lan-force-link eq network.lan.force_link 1
check lan-bridge-empty eq "$lan_bridge.bridge_empty" 1
check lan-igmp-snooping eq "$lan_bridge.igmp_snooping" 1
check lan-stp eq "$lan_bridge.stp" 0
check lan-kernel-igmp-snooping grep -qx 1 /sys/class/net/br-lan/bridge/multicast_snooping
check lan-kernel-stp grep -qx 0 /sys/class/net/br-lan/bridge/stp_state
check lan-members bridge_ports
check lan-address sh -c "ip -4 addr show br-lan | grep -q 'inet 192\\.168\\.1\\.254/24'"
check_wan "$3"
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
check dnsmasq-log-target awk '/^[[:space:]]*log-facility=\/dev\/null[[:space:]]*$/ { exit 1 }' /etc/dnsmasq.conf /var/etc/dnsmasq.conf.*
check packet-steering eq network.globals.packet_steering 2
check fullcone eq 'firewall.@defaults[0].fullcone' 1
check software-offload eq 'firewall.@defaults[0].flow_offloading' 0
check hardware-offload eq 'firewall.@defaults[0].flow_offloading_hw' 0
check firewall nft list table inet fw4
check luci pidof uhttpd
check luci-ucode-handler luci_handler
check root-password-empty awk -F: '$1=="root" {found++; empty=($2=="")} END {exit !(found==1 && empty)}' /etc/shadow
umask 077
printf '\nTERRY_CHECK luci-empty-login\n'
if ! luci_empty_login >/dev/null 2>&1; then
    sleep 2
    check luci-empty-login luci_empty_login
fi
rm -f /tmp/terry-luci-cookies /tmp/terry-onliner-view /tmp/terry-oaf-view
check tmpfs awk '$2=="/tmp" && $3=="tmpfs" {found=1} END {exit !found}' /proc/mounts
# A surviving configuration file does not prove the daemon is still running.
check dnsmasq-running pidof dnsmasq
check dnsmasq-dhcp-listener dnsmasq_dhcp
check dnsmasq-local-dns dnsmasq_dns
printf '\nTERRY_DONE %s\n' "$failed"
exit "$failed"
