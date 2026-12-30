"""Exercise the synthetic guest gate and serial checks without starting QEMU."""
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import subprocess
import sys
import unittest
from unittest.mock import Mock, patch

import test_restore_early as early


scripts = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("guest_restore", scripts / "verify-first-boot.py")
guest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guest)
checks = (scripts / "check-guest-defaults.sh").read_text()


class GuestRestore(unittest.TestCase):
    def test_restoration_is_an_isolated_one_shot_with_the_expected_mac(self):
        with patch.object(guest.shutil, "copyfile"), patch.object(guest.subprocess, "run") as create, \
                patch.dict(os.environ, TERRY_REBOOT_TEST="1"), patch.object(guest, "guest_console") as console:
            guest.boot(Path("fixture.raw"), "25.12.2", 2, Path("."), "a" * 64, injected=True, restore=True)
            create.assert_not_called()
            console.assert_called_once()
            args, _, _, _, mode = console.call_args.args
            self.assertEqual(mode, "restore")
            self.assertIn("if=virtio,format=raw,snapshot=on,file=fixture.raw", args)
            self.assertIn("virtio-net-pci,netdev=n0,addr=0x6,mac=" +
                          guest.restore_fixture()["device"].decode().strip(), args)
            self.assertEqual([args[i+1] for i, arg in enumerate(args) if arg == "-netdev"],
                             ["hubport,id=n0,hubid=0", "hubport,id=n1,hubid=1"])

    def test_guest_cannot_pass_by_skipping_the_restore_checks(self):
        vm = Mock(before="TERRY_CHECK wan-protocol\n")
        vm.expect_exact.return_value = vm.expect.return_value = 0
        vm.match.group.return_value = "0"
        pexpect = Mock(EOF=EOFError, TIMEOUT=TimeoutError)
        pexpect.spawn.return_value = vm
        with patch.dict(sys.modules, pexpect=pexpect):
            with self.assertRaisesRegex(SystemExit, "skipped"):
                guest.guest_console([], "25.12.2", 2, "a" * 64, "restore")
            vm.before = "TERRY_CHECK restore-waiting-wan\r\n"
            guest.guest_console([], "25.12.2", 2, "a" * 64, "restore")
            self.assertFalse(any("reboot" in call.args[0] for call in vm.sendline.call_args_list))

    def test_real_gate_and_guest_probe_stop_before_issuance(self):
        gate = early.RestoreEarly()
        self.addCleanup(gate.doCleanups)
        gate.setUp()
        fixture = guest.restore_fixture()
        (gate.eth0 / "address").write_bytes(fixture["device"])
        gate.execute(early.SLOT["encode"](guest.router_profile.archive(fixture)), rejected=False)
        (gate.pending / "ready").rename(gate.pending / "running")
        gate.fresh.unlink()
        script = checks[checks.index("ports=$1"):checks.index("passwall_geodata() {")]
        script += r"""
sleep() { :; }
worker() { [ "$state" != dead ] && [ "$1" = running ]; }
pidof() { [ "$state" = active ]; }
logread() {
    echo "user.notice terry-restore[1]: network"
    if [ "$state" = early ]; then echo "user.notice terry-restore: acme"; fi
}
"""
        uci = gate.root / "uci"
        uci.write_text(r"""#!/bin/sh
    [ "$2" != export ] || exit 0
    case "$3" in
        network.wan.device) echo eth0 ;;
        network.wan.proto) echo pppoe ;;
        network.wan.username) echo guest ;;
        network.wan.password) echo example ;;
        network.lan.ipaddr) echo 192.0.2.254 ;;
        network.bridge.ports) [ "$state" != stale ] && echo eth1 ;;
        dhcp.lan.start) echo 113 ;;
        firewall.*.input) echo REJECT ;;
        acme.fixture.domains) echo restore.example.invalid ;;
        *.enabled) echo 0 ;;
        *.deferred_fixture) [ "$state" = deferred ] ;;
        *) exit 1 ;;
    esac
""")
        uci.chmod(0o700)
        script += checks[checks.index("check_wan() {"):checks.index("# netifd, the firewall")]
        script = re.sub(r"(?<!\w)/etc/", "./etc/", script.replace("/etc/init.d/terry_restore", "worker"))
        script += "\n# TERRY_EXPECTED " + hashlib.sha256(b"guest\0example").hexdigest()
        script += "\n# TERRY_LOGIN " + hashlib.sha256(fixture["admin"] * 2 + fixture["authorized_keys"]).hexdigest()
        (gate.root / "check").write_text(script + "\n")
        for state, error in (("ok", ""), ("dead", "restore-configuration"), ("stale", "restore-bridge"),
                             ("deferred", "restore-waiting-wan"), ("early", "restore-waiting-wan"),
                             ("active", "restore-waiting-wan"), ("changed", "restore-login")):
            with self.subTest(state=state):
                if state == "changed":
                    gate.pubkey.write_bytes(b"changed\n")
                result = subprocess.run([gate.busybox, "ash", "check", "2", "25.12.2", "1", "restore"],
                                        cwd=gate.root, env=dict(state=state, PATH=str(gate.root) + ":" + os.environ["PATH"]),
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, int(bool(error)))
                if error:
                    self.assertIn("TERRY_FAIL " + error, result.stdout.splitlines())
                self.assertIn("TERRY_DONE " + str(int(bool(error))), result.stdout.splitlines())
                self.assertNotIn("example", result.stdout + result.stderr)
