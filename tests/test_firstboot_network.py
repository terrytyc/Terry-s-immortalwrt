"""Exercise the first-boot scripts in a temporary tree with a fake UCI store."""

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
PPPOE = PROVISION["private_script"]({"username": "test-user", "password": "dummy"})

MOCK = r"""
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
        get)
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
        (self.root / "etc/config/network").touch()
        self.marker = self.root / "etc/.terry-network-pending"
        self.marker.touch()
        self.written = self.root / "committed"
        self.written.touch()

    def execute(self, script, status=0, user="username", fail="", fail_commit=""):
        sandboxed = re.sub(r"/(etc|sys|tmp|lib)/", r"./\1/", script)
        env = dict(os.environ, user=user, fail=fail, fail_commit=fail_commit)
        run = subprocess.run(SHELL, cwd=self.root, env=env, input=(MOCK + sandboxed).encode(),
                             capture_output=True, timeout=10)
        self.assertEqual(run.returncode, status, run.stderr.decode(errors="replace"))
        self.assertFalse(list((self.root / "tmp").iterdir()))

    def test_existing_profile_and_admin_changes_survive(self):
        self.marker.unlink()
        conf = self.root / "etc/dnsmasq.conf"
        conf.write_text("log-facility=/dev/null\n")
        self.execute(PPPOE)
        self.execute(NETWORK)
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
        self.assertTrue(self.marker.exists())
        self.execute(NETWORK)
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
        blank = PROVISION["private_script"]({"username": "", "password": ""})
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
        self.execute(NETWORK, 1, fail_commit="firewall")
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")
        self.execute(NETWORK)
        self.assertFalse(self.marker.exists())
        ports = [line.split("=")[1] for line in self.written.read_text().splitlines()
                 if line.startswith("add_list network.bridge.ports=")]
        self.assertEqual(ports, ["eth1", "eth10"] * 2)
        written = self.written.read_bytes()
        self.execute(NETWORK)
        self.assertEqual(self.written.read_bytes(), written)

    def test_legacy_explicit_exit_is_checked(self):
        self.execute(PROVISION["first_boot"]("#!/bin/sh\nexit 1\n"), 1)
        self.assertFalse(self.marker.read_bytes())
        self.execute(PROVISION["first_boot"]("#!/bin/sh\nexit 0\n"))
        self.assertEqual(self.marker.read_text().strip(), "pppoe-ready")


if __name__ == "__main__":
    unittest.main()
