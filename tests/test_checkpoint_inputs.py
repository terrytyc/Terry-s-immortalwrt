import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


spec = importlib.util.spec_from_file_location("checkpoint_inputs", Path(__file__).resolve().parents[1] / "scripts/checkpoint-inputs.py")
keys = importlib.util.module_from_spec(spec)
spec.loader.exec_module(keys)


@unittest.skipUnless(shutil.which("make") and shutil.which("perl"), "GNU make and Perl required")
class KeyTest(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name).resolve() / "source"
        self.root.mkdir()
        self.project = self.root.parent / "project"
        for p in ["build-base-stage.sh", "compile-llvm-stage.sh", "compile-rust-stage.sh", "compile-firmware-packages.sh"]:
            self.file(self.project / "scripts" / p, "#!/bin/sh\n: # " + p)
        self.selection = self.project / "scripts/prefer-stable-apks.py"
        self.file(self.selection, "def compile_packages(root): return preselect(root)\n"
                  "def preselect(root): return official_catalog(root)\n"
                  "def official_catalog(root): return 1\ndef prefer(root): return 3\n")
        self.enterContext(patch.object(keys, "PROJECT", self.project))
        self.enterContext(patch.object(keys, "runner", return_value={"compiler": "1"}))
        self.shell(["git", "init", "-q"], self.root)
        self.file(".gitignore", ".config\n.terry*\n/feeds/\n/tmp/\n/package/feeds/\n/package/terry/\n")
        for feed in keys.FEEDS:
            repo = self.root / "feeds" / feed
            repo.mkdir(parents=True)
            self.shell(["git", "init", "-q"], repo)
            self.file(repo / "common.mk", "# Shared build settings\n")
        self.file("target/linux/x86/Makefile", "KERNEL_PATCHVER:=6.12\n")
        self.file("toolchain/musl/Makefile", "CFLAGS:= -O2\n")
        self.file("scripts/package-metadata.pl", 'use strict; open my $f, "<", $ARGV[2] or die; '
                  'while (<$f>) {print "CONFIG_NET=y\\n" if /^CONFIG_PACKAGE_kmod-test=y/}\n')
        self.file("package/kernel/linux/Makefile", "all:;")
        self.file("package/system/apk/Makefile", "all:;")
        self.feed_source("rust", "lang/rust", "include $(TOPDIR)/rules.mk\ninclude ./values.mk\n")
        self.file("feeds/packages/lang/rust/values.mk", "LLVM_TARGET:=X86\n")
        self.feed_source("needed", "libs/needed", "include $(TOPDIR)/rules.mk\n")
        self.feed_source("other", "libs/other", "include $(TOPDIR)/rules.mk\n")
        self.feed_source("hostlib", "libs/hostlib", "include $(TOPDIR)/rules.mk\n")
        self.leaf = "package/terry/luci-app-demo"
        self.file(self.leaf + "/Makefile", "include $(TOPDIR)/rules.mk\nPKG_VERSION:=1\n"
                  "LUCI_PKGARCH:=all\ninclude $(TOPDIR)/feeds/luci/luci.mk\n")
        self.file("feeds/luci/luci.mk", "# shared LuCI input\n")
        self.file(self.leaf + "/po/zh_Hans/demo.po", "one\n")
        self.file(self.leaf + "/htdocs/demo.js", "original\n")
        self.file(".config", "CONFIG_HAVE_DOT_CONFIG=y\nCONFIG_TARGET_x86_64=y\nCONFIG_USE_APK=y\n"
                  "CONFIG_PACKAGE_luci-app-demo=y\nCONFIG_PACKAGE_luci-i18n-demo-zh-cn=y\n")
        paths = {"package/kernel/linux": ["kernel"], "package/system/apk": ["apk"],
                 self.leaf: ["luci-app-demo", "luci-i18n-demo-zh-cn"]}
        for name in ("rust", "needed", "other", "hostlib"):
            paths["package/feeds/packages/" + name] = [name]
        self.file("tmp/.packageinfo", "".join("Source-Makefile: " + p + "/Makefile\n"
                  + "".join("Package: " + n + "\n" for n in names) for p, names in paths.items()))
        self.file("tmp/.packagedeps", """package-y += kernel/linux system/apk
package-$(CONFIG_PACKAGE_luci-app-demo) += terry/luci-app-demo
$(curdir)/terry/luci-app-demo/compile += $(curdir)/feeds/packages/needed/compile
$(curdir)/feeds/packages/rust/host/compile += $(curdir)/feeds/packages/hostlib/host/compile
buildtypes-feeds/packages/rust = host
buildtypes-feeds/packages/hostlib = host
buildtypes-system/apk = host
""")
        for name in keys.FEEDS:
            self.commit(self.root / "feeds" / name)
        self.commit(self.root)
        self.versions()
        self.orig = self.get()

    def shell(self, args, cwd):
        return subprocess.check_output(args, cwd=cwd).decode().strip()

    def commit(self, repo):
        self.shell(["git", "config", "core.autocrlf", "false"], repo)
        self.shell(["git", "add", "-A"], repo)
        self.shell(["git", "-c", "user.email=a@example.invalid", "-c", "user.name=Test", "commit", "-qm", "fixture"], repo)

    def versions(self):
        core = self.shell(["git", "rev-parse", "HEAD"], self.root)
        lines = ["ImmortalWrt v25.12.2 https://github.com/immortalwrt/immortalwrt.git " + core]
        for f in keys.FEEDS:
            lines.append(f"src-git {f} https://example.invalid/{f}.git^" + self.shell(
                ["git", "rev-parse", "HEAD"], self.root / "feeds" / f))
        self.file(".terry-source-versions", "\n".join(lines) + "\n")

    def file(self, rel, data):
        path = self.root / rel
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_bytes(data.encode())

    def feed_source(self, name, path, data):
        self.file("feeds/packages/" + path + "/Makefile", data)
        link = self.root / "package/feeds/packages" / name
        link.parent.mkdir(parents=True, exist_ok=True)
        link.symlink_to(self.root / "feeds/packages" / path, target_is_directory=True)

    def get(self):
        result = keys.fingerprint(self.root)
        self.assertTrue(all(len(v) == 64 for v in result.values()))
        self.receipt = json.loads((self.root / ".terry-package-inputs.json").read_text())
        return result

    def test_assets_host_closure_and_independent_stages(self):
        self.assertEqual(self.receipt["leaves"][self.leaf]["packages"], ["luci-app-demo", "luci-i18n-demo-zh-cn"])
        self.file(self.leaf + "/htdocs/demo.js", "updated\n")
        changed = self.get()
        self.assertEqual([k for k in changed if changed[k] != self.orig[k]], ["packages-key"])
        self.file("feeds/packages/libs/needed/Makefile", "# changed target build\n")
        changed = self.get()
        self.assertNotEqual(changed["partial-key"], self.orig["partial-key"])
        self.assertEqual(changed["rust-key"], self.orig["rust-key"])
        self.file("feeds/packages/libs/hostlib/Makefile", "# changed host dependency\n")
        changed = self.get()
        self.assertNotEqual(changed["llvm-key"], self.orig["llvm-key"])
        self.assertEqual(changed["base-key"], self.orig["base-key"])

    def test_luci_payload_changes_keep_legacy_exact_key_but_rebuild_only_one_leaf(self):
        paths = ["luasrc/controller/demo.lua", "luasrc/view/demo.htm", "ucode/demo.uc",
                 "ucode/demo.ut", "root/usr/share/luci/menu.d/demo.json"]
        for path in paths:
            self.file(self.leaf + "/" + path, "old\n")

        def legacy(root, target, bucket, assets):
            return {p: h for p, h in bucket.items() if p not in assets}, assets, {}

        with patch.object(keys, "luci_inputs", side_effect=legacy):
            prior = self.get()
            old = self.receipt
        current = self.get()
        self.assertEqual(prior["packages-key"], current["packages-key"])
        self.assertEqual(self.receipt["exact_inputs"], {k: old[k] for k in ("leaves", "partial_key")})
        for path in paths:
            with self.subTest(path=path):
                self.file(self.leaf + "/" + path, "updated\n")
                updated = self.get()
                self.assertEqual([k for k in updated if updated[k] != current[k]], ["packages-key"])
                current = updated
        (self.root / self.leaf / paths[0]).chmod(0o755)
        self.assertNotEqual(self.get()["partial-key"], current["partial-key"])
        (self.root / self.leaf / paths[0]).chmod(0o644)
        self.file(self.leaf + "/root/etc/init.d/demo", "updated\n")
        self.assertNotEqual(self.get()["partial-key"], current["partial-key"])

    def test_explicit_luci_version_is_separate_from_dependency_or_recipe_change(self):
        recipe = ("include $(TOPDIR)/rules.mk\nLUCI_TITLE:=Demo\nLUCI_PKGARCH:=all\nLUCI_DEPENDS:=+libc\n"
                  "PKG_NAME:=luci-app-demo\nPKG_VERSION:=7.0\nPKG_RELEASE:=3\ninclude $(TOPDIR)/feeds/luci/luci.mk\n")
        makefile = self.leaf + "/Makefile"
        self.file(makefile, recipe)
        original = self.get()
        self.assertEqual(self.receipt["leaves"][self.leaf]["version"], "7.0-r3")
        newer = recipe.replace("7.0", "7.2.1").replace(":=3", ":=4")
        self.file(makefile, newer)
        changed = self.get()
        self.assertEqual([k for k in changed if changed[k] != original[k]], ["packages-key"])
        self.assertEqual(self.receipt["leaves"][self.leaf]["version"], "7.2.1-r4")
        for updated in [newer.replace("+libc", "+libc +libubox"), newer.replace(":=4", ":=$(AUTORELEASE)"),
                        newer.replace(":=4", ":=4\nPKG_RELEASE:=5"), newer.replace("NAME:=", "NAME:=other\nPKG_NAME:=")]:
            self.file(makefile, updated)
            self.assertNotEqual(self.get()["partial-key"], original["partial-key"])
        self.file(makefile, newer)
        graph = (self.root / "tmp/.packagedeps").read_text()
        self.file("tmp/.packagedeps", graph + "$(curdir)/kernel/linux/compile += $(curdir)/terry/luci-app-demo/compile\n")
        self.assertNotEqual(self.get()["partial-key"], original["partial-key"])
        self.assertNotIn(self.leaf, self.receipt["leaves"])

    def test_only_verified_static_xray_without_consumers_can_change_independently(self):
        from test_core_releases import release, recipe
        core = keys.core_releases
        target = "package/feeds/packages/xray-core"
        directory = "feeds/packages/net/xray-core"
        self.feed_source("xray-core", "net/xray-core", recipe("xray-core"))
        self.file(".config", (self.root / ".config").read_text() + "CONFIG_PACKAGE_xray-core=y\n")
        self.file("tmp/.packageinfo", (self.root / "tmp/.packageinfo").read_text() +
                  f"Source-Makefile: {target}/Makefile\nPackage: xray-core\n")
        graph = (self.root / "tmp/.packagedeps").read_text() + "package-y += feeds/packages/xray-core\n"
        self.file("tmp/.packagedeps", graph)
        self.get()
        self.assertNotIn(target, self.receipt["leaves"])

        def prepare(version, binary):
            info = core.candidate("xray-core", release(tag=version))
            data, expected = core.repackage("xray-core", recipe("xray-core"), version)
            info.update(binary_sha256=core.sha(binary.encode()), version=expected)
            core.write(self.root, {"xray-core": info}, "prepared")
            self.file(directory + "/Makefile", data.replace("@SHA256@", info["binary_sha256"]))
            self.file(directory + "/terry-core.bin", binary)
            return self.get()

        old = prepare("v2.1.1", "static-binary")
        self.assertEqual(self.receipt["leaves"][target]["version"], "2.1.1-r1")
        for version, binary in (("v2.1.1", "reissued"), ("v2.1.2", "new-version")):
            changed = prepare(version, binary)
            self.assertEqual([k for k in old if old[k] != changed[k]], ["packages-key"])
        self.file(directory + "/terry-core.bin", "corrupt")
        self.assertNotEqual(self.get()["partial-key"], old["partial-key"])
        self.assertNotIn(target, self.receipt["leaves"])
        self.file(directory + "/terry-core.bin", "new-version")
        self.file(directory + "/files/example.init", "new service")
        self.assertNotEqual(self.get()["partial-key"], old["partial-key"])
        (self.root / directory / "files/example.init").unlink()
        makefile = directory + "/Makefile"
        self.file(makefile, (self.root / makefile).read_text().replace("+ca-bundle", "+libubox"))
        self.assertNotEqual(self.get()["partial-key"], changed["partial-key"])
        self.file("tmp/.packagedeps", graph + "$(curdir)/kernel/linux/compile += $(curdir)/feeds/packages/xray-core/compile\n")
        self.get()
        self.assertNotIn(target, self.receipt["leaves"])

    def test_cold_leaf_requires_unique_version_and_no_reverse_build_dependency(self):
        self.feed_source("geoview", "net/geoview", "PKG_NAME:=geoview\n")
        target = "package/feeds/packages/geoview"
        self.file(".config", (self.root / ".config").read_text() + "CONFIG_PACKAGE_geoview=y\n")
        meta = (self.root / "tmp/.packageinfo").read_text()
        self.file("tmp/.packageinfo", meta + f"Source-Makefile: {target}/Makefile\n"
                  "Package: geoview\nVersion: 0.2.9-r1\nDepends: +libc\n@@\n")
        graph = (self.root / "tmp/.packagedeps").read_text() + "package-y += feeds/packages/geoview\n"
        self.file("tmp/.packagedeps", graph)
        self.get()
        self.assertEqual(self.receipt["standalone"], {"geoview": "0.2.9-r1"})
        self.file("tmp/.packagedeps", graph + f"$(curdir)/kernel/linux/compile += {target}/compile\n")
        self.get()
        self.assertEqual(self.receipt["standalone"], {})
        self.file("tmp/.packagedeps", graph)
        self.file(target + "/Makefile", "define Build/InstallDev\nendef\n")
        self.get()
        self.assertEqual(self.receipt["standalone"], {})

    def test_compile_path_and_transitive_helpers_only_invalidate_package_stages(self):
        original = self.selection.read_text()
        for edit in ("return preselect(root)", "return official_catalog(root)", "return 1"):
            self.file(self.selection, original.replace(edit, "return 2"))
            self.assertEqual([k for k, value in self.get().items() if self.orig[k] != value],
                             ["packages-key", "partial-key"])
        self.file(self.selection, original.replace("return 3", "return 4"))
        self.assertEqual(self.get(), self.orig)

    def add_luci(self, app):
        target = "package/feeds/luci/" + app
        folder = self.root / "feeds/luci/applications" / app
        self.file(folder / "Makefile", "include $(TOPDIR)/rules.mk\nLUCI_PKGARCH:=all\ninclude ../../luci.mk\n")
        self.file(folder / "htdocs/resource.js", "one\n")
        self.file(folder / "po/zh_Hans/page.po", "first\n")
        (self.root / target).parent.mkdir(parents=True, exist_ok=True)
        (self.root / target).symlink_to(folder, target_is_directory=True)
        names = [app, "luci-i18n-" + app.removeprefix("luci-app-") + "-zh-cn"]
        for path, value in ((".config", "".join(f"CONFIG_PACKAGE_{name}=y\n" for name in names)),
                            ("tmp/.packageinfo", f"Source-Makefile: {target}/Makefile\n" +
                             "".join(f"Package: {name}\n" for name in names)),
                            ("tmp/.packagedeps", f"package-y += feeds/luci/{app}\n")):
            self.file(path, (self.root / path).read_text() + value)
        self.commit(self.root / "feeds/luci")
        self.versions()
        return target, folder, names

    def test_real_luci_commits_track_app_and_translation_revisions_separately(self):
        target, folder, names = self.add_luci("luci-app-page")
        old = self.get()
        for i, path in enumerate(("htdocs/resource.js", "po/zh_Hans/page.po")):
            prior = self.receipt["leaves"][target]["git_versions"]
            self.file(folder / path, "changed\n")
            self.commit(self.root / "feeds/luci")
            self.versions()
            new = self.get()
            self.assertEqual([k for k in new if new[k] != old[k]], ["packages-key"])
            fresh = self.receipt["leaves"][target]["git_versions"]
            self.assertEqual([n for n in names if fresh[n] != prior[n]], [names[i]])
            self.assertTrue(fresh[names[i]].endswith("~" + self.shell(
                ["git", "rev-parse", "--short=7", "HEAD"], folder)))
            old = new
        self.add_luci("luci-base")
        old = self.get()
        self.file(folder / "htdocs/resource.js", "another\n")
        self.commit(self.root / "feeds/luci")
        self.versions()
        self.assertNotEqual(old["partial-key"], self.get()["partial-key"])

    def test_same_luci_head_with_a_different_shallow_boundary_is_not_an_exact_hit(self):
        target, folder, names = self.add_luci("luci-app-page")
        self.file("feeds/luci/README", "unrelated")
        self.commit(self.root / "feeds/luci")
        self.versions()
        initial = self.get()
        revision = self.receipt["leaves"][target]["git_versions"]
        self.file("feeds/luci/.git/shallow", self.shell(["git", "rev-parse", "HEAD"], folder) + "\n")
        changed = self.get()
        self.assertNotEqual(initial["packages-key"], changed["packages-key"])
        self.assertNotEqual(revision, self.receipt["leaves"][target]["git_versions"])

    def test_unrelated_feed_commit_ui_and_delivery(self):
        self.file("feeds/packages/libs/other/Makefile", "# unrelated update\n")
        self.commit(self.root / "feeds/packages")
        self.versions()
        self.file(self.project / "scripts/verify-firmware.sh", "new acceptance report")
        self.file("files/etc/uci-defaults/99-terry-pppoe-local", "fixture only")
        self.assertEqual(self.get(), self.orig)
        self.file(self.project / "scripts/compile-rust-stage.sh", "make host/compile")
        changed = self.get()
        self.assertEqual(changed["llvm-key"], self.orig["llvm-key"])
        self.assertNotEqual(changed["rust-key"], self.orig["rust-key"])

    def test_kernel_override_source_and_unknown_graph(self):
        cfg = (self.root / ".config").read_text()
        self.file(".config", cfg + "CONFIG_PACKAGE_kmod-test=y\n")
        self.assertNotEqual(self.get()["base-key"], self.orig["base-key"])
        self.file(".config", cfg)
        self.file("toolchain/musl/Makefile", "# changed compiler input")
        self.assertNotEqual(self.get()["base-key"], self.orig["base-key"])
        self.file("tmp/.packagedeps", "package-y += missing/target\n")
        self.get()
        self.assertEqual(self.receipt["leaves"], {})

    def test_remaining_stages_reject_unsafe_leaves_and_keep_cross_recipe_includes(self):
        self.file("feeds/packages/libs/other/help.mk", "REV:=1\n")
        self.file("feeds/packages/lang/rust/values.mk", "include ../../libs/other/help.mk\n")
        with_include = self.get()
        self.file("feeds/packages/libs/other/help.mk", "REV:=2\n")
        self.assertNotEqual(self.get()["llvm-key"], with_include["llvm-key"])
        graph = (self.root / "tmp/.packagedeps").read_text()
        self.file("tmp/.packagedeps", graph + "$(curdir)/kernel/linux/compile += $(curdir)/terry/luci-app-demo/compile\n")
        self.get()
        self.assertNotIn(self.leaf, self.receipt["leaves"])


if __name__ == "__main__":
    unittest.main()
