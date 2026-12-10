#!/usr/bin/env bash
set -euo pipefail
umask 077
state=$(mktemp -d)
trap 'rm -rf -- "$state"' EXIT
case "${1:?expected one preset}" in
    factory) password='' ; allow=true ;;
    empty-after-upgrade) password='' ; allow=false ;;
    saved) password='Terry-Smoke-After-Upgrade-7' ; allow=true ;;
    *) exit 2 ;;
esac
gateway=192.168.1.254
client=(ip netns exec ttyns1 curl --noproxy '*' --silent --show-error --insecure
    --max-redirs 5 --connect-timeout 4 --max-time 15 --proto '=http,https' --proto-redir '=http,https')
url=$("${client[@]}" --location -o /dev/null -w '%{url_effective}' "http://$gateway/cgi-bin/luci/")
overview="${url%%/cgi-bin/luci*}/cgi-bin/luci/admin/status/overview"
initial=$("${client[@]}" -o "$state/before" -w '%{http_code}' "$overview")
if [[ "$initial" != 403 ]] || ! grep -qi luci_password "$state/before"; then
    echo "FAIL $1 overview was not protected before login (HTTP $initial)"; exit 1
fi
post=$("${client[@]}" --cookie-jar "$state/cookie" -o /dev/null -w '%{http_code}' \
    --data-urlencode luci_username=root --data-urlencode "luci_password=$password" "$overview")
code=$("${client[@]}" --cookie "$state/cookie" -o "$state/after" -w '%{http_code}' "$overview")
if "$allow"; then
    if [[ "$post" != 302 || "$code" != 200 ]] || ! grep -Eq '[[:space:]]sysauth[^[:space:]]*[[:space:]]' "$state/cookie" || grep -qi 'name="luci_password"' "$state/after"; then
        echo "FAIL $1 LAN login expected an authenticated overview, observed HTTP $post / $code"; exit 1
    fi
    echo "PASS $1 root login from the LAN client opened the protected LuCI overview"
else
    if [[ "$code" != 403 ]] || grep -Eq '[[:space:]]sysauth[^[:space:]]*[[:space:]]' "$state/cookie" || ! grep -qi luci_password "$state/after"; then
        echo "FAIL $1 unexpected LuCI authorization, observed HTTP $post / $code"; exit 1
    fi
    echo "PASS $1 root login rejected; protected LuCI overview remained inaccessible"
fi
