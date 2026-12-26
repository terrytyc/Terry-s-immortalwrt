from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import argon_theme as argon


class ArgonTheme(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.feed = self.root / "feeds/luci"
        self.theme = self.feed / argon.THEME
        self.po = self.theme / "po/zh_Hans/argon-config.po"
        self.po.parent.mkdir(parents=True)
        self.versions = self.root / ".terry-source-versions"
        self.versions.write_text("stable\n")
        self.git("init", "-q")
        self.stable = self.commit("3.1.4")

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.feed, text=True).strip()

    def commit(self, version):
        (self.theme / "Makefile").write_text(f"PKG_VERSION:={version}\n")
        self.po.write_text(version)
        (self.feed / "luci.mk").write_text(version)
        self.git("add", "-A")
        self.git("-c", "user.email=a@example.invalid", "-c", "user.name=Test", "commit", "-qm", version)
        return self.git("rev-parse", "HEAD")

    def test_only_replace_integrated_theme_and_translation(self):
        target = self.commit("3.2.3")
        self.git("checkout", "-q", "--detach", self.stable)
        old = self.git("rev-parse", "HEAD:" + argon.THEME)
        new = self.git("rev-parse", target + ":" + argon.THEME)
        with patch.multiple(argon, COMMIT=target, REPO=str(self.feed) + "/",
                            OLD_TREE=old, NEW_TREE=new):
            # Fetch from this fixture's .git directory, without a network dependency.
            with patch.object(argon, "NEW_TREE", old), self.assertRaisesRegex(ValueError, "upstream Argon tree"):
                argon.prepare(self.root)
            self.assertEqual(self.po.read_text(), "3.1.4")
            self.assertFalse(argon.backported(self.root))
            argon.prepare(self.root)
            argon.prepare(self.root)
        self.assertEqual(self.git("rev-parse", "HEAD"), self.stable)
        self.assertEqual((self.feed / "luci.mk").read_text(), "3.1.4")
        self.assertEqual(self.git("write-tree", "--prefix=" + argon.THEME + "/"), new)
        self.assertEqual(self.po.read_text(), "3.2.3")
        self.assertEqual(self.versions.read_text(), "stable\n" + argon.RECORD + "\n")
        self.assertTrue(argon.backported(self.root))
        self.assertEqual(argon.PACKAGES, {"luci-theme-argon", "luci-i18n-argon-config-zh-cn"})

    def test_equal_or_newer_stable_theme_wins(self):
        for version in ("3.2.3", "3.10.0"):
            self.commit(version)
            argon.prepare(self.root)
            self.assertEqual(self.po.read_text(), version)
            self.assertFalse(argon.backported(self.root))

    def test_preserve_unknown_tree_or_local_changes(self):
        with self.assertRaisesRegex(ValueError, "Unknown older"):
            argon.prepare(self.root)
        self.po.write_text("custom")
        with self.assertRaisesRegex(ValueError, "local Argon changes"):
            argon.prepare(self.root)
        self.assertEqual(self.po.read_text(), "custom")
        self.versions.write_text("luci-theme-argon unknown\n")
        with self.assertRaisesRegex(ValueError, "source record"):
            argon.backported(self.root)
