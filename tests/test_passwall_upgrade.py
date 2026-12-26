"""Run the target solver offline against synthetic APK repositories."""

from functools import partial
from http.server import HTTPServer, SimpleHTTPRequestHandler
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import threading
import unittest

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
SOURCE = os.environ.get("TERRY_TEST_APK_SOURCE")
MAIN, ZH = "luci-app-passwall", "luci-i18n-passwall-zh-cn"
OLD, NEW = "26.12.26", "26.12.27"


class Feed(SimpleHTTPRequestHandler):
    def log_message(self, *args):
        pass


@unittest.skipUnless(SOURCE and Path(SOURCE).is_dir(), "requires pristine apk-tools 3.0.5 source")
class PassWallUpgrade(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name).resolve()
        tree = shutil.copytree(SOURCE, cls.work / "apk", ignore=shutil.ignore_patterns(".git"))
        hook = cls.work / "passwall_pair.py"
        shutil.copyfile(SCRIPTS / hook.name, hook)
        header = cls.work / "passwall-pair.h"
        # APK skips downloads for filesystem repositories. Use loopback to
        # exercise the normal package cache and missing-archive behavior.
        cls.repos = cls.work / "repos"
        server = HTTPServer(("127.0.0.1", 0), partial(Feed, directory=cls.repos))
        cls.addClassCleanup(server.server_close)
        threading.Thread(target=server.serve_forever, args=(0.05,), daemon=True).start()
        cls.addClassCleanup(server.shutdown)
        cls.feed = f"http://127.0.0.1:{server.server_port}/passwall_luci/packages.adb"
        header.write_text((SCRIPTS / header.name).read_text().replace("@PASSWALL_INDEX@", cls.feed))
        subprocess.run([sys.executable, hook, tree / "src/commit.c"], cwd=tree, check=True)
        build = subprocess.run(["make", "-j4", "LUA=no", "ZSTD=no", "URL_BACKEND=wget", "VERSION=3.0.5", "compile"],
                               cwd=tree, capture_output=True, text=True, timeout=120)
        if build.returncode:
            raise RuntimeError(build.stderr[-3000:])
        cls.binary = tree / "src/apk"
        cls.env = dict(PATH=os.environ["PATH"], LC_ALL="C", LD_LIBRARY_PATH=str(tree / "src"), no_proxy="127.0.0.1")

    def apk(self, *args):
        return subprocess.check_output([self.binary, "--root", self.root, "--no-progress",
                                        "--allow-untrusted", *args], cwd=self.work, env=self.env, text=True,
                                       stderr=subprocess.STDOUT, timeout=10)

    def index(self, repo, packages):
        path = self.repos / repo
        payload = path / "files"
        payload.mkdir(parents=True, exist_ok=True)
        files = []
        for name, version, *deps in packages:
            item = payload / name
            item.write_text(f"{repo} {version}")
            files.append(path / f"{name}-{version}.apk")
            self.apk("mkpkg", "--files", payload, "--output", files[-1], "--info", "name:" + name,
                     "--info", "version:" + version, "--info", "arch:noarch", "--info", "origin:" + repo,
                     *(["--info", "depends:" + " ".join(deps)] if deps else []))
            item.unlink()
        index = path / "packages.adb"
        self.apk("mkndx", "--output", index, *files)
        if repo == "passwall_luci":
            self.apk("-X", self.feed, "update", "--cache-max-age", "0")
        return index

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=self.work))
        old = self.index("old", [(MAIN, OLD + "-r1"), (ZH, OLD, MAIN), ("extra", "1")])
        self.apk("--no-scripts", "-X", old, "add", "--initdb", "--usermode",
                 MAIN + "=" + OLD + "-r1", ZH + "=" + OLD, "extra")
        # Same name/version as the next upstream main package but different content.
        self.dist = self.index("dist", [(MAIN, NEW + "-r1"), (ZH, "26.349.10384~f3a8385", MAIN), ("extra", "2")])
        self.pair = [(MAIN, NEW + "-r1"), (ZH, NEW, MAIN)]
        self.index("passwall_luci", self.pair)

    def update(self, *args):
        return self.apk("--no-scripts", "-X", self.dist, "-X", self.feed, *args)

    def state(self, version, extra, revision="r1"):
        world = (self.root / "etc/apk/world").read_text().splitlines()
        self.assertCountEqual(world, [f"{MAIN}={version}-{revision}", f"{ZH}={version}", "extra"])
        repo = "old" if (version, revision) == (OLD, "r1") else "passwall_luci"
        self.assertEqual((self.root / MAIN).read_text(), f"{repo} {version}-{revision}")
        self.assertEqual((self.root / ZH).read_text(), f"{repo} {version}")
        self.assertEqual((self.root / "extra").read_text(), extra)

    def test_plan_and_transaction_use_only_the_pair_from_passwall(self):
        plan = self.update("--simulate", "upgrade")
        self.assertNotIn("26.349.", plan)
        self.assertIn(f"Upgrading {MAIN} ({OLD}-r1 -> {NEW}-r1)", plan)
        self.assertIn(f"Upgrading {ZH} ({OLD} -> {NEW})", plan)
        self.state(OLD, "old 1")
        self.update("upgrade")
        self.state(NEW, "dist 2")
        self.assertNotIn("Upgrading", self.update("--simulate", "upgrade"))
        self.update("upgrade")
        self.state(NEW, "dist 2")
        later = "27.1.1"
        self.index("passwall_luci", [(MAIN, later + "-r1"), (ZH, later, MAIN)])
        self.update("upgrade", MAIN)
        self.state(later, "dist 2")

    def test_targeting_either_member_selects_both(self):
        for name in (MAIN, ZH):
            with self.subTest(name=name):
                plan = self.update("--simulate", "upgrade", name)
                self.assertIn("Upgrading " + MAIN, plan)
                self.assertIn("Upgrading " + ZH, plan)
                self.assertNotIn("Upgrading extra", plan)
        self.update("upgrade", ZH)
        self.state(NEW, "old 1")

    def test_revision_refreshes_translation_even_with_unchanged_version(self):
        self.index("passwall_luci", [(MAIN, OLD + "-r2"), (ZH, OLD, MAIN)])
        self.update("upgrade", MAIN)
        self.state(OLD, "old 1", "r2")

    def test_explicit_version_takes_precedence_over_upgrade(self):
        for spec in (MAIN + "=" + OLD + "-r1", ZH + "=" + OLD):
            with self.subTest(spec=spec):
                self.assertNotIn("Upgrading", self.update("--simulate", "add", "-u", spec))
                self.update("add", "-u", spec)
                self.state(OLD, "old 1")

    def test_missing_translation_archive_does_not_install_main(self):
        (self.repos / "passwall_luci" / f"{ZH}-{NEW}.apk").unlink()
        self.assertIn("Upgrading " + MAIN, self.update("--simulate", "upgrade", MAIN))
        with self.assertRaises(subprocess.CalledProcessError):
            self.update("upgrade", MAIN)
        self.state(OLD, "old 1")

    def test_ignore_and_ordinary_selection(self):
        for args in (("extra",), ("--ignore", MAIN), ("--ignore", ZH)):
            with self.subTest(args=args):
                plan = self.update("--simulate", "upgrade", *args)
                self.assertNotIn("passwall", plan)
                self.assertIn("Upgrading extra", plan)
        self.update("upgrade", "--ignore", "extra")
        self.state(NEW, "old 1")

    def test_date_translation_without_upstream_and_bare_add_cannot_unpin(self):
        self.apk("--no-scripts", "-X", self.dist, "upgrade")
        self.state(OLD, "dist 2")
        self.update("add", ZH)
        self.state(OLD, "dist 2")
        self.update("add", "--upgrade", MAIN)
        self.state(NEW, "dist 2")

    def test_incomplete_stale_and_unsatisfiable_pairs_leave_other_upgrades_available(self):
        for rows in (self.pair[:1], self.pair[1:], [(MAIN, NEW + "-r1"), (ZH, OLD, MAIN)],
                     [(MAIN, "26.12.25-r1"), (ZH, "26.12.25", MAIN)],
                     [(MAIN, NEW + "-r1", "missing-dependency"), self.pair[1]]):
            with self.subTest(rows=rows):
                self.index("passwall_luci", rows)
                plan = self.update("--simulate", "upgrade")
                self.assertNotIn("passwall", plan)
                self.assertIn("Upgrading extra", plan)
        # The failed solver trial must also restore the caller's --ignore flags.
        self.assertNotIn("Upgrading", self.update("--simulate", "upgrade", "--ignore", "extra"))
        self.update("upgrade")
        self.state(OLD, "dist 2")
