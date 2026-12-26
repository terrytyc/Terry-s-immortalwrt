"""Image integration checks that don't require the apk-tools source tree."""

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


class PassWallPair(unittest.TestCase):
    def setUp(self):
        work = tempfile.TemporaryDirectory()
        self.addCleanup(work.cleanup)
        self.root = Path(work.name)

    def test_world_only_pins_the_validated_pair(self):
        other = "luci-app-passwall2\nextra@updates\n"
        world = other + MAIN + "\n" + ZH + "\n"
        pinned = pair.pin_world(world, ROWS)
        self.assertEqual(pinned, other + MAIN + "=26.12.26-r1\n" + ZH + "=26.12.26\n")
        self.assertEqual(pair.pin_world(pinned, ROWS), pinned)
        for rows in ([], ROWS[:1], ROWS + ROWS[:1], [ROWS[0], dict(ROWS[1], version="26.349.10384~f3a8385")]):
            with self.assertRaisesRegex(ValueError, "PassWall"):
                pair.pin_world(world, rows)
        for bad in (world + MAIN + "\n", world.replace(ZH, ""), world.replace(MAIN + "\n", MAIN + "@other\n"),
                    world.replace(ZH, ZH + "=26.12.13")):
            with self.assertRaisesRegex(ValueError, "world"):
                pair.pin_world(bad, ROWS)

    def test_prepare_hook_tracks_the_rendered_feed_and_applies_once(self):
        recipe = self.root / "Makefile"
        recipe.write_text(pair.ANCHOR + "\n")
        feed = self.root / "passwall.list"
        template = (ROOT / "files/etc/apk/repositories.d/passwall.list").read_text()
        feed.write_text(template.replace("@SERIES@", "25.12").replace("@ARCH@", "x86_64"))
        source = self.root / "src/commit.c"
        source.parent.mkdir()
        source.write_text("/* prefix */\nint apk_solver_commit_changeset(struct apk_database *db,\n"
                          "\tif (run_commit_hooks(db, PRE_COMMIT_HOOK) == -2)\n" + pair.SOLVE + "\n")
        for _ in range(2):
            pair.install(self.root, feed)
            subprocess.run([sys.executable, self.root / "passwall_pair.py", source], check=True)
        self.assertEqual(recipe.read_text().count("Hooks/Prepare/Post +="), 1)
        self.assertNotIn("HostPrepare", recipe.read_text())
        self.assertEqual(source.read_text().count("pw_solve_pair("), 1)
        self.assertEqual(source.read_text().count("pw_precache("), 1)
        header = source.with_name(pair.HEADER).read_text()
        self.assertIn(feed.read_text().splitlines()[0], header)
        self.assertNotIn("@PASSWALL_INDEX@", header)
        self.assertNotIn("passwall2/", header)
        feed.write_text(feed.read_text().replace("master.dl.sourceforge.net", "example.org"))
        with self.assertRaisesRegex(ValueError, "signed"):
            pair.install(self.root, feed)
        source.write_text(source.read_text().replace(pair.SOLVE, ""))
        with self.assertRaisesRegex(ValueError, "commit"):
            pair.patch(source)

    def test_guest_checks_installed_versions_and_constraints(self):
        guest = (ROOT / "scripts/check-guest-defaults.sh").read_text()
        check = guest[guest.index("project_pins() {"):guest.index("nlbwmon_ready() {")]
        check = check.replace("/lib/apk/db/installed /etc/apk/world", "installed world") + "\nproject_pins"
        pkgs = {name: "7.1-r1" for name in ("appfilter", "kmod-oaf", "luci-app-oaf", "luci-i18n-oaf-zh-cn")}
        pkgs.update({r["name"]: r["version"] for r in ROWS})

        def accepted(change=lambda s: s):
            (self.root / "installed").write_text("".join(f"P:{n}\nV:{v}\n\n" for n, v in pkgs.items()))
            (self.root / "world").write_text(change("".join(f"{n}={v}\n" for n, v in pkgs.items())))
            return subprocess.run([os.environ.get("BUSYBOX", "busybox"), "ash", "-c", check],
                                  cwd=self.root).returncode == 0

        self.assertTrue(accepted())
        self.assertFalse(accepted(lambda s: s.replace(MAIN + "=", MAIN + "@other=")))
        self.assertFalse(accepted(lambda s: s.replace(ZH + "=26.12.26", ZH)))
        self.assertFalse(accepted(lambda s: s.replace("appfilter=7.1-r1", "appfilter")))
        pkgs[ZH] = "26.12.13"
        self.assertFalse(accepted())
