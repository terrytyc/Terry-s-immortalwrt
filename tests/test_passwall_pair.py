"""Exercise the image installer independently of a firmware build or a live feed."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import passwall_pair as pair

MAIN, ZH = "luci-app-passwall", "luci-i18n-passwall-zh-cn"
ROWS = [dict(name=name, version=version, arch="noarch", kind="third-party",
             source="https://example.org/luci/" + name + ".apk")
        for name, version in ((MAIN, "26.12.26-r1"), (ZH, "26.12.26"))]
WORLD = f"extra@other\n{MAIN}@passwall\n{ZH}@passwall\nluci-app-passwall2\n"
DB = "P:extra\nV:1\ns:other\n\n" + "".join(
    f"P:{row['name']}\nV:{row['version']}\ns:passwall\n\n" for row in ROWS)


class PassWallPair(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)
        (self.root / ".terry-apk-origins.json").write_text(json.dumps({"packages": ROWS}))
        self.recipe = self.root / "package/Makefile"
        self.recipe.parent.mkdir()
        self.recipe.write_text("""TOPDIR := $(CURDIR)
STAGING_DIR_HOST := $(TOPDIR)
PACKAGE_DIR_ALL := $(TOPDIR)/all
PACKAGE_INSTALL_FILES := $(TOPDIR)/selected
TMP_DIR := $(TOPDIR)
ARCH_PACKAGES := x86_64
BUILD_KEY_APK_SEC := test-key
GetABISuffix = $(if $(filter extra,$(1)),42)
apk = $(TOPDIR)/bin/apk
merge-index:
""" + pair.INDEX + "install: merge-index\n" + pair.INSTALL + '\t\t\t"kernel=6.12.1"\n')

    def test_native_install_splits_indexes_and_preserves_signing_and_other_selectors(self):
        # Capture the arguments after GNU make and shell expansion, including the quoted tag.
        fake = self.root / "bin/apk"
        fake.parent.mkdir()
        fake.write_text("""#!/usr/bin/env python3
import json, sys
from pathlib import Path
with (Path(__file__).resolve().parents[1] / "calls").open("a") as out:
    print(json.dumps(sys.argv[1:]), file=out)
""")
        fake.chmod(0o755)
        directory = self.root / "all"
        directory.mkdir()
        ui = [f"{row['name']}-{row['version']}.apk" for row in ROWS]
        other = ["extra42-1.apk", "luci-app-passwall2-1.apk", "luci-app-passwall-helper-1.apk"]
        for name in ui + other:
            (directory / name).touch()
        (self.root / "selected").write_text(f"extra {MAIN} {ZH} luci-app-passwall2 luci-app-passwall-helper\n")
        pair.install(self.root)
        with patch.object(Path, "write_bytes", side_effect=AssertionError("unexpected recipe rewrite")):
            pair.install(self.root)
        for signed in ("y", ""):
            with self.subTest(signed=signed):
                calls = self.root / "calls"
                calls.write_text("")
                subprocess.run(["make", "-s", "-f", self.recipe, "install", "CONFIG_SIGNED_PACKAGES=" + signed],
                               cwd=self.root, check=True)
                normal, tagged, add = map(json.loads, calls.read_text().splitlines())
                for command, index, files in ((normal, "packages.adb", other), (tagged, "passwall.adb", ui)):
                    self.assertEqual(command[0], "mkndx")
                    self.assertEqual(command[command.index("--output") + 1], index)
                    self.assertCountEqual([a for a in command if a.endswith(".apk")], files)
                    self.assertEqual("--sign" in command, bool(signed))
                self.assertEqual(add[0], "add")
                self.assertIn("@passwall " + (directory / "passwall.adb").as_uri(), add)
                self.assertIn((directory / "packages.adb").as_uri(), add)
                self.assertEqual("--allow-untrusted" in add, not signed)
                self.assertEqual(add[-6:], ["extra42", MAIN + "@passwall", ZH + "@passwall", "luci-app-passwall2",
                                           "luci-app-passwall-helper", "kernel=6.12.1"])

    def test_unknown_or_partial_recipe_fails_without_rewrite(self):
        original = self.recipe.read_text()
        for bad in (original.replace("--no-scripts", ""), original + pair.INDEX, original + "# @passwall\n"):
            self.recipe.write_text(bad)
            with self.assertRaisesRegex(ValueError, "recipe"):
                pair.install(self.root)
            self.assertEqual(self.recipe.read_text(), bad)

    def test_image_verification_is_read_only(self):
        self.recipe.unlink()
        world, installed = self.root / "world", self.root / "installed"
        world.write_text(WORLD)
        installed.write_text(DB)
        command = [sys.executable, "-B", pair.__file__, self.root, "--verify", world, installed]
        subprocess.run(command, check=True)
        installed.write_text(DB.replace("s:passwall\n", ""))
        rejected = subprocess.run(command, capture_output=True, text=True)
        self.assertNotEqual(rejected.returncode, 0)
        self.assertIn("installed version or provider", rejected.stderr)
        self.assertEqual(world.read_text(), WORLD)
        self.assertNotIn("s:passwall", installed.read_text())

    def test_requires_verified_pair_and_both_native_tags(self):
        pair.check_installed(WORLD, ROWS, DB)
        for rows in ([], ROWS[:1], ROWS + ROWS[:1], [ROWS[0], dict(ROWS[1], version="26.349.10384~f3a8385")]):
            with self.assertRaisesRegex(ValueError, "PassWall"):
                pair.check_installed(WORLD, rows, DB)
        for bad in (WORLD + MAIN + "\n", WORLD.replace(ZH + "@passwall", ""), WORLD.replace("@passwall", "@other"),
                    WORLD.replace("@passwall", "=26.12.26"), WORLD + "extra@passwall\n"):
            with self.assertRaisesRegex(ValueError, "world"):
                pair.check_installed(bad, ROWS, DB)
        for bad in (DB.split("P:" + ZH)[0], DB + DB, DB.replace("s:passwall\n", "", 1),
                    DB.replace("s:passwall", "s:other"), DB.replace("s:other", "s:passwall"),
                    DB.replace("26.12.26-r1", "26.12.26-r2")):
            with self.assertRaisesRegex(ValueError, "installed"):
                pair.check_installed(WORLD, ROWS, bad)

    def test_guest_verifies_tags_alongside_unmodified_oaf_locks(self):
        guest = (ROOT / "scripts/check-guest-defaults.sh").read_text()
        check = guest[guest.index("project_pins() {"):guest.index("nlbwmon_ready() {")]
        check = check.replace("/lib/apk/db/installed /etc/apk/world", "installed world") + "\nproject_pins"
        oaf = ("appfilter", "kmod-oaf", "luci-app-oaf", "luci-i18n-oaf-zh-cn")
        database = DB + "".join(f"P:{name}\nV:1-r1\n\n" for name in oaf)
        world = WORLD + "".join(f"{name}=1-r1\n" for name in oaf)

        def accepted(versions=database, requests=world):
            (self.root / "installed").write_text(versions)
            (self.root / "world").write_text(requests)
            return subprocess.run([os.environ.get("BUSYBOX", "busybox"), "ash", "-c", check],
                                  cwd=self.root).returncode == 0

        self.assertTrue(accepted())
        self.assertFalse(accepted(database.replace("s:passwall", "s:other")))
        self.assertFalse(accepted(database.replace("V:26.12.26\n", "V:26.12.13\n")))
        self.assertFalse(accepted(requests=world.replace(ZH + "@passwall", ZH)))
        self.assertFalse(accepted(requests=world.replace("appfilter=1-r1", "appfilter")))

    def test_recovery_material_is_inactive_and_read_only(self):
        backup = self.root / ".terry-passwall-luci.adb"
        backup.write_bytes(b"original signed metadata")
        source = self.root / "files/etc/apk/repositories.d/passwall.list"
        source.parent.mkdir(parents=True)
        source.write_bytes(b"@passwall https://example.invalid/passwall/packages.adb\n")
        target = self.root / "image"
        target.mkdir()
        assembly = (ROOT / ".github/actions/assemble-firmware/action.yml").read_text()
        install = 'python3 scripts/passwall_pair.py "$SOURCE_DIR" --recovery "${roots[0]}"'
        self.assertLess(assembly.index(" package/install "), assembly.index(install))
        self.assertLess(assembly.index(install), assembly.index(" target/install "))
        subprocess.run([sys.executable, "-B", ROOT / "scripts/passwall_pair.py", self.root, "--recovery", target],
                       check=True)
        verify = (ROOT / "scripts/verify-firmware.sh").read_text()
        for path in ("usr/share/terry-passwall/packages.adb", "usr/share/terry-passwall/online.list",
                     "usr/sbin/terry-passwall-feed"):
            self.assertIn(path, verify)
        share = target / "usr/share/terry-passwall"
        for file, original in ((share / "packages.adb", backup), (share / "online.list", source)):
            self.assertEqual(file.read_bytes(), original.read_bytes())
            self.assertEqual(file.stat().st_mode & 0o777, 0o444)
        helper = target / "usr/sbin/terry-passwall-feed"
        self.assertEqual(helper.stat().st_mode & 0o777, 0o755)
        subprocess.run([os.environ.get("BUSYBOX", "busybox"), "ash", "-n", helper], check=True)
        self.assertFalse((target / "etc").exists())
