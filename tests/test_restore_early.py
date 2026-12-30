"""Run the private first-boot gate under BusyBox in a synthetic directory tree."""

import base64
import io
import os
from pathlib import Path
import re
import runpy
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / ".agents/skills/terry-immortalwrt/scripts"))
import router_profile

WRAPPER = (ROOT / ".agents/skills/terry-immortalwrt/restore/etc/uci-defaults/98-terry-restore").read_text()
HELPER = (ROOT / ".agents/skills/terry-immortalwrt/restore/usr/libexec/terry-restore-early").read_text()
SERVICE = (ROOT / ".agents/skills/terry-immortalwrt/restore/etc/init.d/terry_restore").read_text()
SLOT = runpy.run_path(str(ROOT / "scripts/restore-slot.py"))
MAC = b"02:00:00:00:01:03\n"
ADMIN = b"$6$test$" + b"A" * 86 + b"\n"
LOGIN = "sample_admin-7"
ADMIN_NAME = (LOGIN + "\n").encode()
PUBLIC = b"ssh-ed25519 " + base64.b64encode(b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))) + b"\n"
PASSWD = "root:x:0:0:root:/root:/bin/ash\ndaemon:x:1:1:daemon:/var:/bin/false\n"
SHADOW = "root:::0:99999:7:::\ndaemon:*:0:0:99999:7:::\n"
MASTER = "99-terry-pppoe-local"


def profile(extra=None, **changes):
    data = io.BytesIO()
    members = dict(admin=ADMIN, admin_name=ADMIN_NAME, authorized_keys=PUBLIC, domain=b"router.example.invalid\n", device=MAC,
                   **{"etc/config/network": b"example\n", "www/icons/default.png": b"fixture"})
    with tarfile.open(fileobj=data, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for name, content in (members | changes).items():
            if content is None:
                continue
            item = tarfile.TarInfo(name)
            item.size = len(content)
            item.mode = 0o600
            tar.addfile(item, io.BytesIO(content))
        if extra:
            # Duplicate records must fail even when both values are valid.
            content = members.get(extra.name, b"") if extra.isreg() else b""
            extra.size = len(content)
            tar.addfile(extra, io.BytesIO(content))
    return SLOT["encode"](data.getvalue())


def sandbox(script):
    return re.sub(r"/(etc|sys|usr|tmp|var)/", r"./\1/", script).replace("/sysupgrade.tgz", "./sysupgrade.tgz")


class RestoreEarly(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.busybox = shutil.which(os.environ.get("BUSYBOX", "busybox"))
        for directory in ("bin", "etc/uci-defaults", "usr/libexec", "sys/class/net/eth0", "tmp", "var/run"):
            (self.root / directory).mkdir(parents=True)
        for command in ("awk", "cat", "chmod", "cmp", "dd", "grep", "ln", "ls", "mkdir", "mktemp", "mv", "rm", "rmdir",
                        "sha256sum", "tar", "tr"):
            (self.root / "bin" / command).symlink_to(self.busybox)
        self.etc = self.root / "etc"
        self.pending = self.etc / "terry-restore.pending"
        self.pppoe = self.etc / "uci-defaults" / MASTER
        self.fresh = self.etc / ".terry-network-pending"
        self.fresh.touch()
        self.slot = self.etc / "terry-restore.bin"
        self.passwd = self.etc / "passwd"
        self.passwd.write_text(PASSWD)
        self.shadow = self.etc / "shadow"
        self.shadow.write_text(SHADOW)
        self.pubkey = self.etc / "dropbear/authorized_keys"
        self.eth0 = self.root / "sys/class/net/eth0"
        (self.eth0 / "address").write_bytes(MAC)
        (self.eth0 / "addr_assign_type").write_bytes(b"0\n")
        self.failed = self.root / "var/run/terry-restore-preflight-failed"
        self.log = self.root / "log"
        self.workers = self.root / "workers"
        # File and tar operations use BusyBox with scratch paths exclusively.
        (self.root / "usr/libexec/terry-restore-early").write_text(r"""
id() { echo 0; }
sleep() { :; }
ethtool() { [ "$*" = '-P eth0' ] && [ -s ./permanent ] && cat ./permanent; }
ls() { command ls "$@" | awk '{$3=0; $4=0; print}'; }
""" + sandbox(HELPER))
        logger = 'logger() { echo "$@" >> log; }\n'
        self.wrapper = logger + sandbox(WRAPPER).replace("/bin/sh ", '"$BOX" ash ')
        self.service = logger + sandbox(SERVICE) + """
procd_open_instance() { :; }
procd_set_param() { echo "$@" >> workers; }
procd_close_instance() { :; }
start_service
"""

    def run_hook(self, script, *, root=None):
        result = subprocess.run([self.busybox, "ash", "-c", script], cwd=root or self.root, capture_output=True,
                                env=dict(PATH=str(self.root / "bin"), BOX=self.busybox), timeout=10)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout + result.stderr, b"")

    def execute(self, data, *, rejected=True, mode=0o600):
        self.slot.write_bytes(data)
        self.slot.chmod(mode)
        self.pppoe.write_text("marker\n")
        self.log.unlink(missing_ok=True)
        def accounts():
            return [(p.stat().st_ino, p.stat().st_mode, p.stat().st_nlink, p.read_bytes())
                    if p.exists() else None for p in (self.passwd, self.shadow, self.pubkey)]
        before = accounts()
        self.run_hook(self.wrapper)
        self.assertFalse(self.slot.exists())
        self.assertFalse(list(self.etc.glob(".terry-restore.*")))
        self.assertFalse(self.log.exists())
        self.assertEqual(self.failed.is_dir(), rejected)
        self.assertEqual(self.pppoe.exists(), not rejected)
        if rejected:
            self.assertEqual(list(self.failed.iterdir()), [])
            self.assertEqual(self.failed.stat().st_mode & 0o777, 0o700)
            self.run_hook(self.service)
            self.assertFalse(self.failed.exists())
            self.run_hook(self.service)
            self.assertEqual(self.log.read_text().splitlines(), [
                "-t terry-restore Restore preflight failed. Skipped private provisioning. Check from LAN."])
            self.assertFalse(self.workers.exists())
            self.assertFalse((self.pending / "ready").exists())
            self.assertTrue(before == accounts())

    def test_failed_login_install_or_handoff_restores_original_files(self):
        helper = self.root / "usr/libexec/terry-restore-early"
        script = helper.read_text()
        self.pubkey.parent.mkdir()
        for existing in (False, True):
            if existing:
                self.pubkey.write_text("previous-key\n")
                self.pubkey.chmod(0o640)
            for fail in ("shadow", "passwd", "dropbear/authorized_keys", "terry-restore.pending"):
                with self.subTest(existing=existing, fail=fail):
                    self.fresh.write_bytes(b"")
                    helper.write_text("""
mv() {
    case "$*" in
        *" ./etc/%s") echo failed > fault; return 1 ;;
    esac
    command mv "$@"
}
""" % fail + script)
                    self.execute(profile())
                    (self.root / "fault").unlink()
                    self.assertFalse(self.pending.exists())

    def test_rollback_error_is_reported_without_stopping_other_rollbacks(self):
        helper = self.root / "usr/libexec/terry-restore-early"
        helper.write_text("""
mv() {
    case "$*" in
        *" ./etc/terry-restore.pending"|*"old-passwd ./etc/passwd") return 1 ;;
    esac
    command mv "$@"
}
""" + helper.read_text())
        self.slot.write_bytes(profile())
        self.slot.chmod(0o600)
        self.pppoe.touch()
        self.run_hook(self.wrapper)
        self.assertTrue(self.failed.exists())
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.pubkey.exists())
        self.assertFalse(self.pppoe.exists())
        self.assertTrue(self.shadow.read_text() == SHADOW)
        self.assertNotEqual(self.passwd.read_text(), PASSWD)
        self.run_hook(self.service)
        self.run_hook(self.service)
        self.assertEqual(self.log.read_text().splitlines(), [
            "-t terry-restore Login rollback incomplete. Verify accounts and SSH keys from LAN."])
        self.assertFalse(self.workers.exists())

    def test_service_requires_ready_and_prioritizes_the_early_rejection(self):
        self.run_hook(self.service)
        self.assertFalse(self.log.exists())
        self.assertFalse(self.workers.exists())
        self.pending.mkdir()
        (self.pending / "ready").touch()
        self.failed.mkdir()
        self.run_hook(self.service)
        self.assertTrue(self.log.exists())
        self.assertFalse(self.workers.exists())

    def test_permanent_address_identifies_device_even_if_live_address_changed(self):
        (self.eth0 / "addr_assign_type").write_bytes(b"3\n")
        (self.eth0 / "address").write_bytes(b"02:00:00:00:99:99\n")
        (self.root / "permanent").write_bytes(b"Permanent address: " + MAC)
        self.execute(profile(), rejected=False)
        self.assertTrue((self.pending / "ready").exists())

    def test_changed_address_without_permanent_identity_is_rejected(self):
        (self.eth0 / "addr_assign_type").write_bytes(b"3\n")
        self.execute(profile())

    def test_only_delivery_copy_can_include_restore_hooks(self):
        for name in ("etc/uci-defaults/98-terry-restore", "etc/init.d/terry_restore",
                     "usr/libexec/terry-restore-early", "usr/libexec/terry-restore-worker",
                     "usr/libexec/terry-restore-files", "etc/terry-restore.bin"):
            self.assertFalse((ROOT / "files" / name).exists())
            self.assertNotIn(name, (ROOT / "scripts/configure-firmware.sh").read_text())
        self.assertNotIn("restore-slot", (ROOT / ".github/actions/assemble-firmware/action.yml").read_text())

    def test_public_build_keeps_upstream_dropbear_and_accounts(self):
        # ImmortalWrt 25.12.2 supplies the LAN-only port 22 configuration.
        # The public overlay and provisioning scripts must not replace it.
        overlay = ROOT / "files"
        self.assertIn("CONFIG_PACKAGE_dropbear=y", (ROOT / "configs/x86-64.config").read_text().splitlines())
        for path in ("etc/config/dropbear", "etc/dropbear/authorized_keys", "etc/passwd", "etc/shadow"):
            self.assertFalse(os.path.lexists(overlay / path), path)
        sources = [ROOT / "scripts/configure-firmware.sh", ROOT / "scripts/provision-pppoe.py",
                   ROOT / ".github/actions/assemble-firmware/action.yml"]
        for directory in ("etc/board.d", "etc/uci-defaults", "etc/init.d", "lib/preinit"):
            sources.extend((overlay / directory).glob("*"))
        overrides = re.compile(r"\betc/passwd\b|\betc/config/dropbear\b|\bdropbear\.|\bconfig\s+dropbear\b"
                               r"|\b(?:useradd|adduser)\b")
        for path in sources:
            if path.is_file() and not path.is_symlink() and not path.name.startswith(MASTER):
                for number, line in enumerate(path.read_text().splitlines(), 1):
                    if not line.lstrip().startswith("#"):
                        self.assertFalse(overrides.search(line), f"{path.relative_to(ROOT)}:{number}")

    def test_installs_only_intended_records_and_hands_off_private_files(self):
        self.execute(profile(), rejected=False)
        self.assertEqual(self.fresh.read_bytes(), b"")
        self.assertEqual(self.passwd.read_text(), PASSWD + f"{LOGIN}:x:0:0::/root:/bin/ash\n")
        root = SHADOW.splitlines()[0].replace("root::", "root:" + ADMIN.decode().strip() + ":")
        self.assertTrue(self.shadow.read_text().splitlines() ==
                        [root, SHADOW.splitlines()[1], root.replace("root:", LOGIN + ":")])
        self.assertTrue(self.pubkey.read_bytes() == PUBLIC)
        for file, mode in ((self.shadow, 0o600), (self.pubkey, 0o600), (self.pending, 0o700)):
            self.assertEqual(file.stat().st_mode & 0o777, mode)
        self.assertFalse((self.pending / "admin").exists())
        self.assertFalse((self.pending / "admin_name").exists())
        self.assertFalse((self.pending / "authorized_keys").exists())
        self.assertEqual((self.pending / "ready").read_bytes(), b"")
        self.assertEqual((self.pending / "etc/config/network").read_text(), "example\n")
        self.run_hook(self.service)
        self.assertFalse(self.log.exists())
        self.assertEqual(self.workers.read_text(), "command ./usr/libexec/terry-restore-worker\n")

    def test_supported_rounds_and_existing_admin(self):
        self.passwd.write_text(PASSWD + f"{LOGIN}:x:0:0::/root:/bin/ash\n")
        self.shadow.write_text(SHADOW + f"{LOGIN}:!:0:0:99999:7:::\n")
        alternate = b"$5$rounds=5000$test$" + b"B" * 43
        self.execute(profile(admin=alternate + b"\n"), rejected=False)
        self.assertEqual(self.passwd.read_text().count(LOGIN + ":"), 1)
        self.assertEqual(self.shadow.read_text().count(LOGIN + ":"), 1)
        self.assertEqual(self.shadow.read_bytes().count(alternate), 2)

    def test_profile_supplies_admin_name_at_maximum_length(self):
        name = "_" + "a" * 30
        self.execute(profile(admin_name=(name + "\n").encode()), rejected=False)
        self.assertEqual(self.passwd.read_text(), PASSWD + f"{name}:x:0:0::/root:/bin/ash\n")
        self.assertTrue(self.shadow.read_bytes().splitlines()[-1].startswith(name.encode() + b":" + ADMIN.strip()))

    def test_invalid_admin_names_are_rejected_before_any_writes(self):
        for name in (None, b"", b"\n", b"root\n", b"daemon\n", b"Admin\n", b"-bad\n", b"7bad\n",
                     b"bad:name\n", b"bad.name\n", b" bad\n", b"bad \n", b"bad\t\n", b"bad\r\n", b"bad",
                     b"bad\n\n", b"bad\nother\n", b"bad\0\n", b"bad\0other\n", b"bad\n\0", b"\xff\n",
                     b"a" * 32 + b"\n"):
            with self.subTest(name=name):
                self.fresh.write_bytes(b"")
                self.execute(profile(admin_name=name))

    def test_admin_must_have_matching_unique_entries_in_both_databases(self):
        account = f"{LOGIN}:x:0:0::/root:/bin/ash\n"
        secret = f"{LOGIN}:!:0:0:99999:7:::\n"
        for pw, sp in ((account, ""), ("", secret), (account * 2, secret), (account, secret * 2),
                       (account.replace(":x:0:", ":x:1000:"), secret), (account, f"{LOGIN}:!\n")):
            with self.subTest(pw=pw, sp=sp):
                self.passwd.write_text(PASSWD + pw)
                self.shadow.write_text(SHADOW + sp)
                self.fresh.write_bytes(b"")
                self.execute(profile())

    def test_real_uploader_layout_at_profile_scale_and_no_credentials_in_output(self):
        data = {name: b"fixture\n" for name in router_profile.DATA}
        for index in range(556):
            filename = f"{index}.png" if index else "default.png"
            data[router_profile.ICON_DIR + filename] = b"\x89PNG\r\n\x1a\n" + b"." * 4096
        self.assertEqual(len(data), 589)
        files = data | dict(domain=b"router.example.invalid\n", device=MAC, admin=ADMIN, admin_name=ADMIN_NAME,
                            authorized_keys=PUBLIC)
        self.execute(SLOT["encode"](router_profile.archive(files)), rejected=False)
        self.assertTrue(all((self.pending / name).read_bytes() == value for name, value in data.items()))
        self.assertTrue(self.pubkey.read_bytes() == PUBLIC)
        self.assertEqual(self.shadow.read_bytes().count(ADMIN.strip()), 2)
        self.assertFalse((self.pending / "admin_name").exists())
        self.assertTrue((self.pending / "ready").exists())

    def test_preserved_config_or_in_progress_does_not_arm_restore(self):
        self.fresh.unlink()
        self.execute(profile())
        self.assertFalse(self.fresh.exists())
        self.fresh.write_text("network-ready\n")
        self.execute(profile())
        self.assertEqual(self.fresh.read_text(), "network-ready\n")
        for name in ("sysupgrade.tgz", "tmp/sysupgrade.tar"):
            self.fresh.write_bytes(b"")
            (self.root / name).touch()
            self.execute(profile())
            (self.root / name).unlink()

    def test_wrong_device_bad_slot_permissions_or_tamper_disables_pppoe(self):
        valid = profile()
        for blob, mode in ((profile(device=b"02:00:00:00:02:02\n"), 0o600),
                           (valid, 0o644), (valid[:-1], 0o600),
                           (valid[:4096] + b"!" + valid[4097:], 0o600),
                           (b"EMPTY\n" + valid[6:], 0o600)):
            self.fresh.write_bytes(b"")
            self.execute(blob, mode=mode)
            self.assertEqual(self.fresh.read_text(), "pppoe-ready\n")

    def test_invalid_identity_or_archive_is_never_applied(self):
        for change in (dict(domain=b"bad/name\n"), dict(admin=b"!\n"), dict(admin=ADMIN + ADMIN),
                       dict(admin=ADMIN[:-1]), dict(admin=ADMIN[:-1] + b"\0\n"),
                       dict(admin=b"$6$salt$short\n"), dict(admin=None), dict(authorized_keys=b"\n"),
                       dict(authorized_keys=PUBLIC + PUBLIC), dict(authorized_keys=b"option " + PUBLIC)):
            self.fresh.write_bytes(b"")
            self.execute(profile(**change))
        for name, kind in (("device", tarfile.REGTYPE), ("admin_name", tarfile.REGTYPE), ("../other", tarfile.REGTYPE),
                           ("etc/unsafe", tarfile.SYMTYPE), ("etc/unsafe", tarfile.LNKTYPE)):
            item = tarfile.TarInfo(name)
            item.type = kind
            item.mode = 0o600
            item.linkname = "admin"
            self.fresh.write_bytes(b"")
            self.execute(profile(extra=item))

    def test_unexpected_account_database_is_not_replaced(self):
        self.passwd.write_text(PASSWD + f"{LOGIN}:x:1000:1000::/home/{LOGIN}:/bin/ash\n")
        self.execute(profile())
        self.passwd.write_text(PASSWD)
        self.shadow.write_text(SHADOW + SHADOW)
        self.fresh.write_bytes(b"")
        self.execute(profile())
