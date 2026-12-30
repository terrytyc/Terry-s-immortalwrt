import base64
import hashlib
import importlib.util
import json
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "scripts" / "verify-apk-origins.py"
spec = importlib.util.spec_from_file_location("origins", path)
origins = importlib.util.module_from_spec(spec)
spec.loader.exec_module(origins)


class VerifyApkOrigins(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve()
        self.manifest = self.root / "image.manifest"
        self.manifest.write_text("libc - 1.2.5-r5\n")
        self.db = self.root / "installed"
        # This signed 25.12.2 x86/64 index digest and Q1 field are from the official release rootfs.
        self.digest = "e657494127b230b7dac934ec867d092856657657049d551c4aa07d41bc95b226"
        self.stanza = "P:libc\nV:1.2.5-r5\nA:x86_64\nC:Q15ldJQSeyMLfayTTshn0JKFZldlc=\n"
        self.db.write_text(self.stanza)
        self.archive = self.root / "bin/libc.apk"
        self.archive.parent.mkdir()
        self.archive.write_bytes(b"test archive")
        self.row = {"name": "libc", "version": "1.2.5-r5", "arch": "x86_64", "kind": "official",
                    "source": "test stable catalog", "sha256": hashlib.sha256(self.archive.read_bytes()).hexdigest(),
                    "path": "bin/libc.apk", "index_hash": self.digest}
        self.index = {("libc", "1.2.5-r5", "x86_64"): self.digest}

    def collect(self, rows=None):
        (self.root / ".terry-apk-origins.json").write_text(json.dumps({
            "schema": 1, "packages": [self.row] if rows is None else rows,
        }))
        with patch.object(origins, "payload_identities", return_value=self.index):
            return origins.collect(self.root, self.manifest, self.db)

    def test_complete_provenance_includes_both_digests(self):
        self.assertEqual(self.collect(), [{k: v for k, v in self.row.items() if k != "path"}])

    def test_official_apk_manager_is_allowed(self):
        for name in ("apk-openssl", "apk-mbedtls"):
            self.manifest.write_text(name + " - 1.2.5-r5\n")
            self.db.write_text(self.stanza.replace("P:libc", "P:" + name))
            self.index = {(name, self.row["version"], "x86_64"): self.digest}
            self.assertEqual(self.collect([dict(self.row, name=name)])[0]["kind"], "official")

    def test_passwall_image_requires_a_matching_release_pair(self):
        base = "https://github.com/Openwrt-Passwall/openwrt-passwall/releases/download/26.12.26-1/"
        main = dict(name="luci-app-passwall", version="26.12.26-r1", kind="third-party", arch="noarch",
                    source=base + "main.apk")
        zh = dict(main, name="luci-i18n-passwall-zh-cn", version="26.12.26", source=base + "translation.apk")
        origins.verify_passwall([main, zh])
        for pair in ([main], [zh], [main, dict(zh, version="26.12.13")], [main, dict(zh, kind="source")],
                     [main, dict(zh, source=base.replace("26-1/", "26-2/") + "translation.apk")]):
            with self.subTest(pair=pair), self.assertRaisesRegex(ValueError, "PassWall"):
                origins.verify_passwall(pair)

    def test_apks_cannot_ship_an_adguard_core_or_receipt(self):
        for files in ("F:usr/libexec/agh-manager\nR:AdGuardHome\n", "F:etc/luci-app-adguardhome-core\nR:active\n",
                      "F:usr/bin\nR:AdGuardHome\n"):
            self.db.write_text(self.stanza + files)
            with self.assertRaisesRegex(ValueError, "AdGuard Home core"):
                self.collect()
        self.db.write_text(self.stanza + "F:etc/init.d\nR:AdGuardHome\n")
        self.assertEqual(self.collect()[0]["name"], "libc")

    def test_same_name_version_and_arch_but_different_installed_build(self):
        other = "Q1" + base64.b64encode(bytes(20)).decode()
        self.db.write_text(self.stanza.replace("Q15ldJQSeyMLfayTTshn0JKFZldlc=", other))
        with self.assertRaisesRegex(ValueError, "Installed APK identity"):
            self.collect()

    def test_full_payload_index_checked_beyond_truncated_db_field(self):
        self.row["index_hash"] = self.digest[:40] + "01" * 12
        with self.assertRaisesRegex(ValueError, "archive metadata"):
            self.collect()

    def test_image_and_manifest_must_cover_the_same_packages(self):
        for content in [self.stanza.replace("A:x86_64", "A:noarch"), self.stanza.replace("V:1.2.5-r5", "V:0"),
                        self.stanza + "\n" + self.stanza.replace("P:libc", "P:other"), "", self.stanza + "\n" + self.stanza]:
            with self.subTest(content=content), self.assertRaises(ValueError):
                self.db.write_text(content)
                self.collect()

    def test_receipt_requires_actual_archive_and_unchanged_bytes(self):
        for changed in [{"path": ""}, {"path": "../libc.apk"}, {"sha256": "0" * 64}]:
            with self.subTest(change=changed), self.assertRaises(ValueError):
                self.collect([dict(self.row, **changed)])
        with self.assertRaisesRegex(ValueError, "Conflicting"):
            self.collect([self.row, dict(self.row, source="other provider")])


if __name__ == "__main__":
    unittest.main()
