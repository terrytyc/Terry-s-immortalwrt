#!/usr/bin/env bash
set -eu
ns=terry-pppoe-test
bridge=terryacbr
link=terryaclink
state=/run/terry-fw-validation
case "${1:?Expected start, verify or stop}" in
  start)
    modprobe ppp_generic
    modprobe ppp_async
    ip netns add "$ns"
    ip link add "$bridge" type bridge
    ip link set "$bridge" up
    ip link add "$link" type veth peer name aceth0 netns "$ns"
    ip link set "$link" master "$bridge"
    ip link set "$link" up
    ip link set ttywan0 master "$bridge"
    ip -n "$ns" link set lo up
    iptables -w -I FORWARD 1 -i "$bridge" -o "$bridge" -j ACCEPT
    ip -n "$ns" link set aceth0 up
    ip netns exec "$ns" unshare --mount --propagation private sh -c '
        mount --bind "$1/ppp" /etc/ppp
        exec pppoe-server -F -I aceth0 -L 198.18.0.1 -R 198.18.0.2 -N 1 -O /etc/ppp/ac-options
    ' sh "$state" >"$state/ac.log" 2>&1 </dev/null &
    echo "$!" > "$state/ac.pid"
    sleep 1
    kill -0 "$(cat "$state/ac.pid")"
    ;;
  verify)
    for _ in {1..35}; do
      if ip -n "$ns" -o -4 addr show | grep -Eq 'inet 198\.18\.0\.1 peer 198\.18\.0\.2([ /]|$)'; then
        echo 'PASS WAN authenticated with CHAP in isolated access concentrator'
        exit 0
      fi
      sleep 1
    done
    echo 'FAIL isolated PPPoE peer address missing'
    exit 1
    ;;
  stop)
    if ip netns list | grep -q "^$ns\b"; then
      for pid in $(ip netns pids "$ns"); do kill "$pid" 2>/dev/null || true; done
      ip netns del "$ns" || true
    fi
    ip link set ttywan0 nomaster 2>/dev/null || true
    iptables -w -D FORWARD -i "$bridge" -o "$bridge" -j ACCEPT 2>/dev/null || true
    ip link del "$bridge" 2>/dev/null || true
    rm -f "$state/ac.log" "$state/ac.pid" "$state/ppp/chap-secrets"
    ;;
esac
