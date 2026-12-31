import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import sys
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
                self.assertEqual(result.stdout.decode(), name.removesuffix(".img.gz") + "\n")
                artifact = folder / "artifact"
                data = (folder / image).read_bytes()
                self.assertEqual((artifact / name).read_bytes(), data)
                self.assertEqual((artifact / "SHA256SUMS").read_text(),
                                 f"{hashlib.sha256(data).hexdigest()}  {name}\n")

    def test_luci_language_selects_apps_and_implicit_theme_translations(self):
        seed = ROOT / "configs/x86-64.config"
        self.assertIn("CONFIG_LUCI_LANG_zh_Hans=y", seed.read_text().splitlines())
        self.assertNotIn("\nCONFIG_PACKAGE_luci-i18n-", seed.read_text())
        verify = (ROOT / "scripts/verify-firmware.sh").read_text().split("<<'PY'\n", 1)[1].split("\nPY\n", 1)[0]
        selected = [line.removeprefix("CONFIG_PACKAGE_").removesuffix("=y") for line in seed.read_text().splitlines()
                    if line.startswith("CONFIG_PACKAGE_") and line.endswith("=y")]
        apps = [n.removeprefix("luci-app-") for n in selected if n.startswith("luci-app-")]
        translations = [f"luci-i18n-{key}-zh-cn" for key in ["base", "argon-config", *apps]]
        with tempfile.TemporaryDirectory() as tmp:
            config, manifest = Path(tmp, ".config"), Path(tmp, "image.manifest")
            ddns = "luci-i18n-ddns-zh-cn"
            for missing, omit in ((None, None), ("luci-i18n-argon-config-zh-cn", None),
                                  (None, "luci-i18n-passwall-zh-cn"), (ddns, ddns)):
                config.write_text("".join(f"CONFIG_PACKAGE_{n}=y\n" for n in translations if n != omit))
                manifest.write_text("".join(f"{n} - 1\n" for n in selected + translations if n != missing))
                result = subprocess.run([sys.executable, "-c", verify, manifest, seed, config], capture_output=True)
                self.assertEqual(result.returncode == 0, not missing and not omit, result.stderr)
                if missing or omit:
                    self.assertIn((missing or omit).encode(), result.stderr)

    def test_no_snapshot_or_incorrect_target_label(self):
        for prefix in ("immortalwrt-SNAPSHOT-x86-64-generic", "immortalwrt-25.12.2-x86-generic"):
            with self.subTest(prefix=prefix), tempfile.TemporaryDirectory() as tmp:
                result = self.collect(Path(tmp), prefix + "-ext4-combined-efi.img.gz", "2026-12-12")
                self.assertNotEqual(result.returncode, 0)
                self.assertFalse((Path(tmp) / "artifact").exists())
