"""Exercise restore delivery's LAN preflight against a synthetic sysfs tree."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch

import test_router_profile as fixture


p, store = fixture.p, fixture.store


class DeliveryNetwork(unittest.TestCase):
    def setUp(self):
        self.net = Path(self.enterContext(tempfile.TemporaryDirectory()))
        (self.net / "eth0").mkdir()
        self.network = p.network_template(fixture.fixture(b"test")[p.NETWORK])
        self.read = self.enterContext(patch.object(store, "read_router", side_effect=self.query))

    def query(self, config, command):
        self.assertEqual(config, "master")
        # No arguments from the template may reach the remote command.
        self.assertNotIn("br-lan", command)
        script = """
id() { echo 0; }
uci() {
    case "$3" in
        network.wan.device) echo eth0 ;;
        network.wan.proto) echo pppoe ;;
        acme.*|ddns.*) echo fixture.example.org ;;
        *) return 1 ;;
    esac
}
ethtool() { echo 'Permanent address: 02:00:00:00:00:02'; }
""" + command.replace("/sys/class/net/", "./")
        self.assertNotIn("/sys/", script)
        box = shutil.which(os.environ.get("BUSYBOX", "busybox"))
        result = subprocess.run([box, "ash", "-c", script], cwd=self.net,
                                env={"PATH": str(self.net)}, capture_output=True, timeout=5)
        p.check(result.returncode == 0)
        return result.stdout

    def verify(self, options=b"list ports 'eth1'"):
        template = self.network.replace(b"list ports 'eth1'", options)
        return store.verify_target("master", fixture.DOMAIN, fixture.DOMAIN, network=template)

    def test_only_real_numeric_eth_ports_rebuild_the_bridge(self):
        for name in ("eth01", "eth1.4", "eth20v", "lan1"):
            (self.net / name).mkdir()
        (self.net / "eth2").touch()
        with self.assertRaisesRegex(p.ProfileError, "bridge_empty"):
            self.verify()
        self.read.assert_called_once()
        (self.net / "eth12").mkdir()
        self.assertEqual(self.verify(b""), fixture.TEST_LAN)

    def test_single_nic_needs_a_surviving_member_or_empty_bridge_permission(self):
        for options in (b"", b"option ports 'eth0 eth1\teth34'", b"list ports eth2\n list ports eth03",
                        b"option bridge_empty '0'", b"option bridge_empty 'enabled'",
                        b"config device\n option name 'other'\n option bridge_empty '1'"):
            with self.subTest(options=options), self.assertRaisesRegex(p.ProfileError, "bridge_empty"):
                self.verify(options)
        for options in (b"list ports 'eth1'\n list ports 'eth0.42'", b"option ports 'eth0 tap0'",
                        b"option bridge_empty 1", b"option bridge_empty on", b"option bridge_empty yes",
                        b"option bridge_empty true"):
            with self.subTest(options=options):
                self.assertEqual(self.verify(options), fixture.TEST_LAN)

    def test_target_checks_outside_restore_do_not_probe_lan(self):
        (self.net / "eth0").rmdir()
        self.assertEqual(store.verify_target("master", fixture.DOMAIN, fixture.DOMAIN), fixture.TEST_LAN)
        self.assertNotIn("has_lan", self.read.call_args.args[1])
        with self.assertRaises(p.ProfileError):
            self.verify(b"option bridge_empty 1")

    def test_invalid_probe_never_falls_back_to_an_unchecked_upload(self):
        self.read.side_effect = None
        for result in (fixture.TEST_LAN, b"no\n" + fixture.TEST_LAN, b"1\n", b"1\n" + fixture.TEST_LAN * 2):
            self.read.return_value = result
            with self.subTest(result=result), self.assertRaises(p.ProfileError):
                self.verify(b"option bridge_empty 1")
