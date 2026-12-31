"""Exercise PPPoE second-boot orchestration without launching a VM."""
import importlib.util
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

scripts = Path(__file__).resolve().parents[1] / "scripts"
spec = importlib.util.spec_from_file_location("first_boot", scripts / "verify-first-boot.py")
guest = importlib.util.module_from_spec(spec)
spec.loader.exec_module(guest)
checks = (scripts / "check-guest-defaults.sh").read_text()


class GuestReboot(unittest.TestCase):
    def test_only_four_port_release_boot_has_an_expanded_disk(self):
        with tempfile.TemporaryDirectory() as name, patch.object(guest.shutil, "copyfile"), \
                patch.object(guest.subprocess, "run") as create, patch.object(guest, "guest_console") as console:
            disk = Path(name) / "guest.raw"
            disk.write_bytes(b"fixture")
            guest.check_boots(disk, "25.12.2", None)
            self.assertEqual([c.args[2] for c in console.call_args_list], [1, 2, 4])
            for call in console.call_args_list:
                args, _, ports, _, mode = call.args
                self.assertEqual(mode, "full")
                self.assertEqual(args.count("-netdev"), ports)
                self.assertEqual(any("format=qcow2," in arg for arg in args), ports == 4)
            create.assert_called_once()
            self.assertEqual(int(create.call_args.args[0][-1]), disk.stat().st_size + 128 * 1024**2)

    def test_only_synthetic_guest_reuses_one_disposable_overlay_and_nvram(self):
        with tempfile.TemporaryDirectory() as name, patch.object(guest.shutil, "copyfile") as nvram, \
                patch.object(guest.subprocess, "run") as create, patch.object(guest, "guest_console") as console:
            temp = Path(name)
            disk = temp / "fixture.raw"
            disk.write_bytes(b"untouched")
            guest.boot(disk, "25.12.2", 2, temp, "a" * 64, injected=False)
            self.assertEqual(console.call_args.args[-1], "full")
            self.assertIn(f"if=virtio,format=raw,snapshot=on,file={disk}", console.call_args.args[0])
            create.assert_not_called()
            console.reset_mock()
            nvram.reset_mock()
            guest.boot(disk, "25.12.2", 2, temp, "a" * 64, injected=True)
            nvram.assert_called_once()
            create.assert_called_once()
            self.assertEqual(create.call_args.args[0][-3:], [disk, temp / "disk-2.qcow2", "9"])
            first, second = (entry.args for entry in console.call_args_list)
            self.assertEqual(first[-1], "injected seed")
            self.assertEqual(second[-1], "injected verify")
            self.assertEqual(first[:-1], second[:-1])
            self.assertIn(f"if=virtio,format=qcow2,file={temp}/disk-2.qcow2", first[0])
            self.assertIn("-no-reboot", first[0])
            console.reset_mock()
            console.side_effect = SystemExit("shutdown failed")
            with self.assertRaisesRegex(SystemExit, "shutdown failed"):
                guest.boot(disk, "25.12.2", 2, temp, "a" * 64, injected=True)
            console.assert_called_once()
            self.assertEqual(disk.read_bytes(), b"untouched")

    def test_guest_must_acknowledge_profile_and_exit_cleanly(self):
        for mode, marker, status in (("seed", True, 0), ("seed", True, 1), ("verify", True, 0),
                                     ("seed", False, 0), ("verify", False, 0)):
            vm = Mock(exitstatus=status, before=f"TERRY_CHECK persistence-{mode}\n" if marker else "")
            vm.expect_exact.return_value = 0
            vm.expect.return_value = 0
            vm.match.group.return_value = "0"
            pexpect = Mock(EOF=EOFError, TIMEOUT=TimeoutError)
            pexpect.spawn.return_value = vm
            with self.subTest(mode=mode, marker=marker, status=status), patch.dict(sys.modules, pexpect=pexpect):
                def run():
                    guest.guest_console([], "25.12.2", 2, "a" * 64, "injected " + mode)
                if not marker or status:
                    with self.assertRaises(SystemExit):
                        run()
                else:
                    run()
                commands = [call.args[0] for call in vm.sendline.call_args_list]
                self.assertEqual("sync && reboot" in commands, marker and mode == "seed")

    def test_guest_checks_persisted_edits_and_distinct_boot(self):
        script = checks[checks.index("check() {"):checks.index("passwall_geodata() {")]
        script += checks[checks.index("persistence_seed() {"):checks.index("check_wan() {")]
        script += """
failed=0
ports=2
check_wan() { :; }
stable_feeds() { :; }
project_pins() { :; }
dnsmasq_dhcp() { [ ! -e dhcp-down ]; }
dnsmasq_dns() { :; }
uci() {
    case "$2" in
        set) echo "${3#*=}" > "cfg.${3%%=*}" ;;
        get) cat "cfg.$3" ;;
        commit) echo "$3" >> commits ;;
        *) return 1 ;;
    esac
}
"""
        script += checks[checks.index('if [ "$4" = injected ]'):checks.index("# Package, application")]
        script = script.replace("/proc/sys/kernel/random/boot_id", "boot").replace("/etc/.terry-boot-probe", "last")
        script = script.replace("/proc/sys/net/ipv4/tcp_congestion_control", "live").replace("/usr/share/v2ray/", "")
        with tempfile.TemporaryDirectory() as name:
            temp = Path(name)
            (temp / "ip").write_text("#!/bin/sh\necho 'inet 192.0.2.254/24'\n")
            (temp / "ip").chmod(0o700)
            for filename in ("boot", "live", "geoip.dat", "geosite.dat"):
                (temp / filename).write_text("reno\n")

            def run(mode, fault=None):
                shell = [os.environ["BUSYBOX"], "ash"] if os.environ.get("BUSYBOX") else ["sh"]
                result = subprocess.run([*shell, "-c", script, "probe", "2", "25.12.2", "1", "injected", mode],
                                        env=dict(PATH=name + ":" + os.environ["PATH"]), cwd=temp,
                                        capture_output=True, text=True, timeout=5)
                self.assertEqual(result.returncode, int(bool(fault)), result.stderr)
                if fault:
                    self.assertIn("TERRY_FAIL persistence-" + fault, result.stdout.splitlines())

            run("", "profile")
            run("seed")
            self.assertEqual((temp / "commits").read_text().splitlines(),
                             ["network", "dhcp", "firewall", "terry_performance"])
            run("verify", "verify")
            (temp / "boot").write_text("next\n")
            run("verify")
            (temp / "dhcp-down").touch()
            run("verify", "dnsmasq")
            (temp / "dhcp-down").unlink()
            for key, fault in (("network.lan.ipaddr", "lan"), ("network.globals.packet_steering", "steering"),
                               ("dhcp.lan.start", "dhcp"), ("firewall.@defaults[0].fullcone", "firewall"),
                               ("terry_performance.main.congestion", "performance")):
                file = temp / ("cfg." + key)
                previous = file.read_text()
                file.write_text("reset\n")
                run("verify", fault)
                file.write_text(previous)
