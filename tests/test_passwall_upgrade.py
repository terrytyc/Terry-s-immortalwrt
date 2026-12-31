"""Exercise factory source tags with stock apk-tools and offline repositories."""

import hashlib
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest

SOURCE = os.environ.get("TERRY_TEST_APK_SOURCE")
MAIN, ZH = "luci-app-passwall", "luci-i18n-passwall-zh-cn"
OLD, NEW = "26.12.26", "26.12.27"


@unittest.skipUnless(SOURCE and Path(SOURCE).is_dir(), "requires pristine apk-tools 3.0.5 source")
class PassWallUpgrade(unittest.TestCase):
    @classmethod
    def setUpClass(cls):
        tmp = tempfile.TemporaryDirectory()
        cls.addClassCleanup(tmp.cleanup)
        cls.work = Path(tmp.name).resolve()
        tree = shutil.copytree(SOURCE, cls.work / "apk", ignore=shutil.ignore_patterns(".git"))
        cls.repos = cls.work / "repos"
        cls.feed = cls.repos / "passwall_luci/packages.adb"
        build = subprocess.run(["make", "-j4", "LUA=no", "ZSTD=no", "URL_BACKEND=wget", "VERSION=3.0.5", "compile"],
                               cwd=tree, capture_output=True, text=True, timeout=120)
        if build.returncode:
            raise RuntimeError(build.stderr[-3000:])
        cls.binary = tree / "src/apk"
        cls.env = dict(PATH=os.environ["PATH"], LC_ALL="C", LD_LIBRARY_PATH=str(tree / "src"))

    def apk(self, *args):
        # Only unsigned local fixtures, inside a disposable APK root.
        return subprocess.check_output([self.binary, "--root", self.root, "--no-network", "--no-progress",
                                        "--allow-untrusted", *args], cwd=self.work, env=self.env, text=True,
                                       stderr=subprocess.STDOUT, timeout=10)

    def upgrade(self, *targets):
        self.apk("--no-scripts", "upgrade", *targets)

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
        return index

    def setUp(self):
        self.root = Path(tempfile.mkdtemp(dir=self.work))
        feeds = self.root / "etc/apk/repositories.d"
        feeds.mkdir(parents=True)
        # Reproduce package/install with separate indexes in one package directory.
        old = self.index("old", [(MAIN, OLD + "-r1"), (ZH, OLD, MAIN)])
        tagged = old.rename(old.with_name("passwall.adb"))
        ordinary = self.index("old", [("extra", "1")])
        self.apk("add", "--no-cache", "--initdb", "--no-scripts", "--usermode",
                 "--repositories-file", "/dev/null", "--repository", ordinary.as_uri(),
                 "--repository", "@passwall " + tagged.as_uri(), MAIN + "@passwall", ZH + "@passwall", "extra")
        self.state(OLD)

        # Same version as the next upstream main package, but with different content.
        dist = self.index("dist", [(MAIN, NEW + "-r1"), (ZH, "26.349.10384~f3a8385", MAIN), ("extra", "2")])
        (feeds / "dist.list").write_text(f"{dist}\n")
        (feeds / "passwall.list").write_text(f"@passwall {self.feed}\n")
        self.index("passwall_luci", [(MAIN, NEW + "-r1"), (ZH, NEW, MAIN)])

    def state(self, version, extra="old 1", *, zh=None, revision="r1"):
        world = (self.root / "etc/apk/world").read_text().splitlines()
        self.assertCountEqual(world, [f"{MAIN}@passwall", f"{ZH}@passwall", "extra"])
        db = (self.root / "lib/apk/db/installed").read_text().strip().split("\n\n")
        for name in (MAIN, ZH):
            record, = (r.splitlines() for r in db if f"P:{name}" in r.splitlines())
            self.assertIn("s:passwall", record)
        repo = "old" if (version, revision) == (OLD, "r1") else "passwall_luci"
        self.assertEqual((self.root / MAIN).read_text(), f"{repo} {version}-{revision}")
        zh = zh or version
        zh_repo = "old" if zh == OLD else "passwall_luci"
        self.assertEqual((self.root / ZH).read_text(), f"{zh_repo} {zh}")
        self.assertEqual((self.root / "extra").read_text(), extra)

    def test_versions_alone_do_not_select_the_intended_release_pair(self):
        # Both sources have the same main version, but their bytes differ.
        # Isolate fresh installs from the tagged world created in setUp.
        dist = (self.repos / "dist/packages.adb").as_uri()
        for tagged in (False, True):
            self.root = Path(tempfile.mkdtemp(dir=self.work))
            tag = "@passwall" if tagged else ""
            feed = ("@passwall " if tagged else "") + self.feed.as_uri()
            self.apk("add", "--no-cache", "--initdb", "--no-scripts", "--usermode",
                     "--repositories-file", "/dev/null", "--repository", dist, "--repository", feed,
                     MAIN + tag + "=" + NEW + "-r1", ZH + tag + "=" + NEW)
            selected = [(self.root / name).read_text().split()[0] for name in (MAIN, ZH)]
            self.assertEqual(selected, ["passwall_luci" if tagged else "dist", "passwall_luci"])

    def test_install_tags_keep_native_upgrades_from_downgrading_or_taking_calendar_translation(self):
        self.index("passwall_luci", [(MAIN, "26.12.13-r1"), (ZH, "26.12.13", MAIN)])
        plan = self.apk("--simulate", "upgrade", "--no-self-upgrade")
        self.assertNotIn("passwall", plan)
        self.assertIn("Upgrading extra", plan)
        self.upgrade()
        self.state(OLD, "dist 2")

    def test_default_luci_selection_upgrades_both_from_the_tagged_feed(self):
        plan = self.apk("--simulate", "upgrade", "--no-self-upgrade")
        self.assertNotIn("26.349.", plan)
        self.assertIn(f"Upgrading {MAIN}@passwall ({OLD}-r1 -> {NEW}-r1)", plan)
        self.assertIn(f"Upgrading {ZH}@passwall ({OLD} -> {NEW})", plan)
        self.state(OLD)
        self.upgrade(ZH, MAIN)
        self.state(NEW)

    def test_unchecked_translation_stays_installed(self):
        self.upgrade(MAIN)
        self.state(NEW, zh=OLD)
        self.upgrade(ZH)
        self.state(NEW)

    def test_translation_alone_does_not_force_main_upgrade(self):
        self.upgrade(ZH)
        self.state(OLD, zh=NEW)

    def test_unrelated_target_and_global_upgrade(self):
        self.upgrade("extra")
        self.state(OLD, "dist 2")
        self.upgrade()
        self.state(NEW, "dist 2")

    def test_revision_keeps_matching_translation_without_upgrading_extra(self):
        self.index("passwall_luci", [(MAIN, OLD + "-r2"), (ZH, OLD, MAIN)])
        self.upgrade(MAIN)
        self.state(OLD, revision="r2")

    def recovery(self, rows):
        # Sign fixture metadata only. There are no APK archives in the fallback
        # directory and the recovery command must verify the index without
        # --allow-untrusted. All paths, including the APK lock, are in this root.
        source = Path(__file__).resolve().parents[1] / "files/usr/sbin/terry-passwall-feed"
        command = source.read_text()
        self.share = self.root / "usr/share/terry-passwall"
        self.share.mkdir(parents=True)
        self.listing = self.root / "etc/apk/repositories.d/passwall.list"
        (self.share / "online.list").write_bytes(self.listing.read_bytes())
        self.script = ('awk() { "$BUSYBOX" awk "$@"; }\n'
                       'apk() { [ "$1" = --no-network ] || exit 55; "$APK" --root "$ROOT" "$@"; }\n') + command.replace(
            "/usr/share/terry-passwall", str(self.share)).replace(
            "/etc/apk/", str(self.root / "etc/apk") + "/").replace(
            "/lib/apk/", str(self.root / "lib/apk") + "/").replace(
            "/tmp/ipkg.lock", str(self.root / "lock"))
        keys = self.root / "etc/apk/keys"
        keys.mkdir()
        private = self.root / "private.pem"
        subprocess.run(["openssl", "genrsa", "-out", private, "2048"], check=True, capture_output=True)
        subprocess.run(["openssl", "rsa", "-in", private, "-pubout", "-out", keys / "fixture.pem"],
                       check=True, capture_output=True)
        archive_dir = self.index(self.root.name, rows).parent
        self.apk("mkndx", "--sign", private, "--output", self.share / "packages.adb",
                 *archive_dir.glob("*.apk"))
        self.signing_key = private

    def switch(self, action, *, ok=True):
        busybox = os.environ.get("BUSYBOX", "busybox")
        result = subprocess.run([busybox, "ash", "-c", self.script, "feed", action],
                                env=dict(self.env, APK=str(self.binary), ROOT=str(self.root), BUSYBOX=busybox),
                                capture_output=True, text=True, timeout=10)
        self.assertEqual(result.returncode == 0, ok, result.stderr)
        self.assertNotIn(str(self.root), result.stderr)
        self.assertNotIn("example.invalid", result.stderr)
        return result.stdout.strip()

    def test_cold_mirror_outage_then_recovery_and_normal_updates(self):
        self.recovery([(MAIN, "26.12.13-r1"), (ZH, "26.12.13", MAIN)])
        remote = self.listing.read_bytes()
        self.feed.unlink()
        with self.assertRaises(subprocess.CalledProcessError) as failed:
            self.upgrade("extra")
        self.assertIn("missing repository tags", failed.exception.output)
        self.assertEqual(self.switch("status"), "online")
        self.switch("offline")
        self.switch("offline")
        self.assertEqual(self.switch("status"), "offline")
        self.assertEqual(self.listing.read_text(), f"@passwall {(self.share / 'packages.adb').as_uri()}\n")
        self.upgrade()
        self.state(OLD, "dist 2")
        self.switch("online")
        self.assertEqual(self.listing.read_bytes(), remote)
        self.index("passwall_luci", [(MAIN, NEW + "-r1"), (ZH, NEW, MAIN)])
        self.upgrade()
        self.state(NEW, "dist 2")

    def other_feed(self):
        # Install a separate tagged package, then publish its next version.
        repo = self.root.name + "-other"
        path = self.index(repo, [("custom", "1")])
        self.other = self.listing.with_name("other.list")
        self.other.write_text(f"ndx @other {path.as_uri()}\n")
        self.apk("--no-scripts", "add", "custom@other")
        self.assertIn("custom@other", (self.root / "etc/apk/world").read_text().split())
        self.index(repo, [("custom", "2")])
        self.apk("mkndx", "--sign", self.signing_key, "--output", path, path.parent / "custom-2.apk")
        self.feed.unlink()
        return path

    def test_offline_retains_other_tags_and_their_updates(self):
        self.recovery([(MAIN, "26.12.13-r1"), (ZH, "26.12.13", MAIN)])
        index = self.other_feed()
        # A lower priority definition must stay hidden. Exercise APK's own
        # variable expansion across configuration files, not shell evaluation.
        defaults = self.root / "lib/apk/repositories.d"
        defaults.mkdir(parents=True)
        (defaults / self.other.name).write_text("@other file:///missing/packages.adb\n")
        (defaults / "00-vars.list").write_text(f"set extra={index.as_uri()}\n")
        self.other.write_text("ndx @other ${extra}\n")
        world = self.root / "etc/apk/world"
        original = world.read_bytes(), self.other.read_bytes()
        self.switch("offline")
        self.assertEqual((world.read_bytes(), self.other.read_bytes()), original)
        plan = self.apk("--simulate", "upgrade", "--no-self-upgrade")
        self.assertIn("Upgrading custom@other (1 -> 2)", plan)
        self.assertIn("Upgrading extra (1 -> 2)", plan)
        self.assertNotIn("passwall", plan)
        self.switch("online")
        self.assertEqual((world.read_bytes(), self.other.read_bytes()), original)

    def test_remote_other_tag_uses_cached_signature_only(self):
        self.recovery([(MAIN, "26.12.13-r1"), (ZH, "26.12.13", MAIN)])
        index = self.other_feed()
        # The test apk-tools uses wget. Never let that backend reach a network.
        wget = self.root / "wget"
        wget.write_text('#!/bin/sh\ntouch "$ROOT/attempted-fetch"\nexit 1\n')
        wget.chmod(0o755)
        self.env = dict(self.env, PATH=f"{self.root}:{self.env['PATH']}")
        url = "https://example.invalid/custom/packages.adb"
        other = f"@other {url}\n"
        self.other.write_text(other)
        self.switch("offline", ok=False)
        self.assertEqual(self.switch("status"), "online")
        cache = self.root / "etc/apk/cache"
        cache.mkdir(exist_ok=True)
        digest = hashlib.sha256(url.encode()).hexdigest()[:8]
        entry = cache / f"APKINDEX.{digest}.tar.gz"
        entry.write_bytes(b"broken")
        self.switch("offline", ok=False)
        shutil.copyfile(index, entry)
        self.switch("offline")
        self.assertEqual(self.switch("status"), "offline")
        self.assertEqual(self.other.read_text(), other)
        self.assertFalse((self.root / "attempted-fetch").exists())

    def test_offline_refuses_unavailable_other_tag(self):
        self.recovery([(MAIN, OLD + "-r1"), (ZH, OLD, MAIN)])
        index = self.other_feed()
        index.unlink()
        world = self.root / "etc/apk/world"
        original = world.read_bytes(), self.other.read_bytes(), self.listing.read_bytes()
        self.switch("offline", ok=False)
        self.assertEqual((world.read_bytes(), self.other.read_bytes(), self.listing.read_bytes()), original)
        self.other.unlink()
        self.switch("offline", ok=False)
        self.assertEqual((world.read_bytes(), self.listing.read_bytes()), (original[0], original[2]))

    def test_offline_still_rejects_main_upgrade_with_other_tag(self):
        self.recovery([(MAIN, NEW + "-r1"), (ZH, OLD, MAIN)])
        self.other_feed()
        remote = self.listing.read_bytes()
        self.switch("offline", ok=False)
        self.assertEqual(self.listing.read_bytes(), remote)

    def test_offline_still_rejects_translation_upgrade_with_other_tag(self):
        self.recovery([(MAIN, OLD + "-r1"), (ZH, NEW, MAIN)])
        self.other_feed()
        remote = self.listing.read_bytes()
        self.switch("offline", ok=False)
        self.assertEqual(self.listing.read_bytes(), remote)

    def test_recovery_does_not_offer_an_unrelated_or_incomplete_index(self):
        self.recovery([(MAIN, OLD + "-r1"), (ZH, OLD, MAIN), ("unrelated", "1")])
        remote = self.listing.read_bytes()
        self.switch("offline", ok=False)
        self.assertEqual(self.listing.read_bytes(), remote)
        only_main = self.repos / self.root.name / f"{MAIN}-{OLD}-r1.apk"
        self.apk("mkndx", "--sign", self.signing_key, "--output", self.share / "packages.adb", only_main)
        self.switch("offline", ok=False)
        self.assertEqual(self.listing.read_bytes(), remote)

    def test_refuse_corrupt_or_upgrade_offering_recovery_and_custom_sources(self):
        self.recovery([(MAIN, OLD + "-r1"), (ZH, NEW, MAIN)])
        remote = self.listing.read_bytes()
        self.switch("offline", ok=False)
        self.assertEqual(self.listing.read_bytes(), remote)
        (self.share / "packages.adb").write_bytes(b"corrupt")
        self.switch("offline", ok=False)
        self.assertEqual(self.listing.read_bytes(), remote)
        custom = remote + b"# user change\n"
        self.listing.write_bytes(custom)
        self.switch("online", ok=False)
        self.assertEqual(self.listing.read_bytes(), custom)
        self.listing.unlink()
        self.listing.symlink_to(self.share / "online.list")
        self.switch("offline", ok=False)
        self.assertTrue(self.listing.is_symlink())
        self.state(OLD)
