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
