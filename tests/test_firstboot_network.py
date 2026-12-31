"""Exercise the first-boot scripts in a temporary tree with a fake UCI store."""

import hashlib
import os
from pathlib import Path
import re
import runpy
import subprocess
import tempfile
import unittest


PROJECT = Path(__file__).resolve().parents[1]
SHELL = [os.environ["BUSYBOX"], "ash"] if os.environ.get("BUSYBOX") else ["sh"]
PROVISION = runpy.run_path(str(PROJECT / "scripts/provision-pppoe.py"))
NETWORK = (PROJECT / "files/etc/uci-defaults/zz-terry-network-defaults").read_text()
PPPOE = PROVISION["image_script"]({"username": "test-user", "password": "dummy"}).decode()

MOCK = r"""
sleep() { :; }
config_load() { [ "$1" = network ]; }
config_foreach() { "$1" bridge; }
config_get() { case "$3" in name) name=br-lan ;; type) type=bridge ;; esac; }
uci() {
    [ "$1" = -q ] || exit 90
    shift
    dir=
    if [ "$1" = -t ]; then dir=$2; shift 2; fi
    [ "$1:$2" != "$fail" ] || return 1
    case "$1" in
        show)
            [ "$show" != error ] || return 1
            [ "$show" != empty ] || return 0
            if [ "$2" = network.wan ]; then
                echo 'network.wan=interface'
                echo "network.wan.device='eth0'"
                [ "$missing" = username ] || echo "network.wan.username='$user'"
                [ "$missing" = password ] || echo "network.wan.password='password'"
                return 0
            fi
            [ -d "$dir" ] || return 1
            case "$2" in
                network)
                    echo 'network.lan=interface'
                    [ "$existing" != network.wan6 ] || echo 'network.wan6=interface' ;;
                network.bridge)
                    echo 'network.@device[0]=device'
                    [ "$missing" = network.bridge.ports ] || echo "network.@device[0].ports='eth1'" ;;
                network.lan|network.globals)
                    echo "$2=interface"
                    [ "${existing%.*}" != "$2" ] || echo "$existing='present'" ;;
                'dhcp.@dnsmasq[0]')
                    echo 'dhcp.localdns=dnsmasq'
                    [ "$existing" != 'dhcp.@dnsmasq[0].interface' ] || echo "dhcp.localdns.interface='wan'" ;;
                *) return 1 ;;
            esac ;;
        get)
            [ "$2" != "network.wan.$missing" ] && [ "$2" != "$missing" ] || return 1
            if [ "$2" = "$existing" ]; then echo present; return 0; fi
            case "$2" in
                network.wan.device) echo eth0 ;;
                network.wan.proto) echo pppoe ;;
                network.wan.username) echo "$user" ;;
                network.wan.password) echo password ;;
                network.bridge.ports) echo eth1 ;;
                *) return 1 ;;
            esac ;;
        delete|add_list|set)
            [ -d "$dir" ] || exit 91
            printf '%s %s\n' "$1" "$2" >> "$dir/${2%%.*}" ;;
        commit)
            [ -n "$dir" ] || return 0
            [ "$2" != "$fail_commit" ] || return 1
            cat "$dir/$2" >> "etc/config/$2"
            cat "$dir/$2" >> committed ;;
        *) exit 92 ;;
    esac
}
"""


class FirstBoot(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        for folder in ("etc/config", "lib", "tmp", "sys/class/net/eth0"):
            (self.root / folder).mkdir(parents=True)
        (self.root / "lib/functions.sh").touch()
        for package in ("network", "dhcp", "firewall"):
            (self.root / "etc/config" / package).touch()
        self.marker = self.root / "etc/.terry-network-pending"
        self.marker.touch()
        self.written = self.root / "committed"
        self.written.touch()

    def execute(self, script, status=0, user="username", fail="", fail_commit="", intent=False,
                missing="", show="", existing=""):
        sandboxed = re.sub(r"/(etc|sys|tmp|lib)/", r"./\1/", script)
        env = dict(os.environ, user=user, fail=fail, fail_commit=fail_commit, missing=missing, show=show,
                   existing=existing)
        run = subprocess.run(SHELL, cwd=self.root, env=env, input=(MOCK + sandboxed).encode(),
                             capture_output=True, timeout=10)
        self.assertEqual(run.returncode, status, run.stderr.decode(errors="replace"))
        self.assertFalse(list((self.root / "tmp").iterdir()))
        self.assertEqual(list(self.marker.parent.glob(self.marker.name + ".*")),
                         [self.marker.with_suffix(".intent")] if intent else [])

    def test_single_nic_has_bounded_wait_and_empty_bridge(self):
        self.execute(PPPOE)
        self.execute('sleep() { echo "$1" >> waited; }\n' + NETWORK)
        self.assertEqual((self.root / "waited").read_text().split(), ["5"])
        self.assertNotIn("add_list network.bridge.ports", self.written.read_text())
        self.assertFalse(self.marker.exists())

    def test_missing_bridge_ports_are_optional_even_for_an_anonymous_bridge(self):
        self.execute(PPPOE)
        self.execute(NETWORK, missing="network.bridge.ports")
        self.assertNotIn("network.bridge.ports", self.written.read_text())
        self.assertFalse(self.marker.exists())

    def test_optional_read_errors_never_commit_or_skip_network_defaults(self):
        self.execute(PPPOE)
        previous = self.written.read_bytes()
        for field in ("network.bridge.ports", "network.wan6", "network.lan.ip6assign",
                      "network.globals.ula_prefix", "dhcp.@dnsmasq[0].interface"):
            with self.subTest(field=field):
                self.execute(NETWORK, 1, fail="get:" + field, existing=field)
                self.assertEqual(self.written.read_bytes(), previous)
                self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")
        for show in ("error", "empty"):
            self.execute(NETWORK, 1, show=show)
            self.assertEqual(self.written.read_bytes(), previous)
            self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")
        self.execute(NETWORK, existing="network.wan6")
        self.assertIn("delete network.wan6", self.written.read_text())
        self.assertFalse(self.marker.exists())

    def test_retry_on_named_dnsmasq_preserves_committed_network(self):
        self.execute(PPPOE)
        self.execute(NETWORK, 1, fail_commit="dhcp")
        previous = self.written.read_bytes()
        field = "dhcp.@dnsmasq[0].interface"
        self.execute(NETWORK, 1, existing=field, fail="get:" + field)
        self.assertEqual(self.written.read_bytes(), previous)
        self.assertEqual(self.marker.read_text().strip(), "network-ready")
        self.execute(NETWORK, existing=field, fail="commit:network")
        self.assertIn(f"delete {field}\nadd_list {field}=lan", self.written.read_text())
        self.assertFalse(self.marker.exists())

    def test_initial_lan_port_does_not_shorten_driver_discovery(self):
        self.execute(PPPOE)
        (self.root / "sys/class/net/eth1").mkdir()
        self.execute(r"""
elapsed=0
sleep() {
    elapsed=$((elapsed + $1))
    echo "$elapsed" > waited
    if [ "$elapsed" -ge 3 ]; then mkdir -p sys/class/net/eth2; fi
    if [ "$elapsed" -ge 5 ]; then mkdir -p sys/class/net/eth3; fi
}
""" + NETWORK)
        self.assertEqual((self.root / "waited").read_text().strip(), "5")
        for port in ("eth1", "eth2", "eth3"):
            self.assertIn("add_list network.bridge.ports=" + port, self.written.read_text())
        self.assertFalse(self.marker.exists())
        self.execute('sleep() { exit 80; }\n' + NETWORK)

    def test_interrupted_discovery_stops_before_commit(self):
        self.execute(PPPOE)
        previous = self.written.read_text()
        self.execute('sleep() { return 1; }\n' + NETWORK, 1)
        self.assertEqual(previous, self.written.read_text())
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")
        self.execute(NETWORK)
        self.assertFalse(self.marker.exists())

    def test_progress_failure_and_interrupted_recovery_preserve_admin_edits(self):
        self.execute(PPPOE)
        stop = 'mv() { [ "$3" != "$pending" ] && command mv "$@"; }\n'
        self.execute(stop + NETWORK, 1, intent=True)
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")
        path = self.root / "etc/config/network"
        edited = path.read_text() + "manual edit\n"
        path.write_text(edited)
        self.execute(stop + NETWORK, 1, intent=True)
        self.execute(NETWORK)
        self.assertEqual(path.read_text(), edited)
        self.assertEqual(self.written.read_text().count("set network.globals.packet_steering="), 1)
        self.assertIn("set dhcp.lan.limit=100", self.written.read_text())
        self.assertIn("set dhcp.lan.leasetime=24h", self.written.read_text())
        for field in ("lan.start", *(f"@dnsmasq[0].{key}" for key in (
                "authoritative", "localservice", "domain", "local", "expandhosts"))):
            self.assertNotIn("set dhcp." + field + "=", self.written.read_text())
        self.assertFalse(self.marker.exists())

    def test_uncommitted_intent_retries_unchanged_config(self):
        self.execute(PPPOE)
        digest = hashlib.sha256((self.root / "etc/config/network").read_bytes()).hexdigest()
        self.marker.with_suffix(".intent").write_text("network " + digest + "\n")
        self.execute(NETWORK)
        self.assertEqual(self.written.read_text().count("set network.globals.packet_steering="), 1)

    def test_invalid_intent_does_not_reapply_network(self):
        self.execute(PPPOE)
        previous = self.written.read_bytes()
        self.marker.with_suffix(".intent").write_text("network truncated\n")
        self.execute(NETWORK, 1, intent=True)
        self.assertEqual(self.written.read_bytes(), previous)

    def test_existing_profile_and_admin_changes_survive(self):
        self.marker.unlink()
        conf = self.root / "etc/dnsmasq.conf"
        conf.write_text("log-facility=/dev/null\n")
        self.execute(PPPOE)
        self.execute('sleep() { exit 80; }\n' + NETWORK)
        self.assertEqual(conf.read_text(), "log-facility=/dev/null\n")
        self.marker.touch()
        self.execute(PPPOE, user="manual-account")
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")
        self.assertFalse(self.written.read_bytes())

    def test_fresh_dnsmasq_only_reverts_the_null_log_destination(self):
        conf = self.root / "etc/dnsmasq.conf"
        conf.write_text("# example\nlog-facility=/dev/null\n")
        self.execute(PPPOE)
        self.execute(NETWORK, 1, fail_commit="dhcp")
        self.assertEqual(conf.read_text(), "# example\nlog-facility=/dev/null\n")
        self.assertEqual(self.marker.read_text().strip(), "network-ready")
        self.execute(PPPOE)
        self.assertEqual(self.marker.read_text().strip(), "network-ready")
        self.execute(NETWORK, fail="commit:network")
        self.assertEqual(self.written.read_text().count("set network.globals.packet_steering="), 1)
        self.assertEqual(conf.read_text(), "# example\n#log-facility=/dev/null\n")
        for option in ("logqueries", "quietdhcp", "logdhcp", "logfacility"):
            self.assertNotIn("dhcp.@dnsmasq[0]." + option, self.written.read_text())

    def test_dnsmasq_keeps_explicit_logging_destination(self):
        conf = self.root / "etc/dnsmasq.conf"
        original = "#log-facility=/dev/null\nlog-facility=local0\n"
        conf.write_text(original)
        self.execute(PPPOE)
        self.execute(NETWORK)
        self.assertEqual(conf.read_text(), original)

    def test_blank_form_removes_only_factory_placeholders_and_allows_network(self):
        blank = PROVISION["image_script"]({"username": "", "password": ""}).decode()
        self.execute(blank, 1, fail="delete:network.wan.password")
        self.assertFalse(self.marker.read_bytes())
        self.assertFalse(self.written.read_bytes())
        self.execute(blank)
        self.assertEqual(self.written.read_text().splitlines(),
                         ["delete network.wan.username", "delete network.wan.password"])
        self.execute(NETWORK)
        self.assertFalse(self.marker.exists())
        self.marker.touch()
        self.written.write_bytes(b"")
        self.execute(blank, user="manual-account")
        self.assertFalse(self.written.read_bytes())
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")

    def test_credential_read_errors_never_stage_half_a_pair_or_acknowledge(self):
        blank = PROVISION["image_script"]({"username": "", "password": ""}).decode()
        for script in (blank, PPPOE):
            for field in ("username", "password"):
                for show in ("", "error", "empty"):
                    with self.subTest(field=field, show=show, manual=script == PPPOE):
                        self.execute(script, 1, user="manual-account" if field == "username" else "username",
                                     fail="get:network.wan." + field, show=show)
                        self.assertFalse(self.marker.read_bytes())
                        self.assertFalse(self.written.read_bytes())
        self.execute(PPPOE, user="manual-account")
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")
        self.assertFalse(self.written.read_bytes())

    def test_absent_option_is_distinct_from_failed_read(self):
        blank = PROVISION["image_script"]({"username": "", "password": ""}).decode()
        self.execute(blank, missing="username")
        self.assertEqual(self.written.read_text().splitlines(), ["delete network.wan.password"])
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")
        self.marker.write_text("")
        self.execute(PPPOE, missing="password")
        self.assertEqual(self.written.read_text().count("set network.wan."), 2)
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")

    def test_failed_credentials_block_network_until_successful_retry(self):
        self.execute(PPPOE, 1, fail="set:network.wan.password=dummy")
        self.execute(NETWORK, 1)
        self.assertTrue(self.marker.exists())
        self.assertFalse(self.written.read_bytes())
        self.execute(PPPOE)
        self.execute(PPPOE)
        self.assertEqual(self.written.read_text().count("set network.wan."), 2)
        self.execute(NETWORK)
        self.assertFalse(self.marker.exists())
        self.assertNotIn("add_list network.bridge.ports", self.written.read_text())

    def test_network_failure_does_not_publish_partial_settings(self):
        self.execute(PPPOE)
        previous = self.written.read_bytes()
        for name in ("eth1", "eth10", "eth2.1", "eth3extra"):
            (self.root / "sys/class/net" / name).mkdir()
        for error in ("delete:network.bridge.ports", "add_list:network.bridge.ports=eth10",
                      "set:firewall.@defaults[0].flow_offloading_hw=0"):
            with self.subTest(error=error):
                self.execute(NETWORK, 1, fail=error)
                self.assertEqual(self.written.read_bytes(), previous)
        self.execute(NETWORK, 1, fail_commit="network")
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")
        self.assertEqual(self.written.read_bytes(), previous)
        self.execute(NETWORK, 1, fail_commit="firewall")
        self.assertEqual(self.marker.read_text().strip(), "dhcp-ready")
        # A later boot must keep manual edits to the two successful packages.
        with self.written.open("a") as changes:
            changes.write("set network.bridge.ports=eth10\nset dhcp.lan.start=150\n")
        before = self.written.read_text()
        self.execute(PPPOE)
        self.execute(NETWORK, fail="commit:dhcp")
        self.assertFalse(self.marker.exists())
        writes = self.written.read_text().removeprefix(before).splitlines()
        self.assertEqual(len(writes), 3)
        self.assertTrue(all(line.startswith("set firewall.") for line in writes))
        ports = [line.split("=")[1] for line in self.written.read_text().splitlines()
                 if line.startswith("add_list network.bridge.ports=")]
        self.assertEqual(ports, ["eth1", "eth10"])
        written = self.written.read_bytes()
        self.execute(NETWORK)
        self.assertEqual(self.written.read_bytes(), written)

    def test_log_repair_retry_skips_all_committed_packages(self):
        conf = self.root / "etc/dnsmasq.conf"
        conf.write_text("log-facility=/dev/null\n")
        self.execute(PPPOE)
        self.execute("sed() { return 1; }\n" + NETWORK, 1)
        self.assertEqual(self.marker.read_text().strip(), "firewall-ready")
        previous = self.written.read_bytes()
        self.execute(PPPOE)
        self.execute(NETWORK, fail="commit:firewall")
        self.assertEqual(previous, self.written.read_bytes())
        self.assertFalse(self.marker.exists())
        self.assertEqual(conf.read_text(), "#log-facility=/dev/null\n")

    def test_unknown_progress_does_not_reapply_defaults(self):
        self.marker.write_text("unknown\n")
        self.execute(PPPOE, 1)
        self.execute(NETWORK, 1)
        self.assertFalse(self.written.read_bytes())
        self.assertEqual(self.marker.read_text(), "unknown\n")

    def test_legacy_explicit_exit_is_checked(self):
        self.execute(PROVISION["first_boot"]("#!/bin/sh\nexit 1\n"), 1)
        self.assertFalse(self.marker.read_bytes())
        self.execute(PROVISION["first_boot"]("#!/bin/sh\nexit 0\n"))
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")


if __name__ == "__main__":
    unittest.main()
