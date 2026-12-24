"""Offline tests for the upstream core policy and the stable recipe adapters."""

from contextlib import redirect_stdout
import io
from pathlib import Path
import subprocess
import sys
import tarfile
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

    def test_adguard_requires_a_valid_signature_from_expected_key(self):
        buf = io.BytesIO()
        with tarfile.open(fileobj=buf, mode="w:gz") as tar:
            for name in ("AdGuardHome", "AdGuardHome.sig"):
                item = tarfile.TarInfo("./AdGuardHome/" + name)
                item.size = 4
                tar.addfile(item, io.BytesIO(b"data"))
        with patch.object(subprocess, "check_output", return_value="[GNUPG:] VALIDSIG WRONG_KEY "), \
                self.assertRaisesRegex(ValueError, "signing key"):
            cores.signed_adguard(buf.getvalue(), self.root)
        with patch.object(subprocess, "check_output", side_effect=subprocess.CalledProcessError(1, "gpgv")), \
                self.assertRaises(subprocess.CalledProcessError):
            cores.signed_adguard(buf.getvalue(), self.root)

    def test_reject_incompatible_elf_and_wrong_version(self):
        for text in ("ELF64 ARM", "ELF64 X86-64 INTERP", "ELF64 X86-64 DYNAMIC"):
            with patch.object(subprocess, "check_output", return_value=text), self.assertRaises(ValueError):
                cores.probe("adguardhome", self.root / "agh", "1.0.3")
        with patch.object(subprocess, "check_output", side_effect=["ELF64 X86-64", "Xray 26.12.21 release"]), \
                self.assertRaisesRegex(ValueError, "version mismatch"):
            cores.probe("xray-core", self.root / "xray", "26.12.22")

    def test_no_distro_fallback_for_adguardhome(self):
        with patch.object(cores.github, "get_json", side_effect=[dict(release("adguardhome"), assets=[]), release()]), \
                self.assertRaisesRegex(ValueError, "Missing stable AdGuard"):
            cores.resolve(self.root)
        (self.root / ".config").write_text("CONFIG_PACKAGE_adguardhome=y\n")
        with self.assertRaisesRegex(ValueError, "Legacy"):
            cores.selected(self.root)

    def test_selected_receipt_binds_packaging_and_delivered_files(self):
        with self.assertRaises(FileNotFoundError):
            cores.selected(self.root)
        with patch.object(cores.github, "get_json", side_effect=[release("adguardhome", "v1.0.3"), release()]):
            cores.resolve(self.root)
        image = self.root / "files"
        binary = image / "usr/bin/xray"
        binary.parent.mkdir(parents=True)
        binary.write_bytes(b"official")
        binary.chmod(0o755)
        with patch.object(cores, "extract", return_value=binary), patch.object(cores, "probe"), \
                redirect_stdout(io.StringIO()) as log:
            cores.prepare(self.root)
        self.assertNotIn("adguardhome keeps ImmortalWrt", log.getvalue())
        self.assertFalse(cores.recipe(self.root, "adguardhome").exists())
        self.assertEqual(cores.read(self.root, "prepared")["adguardhome"]["version"], "1.0.3")
        self.assertFalse((image / "usr/bin/AdGuardHome").exists())
        managed = image / "usr/libexec/agh-manager/AdGuardHome"
        active = image / "etc/luci-app-adguardhome-core/active"
        self.assertEqual(managed.read_bytes(), b"official")
        self.assertEqual(active.read_text(), cores.sha(b"official") + " 1.0.3\n")
        for file, mode in ((active.parent, 0o700), (active, 0o600), (managed.parent, 0o755), (managed, 0o755)):
            self.assertEqual(file.stat().st_mode & 0o777, mode)
        rows = cores.selected(self.root)
        self.assertEqual(set(rows), {"xray-core"})
        self.assertEqual(rows["xray-core"]["version"], "26.12.22-r1")
        self.assertIn(cores.sha(binary.read_bytes()), cores.recipe(self.root, "xray-core").read_text())
        with redirect_stdout(io.StringIO()):
            cores.verify(self.root, image)
        active.write_text(cores.sha(b"official") + " 1.0.2\n")
        with self.assertRaisesRegex(ValueError, "active receipt"):
            cores.verify(self.root, image)
        binary.write_bytes(b"corrupted")
        with self.assertRaisesRegex(ValueError, "executable mismatch"):
            cores.verify(self.root, image)
        cores.recipe(self.root, "xray-core").write_text(recipe("xray-core"))
        with self.assertRaisesRegex(ValueError, "receipt mismatch"):
            cores.selected(self.root)


if __name__ == "__main__":
    unittest.main()
