"""Exercise local provisioning on small real ext4 filesystems, without SSH or mounts."""
import gzip
import hashlib
import importlib.util
import io
import os
from pathlib import Path
import struct
import subprocess
import sys
import tarfile
import tempfile
import time
import unittest
from unittest.mock import Mock, patch

from test_normalize_image_gpt import primary, update_crcs

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/scripts"))
import router_image
from router_image import gpt, personalize, provision, restore_slot, verify_original, ImageError


SLOT = "/etc/uci-defaults/99-terry-pppoe-local"
RESTORE_ROOT = Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/restore"
RESTORE_DIRS = ("/etc", "/etc/init.d", "/etc/rc.d", "/etc/uci-defaults", "/usr", "/usr/libexec")
RESTORE_SCRIPTS = ("/etc/uci-defaults/98-terry-restore", "/etc/init.d/terry_restore",
                   "/usr/libexec/terry-restore-early", "/usr/libexec/terry-restore-files",
                   "/usr/libexec/terry-restore-worker")
RESTORE_LINK = "/etc/rc.d/S99terry_restore"
PENDING = "/etc/terry-restore.pending"
EMPTY = dict(username="", password="")
FACTORY_LOGIN = {
    "etc/config/dropbear": b"config dropbear\n option Port '22'\n option Interface 'lan'\n",
    "etc/passwd": b"root:x:0:0:root:/root:/bin/ash\n",
}
FIELDS = dict(username=" u' ser ", password="密\\$ `' ")
ROOT_SIZE = 16 * 1024 * 1024


def debugfs(disk, *args):
    return subprocess.run(["debugfs", *args, disk], capture_output=True, check=True, timeout=10).stdout


class RouterImageTest(unittest.TestCase):
    def setUp(self):
        tmp = self.enterContext(tempfile.TemporaryDirectory())
        self.disk = Path(tmp) / "root.ext4"
        # Split the boot/root boundary inside a decompression chunk.
        start = 1024
        table = start + ROOT_SIZE // 512
        self.enterContext(patch.multiple(gpt, ROOT_START=start, TABLE_START=table,
                                         BACKUP_LBA=table + 32, PREFIX_BYTES=table * 512))
        header = primary()
        struct.pack_into("<I", header, 458, gpt.BACKUP_LBA)
        struct.pack_into("<Q", header, 512 + 32, gpt.BACKUP_LBA)
        struct.pack_into("<Q", header, 512 + 48, table - 1)
        struct.pack_into("<Q", header, 1024 + 40, start - 1)
        struct.pack_into("<QQ", header, 1152 + 32, start, table - 1)
        update_crcs(header)
        self.prefix = bytes(header).ljust(start * 512, b"B")
        self.backup = gpt.backup_gpt(header)
        self.blank = provision.image_script(EMPTY)
        self.assertEqual(len(self.blank), 4096)

    def filesystem(self, block=4096, content=None, extra=None, hardlink=False):
        tree = self.disk.parent / "tree"
        for path in RESTORE_DIRS:
            directory = tree / path.lstrip("/")
            directory.mkdir(exist_ok=True, parents=True)
            directory.chmod(0o755)
        script = tree / SLOT.lstrip("/")
        script.write_bytes(self.blank if content is None else content)
        script.chmod(0o600)
        if hardlink:
            (tree / "etc/copy").hardlink_to(script)
        (tree / "etc/sentinel").write_bytes(b"untouched")
        for path, data in FACTORY_LOGIN.items():
            (tree / path).parent.mkdir(exist_ok=True)
            (tree / path).write_bytes(data)
        subprocess.run(["mke2fs", "-q", "-F", "-t", "ext4", "-b", str(block), "-d", tree,
                        self.disk, "16M"], capture_output=True, check=True, timeout=15)
        for change in ("uid 0", "gid 0"):
            debugfs(self.disk, "-w", "-R", f"set_inode_field {SLOT} {change}")
        if extra:
            debugfs(self.disk, "-w", "-R", extra)
        return self.prefix + self.disk.read_bytes() + self.backup

    @staticmethod
    def archive():
        data = io.BytesIO()
        with tarfile.open(fileobj=data, mode="w", format=tarfile.USTAR_FORMAT) as tar:
            item = tarfile.TarInfo("etc/hosts")
            contents = b"127.0.0.1 fixture.invalid\n"
            item.size = len(contents)
            tar.addfile(item, io.BytesIO(contents))
        return data.getvalue()

    def test_restore_adds_verified_files_only_to_the_profile_copy(self):
        archive = self.archive()
        header = f"TERRY1 {len(archive)} {hashlib.sha256(archive).hexdigest()}\n".encode()
        expected = header.ljust(4096, b"#") + archive
        self.assertEqual(restore_slot.PATH, "/etc/terry-restore.bin")
        self.assertTrue(restore_slot.encode(archive) == expected)
        for block in (1024, 4096):
            with self.subTest(block=block):
                original = self.filesystem(block)
                for path in (*RESTORE_SCRIPTS, RESTORE_LINK, restore_slot.PATH, PENDING):
                    self.assertEqual(debugfs(self.disk, "-R", "stat " + path), b"")
                generic = gzip.compress(original, compresslevel=1)
                source = io.BytesIO(generic)
                target = io.BytesIO()
                call_order = []
                personalize(source, target, lambda: call_order.append("wan") or FIELDS,
                            read_restore=lambda: call_order.append("restore") or archive)
                self.assertEqual(call_order, ["wan", "restore"])
                self.assertTrue(source.getvalue() == generic)
                disk = gzip.decompress(target.getvalue())
                self.assertEqual(len(disk), len(original))
                self.assertTrue(disk.startswith(self.prefix) and disk.endswith(self.backup))
                self.disk.write_bytes(disk[len(self.prefix):-len(self.backup)])
                subprocess.run(["e2fsck", "-fn", self.disk], capture_output=True, check=True, timeout=15)
                for path in (*RESTORE_SCRIPTS, restore_slot.PATH):
                    content = expected if path == restore_slot.PATH else (RESTORE_ROOT / path.lstrip("/")).read_bytes()
                    self.assertTrue(debugfs(self.disk, "-R", "cat " + path) == content, path)
                    info = debugfs(self.disk, "-R", "stat " + path)
                    self.assertRegex(info, rb"User:\s+0\s+Group:\s+0\b")
                    self.assertRegex(info, rb"Links:\s+1\b")
                    mode = b"0600" if path == restore_slot.PATH or path.startswith("/etc/uci-defaults/") else b"0755"
                    self.assertRegex(info, rb"Type:\s+regular\s+Mode:\s+" + mode + rb"\b")
                link = debugfs(self.disk, "-R", "stat " + RESTORE_LINK)
                self.assertRegex(link, rb"Type:\s+symlink\b")
                self.assertIn(b'Fast link dest: "../init.d/terry_restore"', link)
                self.assertEqual(debugfs(self.disk, "-R", "stat " + PENDING), b"")
                self.assertTrue(debugfs(self.disk, "-R", "cat " + SLOT) == provision.image_script(FIELDS))
                self.assertEqual(debugfs(self.disk, "-R", "cat /etc/sentinel"), b"untouched")
                # Adding the private payload must defer account and SSH changes to first boot.
                for path, data in FACTORY_LOGIN.items():
                    self.assertEqual(debugfs(self.disk, "-R", "cat /" + path), data)
                # Without a profile even ext4 metadata must remain byte-for-byte unchanged.
                self.assertTrue(gzip.decompress(self.apply(generic, FIELDS)) ==
                                original.replace(self.blank, provision.image_script(FIELDS), 1))

    def test_restore_retry_after_a_second_has_the_same_digest(self):
        generic = gzip.compress(self.filesystem(), compresslevel=1)
        archive = self.archive()

        def digest():
            target = io.BytesIO()
            personalize(io.BytesIO(generic), target, lambda: FIELDS, read_restore=lambda: archive)
            return hashlib.sha256(target.getvalue()).digest()

        first = digest()
        # Real debugfs normally records wall-clock seconds for created inodes.
        time.sleep(1.05)
        self.assertEqual(first, digest())

    def reject_restore_before_callbacks(self, *changes):
        self.filesystem()
        for command in changes:
            debugfs(self.disk, "-w", "-R", command)
        # A clean filesystem may still be an unsafe destination for a profile.
        subprocess.run(["e2fsck", "-fn", self.disk], capture_output=True, check=True, timeout=15)
        generic = gzip.compress(self.prefix + self.disk.read_bytes() + self.backup, compresslevel=1)
        source, target = io.BytesIO(generic), io.BytesIO()
        wan, reader = Mock(return_value=FIELDS), Mock(return_value=self.archive())
        with self.assertRaises(ImageError):
            personalize(source, target, wan, read_restore=reader)
        wan.assert_not_called()
        reader.assert_not_called()
        self.assertTrue(source.getvalue() == generic)
        self.assertEqual(target.getvalue(), b"")

    def test_restore_rejects_conflicting_files_and_dangling_links_before_wan(self):
        for path in (*RESTORE_SCRIPTS, RESTORE_LINK, restore_slot.PATH, PENDING):
            for command in (f"write /dev/null {path}", f"symlink {path} missing"):
                with self.subTest(command=command):
                    self.reject_restore_before_callbacks(command)
        self.reject_restore_before_callbacks("mkdir " + PENDING)

    def test_restore_requires_trusted_directories_before_wan(self):
        for path in RESTORE_DIRS:
            for mode in ("040775", "040757"):
                with self.subTest(path=path, mode=mode):
                    self.reject_restore_before_callbacks(f"set_inode_field {path} mode {mode}")
        for path in ("/etc/init.d", "/etc/rc.d", "/usr/libexec"):
            with self.subTest(missing=path):
                self.reject_restore_before_callbacks("rmdir " + path)
        for replacement in ("symlink /usr/libexec /etc/init.d", "write /dev/null /usr/libexec"):
            with self.subTest(replacement=replacement):
                self.reject_restore_before_callbacks("rmdir /usr/libexec", replacement)

    def test_restore_invalid_archives_and_short_or_lost_writes_stop_delivery(self):
        generic = gzip.compress(self.filesystem(), compresslevel=1)
        archive = self.archive()
        output = io.BytesIO()
        for invalid in (None, b"", bytes(4096), archive[:-1], archive + bytes(4 * 1024**2)):
            with self.assertRaises(ImageError):
                personalize(io.BytesIO(generic), output, lambda: FIELDS, read_restore=lambda: invalid)
        for count in (0, 4096):
            with patch("router_image.os.pwrite", return_value=count), self.assertRaises(ImageError):
                personalize(io.BytesIO(generic), output, lambda: FIELDS, read_restore=lambda: archive)
        self.assertEqual(output.getvalue(), b"")

    def test_restore_insufficient_ext4_space_produces_no_output(self):
        self.filesystem()
        # s_free_blocks_count_lo is exact for this tiny ext4 image. Leave one
        # block so that debugfs may succeed partially before running out.
        free, = struct.unpack_from("<I", self.disk.read_bytes(), 1024 + 12)
        debugfs(self.disk, "-w", "-R", f"fallocate /etc/sentinel 1 {free - 1}")
        root = self.disk.read_bytes()
        self.assertLessEqual(struct.unpack_from("<I", root, 1024 + 12)[0], 1)
        subprocess.run(["e2fsck", "-fn", self.disk], capture_output=True, check=True, timeout=15)
        generic = gzip.compress(self.prefix + root + self.backup, compresslevel=1)
        source, target = io.BytesIO(generic), io.BytesIO()
        with self.assertRaises(ImageError):
            personalize(source, target, lambda: FIELDS, read_restore=self.archive)
        self.assertTrue(source.getvalue() == generic)
        self.assertEqual(target.getvalue(), b"")

    def apply(self, data, fields):
        read = Mock(return_value=fields)
        with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
            source.write(data)
            source.seek(0)
            personalize(source, target, read)
            read.assert_called_once_with()
            source.seek(0)
            self.assertTrue(source.read() == data)
            target.seek(0)
            return target.read()

    def test_only_the_template_changes_and_retries_reproduce_the_same_bytes(self):
        for block in (1024, 4096):
            with self.subTest(block=block):
                original = self.filesystem(block)
                generic = gzip.compress(original, compresslevel=1)
                private = self.apply(generic, FIELDS)
                self.assertTrue(self.apply(generic, FIELDS) == private)
                # 255 apostrophes per field is the longest shell-quoted payload.
                longest = dict.fromkeys(EMPTY, "'" * 255)
                other = self.apply(generic, longest)
                self.assertEqual(len({hashlib.sha256(b).digest() for b in (generic, private, other)}), 3)
                for image, fields in ((private, FIELDS), (other, longest)):
                    disk = gzip.decompress(image)
                    self.assertTrue(disk.startswith(self.prefix) and disk.endswith(self.backup))
                    expected = provision.image_script(fields)
                    self.assertEqual(len(expected), len(self.blank))
                    self.disk.write_bytes(disk[len(self.prefix):-len(self.backup)])
                    subprocess.run(["e2fsck", "-fn", self.disk], capture_output=True, check=True, timeout=15)
                    self.assertTrue(debugfs(self.disk, "-R", "cat " + SLOT) == expected)
                    self.assertEqual(debugfs(self.disk, "-R", "cat /etc/sentinel"), b"untouched")
                    # The fixture allocates its four KiB consecutively. This also
                    # verifies that every inode and all other sectors are intact.
                    self.assertTrue(disk.replace(expected, self.blank, 1) == original)

    def test_previous_release_accepts_only_its_exact_blank_script(self):
        # Generic template shipped before stricter UCI reads.
        script = b"""#!/bin/sh
[ -f /etc/.terry-network-pending ] || exit 0
progress=$(cat /etc/.terry-network-pending) || exit 1
case "$progress" in
    "") ;;
    pppoe-ready|network-ready|dhcp-ready|firewall-ready) exit 0 ;;
    *) exit 1 ;;
esac
(
[ "$(uci -q get network.wan.device)" = eth0 ] || exit 1
[ "$(uci -q get network.wan.proto)" = pppoe ] || exit 1
chmod 600 /etc/config/network || exit 1
case "$(uci -q get network.wan.username)" in ""|username) ;; *) exit 0 ;; esac
case "$(uci -q get network.wan.password)" in ""|password) ;; *) exit 0 ;; esac
uci -q commit network || exit 1
umask 077
stage=$(mktemp -d /tmp/terry-pppoe.XXXXXX) || exit 1
trap 'rm -f "$stage/network"; rmdir "$stage"' EXIT
for key in username password; do
    if uci -q get "network.wan.$key" >/dev/null; then
        uci -q -t "$stage" delete "network.wan.$key" || exit 1
    fi
done
[ -s "$stage/network" ] || exit 0
uci -q -t "$stage" commit network
) || exit 1
echo pppoe-ready > /etc/.terry-network-pending
"""
        legacy = script.ljust(4095, b"#") + b"\n"
        self.assertNotEqual(legacy, self.blank)
        disk = self.filesystem(block=1024, content=legacy)
        private = self.apply(gzip.compress(disk, compresslevel=1), FIELDS)
        self.assertTrue(gzip.decompress(private) == disk.replace(legacy, provision.image_script(FIELDS), 1))
        self.reject(gzip.compress(disk.replace(legacy, b"!" + legacy[1:], 1), compresslevel=1))

    def reject(self, data, fields=None):
        read = Mock(return_value=FIELDS if fields is None else fields)
        with tempfile.TemporaryFile() as source, tempfile.TemporaryFile() as target:
            source.write(data)
            source.seek(0)
            with self.assertRaises(ValueError):
                personalize(source, target, read)
            if fields is None:
                read.assert_not_called()
            else:
                read.assert_called_once_with()
            source.seek(0)
            self.assertTrue(source.read() == data)
            self.assertEqual(target.seek(0, 2), 0)

    def test_as_published_checks_both_variants_and_rewinds_exact_bytes(self):
        for fields in (EMPTY, FIELDS):
            data = gzip.compress(self.filesystem(content=provision.image_script(fields)), compresslevel=1)
            source = io.BytesIO(data)
            verify_original(source)
            self.assertTrue(source.read() == data)
        broken = self.filesystem(extra="set_inode_field /etc/sentinel links_count 2")
        for invalid in (gzip.compress(b"not a disk"), data[:-1], data + gzip.compress(b""),
                        gzip.compress(broken), gzip.compress(broken[:-1] + b"!")):
            with self.assertRaises(ImageError):
                verify_original(io.BytesIO(invalid))

    def test_guest_restore_is_opt_in_and_exclusive(self):
        original = self.filesystem()
        public = gzip.compress(original, compresslevel=1)
        source = io.BytesIO(public)
        archive = self.archive()
        scratch = self.disk.parent / "restore.raw"
        with self.assertRaises(ImageError):
            router_image.test_disk(source, scratch, FIELDS, synthetic_restore=b"")
        self.assertFalse(scratch.exists())
        router_image.test_disk(source, scratch, FIELDS, synthetic_restore=archive)
        disk = scratch.read_bytes()
        self.assertTrue(len(disk) == len(original) and disk.startswith(self.prefix) and disk.endswith(self.backup))
        self.disk.write_bytes(disk[len(self.prefix):-len(self.backup)])
        self.assertTrue(debugfs(self.disk, "-R", "cat " + SLOT) == provision.image_script(FIELDS))
        self.assertTrue(debugfs(self.disk, "-R", "cat " + restore_slot.PATH) == restore_slot.encode(archive))
        self.assertIn(b'Fast link dest: "../init.d/terry_restore"', debugfs(self.disk, "-R", "stat " + RESTORE_LINK))
        with self.assertRaises(FileExistsError):
            router_image.test_disk(source, scratch, FIELDS)
        self.assertTrue(scratch.read_bytes() == disk)
        pppoe = self.disk.parent / "pppoe.raw"
        router_image.test_disk(source, pppoe, FIELDS)
        self.assertTrue(pppoe.read_bytes() == original.replace(self.blank, provision.image_script(FIELDS), 1))
        self.assertTrue(source.getvalue() == public)

    def test_extra_guest_only_uses_a_disposable_provisioned_copy(self):
        path = Path(__file__).resolve().parents[1] / "scripts/verify-first-boot.py"
        spec = importlib.util.spec_from_file_location("first_boot", path)
        guest = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(guest)
        image = self.disk.parent / "public.gz"
        original = self.filesystem()
        public = gzip.compress(original, compresslevel=1)
        image.write_bytes(public)
        raw = self.disk.parent / "public.raw"
        raw.write_bytes(original)
        scratch = []
        boots = []

        def observe(disk, release, count, temp, expected, *, injected, restore):
            self.assertEqual(injected, disk != raw)
            boots.append(count)
            checks = (temp / "checks.raw").read_bytes()
            self.assertEqual(len(checks) % 512, 0)
            if disk == raw:
                self.assertFalse(restore)
                self.assertTrue(disk.read_bytes() == original)
                self.assertEqual(expected, manual)
                if not manual:
                    self.assertNotIn(b"\n# TERRY_EXPECTED ", checks)
                return
            if restore:
                self.assertEqual(len(scratch), 1)
                self.assertFalse(scratch[-1].exists())
                fixture = guest.restore_fixture()
                self.assertIn(b"\n# TERRY_LOGIN ", checks)
                self.assertTrue(restore_slot.encode(guest.router_profile.archive(fixture)) in disk.read_bytes())
            else:
                self.assertNotIn(b"\n# TERRY_LOGIN ", checks)
                self.assertFalse(b"TERRY1 " in disk.read_bytes())
            scratch.append(disk)
            self.assertEqual(count, 2)
            self.assertTrue(provision.image_script(fake) in disk.read_bytes())
            self.assertEqual(expected, hashlib.sha256((fake["username"] + "\0" + fake["password"]).encode()).hexdigest())
            self.assertIn(b"\n# TERRY_EXPECTED " + expected.encode() + b"\n", checks)

        fake = dict(username="fake@example.invalid", password="x'$ test")
        for manual in (None, "a" * 64):
            boots.clear()
            check = raw.with_suffix(".digest")
            check.write_text(manual or "")
            with patch.object(guest, "boot", side_effect=observe), \
                    patch.dict(os.environ, PPPOE_EXPECTED_FILE=str(check) if manual else ""), \
                    patch.object(guest.uuid, "uuid4", side_effect=[Mock(hex="fake"), Mock(hex="test")]):
                guest.main([str(raw), "25.12.2"])
                if manual:
                    with self.assertRaisesRegex(SystemExit, "manually provisioned"):
                        guest.main([str(image), "25.12.2", "--inject"])
                else:
                    guest.main([str(image), "25.12.2", "--inject"])
            self.assertEqual(boots, [1, 2, 4] if manual else [1, 2, 4, 2, 2])
            self.assertTrue(image.read_bytes() == public and raw.read_bytes() == original)
        self.assertEqual(len(scratch), 2)
        self.assertFalse(any(disk.exists() for disk in scratch))

        # An injected guest failure must stop acceptance and release its disk.
        def fail_injected(disk, release, count, temp, expected, *, injected, restore):
            self.assertTrue(injected)
            scratch.append(disk)
            self.assertTrue(disk.exists())
            if restore != fail_restore:
                return
            raise SystemExit("injected guest failed")

        for fail_restore in (False, True):
            with patch.object(guest, "boot", side_effect=fail_injected), self.assertRaisesRegex(SystemExit, "injected guest"):
                guest.verify_injection(image, "25.12.2")
            self.assertFalse(scratch[-1].parent.exists())
        self.assertTrue(image.read_bytes() == public and raw.read_bytes() == original)

    def test_assembly_frees_original_scratch_only_before_injection(self):
        verify = (Path(__file__).resolve().parents[1] / "scripts/verify-firmware.sh").read_text()
        calls = verify[verify.index('/usr/bin/python3 "$project/scripts/verify-first-boot.py"'):]
        stub = """
        probe() {
            if [[ $1 == "$work/disk.img" && $# == 2 && -f $1 ]]; then
                echo full
            elif [[ $1 == "$image" && $3 == --inject && ! -e "$work/disk.img" ]]; then
                echo injected
            else
                return 1
            fi
        }
        """
        script = stub + calls.replace('/usr/bin/python3 "$project/scripts/verify-first-boot.py"', "probe")
        for manual in ("", "digest"):
            (self.disk.parent / "disk.img").touch()
            env = dict(PATH=os.environ["PATH"], PPPOE_EXPECTED_FILE=manual, release="25.12.2",
                       image="generic.gz", work=str(self.disk.parent))
            result = subprocess.run(["bash", "-euc", script], env=env, capture_output=True, text=True, check=True)
            self.assertEqual(result.stdout.splitlines(), ["full"] if manual else ["full", "injected"])

    def test_missing_credentials_never_fall_back_to_the_public_image(self):
        generic = gzip.compress(self.filesystem(), compresslevel=1)
        for index, fields in enumerate((EMPTY, {**FIELDS, "password": ""}, {"password": FIELDS["password"]})):
            with self.subTest(index=index):
                self.reject(generic, fields)

    def test_short_or_silently_lost_writes_produce_no_output(self):
        generic = gzip.compress(self.filesystem(), compresslevel=1)
        for reported in (0, 4096):
            with self.subTest(reported=reported), patch("router_image.os.pwrite", return_value=reported):
                self.reject(generic, FIELDS)

    def test_rejects_non_generic_template_and_untrusted_ext4_before_reading(self):
        for reason, content, change in (
                ("old script", provision.private_script(EMPTY).encode(), None),
                ("changed", b"!" + self.blank[1:], None),
                ("already provisioned", provision.image_script(FIELDS), None),
                ("owner", None, f"set_inode_field {SLOT} uid 1"),
                ("group", None, f"set_inode_field {SLOT} gid 1"),
                ("permissions", None, f"set_inode_field {SLOT} mode 0100644"),
                ("other file corrupt", None, "set_inode_field /etc/sentinel links_count 2")):
            with self.subTest(reason=reason):
                disk = self.filesystem(content=content, extra=change)
                self.reject(gzip.compress(disk, compresslevel=1))

    def test_rejects_additional_hard_link_even_on_a_clean_filesystem(self):
        disk = self.filesystem(hardlink=True)
        subprocess.run(["e2fsck", "-fn", self.disk], capture_output=True, check=True, timeout=15)
        self.assertIn(b"Links: 2", debugfs(self.disk, "-R", "stat " + SLOT))
        self.reject(gzip.compress(disk, compresslevel=1))

    def test_rejects_bad_gpt_and_gzip_before_reading(self):
        disk = bytearray(self.filesystem())
        for offset in (528, -512 + 16):
            with self.subTest(offset=offset):
                disk[offset] ^= 1
                self.reject(gzip.compress(disk, compresslevel=1))
                disk[offset] ^= 1
        self.reject(gzip.compress(disk[:-len(self.backup)] + bytes(len(self.backup)), compresslevel=1))
        clean = gzip.compress(disk, compresslevel=1)
        self.reject(clean + gzip.compress(b""))
        self.reject(clean[:-3])


if __name__ == "__main__":
    unittest.main()
