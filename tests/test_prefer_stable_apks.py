import importlib.util
from contextlib import chdir
import json
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import unittest
from unittest.mock import patch


SPEC = importlib.util.spec_from_file_location("stable_apks", Path(__file__).parents[1] / "scripts/prefer-stable-apks.py")
stable = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stable)


def pkg(name="xray-core", version="20", arch="x86_64", **extra):
    return {"name": name, "version": version, "arch": arch, "origin": "feeds/packages/net/" + name,
            "depends": ["libc"], **extra}


def payload(*entries):
    return {"paths": [{"name": folder, "files": [{"name": name, "acl": {"mode": mode}}]}
                      for folder, name, mode in entries]}


class Policy(unittest.TestCase):
    def test_oaf_world_tracks_the_selected_release_and_rejects_other_providers(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            world = root / "build_dir/target-x86_64_musl/root-x86/etc/apk/world"
            world.parent.mkdir(parents=True)
            versions = {"appfilter": "7.1.4-r2", "kmod-oaf": "6.12.104-r1",
                        "luci-app-oaf": "7.1-r2", "luci-i18n-oaf-zh-cn": "26.300.25837~f75e9ff"}
            rows = [{"name": name, "version": version, "kind": "source",
                     "source": "https://github.com/destan19/OpenAppFilter/tree/abc"} for name, version in versions.items()]
            rows[2].update(kind="third-party", source="https://github.com/destan19/OpenAppFilter/releases/download/v7.1.4/luci.apk")
            receipt = root / ".terry-apk-origins.json"
            receipt.write_text(json.dumps({"packages": rows}))
            other = "libc=1\nluci-app-adguardhome@terrytyc\nappfilter-extra\n"
            original = other + "appfilter@oaf=7.0.2-r1\nkmod-oaf\nluci-app-oaf\nluci-i18n-oaf-zh-cn\n"
            world.write_text(original)
            stable.pin_oaf(root)
            stable.pin_oaf(root)
            self.assertEqual(world.read_text(), other + "".join(
                name + ("@oaf" if name == "appfilter" else "") + "=" + version + "\n"
                for name, version in versions.items()))
            for change in ({"kind": "official"}, {"version": "2026.04.20~569f93bf-r1"},
                           {"source": "https://github.com/not-the-selected-provider/"}):
                world.write_text(original)
                receipt.write_text(json.dumps({"packages": [dict(rows[0], **change), *rows[1:]]}))
                with self.subTest(change=change), self.assertRaises(ValueError):
                    stable.pin_oaf(root)
                self.assertEqual(world.read_text(), original)

    def test_image_kernel_and_designated_sources(self):
        for name in ("base-files", "kernel", "libc", "kmod-oaf", "kmod-nft-fullcone", "default-settings-chn"):
            self.assertTrue(stable.protected(pkg(name)))
        self.assertFalse(stable.protected(pkg("adguardhome")))
        self.assertIn("luci-app-onliner", stable.THIRD)

    def test_ahead_of_published_command_favors_release_only_with_same_entrypoints_and_abi(self):
        old_files = payload(("usr/bin", "xray", 0o755), ("lib/apk/packages", "xray-core.list", 0o644))
        new_files = payload(("usr/bin", "xray", 0o755), ("etc/config", "xray", 0o644))
        old, official = pkg(version="26.12.2"), pkg(version="26.10.7")
        standalone = bool(stable.command_files(old_files)) and stable.command_files(old_files) == stable.command_files(new_files)
        self.assertTrue(standalone)
        self.assertEqual(stable.compatible(old, official, set(), standalone), "")
        self.assertTrue(stable.compatible(old, official, set()))
        self.assertTrue(stable.compatible(old, dict(official, depends=["libc", "libexample2"]), set(), standalone))
        self.assertFalse(stable.command_files(payload(("usr/bin", "xray", 0o755), ("usr/lib", "plugin.so.1", 0o755))))
        self.assertFalse(stable.command_files(payload(("usr/bin", "xray", 0o755), ("usr/share/xray", "plugin.so", 0o755))))
        self.assertFalse(stable.command_files(payload(("usr/bin", "xray", 0o644))))

    def test_designated_older_ui_and_required_backend(self):
        old = pkg("luci-app-oaf", "7.0-r3", "noarch", depends=["appfilter", "kmod-oaf", "libc"])
        released = dict(old, origin="feeds/base/OpenAppFilter/luci-app-oaf", version="7.0-r2", depends=["appfilter", "libc"])
        self.assertEqual(stable.compatible(old, released, {"kmod-oaf"}), "")
        self.assertTrue(stable.compatible(old, released, set()))
        self.assertTrue(stable.compatible(old, dict(released, arch="aarch64"), {"kmod-oaf"}))
        self.assertTrue(stable.compatible(old, dict(released, origin="feeds/another-app"), {"kmod-oaf"}))
        self.assertTrue(stable.compatible(old, dict(released, provides=["another-api"]), {"kmod-oaf"}))
        self.assertEqual(stable.compatible(old, dict(released, tags=["openwrt:section=luci"]), {"kmod-oaf"}), "")
        self.assertTrue(stable.compatible(old, dict(released, tags=["openwrt:abiversion=2"]), {"kmod-oaf"}))

    def test_failed_candidate_retains_source_and_other_valid_publications(self):
        def plan(items):
            return subprocess.CompletedProcess("", int(items["b"].kind == "official"), stderr="cannot satisfy libc")
        local = {n: stable.Package(pkg(n), Path(n), "source", "", "") for n in "abc"}
        candidates = {n: stable.Package(pkg(n), Path(n), "official", "", "") for n in local}
        self.assertEqual(set(stable.select_solvable(local, candidates, plan)), {"a", "c"})
        self.assertIn("dependencies", local["b"].reason)

    def test_bad_archive_digest_and_ambiguous_signed_checksums(self):
        with tempfile.TemporaryDirectory() as directory:
            path = Path(directory) / "pkg"
            path.write_bytes(b"tampered")
            with patch.object(subprocess, "run"), self.assertRaisesRegex(ValueError, "SHA256"):
                stable.download("https://example.test/pkg", path, "0" * 64)
            path.write_text(("0" * 64 + " *luci/app.apk\n") * 2)
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                stable.checksum_list(path)

    def test_later_dependency_makes_an_earlier_published_ui_installable(self):
        local = {n: stable.Package(pkg(n), Path(n), "source", "", "") for n in ("bad", "pushbot", "ucode", "zz")}
        candidates = {n: stable.Package(pkg(n), Path(n), "official", "", "") for n in local}

        def check(plan):
            published = {n for n, p in plan.items() if p.kind == "official"}
            broken = "bad" in published or ("pushbot" in published and "ucode" not in published)
            return subprocess.CompletedProcess("", int(broken), stderr="unsatisfied dependencies")

        self.assertEqual(set(stable.select_solvable(local, candidates, check)), {"pushbot", "ucode", "zz"})

    def test_upstream_install_abi_suffixes_and_world_pins(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            target = root / "staging_dir/target-test"
            p = target / "pkginfo"
            p.mkdir(parents=True)
            (p / "one.default.install").write_text("libdemo\nlibx2\nkmod-test\nmycmd\n")
            for name in ("libdemo", "libx2", "kmod-test"):
                (p / (name + ".version")).write_text("7")
            for name in ("kernel", "libc", "base-files"):
                (target / (name + ".version")).write_text("82-r1")
            requested, selected = stable.world(root)
            self.assertEqual(set(requested), {"libdemo7", "libx2-7", "kmod-test", "mycmd",
                                             "kernel=82-r1", "libc=82-r1", "base-files=82-r1"})
            self.assertIn("libdemo", selected)


@unittest.skipUnless(os.environ.get("TERRY_TEST_APK") or shutil.which("apk"), "requires apk-tools v3")
class RealApk(unittest.TestCase):
    def test_solve_and_install_population_preserves_release_bytes_and_index_identity(self):
        apk = os.environ.get("TERRY_TEST_APK") or shutil.which("apk")
        with tempfile.TemporaryDirectory() as directory, chdir(directory):
            root = Path(directory).resolve()
            old, new = root / "bin/packages/x86_64/base", root / "published"
            old.mkdir(parents=True)
            new.mkdir()

            def make(meta, where, data):
                path = where / stable.filename(meta)
                files = where / (meta["name"] + "-payload")
                files.mkdir()
                (files / "content").write_bytes(data)
                cmd = [apk, "mkpkg", "--files", files, "--output", path]
                for field, value in meta.items():
                    if value:
                        cmd.extend(["--info", field + ":" + (" ".join(value) if isinstance(value, list) else value)])
                subprocess.run(cmd, check=True)
                return path

            base = pkg("libc", "1", depends=[])
            old_app, released = pkg(version="2"), pkg(version="1")
            original, previous, published = make(base, old, b"base"), make(old_app, old, b"old"), make(released, new, b"published")
            local = {m["name"]: stable.Package(m, p, "source", "recipe", "source")
                     for m, p in ((base, original), (old_app, previous))}
            sha = stable.digest(published)
            work = root / "work"
            work.mkdir()
            candidate = stable.Package(released, published, "official", "https://example.test/xray.apk", "verified", sha)
            stable.apply(root, apk, work, local, {"xray-core": candidate}, ["xray-core", "libc=1"])
            rows = {row["name"]: row for row in json.loads((root / ".terry-apk-origins.json").read_bytes())["packages"]}
            self.assertEqual(rows["xray-core"]["sha256"], sha)
            self.assertEqual(rows["xray-core"]["kind"], "official")
            self.assertEqual(rows["xray-core"]["version"], "1")
            self.assertRegex(rows["xray-core"]["index_hash"], "^[0-9a-f]{64}$")
            self.assertFalse(previous.exists())
            self.assertEqual(stable.digest(root / rows["xray-core"]["path"]), sha)
            self.assertEqual(rows["libc"]["kind"], "source")


if __name__ == "__main__":
    unittest.main()
