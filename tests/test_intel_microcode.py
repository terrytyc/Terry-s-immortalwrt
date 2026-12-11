from importlib import import_module
from pathlib import Path
import shutil
import struct
import sys
import tempfile
import unittest
from unittest.mock import patch

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]):
    ucode = import_module("intel-microcode")


def update(cpu, mask, rev, extended=None):
    # A legacy 2 KiB update or a record with one 32-byte extended signature table.
    payload = 1968 if extended else 0
    words = [1, rev, 0, cpu, 0, 1, mask, payload, 2048 if extended else 0, 0, 0, 0]
    words[4] = -sum(words) & 0xffffffff
    data = struct.pack("<12I", *words) + bytes(payload or 2000)
    if extended:
        check = (cpu + mask + words[4] - extended - mask) & 0xffffffff
        extra = [1, 0, 0, 0, 0, extended, mask, check]
        extra[1] = -sum(extra) & 0xffffffff
        data += struct.pack("<8I", *extra)
    return data


GRUB = """set default="0"
menuentry "ImmortalWrt" {
    linux /boot/vmlinuz root=PARTUUID=test rootwait
    initrd /boot/intel-ucode.img
}
menuentry "ImmortalWrt (failsafe)" {
    linux /boot/vmlinuz failsafe=true root=PARTUUID=test rootwait noinitrd
}
"""


class IntelMicrocode(unittest.TestCase):
    def test_release_excludes_previews_and_accepts_revised_tags(self):
        release = dict(tag_name="microcode-20260210-rev1", draft=False, prerelease=False, published_at="2026-02-10")
        with patch.object(ucode.github, "get_json", return_value=release), \
                patch.object(ucode.github, "release_tag_commit", return_value="a" * 40):
            self.assertEqual(ucode.stable_release(), (release["tag_name"], "a" * 40))
            for field, invalid in (("draft", True), ("prerelease", True), ("published_at", None), ("tag_name", "main")):
                with patch.dict(release, {field: invalid}), self.assertRaises(ValueError):
                    ucode.stable_release()

    def test_multiple_platform_masks_and_extended_cpu_signatures(self):
        data = update(0x30678, 2, 0x838) + update(0x30678, 12, 0x838) + update(0x12345, 1, 7, 0x12346)
        count, cpus, rows = ucode.inventory(data)
        self.assertEqual((count, cpus), (3, 3))
        self.assertIn("0x00030678\t0x02\t0x838\n", rows)
        self.assertIn("0x00030678\t0x0c\t0x838\n", rows)
        self.assertIn("0x00012346\t0x01\t0x7\n", rows)

    def test_corruption_missing_data_and_invalid_signature_tables(self):
        good = update(0x12345, 1, 7, 0x12346)
        for invalid in (b"", good[:20], good[:-1], good + b"\0"):
            with self.assertRaises(ValueError):
                ucode.inventory(invalid)
        for pos in (0, 28, 124, 2016, 2047):
            invalid = bytearray(good)
            invalid[pos] ^= 1
            with self.assertRaises(ValueError):
                ucode.inventory(invalid)

    @unittest.skipUnless(shutil.which(ucode.BSDTAR), "requires libarchive bsdtar")
    def test_cpio_round_trip_and_alignment(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            data = update(0x30678, 2, 0x838) + update(0xb06e0, 0x19, 0x21)
            path = root / "test.img"
            ucode.write_archive(root, path, data)
            self.assertEqual(path.read_bytes().index(data) % 16, 0)

    def test_efi_requires_matching_archive_license_and_independent_failsafe(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            boot = root / "boot"
            boot.mkdir()
            for name in ("intel-ucode.img", "intel-ucode.license"):
                (root / name).write_bytes(b"current")
                (boot / name).write_bytes(b"current")
            cfg = boot / "grub.cfg"
            cfg.write_text(GRUB)
            ucode.verify(root, boot)
            for name in ("intel-ucode.img", "intel-ucode.license"):
                (boot / name).write_bytes(b"stale")
                with self.assertRaises(ValueError):
                    ucode.verify(root, boot)
                (boot / name).write_bytes(b"current")
            for old, new in (("rootwait", "rootwait noinitrd"), ("intel-ucode.img", "missing.img"),
                             ("noinitrd", "\n    initrd /boot/intel-ucode.img"), ('default="0"', 'default="1"')):
                cfg.write_text(GRUB.replace(old, new))
                with self.assertRaises(ValueError):
                    ucode.verify(root, boot)


if __name__ == "__main__":
    unittest.main()
