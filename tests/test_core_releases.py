"""Offline tests for the upstream core policy and the stable recipe adapters."""

from contextlib import redirect_stdout
import io
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch
import zipfile

with patch.object(sys, "path", [str(Path(__file__).resolve().parents[1] / "scripts"), *sys.path]):
    import core_releases as cores


def release(name="xray-core", tag="v26.12.22"):
    repo, archive, checksums, _ = cores.PROJECTS[name]
    assets = [{"name": file, "state": "uploaded", "size": 8, "digest": "sha256:" + "a" * 64,
               "browser_download_url": cores.github.public_url(repo, tag, file)} for file in (archive, checksums)]
    return dict(tag_name=tag, draft=False, prerelease=False, published_at="2026-12-22", assets=assets)


def recipe(name):
    base = (f"PKG_NAME:={name}\nPKG_VERSION:=1.0.1\nPKG_RELEASE:=3\nPKG_LICENSE:=MIT\n"
            "PKG_BUILD_DEPENDS:=golang1.27/host\ninclude $(INCLUDE_DIR)/package.mk\n"
            "include ../../lang/golang/golang-package.mk\n"
            f"define Package/{name}\n  DEPENDS:=$(GO_ARCH_DEPENDS) +ca-bundle\nendef\n"
            f"define Package/{name}/conffiles\n/etc/config/example\nendef\n")
    base += ("define Package/xray-core/install\n\t$(call GoPackage/Package/Install/Bin,$(PKG_INSTALL_DIR))\n"
             "\t$(INSTALL_DIR) $(1)/usr/bin/\n\t$(INSTALL_BIN) $(PKG_INSTALL_DIR)/usr/bin/main $(1)/usr/bin/xray\n")
    base += "\t$(INSTALL_BIN) ./files/example.init $(1)/etc/init.d/example\nendef\n"
    return base + f"$(eval $(call BuildPackage,{name}))\n"


class CoreReleases(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        (self.root / ".config").write_text("CONFIG_PACKAGE_xray-core=y\n" +
                                          "".join(f"CONFIG_PACKAGE_{p}=y\n" for p in cores.MANAGER))
        file = cores.recipe(self.root, "xray-core")
        file.parent.mkdir(parents=True)
        file.write_text(recipe("xray-core"))

    def test_stable_only_with_unique_assets_and_expected_download_urls(self):
        for field, value in (("draft", True), ("prerelease", True), ("published_at", None),
                             ("tag_name", "v1.1.0-b.2"), ("tag_name", "latest"), ("assets", [])):
            self.assertIn("fallback", cores.candidate("xray-core", dict(release(), **{field: value})))
        data = release()
        data["assets"].append(data["assets"][0])
        self.assertIn("fallback", cores.candidate("xray-core", data))
        data = release()
        data["assets"][0]["digest"] = None
        self.assertIn("fallback", cores.candidate("xray-core", data))
        data = release()
        data["assets"][0]["browser_download_url"] = "https://example.invalid/xray"
        with self.assertRaises(ValueError):
            cores.candidate("xray-core", data)

    def test_feed_revision_and_unknown_or_newer_recipes(self):
        with self.assertRaisesRegex(ValueError, "Only Xray"):
            cores.repackage("adguardhome", "", "v1.0.3")
        name = "xray-core"
        data = recipe(name)
        self.assertIsNone(cores.repackage(name, data, "v0.99.3"))
        self.assertIsNone(cores.repackage(name, data.replace("GoPackage", "Other"), "v1.0.2"))
        self.assertIsNone(cores.repackage(name, data.replace("golang1.27/host", "newlib"), "v2.0.0"))
        adapted, version = cores.repackage(name, data, "v1.0.1")
        self.assertEqual(version, "1.0.1-r3")
        self.assertIn("DEPENDS:=@TARGET_x86_64 +ca-bundle", adapted)
        self.assertIn("$(1)/etc/init.d/example", adapted)
        self.assertIn("/etc/config/example", adapted)
        self.assertIn("$(1)/usr/bin/" + cores.PROJECTS[name][3], adapted)
        self.assertIn("RSTRIP:=:", adapted)
        self.assertNotRegex(adapted, "golang|GoPackage|GoBinPackage|Download,|FRONTEND_URL")
        self.assertEqual(cores.repackage(name, data, "v1.0.10")[1], "1.0.10-r1")

    def test_reject_corruption_in_archive_and_publisher_digest(self):
        candidate = cores.candidate("xray-core", release())
        with patch.object(cores.github, "request", return_value=io.BytesIO(b"bad data")), \
                self.assertRaisesRegex(ValueError, "SHA256"):
            cores.fetch(candidate)
        with patch.object(cores, "fetch", return_value=b"SHA2-256= " + b"b" * 64), \
                self.assertRaisesRegex(ValueError, "checksum mismatch"):
            cores.extract("xray-core", candidate, self.root)

    def test_xray_extracts_only_its_binary(self):
        buf = io.BytesIO()
        with zipfile.ZipFile(buf, "w") as z:
            z.writestr("xray", b"binary")
            z.writestr("../unsafe", b"ignored")
            z.writestr("geoip.dat", b"ignored")
        archive = buf.getvalue()
        candidate = {"sha256": cores.sha(archive)}
        checksums = ("SHA2-256= " + candidate["sha256"] + "\n").encode()
        out = self.root / "out"
        out.mkdir()
        with patch.object(cores, "fetch", side_effect=[checksums, archive]):
            self.assertEqual(cores.extract("xray-core", candidate, out).read_bytes(), b"binary")
        self.assertFalse((self.root / "unsafe").exists())
        self.assertFalse((out / "geoip.dat").exists())

    def test_no_adguard_download_even_on_xray_fallback(self):
        with patch.object(cores.github, "get_json", return_value=dict(release(), assets=[])) as query, \
                patch.object(cores, "fetch") as fetch, redirect_stdout(io.StringIO()):
            with self.assertRaises(FileNotFoundError):
                cores.prepare(self.root)
            query.assert_not_called()
            cores.resolve(self.root)
            cores.prepare(self.root)
        query.assert_called_once_with("XTLS/Xray-core", "releases/latest")
        fetch.assert_not_called()
        self.assertEqual(cores.selected(self.root), {})
        self.assertFalse((self.root / "files").exists())
        self.assertNotIn("adguardhome", (self.root / ".terry-source-versions").read_text())
        cores.verify(self.root, self.root / "image")

    def test_reject_incompatible_elf_and_wrong_version(self):
        for text in ("ELF64 ARM", "ELF64 X86-64 INTERP", "ELF64 X86-64 DYNAMIC"):
            with patch.object(subprocess, "check_output", return_value=text), self.assertRaises(ValueError):
                cores.probe("xray-core", self.root / "xray", "26.12.22")
        with patch.object(subprocess, "check_output", side_effect=["ELF64 X86-64", "Xray 26.12.21 release"]), \
                self.assertRaisesRegex(ValueError, "version mismatch"):
            cores.probe("xray-core", self.root / "xray", "26.12.22")

    def test_reject_legacy_packages_and_missing_manager(self):
        for pkg in ("adguardhome", "luci-app-adguardhome", "luci-i18n-adguardhome-zh-cn"):
            (self.root / ".config").write_text(f"CONFIG_PACKAGE_{pkg}=y\n")
            with self.subTest(pkg=pkg), self.assertRaisesRegex(ValueError, "Legacy"):
                cores.selected(self.root)
        (self.root / ".config").write_text("CONFIG_PACKAGE_luci-app-adguardhome-manager=y\n")
        with self.assertRaisesRegex(ValueError, "Missing AdGuard Home Manager"):
            cores.verify(self.root, self.root / "image")

    def test_reject_old_core_receipts_and_stale_overlays(self):
        old = {"xray-core": {"fallback": "no stable release"}, "adguardhome": {}}
        cores.write(self.root, old, "resolved")
        with self.assertRaisesRegex(ValueError, "Incomplete upstream core receipt"):
            cores.prepare(self.root)
        cores.write(self.root, old, "prepared")
        with self.assertRaisesRegex(ValueError, "Incomplete upstream core receipt"):
            cores.selected(self.root)
        cores.write(self.root, {"xray-core": old["xray-core"]}, "prepared")
        for path in ("usr/bin/AdGuardHome", "usr/libexec/agh-manager/AdGuardHome",
                     "etc/luci-app-adguardhome-core/active"):
            file = self.root / "files" / path
            file.parent.mkdir(parents=True, exist_ok=True)
            file.touch()
            for action in (cores.prepare, cores.selected):
                with self.subTest(path=path, action=action), self.assertRaisesRegex(ValueError, "preinstalled"):
                    action(self.root)
            file.unlink()
            delivered = self.root / "image" / path
            delivered.parent.mkdir(parents=True, exist_ok=True)
            delivered.touch()
            with self.subTest(path=path), self.assertRaisesRegex(ValueError, "preinstalled"):
                cores.verify(self.root, self.root / "image")
            delivered.unlink()

    def test_selected_receipt_binds_packaging_and_delivered_files(self):
        with self.assertRaises(FileNotFoundError):
            cores.selected(self.root)
        with patch.object(cores.github, "get_json", return_value=release()) as query:
            cores.resolve(self.root)
        query.assert_called_once_with("XTLS/Xray-core", "releases/latest")
        image = self.root / "files"
        binary = image / "usr/bin/xray"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"official")
        binary.chmod(0o755)
        with patch.object(cores, "extract", return_value=binary) as extract, patch.object(cores, "probe"):
            cores.prepare(self.root)
        extract.assert_called_once()
        self.assertEqual(extract.call_args.args[0], "xray-core")
        self.assertFalse(cores.recipe(self.root, "adguardhome").exists())
        self.assertEqual(set(cores.read(self.root, "prepared")), {"xray-core"})
        self.assertFalse(any((image / file).exists() for file in cores.ADGUARD_FILES))
        rows = cores.selected(self.root)
        self.assertEqual(set(rows), {"xray-core"})
        self.assertEqual(rows["xray-core"]["version"], "26.12.22-r1")
        self.assertIn(cores.sha(binary.read_bytes()), cores.recipe(self.root, "xray-core").read_text())
        with redirect_stdout(io.StringIO()):
            cores.verify(self.root, image)
        binary.write_bytes(b"corrupted")
        with self.assertRaisesRegex(ValueError, "executable mismatch"):
            cores.verify(self.root, image)
        cores.recipe(self.root, "xray-core").write_text(recipe("xray-core"))
        with self.assertRaisesRegex(ValueError, "receipt mismatch"):
            cores.selected(self.root)


if __name__ == "__main__":
    unittest.main()
