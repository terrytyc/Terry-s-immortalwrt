from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import msd_lite


RECIPE = """include $(TOPDIR)/rules.mk

PKG_NAME:=msd_lite
PKG_RELEASE:=1

PKG_SOURCE_PROTO:=git
PKG_SOURCE_URL:=https://github.com/rozhuk-im/msd_lite.git
PKG_SOURCE_DATE:=2026-07-21
PKG_SOURCE_VERSION:=fa68e131343fb58c67ad77b2d26f2cb7c49a2c95
PKG_MIRROR_HASH:=2bea5dc389328b5f885abc14215134db62f8c26052c859340e1c1f85872af2fb

include $(INCLUDE_DIR)/package.mk
include $(INCLUDE_DIR)/cmake.mk
"""


class MsdLite(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.recipe = self.root / "feeds/packages/net/msd_lite/Makefile"
        self.recipe.parent.mkdir(parents=True)
        self.versions = self.root / ".terry-source-versions"
        self.versions.write_text("ImmortalWrt v25.12.2\n")

    def test_update_only_source_fields_and_recognize_restored_snapshot(self):
        self.recipe.write_text(RECIPE)
        msd_lite.prepare(self.root)
        msd_lite.prepare(self.root)
        expected = (RECIPE.replace("2026-07-21", "2026-11-22")
                    .replace("fa68e131343fb58c67ad77b2d26f2cb7c49a2c95", "4543cb88e138af872b4aa57fcefc218149cde108")
                    .replace("2bea5dc389328b5f885abc14215134db62f8c26052c859340e1c1f85872af2fb",
                             "50ddb492d82158e43573a0baaa9b06c9d5c3303a307aa7648b2ecbe0cb447fe7"))
        self.assertEqual(self.recipe.read_text(), expected)
        self.assertTrue(msd_lite.backported(self.root))
        self.assertEqual(self.versions.read_text(), "ImmortalWrt v25.12.2\n" + msd_lite.RECORD + "\n")
        self.assertEqual(msd_lite.VERSION, "2026.11.22~4543cb88-r1")
        self.assertTrue(msd_lite.SOURCE.endswith("/tree/" + msd_lite.NEW[1]))

    def test_newer_distribution_snapshot_wins(self):
        newer = (RECIPE.replace("2026-07-21", "2026-12-01").replace(msd_lite.OLD[1], "a" * 40)
                 .replace(msd_lite.OLD[2], "b" * 64))
        self.recipe.write_text(newer)
        msd_lite.prepare(self.root)
        self.assertEqual(self.recipe.read_text(), newer)
        self.assertEqual(self.versions.read_text(), "ImmortalWrt v25.12.2\n")
        self.assertFalse(msd_lite.backported(self.root))

    def test_stale_or_conflicting_backport_record_is_rejected(self):
        self.recipe.write_text(RECIPE)
        self.versions.write_text(msd_lite.RECORD + "\n")
        with self.assertRaisesRegex(ValueError, "source record"):
            msd_lite.backported(self.root)
        self.versions.write_text("msd_lite unrelated\n")
        with self.assertRaisesRegex(ValueError, "source record"):
            msd_lite.prepare(self.root)
        self.assertEqual(self.recipe.read_text(), RECIPE)

    def test_missing_ambiguous_or_unreviewed_input_does_not_change_recipe(self):
        for text in ("", RECIPE * 2, RECIPE + "PKG_SOURCE_VERSION=other\n",
                     RECIPE + "PKG_SOURCE_SUBMODULES:=skip\n", RECIPE + "PKG_VERSION:=other\n",
                     RECIPE.replace("rozhuk-im", "other"), RECIPE.replace("PROTO:=git", "PROTO:=svn"),
                     RECIPE.replace("fa68e131", "fa68e132"), RECIPE.replace("2026-07-21", "2026-11-22"),
                     RECIPE.replace(msd_lite.OLD[2], "SKIP"), RECIPE.replace("RELEASE:=1", "RELEASE:=2")):
            with self.subTest(recipe=text):
                self.recipe.write_text(text)
                with self.assertRaises(ValueError):
                    msd_lite.prepare(self.root)
                self.assertEqual(self.recipe.read_text(), text)
                self.assertEqual(self.versions.read_text(), "ImmortalWrt v25.12.2\n")
