"""Run the VM's network service checks against local process and socket fixtures."""
import hashlib
import os
from pathlib import Path
import subprocess
import tempfile
import unittest


GUEST = (Path(__file__).resolve().parents[1] / "scripts/check-guest-defaults.sh").read_text()
SHELL = [os.environ["BUSYBOX"], "ash"] if os.environ.get("BUSYBOX") else ["sh"]
CHECK = GUEST[GUEST.index("check() {"):GUEST.index("eq() {")]
START = GUEST[GUEST.index("wait_for_services() {"):GUEST.index("check uefi ")]
START = START.replace("/etc/.terry-network-pending", "/dev/null/missing").replace("/sys/class/net/br-lan/brif", ".")
START = START.replace("/proc/$pid/", "./$pid/")
END = GUEST[GUEST.index("check dnsmasq-running "):]
MOCK = r'''
failed=0
sleep() { :; }
nft() { return 0; }
ip() {
    [ "$*" = "-4 addr show br-lan" ] || return 1
    case "$state" in
        ip_error) return 1 ;;
        no_address) return 0 ;;
        wrong_lan) echo '    inet 192.168.1.254/24 scope global br-lan' ;;
        wrong_mask) echo "    inet $net.254/16 scope global br-lan" ;;
        *) echo "    inet $net.254/24 scope global br-lan" ;;
    esac
}
pidof() {
    [ "$1" != dnsmasq ] || [ "$state" != down ]
}
ss() {
    [ "$*" = "-4 -lunp" ] || return 1
    [ "$state" != ss_error ] || return 1
    # ImmortalWrt 25.12 dnsmasq.init passes the generated file with -C.
    file=/var/etc/dnsmasq.conf.cfg01411c
    active=1/root$file
    pool="dhcp-range=set:lan,$net.$first,$net.$last,255.255.255.0,24h"
    printf '/usr/sbin/dnsmasq\000-C\000%s\000-k\000' "$file" > 1/cmdline
    echo 'interface=br-lan' > "$active"
    case "$state" in
        wrong_interface) echo 'interface=eth0' > "$active" ;;
        except_lan) echo 'except-interface=br-lan' >> "$active" ;;
        dhcp_disabled) echo 'no-dhcp-interface=br-lan' >> "$active" ;;
        no_pool) pool='' ;;
        wrong_end) pool='dhcp-range=set:lan,192.0.2.110,192.0.2.199,255.255.255.0,24h' ;;
        stale_pool) pool='dhcp-range=set:lan,192.168.1.100,192.168.1.199,255.255.255.0,24h' ;;
        short_lease) pool="dhcp-range=set:lan,$net.$first,$net.$last,255.255.255.0,1h" ;;
        duplicate_pool) echo "$pool" >> "$active" ;;
        stale_file) printf 'dnsmasq\000-C\000%s\000' "$file.other" > 1/cmdline ;;
        wrong_pid) mv 1/cmdline 1/unused ;;
    esac
    printf '%s\n' "$pool" >> "$active"
    echo 'UNCONN 0 0 0.0.0.0:53 0.0.0.0:* users:(("dnsmasq",pid=1,fd=2))'
    if [ "$state" = netid ]; then
        echo 'udp UNCONN 0 0 0.0.0.0:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = bound ]; then
        echo 'UNCONN 0 0 '$net'.254:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = bound_lan ]; then
        echo 'udp UNCONN 0 0 192.0.2.254%br-lan:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = wildcard_lan ]; then
        echo 'UNCONN 0 0 *%br-lan:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = old_lan ]; then
        echo 'UNCONN 0 0 192.168.1.254%br-lan:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = loopback_on_lan ]; then
        echo 'udp UNCONN 0 0 127.0.0.1%br-lan:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = wan ]; then
        echo 'udp UNCONN 0 0 0.0.0.0%eth0:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = loopback ]; then
        echo 'UNCONN 0 0 0.0.0.0%lo:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = peer ]; then
        echo 'UNCONN 0 0 0.0.0.0:68 0.0.0.0:67 users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = other_ip ]; then
        echo 'UNCONN 0 0 192.0.2.1:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = no_dhcp ]; then
        echo 'UNCONN 0 0 0.0.0.0:67 0.0.0.0:* users:(("other",pid=2,fd=3))'
    else
        echo 'UNCONN 0 0 0.0.0.0%br-lan:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    fi
}
timeout() {
    [ "$*" = "5 drill @127.0.0.1 localhost. A" ] || return 1
    case "$state" in
        no_dns) return 124 ;;
        wrong_dns) echo 'localhost. 0 IN A 192.0.2.1' ;;
        *) echo 'localhost. 0 IN A 127.0.0.1' ;;
    esac
}
'''


class GuestNetwork(unittest.TestCase):
    def run_check(self, script, initial="up", final="up", mode="verify"):
        net, first, last = ("192.0.2", "110", "209") if mode == "verify" else ("192.168.1", "100", "199")
        with tempfile.TemporaryDirectory() as name:
            (Path(name) / "1/root/var/etc").mkdir(parents=True)
            return subprocess.run([*SHELL, "-s", "--", "2", "25.12.2", "1", "injected", mode],
                                  input=script, text=True, cwd=name, capture_output=True, timeout=8,
                                  env=dict(os.environ, state=initial, final=final, net=net, first=first, last=last))

    def probe(self, initial="up", final="up", failure=None, mode="verify"):
        script = MOCK + CHECK + START + '\nstate=$final\n' + END
        result = self.run_check(script, initial, final, mode)
        failures = [line for line in result.stdout.splitlines() if line.startswith("TERRY_FAIL ")]
        self.assertEqual(failures, ["TERRY_FAIL " + failure] if failure else [])
        self.assertEqual(result.returncode, int(bool(failure)), result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], f"TERRY_DONE {result.returncode}")

    def test_injected_profile_and_passwall_recovery(self):
        # Exercise the real guest's profile selection, digest check and
        # recovery commands with an isolated feed and synthetic UCI values.
        with tempfile.TemporaryDirectory() as name:
            tmp = Path(name)
            (tmp / "uci").write_text("""#!/bin/sh
case "$3" in
    network.wan.username) echo example ;;
    network.wan.password) echo example-test ;;
    network.wan.device) echo eth0 ;;
    network.wan.proto) echo pppoe ;;
esac
""")
            (tmp / "uci").chmod(0o700)
            (tmp / "feed").write_text("""#!/bin/sh
echo "$1" >> calls
case "$1" in
    status) cat current ;;
    offline) [ "$fault" != switch ] || exit 1; echo offline >current ;;
    online) [ "$fault" != restore ] || exit 1; echo online >current ;;
esac
""")
            (tmp / "feed").chmod(0o700)
            (tmp / "original").write_text("online\n")
            wan = GUEST[GUEST.index("check_wan() {"):GUEST.index("wait_for_services() {")]
            checks = GUEST[GUEST.index('if [ "$4" = injected ]'):GUEST.index("check passwall-geodata ")] + "fi\n"
            script = "failed=0\nports=$1\nstable_feeds() { :; }\napk() { :; }\npersistence_seed() { :; }\n"
            script += GUEST[GUEST.index("check() {"):GUEST.index("passwall_geodata() {")] + wan + checks
            script = script.replace("/usr/sbin/terry-passwall-feed", "./feed").replace("/etc/.terry-", "./.terry-")
            script = script.replace("/usr/share/terry-passwall/online.list", "original")
            script = script.replace("/etc/apk/repositories.d/passwall.list", "current")
            script += 'exit "$failed"\n# TERRY_EXPECTED '
            digest = hashlib.sha256(b"example\0example-test").hexdigest()
            for profile, ports, fault in (("injected", 2, ""), ("injected", 2, "digest"),
                                          ("full", 2, ""), ("full", 2, "switch"), ("full", 2, "restore"),
                                          ("full", 1, ""), ("full", 4, "")):
                with self.subTest(profile=profile, ports=ports, fault=fault):
                    (tmp / "probe").write_text(script + (digest if fault != "digest" else "0" * 64) + "\n")
                    (tmp / "calls").write_text("")
                    (tmp / "current").write_text("online\n")
                    result = subprocess.run([*SHELL, "probe", str(ports), "25.12.2", "1", profile, "seed"],
                                            env=dict(PATH=f"{tmp}:" + os.environ["PATH"], fault=fault),
                                            cwd=tmp, text=True, capture_output=True, timeout=5)
                    self.assertEqual(result.returncode, int(bool(fault)), result.stderr)
                    calls = (tmp / "calls").read_text().splitlines()
                    if profile == "injected":
                        self.assertFalse(calls)
                        self.assertIn("TERRY_CHECK wan-credential-bytes", result.stdout)
                        self.assertIn("TERRY_CHECK initial-network-committed", result.stdout)
                    else:
                        self.assertEqual(calls, ["status", "offline", "status", "online"] if ports == 2 else [])
                        self.assertEqual((tmp / "current").read_text(), "offline\n" if fault == "restore" else "online\n")

    def test_all_topologies_exercise_network_and_only_two_ports_exercise_applications(self):
        # Execute the guest's actual branch selection with the checks stubbed out.
        script = """
ports=$1
failed=0
check() { echo "$1"; }
check_wan() { echo wan; }
lan_bridge_section() { echo bridge; }
luci_empty_login() { :; }
rm() { :; }
""" + GUEST[GUEST.index("check service-startup "):]
        for ports in (1, 2, 4):
            with self.subTest(ports=ports):
                run = subprocess.run([*SHELL, "-c", script, "probe", str(ports), "25.12.2", "0", "full"],
                                     text=True, capture_output=True, check=True, timeout=5)
                markers = run.stdout.splitlines()
                for name in ("uefi", "wan", "lan-members", "dhcp-start", "dns-expand-hosts", "firewall", "dnsmasq-dhcp-listener",
                             "dnsmasq-local-dns", "gpt-expanded" if ports == 4 else "gpt-unchanged"):
                    self.assertIn(name, markers)
                for name in ("passwall-geodata", "project-version-locks", "luci-apk-post-commit", "oaf-live-rates",
                             "package-manager-plan-status", "luci-ucode-handler", "TERRY_CHECK luci-empty-login"):
                    self.assertEqual(name in markers, ports == 2, name)
                self.assertEqual("gpt-expanded" in markers, ports == 4)

    def test_services_reach_readiness_and_stay_up(self):
        self.probe()
        self.probe(final="netid")
        self.probe(initial="bound", final="bound")

    def test_default_and_changed_lan_use_the_active_dnsmasq_address_pool(self):
        for mode in ("", "seed", "verify"):
            with self.subTest(mode=mode):
                self.probe(initial="bound", final="up", mode=mode)
        self.probe(initial="no_pool", failure="service-startup")
        for state in ("no_pool", "stale_pool", "wrong_end", "short_lease", "duplicate_pool",
                      "wrong_interface", "except_lan", "dhcp_disabled", "stale_file", "wrong_pid"):
            with self.subTest(state=state):
                self.probe(final=state, failure="dnsmasq-dhcp-listener")

    def test_wildcard_socket_does_not_substitute_for_lan_ipv4(self):
        self.probe(initial="ip_error", failure="service-startup")
        for state in ("ip_error", "no_address", "wrong_mask", "wrong_lan"):
            with self.subTest(state=state):
                self.probe(final=state, failure="dnsmasq-dhcp-listener")

    def test_dhcp_listener_must_cover_lan(self):
        self.probe(initial="wan", failure="service-startup")
        for state in ("wan", "loopback", "other_ip", "peer"):
            with self.subTest(state=state):
                self.probe(final=state, failure="dnsmasq-dhcp-listener")

    def test_lan_suffix_still_requires_wildcard_or_current_reboot_address(self):
        self.probe(initial="wildcard_lan", final="bound_lan")
        self.probe(initial="old_lan", failure="service-startup")
        for state in ("old_lan", "loopback_on_lan"):
            with self.subTest(state=state):
                self.probe(final=state, failure="dnsmasq-dhcp-listener")

    def test_dhcp_can_start_after_the_dnsmasq_process(self):
        # DNS already works while netifd is still bringing up the LAN.
        script = MOCK + CHECK + """
state=no_dhcp
ticks=0
sleep() {
    ticks=$((ticks+1))
    if [ "$ticks" -eq 4 ]; then state=up; fi
}
""" + START + END
        result = self.run_check(script)
        self.assertEqual(result.returncode, 0, result.stdout)
        self.assertIn("TERRY_DONE 0", result.stdout.splitlines())

    def test_startup_timeout_is_not_lost_if_service_later_appears(self):
        for state in ("down", "no_dhcp", "ss_error"):
            with self.subTest(state=state):
                self.probe(initial=state, failure="service-startup")

    def test_daemon_or_local_service_failure_after_startup(self):
        for state, name in (("down", "running"), ("no_dhcp", "dhcp-listener"),
                            ("no_dns", "local-dns"), ("wrong_dns", "local-dns")):
            with self.subTest(state=state):
                self.probe(final=state, failure="dnsmasq-" + name)


if __name__ == "__main__":
    unittest.main()
