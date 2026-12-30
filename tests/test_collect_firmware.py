import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
BASH = os.environ.get("BASH") or shutil.which("bash")


@unittest.skipUnless(BASH and shutil.which("sha256sum"), "Bash and sha256sum required")
class CollectFirmware(unittest.TestCase):
    def collect(self, folder, image, date):
        (folder / image).write_bytes(b"verified image")
        (folder / "packages.manifest").write_text("test - 1.0\n")
        (folder / "versions").write_text("test release\n")
        script = (ROOT / "scripts/collect-firmware.sh").read_text()
        return subprocess.run([BASH, "-c", script, "collect-firmware.sh", image, "packages.manifest",
                               "versions", "artifact", date], cwd=folder, capture_output=True)

    def test_version_date_and_checksum_use_the_same_image(self):
        for version, date in (("25.12.2", "2026-12-12"), ("26.1.10", "2027-01-03")):
            with self.subTest(version=version), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                image = f"immortalwrt-{version}-x86-64-generic-ext4-combined-efi.img.gz"
                result = self.collect(folder, image, date)
                self.assertEqual(result.returncode, 0, result.stderr)
                name = f"terry-immortalwrt-{version}-x86_64_ext4_efi-{date.replace('-', '')}.img.gz"
                artifact = folder / "artifact"
                data = (folder / image).read_bytes()
                self.assertEqual((artifact / name).read_bytes(), data)
                self.assertEqual((artifact / "SHA256SUMS").read_text(),
                                 f"{hashlib.sha256(data).hexdigest()}  {name}\n")

    def test_no_snapshot_or_incorrect_target_label(self):
        for prefix in ("immortalwrt-SNAPSHOT-x86-64-generic", "immortalwrt-25.12.2-x86-generic"):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                result = self.collect(Path(tmp), prefix + "-ext4-combined-efi.img.gz", "2026-12-12")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((Path(tmp) / "artifact").exists())
