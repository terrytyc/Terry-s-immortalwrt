"""Exercise first boot and a second service dispatch in one disposable tree."""
import re
import shutil
import unittest

import test_firstboot_network as network
import test_restore_early as early
import test_restore_files as files
import test_restore_worker as worker


class FirstBootRestore(unittest.TestCase):
    def fixture(self, cls):
        case = cls()
        self.addCleanup(case.doCleanups)
        case.setUp()
        return case

    def setUp(self):
        self.gate = gate = self.fixture(early.RestoreEarly)
        source = self.fixture(files.RestoreFiles)
        self.service = service = self.fixture(worker.Worker)
        self.root = root = service.root
        service.certificates("")
        # Discard the worker's prebuilt handoff. Only the real early helper
        # can arm its service by unpacking the synthetic USTAR slot.
        shutil.rmtree(service.pending)
        for name in ("etc", "sys", "usr", "var"):
            shutil.copytree(gate.root / name, root / name, dirs_exist_ok=True)
        (root / "sys/class/net/eth2").mkdir()
        (root / "etc/crontabs").mkdir()
        (root / "lib").mkdir()
        (root / "lib/functions.sh").touch()
        for package in ("network", "dhcp", "firewall"):
            (root / "etc/config" / package).touch()
        contents = {str(p.relative_to(source.stage)): p.read_bytes() for p in source.stage.rglob("*")
                    if p.is_file() and p.name != "running"}
        contents.update(domain=(worker.DOMAIN + "\n").encode(), device=early.MAC, admin=early.ADMIN,
                        admin_name=early.ADMIN_NAME, authorized_keys=early.PUBLIC)
        slot = root / "etc/terry-restore.bin"
        slot.write_bytes(early.SLOT["encode"](early.router_profile.archive(contents)))
        slot.chmod(0o600)
        self.pppoe = root / "etc/uci-defaults" / early.MASTER
        self.pppoe.write_bytes(network.PROVISION["image_script"](
            {"username": " mock-bridge ", "password": "mock-'shared$pair"}))
        # Keep only service, UCI and OS probes simulated. The file installer,
        # its network merge, the worker and its certificate checks all run.
        (gate.root / "bin/sed").symlink_to(gate.busybox)
        for cmd in ("chmod", "cmp", "cp", "cut", "find", "rmdir", "sed"):
            (root / "bin" / cmd).symlink_to(service.busybox)
        manager = root / "usr/share/luci-app-adguardhome/core-manager.sh"
        manager.write_text('if [ "$1" = trusted ]; then exit 0; fi\n' +
                           (source.root / manager.relative_to(root)).read_text())
        installer = root / "usr/libexec/terry-restore-files"
        installer.write_text(f"#!{service.busybox} ash\nFAIL=\n" + files.sandbox())

    def start(self):
        root = self.root
        self.gate.run_hook(self.gate.wrapper, root=root)
        self.assertTrue((self.service.pending / "ready").is_file())
        self.assertIn(early.LOGIN + ":x:0:", (root / "etc/passwd").read_text())
        self.assertTrue((root / "etc/dropbear/authorized_keys").read_bytes() == early.PUBLIC)
        mock = network.MOCK + "\nfail= fail_commit= show= existing= missing= user=username\n"
        for script in (self.pppoe.read_text(), network.NETWORK):
            self.gate.run_hook(mock + re.sub(r"/(etc|sys|tmp|lib)/", r"./\1/", script), root=root)
        self.pppoe.unlink()
        committed = (root / "etc/config/network").read_text()
        self.assertIn("set network.wan.username= mock-bridge \n", committed)
        self.assertIn("set network.wan.password=mock-'shared$pair\n", committed)
        self.assertFalse((root / "etc/.terry-network-pending").exists())
        self.gate.run_hook(self.gate.service, root=root)
        self.assertEqual((root / "workers").read_text(), "command ./usr/libexec/terry-restore-worker\n")

    def assert_no_replay(self, events):
        (self.root / "workers").unlink()
        self.gate.run_hook(self.gate.service, root=self.root)
        self.assertFalse((self.root / "workers").exists())
        self.assertEqual(self.service.execute(), events)

    def test_first_boot_restores_once(self):
        self.start()
        events = self.service.execute()
        config = self.root / "etc/config"
        for package in ("uhttpd", "passwall"):
            self.assertEqual((config / package).read_text(), "config section disabled\n")
        merged = (config / "network").read_text()
        self.assertIn("port=eth2\nport=eth4.50", merged)
        self.assertIn("network.wan.username=' mock-bridge '", merged)
        self.assertIn(r"network.wan.password='mock-'\''shared$pair'", merged)
        self.assertTrue((self.root / "etc/crontabs/root").read_text().endswith(files.TRIM))
        self.assertNotIn("mock-", events)
        self.assertEqual(events.count("\nreboot "), 1)
        self.assertLess(events.index("acme renew"), events.index("AdGuardHome start"))
        self.assertLess(events.index("AdGuardHome start"), events.index("passwall start"))
        self.assertFalse(self.service.pending.exists())
        self.assertFalse(self.service.link.is_symlink())
        self.assert_no_replay(events)

    def test_rejected_template_stops_before_issuance(self):
        self.start()
        (self.root / "tmp/.uci/dhcp").write_text("pending edit")
        events = self.service.execute(rc=1)
        self.assertEqual((self.service.pending / "failed").read_text(), "configuration\n")
        for action in ("acme renew", "AdGuardHome start", "passwall start", "\nreboot "):
            self.assertNotIn(action, events)
        self.assert_no_replay(events)
