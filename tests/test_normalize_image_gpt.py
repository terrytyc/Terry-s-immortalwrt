"""Test actual x86 GPT geometry with a short stand-in for the partition payload."""

import gzip
import importlib.util
import os
from pathlib import Path
import shutil
import struct
import subprocess
import tempfile
import unittest
from unittest.mock import patch
import zlib


SPEC = importlib.util.spec_from_file_location("gpt", Path(__file__).parents[1] / "scripts/normalize-image-gpt.py")
gpt = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(gpt)


def primary():
    raw = bytearray(34 * 512)
    disk = bytes.fromhex("fde220028e4ca11c399b1681cd13aa00")
    raw[:4] = b"GRUB"
    raw[440:444] = disk[:4]
    raw[446:462] = bytes.fromhex("00000200ee7728580100000020a20f01")
    raw[510:512] = b"\x55\xaa"
    linux = bytes.fromhex("af3dc60f838472478e793d69d8477de4")
    bios = bytes.fromhex("4861682149646f6e744e656564454649")
    for part, kind, first, last, flags in ((1, linux, 512, 1024511, 4),
                                           (2, linux, 1024512, 17801727, 0),
                                           (128, bios, 34, 511, 0)):
        struct.pack_into("<16s16sQQQ", raw, 1024 + (part - 1) * 128,
                         kind, disk[:15] + bytes([part]), first, last, flags)
    struct.pack_into("<8sIIIIQQQQ16sQIII", raw, 512, b"EFI PART", 65536, 92, 0, 0, 1, 17801760,
                     34, 17801727, disk, 2, 128, 128, 0)
    update_crcs(raw)
    return raw


def update_crcs(raw):
    struct.pack_into("<I", raw, 512 + 88, zlib.crc32(raw[1024:]))
    struct.pack_into("<I", raw, 512 + 16, 0)
    struct.pack_into("<I", raw, 512 + 16, zlib.crc32(raw[512:604]))


class NormalizeGPT(unittest.TestCase):
    def setUp(self):
        tmp = tempfile.TemporaryDirectory()
        self.addCleanup(tmp.cleanup)
        self.path = Path(tmp.name) / "test.img.gz"
        self.data = primary() + bytes(range(256)) * 10
        self.assertEqual(gpt.PREFIX_BYTES, 17801728 * 512)
        # Change only the payload length, never any on-disk geometry constants.
        self.enterContext(patch.object(gpt, "PREFIX_BYTES", len(self.data)))
        self.enterContext(patch.object(gpt, "CHUNK", 787))

    def test_completes_blank_tail_and_is_idempotent(self):
        for extra in (0, 1, 30):
            with self.subTest(extra=extra):
                self.path.write_bytes(gzip.compress(self.data + bytes((33 + extra) * 512)))
                self.assertTrue(gpt.normalize(self.path))
                result = self.path.read_bytes()
                raw = gzip.decompress(result)
                self.assertEqual(raw[:-33 * 512], self.data)
                self.assertEqual(raw[-33 * 512:-512], self.data[1024:34 * 512])
                backup = raw[-512:]
                self.assertEqual(struct.unpack_from("<QQ", backup, 24), (17801760, 1))
                self.assertEqual(struct.unpack_from("<Q", backup, 72), (17801728,))
                self.assertEqual(backup[40:72], self.data[552:584])
                self.assertEqual(struct.unpack_from("<I", backup, 16)[0],
                                 zlib.crc32(backup[:16] + bytes(4) + backup[20:92]))
                self.assertEqual(struct.unpack_from("<I", backup, 88)[0], zlib.crc32(raw[-33 * 512:-512]))
                with patch.object(gpt.os, "replace", side_effect=AssertionError("unnecessary write")):
                    self.assertFalse(gpt.normalize(self.path))
                self.assertEqual(self.path.read_bytes(), result)

    def test_exact_backup_with_extra_padding_is_preserved(self):
        correct = self.data + gpt.backup_gpt(self.data[:34 * 512])
        self.path.write_bytes(gzip.compress(correct + bytes(512)))
        self.assertTrue(gpt.normalize(self.path))
        self.assertEqual(gzip.decompress(self.path.read_bytes()), correct)

    def test_extracts_the_verified_disk_without_decompressing_the_source_again(self):
        backup = gpt.backup_gpt(self.data[:34 * 512])
        for repaired in (False, True):
            with self.subTest(repaired=repaired):
                tail = bytes(63 * 512) if repaired else backup
                disk = self.path.parent / "disk.img"
                self.path.write_bytes(gzip.compress(self.data + tail))
                with patch.object(gpt, "decompress", wraps=gpt.decompress) as streams:
                    self.assertEqual(gpt.normalize(self.path, disk), repaired)
                # Only a newly compressed replacement requires an additional verification pass.
                self.assertEqual(streams.call_count, 2 if repaired else 1)
                self.assertEqual(disk.read_bytes(), self.data + backup)
                self.assertEqual(gzip.decompress(self.path.read_bytes()), disk.read_bytes())
                with self.assertRaises(FileExistsError):
                    gpt.normalize(self.path, disk)
                disk.unlink()

    def test_recompression_cannot_replace_the_image_with_a_different_payload(self):
        original = gzip.compress(self.data + bytes(33 * 512))
        self.path.write_bytes(original)
        changed = self.data[:-1] + b"!" + gpt.backup_gpt(self.data[:34 * 512])
        with patch.object(gpt.shutil, "copyfileobj", side_effect=lambda src, dst, length: dst.write(changed)):
            with self.assertRaisesRegex(ValueError, "Recompressed image failed verification"):
                gpt.normalize(self.path)
        self.assertEqual(self.path.read_bytes(), original)

    def test_rejects_bad_checksums_or_unexpected_layout_even_with_valid_crcs(self):
        for offset in (440, 450, 454, 458, 462, 510, 528, 600, 1024):
            block = primary()
            block[offset] ^= 1
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                gpt.backup_gpt(block)
        for offset in (544, 560, 592, 1024 + 32, 1152 + 40, 1280, 1024 + 127 * 128):
            block = primary()
            block[offset] ^= 1
            update_crcs(block)
            with self.subTest(offset=offset), self.assertRaises(ValueError):
                gpt.backup_gpt(block)

    def test_invalid_tail_or_extra_compressed_data_never_replaced(self):
        backup = gpt.backup_gpt(self.data[:34 * 512])
        valid = gzip.compress(self.data + bytes(33 * 512))
        tails = [bytes(32 * 512), bytes(33 * 512 + 1), bytes(64 * 512),
                 b"!" + bytes(33 * 512 - 1), backup[:-1] + b"!", backup + bytes(511) + b"!"]
        cases = [gzip.compress(self.data + tail) for tail in tails]
        cases += [valid[:-1], valid + b"\0", valid + b"FWx0", valid + gzip.compress(b""),
                  valid[:-8] + bytes(8)]
        for i, data in enumerate(cases):
            self.path.write_bytes(data)
            with self.subTest(case=i), self.assertRaises((ValueError, zlib.error)):
                gpt.normalize(self.path)
            self.assertEqual(self.path.read_bytes(), data)

    def test_interrupted_replacement_leaves_only_original(self):
        data = gzip.compress(self.data + bytes(63 * 512))
        self.path.write_bytes(data)
        with patch.object(gpt.os, "replace", side_effect=OSError("interrupted")), self.assertRaises(OSError):
            gpt.normalize(self.path)
        self.assertEqual(self.path.read_bytes(), data)
        self.assertEqual(list(self.path.parent.iterdir()), [self.path])

    @unittest.skipUnless(os.environ.get("BUSYBOX") or shutil.which("hexdump"), "needs hexdump or BusyBox")
    def test_boot_rejects_unknown_backup_header_data_even_with_valid_crc(self):
        # Run only the sector reader and validation functions against synthetic files.
        boot = (Path(__file__).parents[1] / "files/etc/uci-defaults/98-terry-gpt").read_text()
        reader = boot[boot.index("    read_sectors()"):boot.index("    # Validate both original GPT copies")]
        checks = boot[boot.index("    number()"):boot.index('    [ "$(hex "$work/head" 510 2)"')]
        script = "work=.\n" + reader + checks + "valid_gpt backup 32 17801760 1 17801727 17801728 entries\n"
        shell = [os.environ["BUSYBOX"], "ash"] if os.environ.get("BUSYBOX") else ["sh"]
        original = gpt.backup_gpt(primary())
        root = self.path.parent
        (root / "entries").write_bytes(original[:-512])
        for changed in (None, 20, 92, 511):
            backup = bytearray(original)
            if changed is not None:
                header = memoryview(backup)[-512:]
                header[changed] = 1
                struct.pack_into("<I", header, 16, 0)
                struct.pack_into("<I", header, 16, zlib.crc32(header[:92]))
            (root / "backup").write_bytes(backup)
            with self.subTest(changed=changed):
                run = subprocess.run(shell, cwd=root, input=script.encode(), capture_output=True, timeout=10)
                self.assertEqual(run.returncode == 0, changed is None, run.stderr.decode(errors="replace"))


if __name__ == "__main__":
    unittest.main()
