import importlib.util
from contextlib import chdir, redirect_stderr
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
from urllib.error import HTTPError

from test_third_party_releases import manager_recipe, receipt as release_lock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import apk_catalog
import compile_packages as compiler

SPEC = importlib.util.spec_from_file_location("stable_apks", SCRIPTS / "prefer-stable-apks.py")
stable = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(stable)


def pkg(name="xray-core", version="20", arch="x86_64", **extra):
    return {"name": name, "version": version, "arch": arch, "origin": "feeds/packages/net/" + name,
            "depends": ["libc"], **extra}


def payload(*entries):
    return {"paths": [{"name": folder, "files": [{"name": name, "acl": {"mode": mode}}]}
                      for folder, name, mode in entries]}


def curl_fixture(args, **kwargs):
    assert args[0] == "curl"
    Path(args[args.index("-o") + 1]).write_bytes(b"apk")


class Transfers(unittest.TestCase):
    def test_manager_rejects_unexpected_key_before_download(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(stable, "download") as download:
            root = Path(directory)
            key = root / "files/etc/apk/keys/terrytyc-adguardhome.pem"
            key.parent.mkdir(parents=True)
            key.write_bytes(b"unexpected key")
            with self.assertRaisesRegex(ValueError, "signing key"):
                stable.manager_index(root, "apk", root, {})
            download.assert_not_called()

    def test_manager_release_must_match_both_entries_in_the_signed_feed(self):
        gh = stable.core_releases.github
        assets = {name: {"name": gh.manager_asset(name, "4.0.2"), "size": 123}
                  for name in gh.packages("adguardhome")}
        key_digest = "c9ce1f37a110ad98e2e6f67a4a4a4c6473919286cddb0790d0c8692d2f43a525"
        release = {"tag": "v4.0.2", "assets": assets, "index_sha256": hashlib.sha256(b"snapshot").hexdigest()}
        rows = [{"name": name, "version": "4.0.2-r1" if name == gh.MANAGER_MAIN else "4.0.2",
                 "arch": "x86_64" if name == gh.MANAGER_MAIN else "noarch",
                 "file-size": 123, "hashes": "a" * 64} for name in assets]
        for change in (None, {"version": "4.0.2"}, {"file-size": 122}, {"arch": "noarch"}, {"hashes": "invalid"}):
            with self.subTest(change=change), tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                key = root / "files/etc/apk/keys/terrytyc-adguardhome.pem"
                key.parent.mkdir(parents=True)
                key.write_bytes(b"fixture")
                data = json.dumps({"packages": [dict(rows[0], **(change or {})), rows[1]]})
                index = root / gh.MANAGER_INDEX
                index.write_bytes(b"snapshot")
                digest = stable.digest
                with (patch.object(stable, "digest", side_effect=lambda p: key_digest if p == key else digest(p)),
                      patch.object(stable, "download", side_effect=AssertionError("mutable feed read")),
                      patch.object(stable, "run", return_value=data), patch.object(subprocess, "run") as verify):
                    if change:
                        with self.assertRaisesRegex(ValueError, "feed differs"):
                            stable.manager_index(root, "apk", root, release)
                    else:
                        result = stable.manager_index(root, "apk", root, release)
                        self.assertEqual(result, dict.fromkeys(assets, "a" * 64))
                        verify.assert_called_once_with(["apk", "--keys-dir", root / "manager-keys", "verify", index],
                                                       check=True)
                        def check_again():
                            shutil.rmtree(root / "manager-keys")
                            return stable.manager_index(root, "apk", root, release)
                        verify.side_effect = subprocess.CalledProcessError(1, "apk verify")
                        with self.assertRaises(subprocess.CalledProcessError):
                            check_again()
                        index.write_bytes(b"other")
                        with self.assertRaisesRegex(ValueError, "index snapshot"):
                            check_again()
                        index.unlink()
                        with self.assertRaisesRegex(ValueError, "index snapshot"):
                            check_again()

    def test_stages_bounded_download_and_verifies_before_publishing(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "release.apk"
            dest.write_bytes(b"old")

            def execute(args, **kwargs):
                self.assertTrue(kwargs["check"])
                if args[0] == "curl":
                    self.assertIn("--retry-all-errors", args)
                    for flag in ("--connect-timeout", "--max-time", "--retry", "--retry-max-time"):
                        self.assertGreater(int(args[args.index(flag) + 1]), 0)
                    self.assertEqual(args[args.index("--max-filesize") + 1], "3")
                    self.assertGreater(kwargs["timeout"], 0)
                    curl_fixture(args)
                else:
                    self.assertEqual(args[:-1], ["apk", "verify"])
                    self.assertEqual(args[-1].read_bytes(), b"apk")
                    self.assertEqual(dest.read_bytes(), b"old")

            with patch.object(subprocess, "run", side_effect=execute) as run:
                stable.download("https://example.test/pkg", dest, hashlib.sha256(b"apk").hexdigest(),
                                size=3, verify=["apk", "verify"])
            self.assertEqual(run.call_count, 2)
            self.assertEqual(dest.read_bytes(), b"apk")
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_only_transport_failures_return_75_and_leave_no_partial_files(self):
        with tempfile.TemporaryDirectory() as directory:
            dest = Path(directory) / "release.apk"
            dest.write_bytes(b"old")

            def transfer(root):
                stable.download("https://example.test/pkg", dest, verify=["apk", "verify"])

            for code in (18, 22, 28, "timeout", 23, 60, 63, "signature"):
                def execute(args, **kwargs):
                    if args[0] == "curl":
                        curl_fixture(args)
                        if code == "signature":
                            return
                        if code == "timeout":
                            raise subprocess.TimeoutExpired(args, kwargs["timeout"])
                        raise subprocess.CalledProcessError(code, args)
                    raise subprocess.CalledProcessError(18, args)

                with self.subTest(code=code), patch.object(stable, "prefer", transfer), \
                     patch.object(subprocess, "run", side_effect=execute), redirect_stderr(io.StringIO()):
                    if code in (18, 22, 28, "timeout"):
                        self.assertEqual(stable.main([directory]), 75)
                    else:
                        with self.assertRaises(subprocess.CalledProcessError):
                            stable.main([directory])
                    self.assertEqual(dest.read_bytes(), b"old")
                    self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_third_party_candidates_share_one_verified_lock_and_download_only_listed_assets(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".config").write_text('CONFIG_VERSION_NUMBER="25.12.3"\nCONFIG_TARGET_x86_64=y\n')
            lock = release_lock()
            (root / stable.github.RECEIPT).write_text(json.dumps(lock))
            names = ("luci-app-pushbot", "luci-i18n-pushbot-zh-cn", "luci-app-oaf", "kmod-oaf")
            local = {name: stable.Package(pkg(name), root / name, "source", "", "") for name in names}
            with (patch.object(stable, "world", return_value=(list(names), set(names))),
                  patch.object(stable, "local_packages", return_value=local),
                  patch.object(stable, "official_catalog", return_value={}),
                  patch.object(stable.github, "validate", wraps=stable.github.validate) as validate,
                  patch.object(stable.github, "download", side_effect=lambda asset, dest: dest.touch()) as fetch,
                  patch.object(stable, "info", side_effect=lambda _, p: pkg(p.parent.name.removeprefix("third-"))),
                  patch.object(stable, "digest", side_effect=AssertionError("redundant file hash")),
                  patch.object(stable, "apply") as apply):
                stable.prefer(root)
                validate.assert_called_once_with(lock)
                self.assertEqual(fetch.call_count, 2)
                chosen = apply.call_args.args[4]
                self.assertEqual(set(chosen), {"luci-app-pushbot", "luci-app-oaf"})
                for name, package in chosen.items():
                    asset = lock["sources"][stable.THIRD[name]]["assets"][name]
                    self.assertEqual((package.source, package.sha256), (asset["url"], asset["sha256"]))

    def test_github_download_status_only_propagates_temporary_failures(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".config").write_text('CONFIG_VERSION_NUMBER="25.12.2"\nCONFIG_TARGET_x86_64=y\n')
            name = "luci-app-pushbot"
            lock = release_lock()
            (root / stable.github.RECEIPT).write_text(json.dumps(lock))
            local = {name: stable.Package(pkg(name), Path("local.apk"), "source", "", "")}
            with patch.object(stable, "world", return_value=([name], {name})), \
                 patch.object(stable, "local_packages", return_value=local), \
                 patch.object(stable, "official_catalog", return_value={}), \
                 patch.object(stable, "passwall_candidates", return_value={}), \
                 patch.object(stable.github, "download") as fetch, redirect_stderr(io.StringIO()):
                fetch.side_effect = stable.github.NetworkError("temporary outage")
                self.assertEqual(stable.main([directory]), 75)
                self.assertEqual(fetch.call_args.args[0], lock["sources"]["pushbot"]["assets"][name])
                fetch.side_effect = ValueError("digest mismatch")
                with self.assertRaisesRegex(ValueError, "digest mismatch"):
                    stable.main([directory])
            self.assertEqual(list(root.glob(".terry-apks-*")), [])


class PublishedManager(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory())).resolve()
        self.summary = self.root / "summary"
        self.enterContext(patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(self.summary)))
        self.target = self.root / "staging_dir/target-x86_64"
        self.pkginfo = self.target / "pkginfo"
        self.pkginfo.mkdir(parents=True)
        self.dest = self.root / "bin/targets/x86/64/packages"
        self.dest.mkdir(parents=True)
        for name in ("base-files", "libc", "kernel"):
            (self.target / (name + ".version")).write_text("1")
        self.main, self.zh = stable.github.packages("adguardhome")
        self.names = {self.main, self.zh}
        recipe = stable.core_releases.MANAGER_TARGET
        (self.root / recipe).mkdir(parents=True)
        (self.root / recipe / "Makefile").write_text(manager_recipe("4.0.2"))
        config = 'CONFIG_VERSION_NUMBER="25.12.3"\nCONFIG_TARGET_x86_64=y\n' + "".join(f"CONFIG_PACKAGE_{n}=y\n" for n in self.names)
        (self.root / ".config").write_text(config)
        (self.root / stable.github.RECEIPT).write_text(json.dumps(release_lock()))
        self.inputs = self.root / ".terry-package-inputs.json"
        self.inputs.write_text(json.dumps({"standalone": {}, "published": {
            recipe: {self.main: ["!luci-app-adguardhome", "curl", "libc", "luci-base"], self.zh: ["libc", self.main]}}}))
        self.meta = {n: pkg(n, "4.0.2-r1" if n == self.main else "4.0.2", "x86_64" if n == self.main else "noarch",
                            origin="feeds/base/feeds/local/luci-app-adguardhome", provides=[n + "-any"],
                            depends=["libc", "curl", "!luci-app-adguardhome", "luci-base"] if n == self.main
                            else ["libc", self.main]) for n in self.names}
        with patch.object(compiler, "run", return_value="2"), patch.object(subprocess, "run") as make:
            compiler.compile_packages(self.root)
        self.assertIn("filter-out terry/luci-app-adguardhome,", str(make.call_args.args[0]))
        self.selector = self.pkginfo / "luci-app-adguardhome.default.install"
        self.assertEqual(set(self.selector.read_text().splitlines()), self.names)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.enterContext(patch.object(stable, "local_packages", return_value={}))
        self.enterContext(patch.object(stable, "official_catalog", return_value={}))
        self.enterContext(patch.object(stable, "manager_index", return_value=dict.fromkeys(self.names, "a" * 64)))
        self.enterContext(patch.object(stable.github, "download", side_effect=lambda asset, p: p.write_bytes(b"release")))
        self.enterContext(patch.object(stable, "info", side_effect=lambda apk, p: self.meta[p.parent.name[6:]]))
        self.verify = self.enterContext(patch.object(subprocess, "run"))
        self.solve = self.enterContext(patch.object(stable, "solve", return_value=subprocess.CompletedProcess("", 0)))
        self.index = self.enterContext(patch.object(stable, "run", return_value=json.dumps(
            {"packages": [dict(m, hashes="a" * 64) for m in self.meta.values()]})))

    def test_direct_pair_is_required_in_the_final_solver_and_origins(self):
        stable.prefer(self.root)
        self.assertIn(self.main + " 4.0.2-r1", self.summary.read_text())
        self.assertIn(self.zh + " 4.0.2", self.summary.read_text())
        self.assertEqual(self.verify.call_count, 2)
        self.assertTrue(all(c.args[0][-2] == "verify" and c.kwargs["check"] for c in self.verify.call_args_list))
        self.assertEqual(set(self.solve.call_args.args[2]), self.names)
        self.assertLessEqual(self.names, set(self.solve.call_args.args[3]))
        rows = json.loads((self.root / ".terry-apk-origins.json").read_text())["packages"]
        self.assertEqual({p["name"] for p in rows}, self.names)
        for row in rows:
            self.assertEqual(row["kind"], "third-party")
            self.assertEqual(row["index_hash"], "a" * 64)
            self.assertEqual(self.root / row["path"], self.dest / stable.filename(self.meta[row["name"]]))
            self.assertEqual((self.root / row["path"]).read_bytes(), b"release")

    def test_rejects_incompatible_signed_pair_or_unplanned_absence(self):
        for name, change in ((self.main, {"version": "4.0.1-r1"}), (self.zh, {"version": "4.0.1"}),
                             (self.main, {"arch": "noarch"}), (self.main, {"origin": "other"}),
                             (self.zh, {"depends": ["libc"]}), (self.main, {"replaces": ["demo"]}),
                             (self.main, {"depends": ["libc", "extra"]})):
            with self.subTest(change=change), patch.dict(self.meta[name], change), self.assertRaisesRegex(
                    ValueError, "Incompatible signed"):
                stable.prefer(self.root)
        self.inputs.write_text("{}")
        with self.assertRaisesRegex(ValueError, "published APK plan"):
            stable.prefer(self.root)
        self.selector.write_text(self.main + "\n")
        with self.assertRaisesRegex(ValueError, "Missing AdGuard"):
            stable.prefer(self.root)
        self.solve.assert_not_called()
        self.assertEqual(list(self.dest.iterdir()), [])

    def test_no_partial_install_on_bad_signature_solver_failure_or_wrong_identity(self):
        self.verify.side_effect = [None, subprocess.CalledProcessError(1, "verify")]
        with self.assertRaises(subprocess.CalledProcessError):
            stable.prefer(self.root)
        self.solve.assert_not_called()
        self.verify.side_effect = None
        self.solve.return_value = subprocess.CompletedProcess("", 1, stderr="conflict")
        with self.assertRaisesRegex(ValueError, "Unsatisfied signed"):
            stable.prefer(self.root)
        self.solve.return_value = subprocess.CompletedProcess("", 0)
        self.index.return_value = self.index.return_value.replace("a" * 64, "b" * 64)
        with self.assertRaisesRegex(ValueError, "identity mismatch"):
            stable.prefer(self.root)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertFalse((self.root / ".terry-apk-origins.json").exists())

    def test_failure_moving_the_second_new_apk_removes_the_first(self):
        replace = Path.replace

        def move(path, dest):
            if dest.parent == self.dest and dest.name.startswith(self.zh + "-"):
                raise OSError("fixture failure")
            return replace(path, dest)

        with patch.object(Path, "replace", move), self.assertRaisesRegex(OSError, "fixture failure"):
            stable.prefer(self.root)
        self.assertEqual(list(self.dest.iterdir()), [])
        self.assertFalse((self.root / ".terry-apk-origins.json").exists())


class Policy(unittest.TestCase):
    def test_full_manager_is_the_only_native_ui_exception(self):
        old = pkg("luci-app-adguardhome-manager", "4.0.2", "noarch")
        full = dict(old, version="4.0.2-r1", arch="x86_64")
        self.assertEqual(stable.compatible(old, full, set()), "")
        for change in ({"arch": "aarch64"}, {"version": "4.0.3-r1"}, {"depends": ["libc", "extra"]}):
            self.assertTrue(stable.compatible(old, dict(full, **change), set()))
        self.assertTrue(stable.compatible(dict(old, name="luci-app-oaf"), dict(full, name="luci-app-oaf"), set()))

    def test_luci_runtime_requires_matching_commit_and_exact_recipe_version(self):
        commit = "4b4ebd805036409f37529d20c604cd795fa762b8"
        version = "26.341.31759~" + commit[:7]
        group = ["luci-base", "luci-mod-network", "luci-lib-ip", "luci-compat", "luci-lua-runtime",
                 "luci-i18n-base-zh-cn", "luci-proto-wireguard"]
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            (root / ".terry-source-versions").write_text(
                "src-git luci https://github.com/immortalwrt/luci.git^" + commit + "\n")
            rows = [dict(name=n, version=version, kind="source" if i == 0 else "official")
                    for i, n in enumerate(group)]
            stable.luci_cohort.verify(root, rows)
            rows[-1]["version"] = "26.322.27569~476b525"
            with self.assertRaisesRegex(ValueError, "LuCI feed mismatch"):
                stable.luci_cohort.verify(root, rows)
            with self.assertRaisesRegex(ValueError, "luci-base"):
                stable.luci_cohort.verify(root, rows[1:])
        for name in group:
            local = pkg(name, version, "noarch")
            self.assertTrue(stable.compatible(local, dict(local, version="1"), set(), standalone=True))
            self.assertEqual(stable.compatible(local, local, set()), "")

    def test_cores_bind_exact_recipe_and_do_not_fall_back_to_same_version_apk(self):
        name = "xray-core"
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".config").write_text('CONFIG_VERSION_NUMBER="25.12.2"\nCONFIG_TARGET_x86_64=y\n')
            (root / stable.github.RECEIPT).write_text(json.dumps(release_lock()))
            meta = pkg(name, "26.12.22-r1", origin="feeds/packages/feeds/packages/net/" + name)
            local = {name: stable.Package(meta, root / "bin/packages/x86_64/packages/x.apk", "source", "", "")}
            record = dict(version=meta["version"], url="https://github.com/XTLS/Xray-core/releases/asset",
                          sha256="a" * 64, binary_sha256="b" * 64)
            with self.assertRaisesRegex(ValueError, "Incorrect APK"):
                stable.mark_cores(local, {name: dict(record, version="26.11.9-r1")})
            with (patch.object(stable, "world", return_value=([name], {name})),
                  patch.object(stable, "local_packages", return_value=local),
                  patch.object(stable.core_releases, "selected", return_value={name: record}),
                  patch.object(stable, "official_catalog", return_value={("packages/x86_64", "packages", name):
                               stable.Package(meta, root / "stock.apk", "official", "", "")}),
                  patch.object(stable, "apply") as apply):
                stable.prefer(root)
                self.assertEqual(apply.call_args.args[4], {})
                self.assertEqual(local[name].kind, "upstream-core")
                self.assertEqual(local[name].source, record["url"])
                self.assertIn(record["binary_sha256"], local[name].reason)

    def test_cold_selection_and_provenance_on_checkpoint_reuse(self):
        name = "tcping"
        leaf = stable.standalone_apks
        version = "2020.07.04~db910183-r1"
        meta = pkg(name, version, provides=[name + "-any"], **{"file-size": 3})
        archive = dict(payload(("usr/bin", name, 0o755)), info=meta)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".config").write_text('CONFIG_VERSION_NUMBER="25.12.2"\nCONFIG_TARGET_x86_64=y\n')
            plan = {name: version}
            (root / ".terry-package-inputs.json").write_text(json.dumps({"standalone": plan}))
            pkginfo = root / "staging_dir/target-x86/pkginfo"
            pkginfo.mkdir(parents=True)
            path = root / stable.filename(meta)
            path.write_bytes(b"apk")
            item = stable.Package(meta, path, "official", "url", "", stable.digest(path), "b" * 64)
            with (patch.object(compiler, "official_catalog", return_value={("packages/x86_64", "packages", name): item}),
                  patch.object(compiler, "download"), patch.object(compiler, "run", return_value=json.dumps(archive))):
                selected = compiler.preselect(root, "apk", root, plan)
                self.assertEqual(selected, {name: item})
                self.assertEqual(compiler.preselect(root, "apk", root, {name: "9"}), {})
            self.assertEqual(leaf.install(root, pkginfo, selected), [name])
            self.assertEqual((pkginfo / "tcping.default.install").read_text().strip(), name)
            dest = root / "bin/packages/x86_64/packages" / path.name
            restored = {name: stable.Package(meta, dest, "source", "wrong", "")}
            leaf.restored(root, restored, "https://example.org", stable.digest)
            self.assertEqual(restored[name].kind, "official")
            self.assertEqual(restored[name].identity, item.identity)
            dest.write_bytes(b"damaged")
            with self.assertRaisesRegex(ValueError, "Invalid standalone"):
                leaf.restored(root, restored, "https://example.org", stable.digest)
        for invalid in ({"arch": "noarch"}, {"origin": "different/" + name}, {"depends": ["other"]},
                        {"provides": ["other"]}, {"replaces": ["demo"]}):
            self.assertFalse(leaf.compatible(name, version, dict(meta, **invalid)))
        for other in (("etc/init.d", "daemon", 0o755), ("usr/lib", "plugin.so", 0o644)):
            self.assertFalse(leaf.single_command(name, payload(("usr/bin", name, 0o755), other)))
        self.assertEqual(leaf.make_flags([]), [])
        with self.assertRaisesRegex(ValueError, "Unknown"):
            leaf.make_flags(["kernel"])

    def test_cold_download_outage_permits_normal_build_but_invalid_signature_stops(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "staging_dir/target-x86").mkdir(parents=True)
            (root / ".terry-package-inputs.json").write_text('{"standalone":{"tcping":"1"}}')
            with (patch.object(compiler, "preselect", side_effect=stable.DownloadError("outage")),
                  patch.object(compiler, "run", return_value="2"),
                  patch.object(subprocess, "run") as make):
                compiler.compile_packages(root)
                args = make.call_args.args[0]
                self.assertIn("-j2", args)
                self.assertNotIn("builddirs-compile", str(args))
                self.assertIn(".package_compile", str(args))
            with (patch.object(compiler, "preselect", side_effect=ValueError("bad signature")),
                  patch.object(subprocess, "run") as make, self.assertRaisesRegex(ValueError, "signature")):
                compiler.compile_packages(root)
            make.assert_not_called()

    def test_pushbot_crypto_requires_a_matching_native_release(self):
        name = "pushbot-bark-crypto"
        self.assertEqual(stable.THIRD[name], name)
        local = pkg(name, "1.0-r1", origin="package/terry/" + name, depends=["libc", "libopenssl3"])
        upstream = dict(local, origin="feeds/base/" + name)
        self.assertEqual(stable.compatible(local, upstream, set()), "")
        for change in ({"arch": "aarch64_generic"}, {"version": "1.1-r1"}, {"depends": ["libc"]}):
            with self.subTest(change=change):
                self.assertTrue(stable.compatible(local, dict(upstream, **change), set()))

    def test_only_backported_uloop_avoids_same_version_official_replacement(self):
        fix = stable.ucode_uloop
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory).resolve()
            (root / ".config").write_text('CONFIG_VERSION_NUMBER="25.12.2"\nCONFIG_TARGET_x86_64=y\n')
            (root / stable.github.RECEIPT).write_text(json.dumps(release_lock()))
            marker = root / "staging_dir/target-x86_64_musl/pkginfo" / fix.MARKER
            marker.parent.mkdir(parents=True)
            local, catalog = {}, {}
            for name in (fix.MODULE, "ucode-mod-fs"):
                path = root / "bin/packages/x86_64/base" / (name + ".apk")
                local[name] = stable.Package(pkg(name), path, "source", "", "")
                download = root / path.name
                download.touch()
                catalog["packages/x86_64", "base", name] = stable.Package(pkg(name), download, "official", "", "")
            with (patch.object(stable, "world", return_value=(list(local), set(local))),
                  patch.object(stable, "local_packages", return_value=local),
                  patch.object(stable, "official_catalog", return_value=catalog),
                  patch.object(stable, "passwall_candidates", return_value={}),
                  patch.object(stable, "apply") as apply):
                marker.write_text(fix.COMMIT)
                stable.prefer(root)
                self.assertEqual(set(apply.call_args.args[4]), {"ucode-mod-fs"})
                self.assertIn(fix.COMMIT, local[fix.MODULE].reason)
                marker.write_text("upstream")
                stable.prefer(root)
                self.assertEqual(set(apply.call_args.args[4]), set(local))

    def test_backported_software_keeps_its_own_artefacts_and_provenance(self):
        theme, msd = stable.argon_theme, stable.msd_lite
        versions = {"luci-theme-argon": theme.VERSION, "luci-i18n-argon-config-zh-cn": "26.358.08250~5dac2a4",
                    "msd_lite": msd.VERSION}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".config").write_text('CONFIG_VERSION_NUMBER="25.12.2"\nCONFIG_TARGET_x86_64=y\n')
            (root / stable.github.RECEIPT).write_text(json.dumps(release_lock()))
            local, catalog = {}, {}
            for name, version in versions.items():
                feed = "luci" if name in theme.PACKAGES else "packages"
                meta = pkg(name, version, "noarch" if feed == "luci" else "x86_64")
                path = root / "bin/packages/x86_64" / feed / (name + ".apk")
                local[name] = stable.Package(meta, path, "source", "", "")
                catalog["packages/x86_64", feed, name] = stable.Package(
                    dict(meta, version="1"), root / path.name, "official", "", "")
            with (patch.object(stable, "world", return_value=(list(local), set(local))),
                  patch.object(stable, "local_packages", return_value=local),
                  patch.object(stable, "official_catalog", return_value=catalog),
                  patch.object(theme, "backported", return_value=True),
                  patch.object(msd, "backported", return_value=True),
                  patch.object(stable, "download") as download, patch.object(stable, "apply") as apply):
                stable.prefer(root)
                self.assertFalse(apply.call_args.args[4])
                download.assert_not_called()
                for name in versions:
                    self.assertEqual(local[name].source, theme.SOURCE if name in theme.PACKAGES else msd.SOURCE)
                for name in ("luci-theme-argon", "msd_lite"):
                    with patch.dict(local[name].meta, version="1"), self.assertRaisesRegex(ValueError, "APK version"):
                        stable.prefer(root)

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
            rows.extend(dict(name=n, kind="third-party") for n in sorted(stable.core_releases.MANAGER))
            pair = {stable.PASSWALL_MAIN: "26.12.26-r1", stable.PASSWALL_ZH: "26.12.26"}
            rows.extend(dict(name=n, version=v, kind="third-party", arch="noarch",
                             source="https://example.org/passwall_luci/" + n + ".apk") for n, v in pair.items())
            db = world.parents[2] / "lib/apk/db/installed"
            db.parent.mkdir(parents=True)
            db.write_text("".join(f"P:{name}\nV:{v}\ns:passwall\n\n" for name, v in pair.items()))
            receipt = root / ".terry-apk-origins.json"
            receipt.write_text(json.dumps({"packages": rows}))
            other = "libc=1\nluci-app-adguardhome-manager\nluci-i18n-adguardhome-manager-zh-cn\nappfilter-extra\n"
            original = other + "appfilter@oaf=7.0.2-r1\nkmod-oaf\nluci-app-oaf\nluci-i18n-oaf-zh-cn\n"
            tagged_pair = "".join(name + "@passwall\n" for name in pair)
            original += tagged_pair
            world.write_text(original)
            stable.pin_projects(root)
            with patch.object(os, "replace", side_effect=AssertionError("unexpected world rewrite")):
                stable.pin_projects(root)
            expected = other + "".join(
                name + ("@oaf" if name == "appfilter" else "") + "=" + version + "\n"
                for name, version in versions.items()) + tagged_pair
            self.assertEqual(world.read_text(), expected)
            tagged = original
            for name in stable.core_releases.MANAGER:
                tagged = tagged.replace(name + "\n", name + "@terrytyc\n")
            for invalid in (tagged, original.replace("luci-app-adguardhome-manager\n", "luci-app-adguardhome-manager=4.0.0\n"),
                            original + "luci-app-adguardhome-manager@other\n",
                            original + "luci-i18n-adguardhome-manager-zh-cn@terrytyc\n"):
                world.write_text(invalid)
                with self.assertRaisesRegex(ValueError, "Manager APK world entry"):
                    stable.pin_projects(root)
                self.assertEqual(world.read_text(), invalid)
            world.write_text(original)
            receipt.write_text(json.dumps({"packages": [*rows, rows[0]]}))
            with self.assertRaisesRegex(ValueError, "Duplicate"):
                stable.pin_projects(root)
            for change in ({"kind": "official"}, {"version": "2026.04.20~569f93bf-r1"},
                           {"source": "https://github.com/not-the-selected-provider/"}):
                world.write_text(original)
                receipt.write_text(json.dumps({"packages": [dict(rows[0], **change), *rows[1:]]}))
                with self.subTest(change=change), self.assertRaises(ValueError):
                    stable.pin_projects(root)
                self.assertEqual(world.read_text(), original)

    def test_image_kernel_and_designated_sources(self):
        for name in ("base-files", "kernel", "libc", "kmod-oaf", "kmod-nft-fullcone", "default-settings-chn"):
            self.assertTrue(stable.protected(pkg(name)))
        for name in ("apk-openssl", "apk-mbedtls"):
            self.assertFalse(stable.protected(pkg(name)))
        self.assertNotIn("adguardhome", stable.THIRD)
        self.assertEqual(stable.THIRD["luci-app-adguardhome-manager"], "adguardhome")
        self.assertEqual(stable.THIRD["luci-i18n-adguardhome-manager-zh-cn"], "adguardhome")
        self.assertNotIn("luci-app-onliner", stable.THIRD)

    def test_no_official_downgrades_even_for_compatible_noarch_and_standalone_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / ".config").write_text('CONFIG_VERSION_NUMBER="25.12.2"\nCONFIG_TARGET_x86_64=y\n')
            (root / stable.github.RECEIPT).write_text(json.dumps(release_lock()))
            local, catalog = {}, {}
            for name in ("luci-app-ddns", "tcping", "luci-app-new", "unused"):
                feed = "luci" if name.startswith("luci-") else "packages"
                meta = pkg(name, "1-r10", "noarch" if feed == "luci" else "x86_64")
                path = root / "bin/packages/x86_64" / feed / (name + ".apk")
                local[name] = stable.Package(meta, path, "source", "", "")
                meta = dict(meta, version="1-r11" if name == "luci-app-new" else "1-r2")
                catalog["packages/x86_64", feed, name] = stable.Package(meta, root / path.name, "official", "", "")
            selected = set(local) - {"unused"}
            def compare(args):
                self.assertEqual(args[1:3], ["version", "-t"])
                self.assertEqual(args[-1], "1-r10")
                return ">" if args[-2] == "1-r11" else "<"
            with (patch.object(stable, "world", return_value=(list(selected), selected)),
                  patch.object(stable, "local_packages", return_value=local),
                  patch.object(stable, "official_catalog", return_value=catalog),
                  patch.object(stable, "run", side_effect=compare),
                  patch.object(stable, "download") as download, patch.object(stable, "apply") as apply):
                stable.prefer(root)
                self.assertEqual(set(apply.call_args.args[4]), {"luci-app-new"})
                self.assertEqual(download.call_count, 1)
                for name in set(local) - {"luci-app-new"}:
                    self.assertIn("newer", local[name].reason)

    def test_compatible_commands_require_same_entrypoints_and_abi(self):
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
            with patch.object(subprocess, "run", side_effect=curl_fixture), self.assertRaisesRegex(ValueError, "SHA256"):
                stable.download("https://example.test/pkg", path, "0" * 64)
            self.assertEqual(path.read_bytes(), b"tampered")
            path.write_text(("0" * 64 + " *luci/app.apk\n") * 2)
            with self.assertRaisesRegex(ValueError, "Ambiguous"):
                apk_catalog.checksum_list(path)

    def test_later_dependency_makes_an_earlier_published_ui_installable(self):
        local = {n: stable.Package(pkg(n), Path(n), "source", "", "") for n in ("bad", "pushbot", "ucode", "zz")}
        candidates = {n: stable.Package(pkg(n), Path(n), "official", "", "") for n in local}

        def check(plan):
            published = {n for n, p in plan.items() if p.kind == "official"}
            broken = "bad" in published or ("pushbot" in published and "ucode" not in published)
            return subprocess.CompletedProcess("", int(broken), stderr="unsatisfied dependencies")

        self.assertEqual(set(stable.select_solvable(local, candidates, check)), {"pushbot", "ucode", "zz"})

    def test_required_releases_win_over_optional_uis_pinning_the_old_versions(self):
        manager = stable.core_releases.github.MANAGER_MAIN
        required = stable.core_releases.MANAGER | {"sing-box"}
        conflicts = {"luci-app-aaa": manager, "luci-app-example": "sing-box"}
        names = required | conflicts.keys() | {"luci-app-other"}
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            local, candidates = {}, {}
            for name in sorted(names):
                old = pkg(name, "1")
                new = dict(old, version="2")
                if name in conflicts:
                    new["depends"] = [conflicts[name] + "=1"]
                previous, published = root / stable.filename(old), root / (name + ".apk")
                previous.write_bytes(b"previous")
                published.write_bytes(b"published")
                local[name] = stable.Package(old, previous, "source", "", "")
                kind = "third-party" if name in required else "official"
                candidates[name] = stable.Package(new, published, kind, "", "", identity="a" * 64)

            def solve(apk, work, packages, requested):
                clash = any(packages[ui] is candidates[ui] and packages[backend].meta["version"] != "1"
                            for ui, backend in conflicts.items())
                index = [dict(p.meta, hashes="a" * 64) for p in packages.values()]
                (work / "image.adb").write_text(json.dumps({"packages": index}))
                return subprocess.CompletedProcess("", int(clash), stderr="conflicting version")

            with patch.object(stable, "solve", solve), patch.object(stable, "run", lambda args: args[-1].read_text()):
                stable.apply(root, "apk", root, local, candidates, sorted(names))
            rows = json.loads((root / ".terry-apk-origins.json").read_text())["packages"]
            versions = {row["name"]: row["version"] for row in rows}
            self.assertEqual(versions, {name: "1" if name in conflicts else "2" for name in names})

    def test_required_release_can_need_an_optional_dependency_upgrade(self):
        local = {name: stable.Package(pkg(name), Path(name), "source", "", "")
                 for name in ("sing-box", "helper", "conflict")}
        candidates = {name: stable.Package(pkg(name), Path(name), "official", "", "") for name in local}

        def check(plan):
            updated = {name for name in plan if plan[name] is candidates[name]}
            self.assertNotEqual(updated, {"sing-box"}, "a working combination makes a baseline trial redundant")
            conflict = "sing-box" in updated and ("conflict" in updated or "helper" not in updated)
            return subprocess.CompletedProcess("", int(conflict), stderr="unsatisfied dependency")

        chosen = stable.select_solvable(local, candidates, check, required={"sing-box"})
        self.assertEqual(set(chosen), {"sing-box", "helper"})

    def test_required_only_solution_is_checked_once_and_last(self):
        names = ("sing-box", "conflict-a", "conflict-b")
        local = {n: stable.Package(pkg(n), Path(n), "source", "", "") for n in names}
        candidates = {n: stable.Package(pkg(n), Path(n), "official", "", "") for n in names}
        trials = []

        def check(plan):
            updated = {n for n in plan if plan[n] is candidates[n]}
            trials.append(updated)
            return subprocess.CompletedProcess("", int(updated != {"sing-box"}), stderr="conflict")

        chosen = stable.select_solvable(local, candidates, check, required={"sing-box"})
        self.assertEqual(set(chosen), {"sing-box"})
        self.assertEqual(trials[-1], set(chosen))
        self.assertEqual(trials.count(set(chosen)), 1)

    def test_required_update_needs_helpers_from_both_halves(self):
        names = ("sing-box", "helper-a", "helper-other", "helper-z", "ui")
        local = {n: stable.Package(pkg(n), Path(n), "source", "", "") for n in names}
        candidates = {n: stable.Package(pkg(n), Path(n), "official", "", "") for n in names}
        seen = []

        def check(plan):
            updated = {n for n in plan if plan[n] is candidates[n]}
            self.assertIn("sing-box", updated)
            seen.append(updated)
            unsolved = "helper-other" in updated or not {"helper-a", "helper-z"} <= updated
            return subprocess.CompletedProcess("", int(unsolved), stderr="unsatisfied dependencies")

        chosen = stable.select_solvable(local, candidates, check, required={"sing-box"})
        self.assertEqual(chosen, {n: candidates[n] for n in names if n != "helper-other"})
        self.assertEqual(seen[-1], set(chosen))
        self.assertIn("dependencies", local["helper-other"].reason)
        self.assertFalse(local["helper-a"].reason)
        self.assertFalse(local["helper-z"].reason)

    def test_required_release_can_need_multiple_helpers_and_multiple_optional_removals(self):
        for conflicts in ({"b", "c"}, {"b", "c", "e", "f"}):
            names = {"sing-box", "a", "d"} | conflicts
            local = {n: stable.Package(pkg(n), Path(n), "source", "", "") for n in names}
            candidates = {n: stable.Package(pkg(n), Path(n), "official", "", "") for n in names}
            if len(conflicts) > 2:
                candidates["sing-box"].meta["depends"] = ["a>=1"]
                candidates["a"].meta["depends"] = ["d"]
            def check(plan):
                updated = {n for n in plan if plan[n] is candidates[n]}
                self.assertIn("sing-box", updated)
                broken = not {"a", "d"} <= updated or bool(conflicts & updated)
                return subprocess.CompletedProcess("", int(broken), stderr="cannot resolve")
            chosen = stable.select_solvable(local, candidates, check, required={"sing-box"})
            self.assertEqual(set(chosen), {"sing-box", "a", "d"})
            for name in conflicts:
                self.assertIn("dependencies", local[name].reason)

    def test_solver_recovery_has_linear_cost_and_never_drops_a_required_release(self):
        for size in (0, 1, 2, 8, 33):
            names = ["sing-box", *(f"helper-{n}" for n in range(size))]
            local = {n: stable.Package(pkg(n), Path(n), "source", "", "") for n in names}
            candidates = {n: stable.Package(pkg(n), Path(n), "official", "", "") for n in names}
            check = Mock(return_value=subprocess.CompletedProcess("", 1, stderr="unsatisfiable"))
            self.assertEqual(stable.select_solvable(local, candidates, check, required={"sing-box"}), {})
            # At most two new trials per optional package, capped at 32,
            # and a final dependency closure for explicit helper edges.
            self.assertLessEqual(check.call_count, max(2, size * 3 + min(32, size * 2) + 1))
            for call in check.call_args_list:
                self.assertIs(call.args[0]["sing-box"], candidates["sing-box"])
            check.reset_mock()
            check.return_value = subprocess.CompletedProcess("", 0)
            self.assertEqual(stable.select_solvable(local, candidates, check, required={"sing-box"}), candidates)
            check.assert_called_once()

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
            self.assertEqual(selected, {"libdemo7", "libx2-7", "kmod-test", "mycmd"})
            old = pkg("ipt2socks", "1", depends=["libdemo7"])
            new = dict(old, version="2", depends=["libx2-7"])
            archive = dict(payload(("usr/bin", "ipt2socks", 0o755)), info=new)
            stable.check_passwall("x86_64", old, archive, selected)
            for wrong in ("libx2", "libx2-8"):
                with self.subTest(dependency=wrong), self.assertRaisesRegex(ValueError, "dependencies"):
                    stable.check_passwall("x86_64", old, dict(archive, info=dict(new, depends=[wrong])), selected)


class PassWall(unittest.TestCase):
    def write_feeds(self, root, version="25.12.2", arch="x86_64"):
        (root / ".config").write_text(
            f'CONFIG_VERSION_NUMBER="{version}"\nCONFIG_TARGET_ARCH_PACKAGES="{arch}"\n'
            + ("CONFIG_TARGET_x86_64=y\n" if arch == "x86_64" else ""))
        with patch.object(stable, "PASSWALL_KEY_SHA256", hashlib.sha256(b"apk").hexdigest()), \
                patch.object(subprocess, "run", side_effect=curl_fixture) as fetch:
            stable.main(["--write-passwall-feeds", str(root)])
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(fetch.call_args.args[0][-1],
                             "https://master.dl.sourceforge.net/project/openwrt-passwall-build/apk.pub")
        self.assertEqual((root / "files" / stable.PASSWALL_KEY).read_bytes(), b"apk")

    def test_firmware_feeds_follow_the_stable_target(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            feeds = root / "files/etc/apk/repositories.d"
            for version, arch in (("SNAPSHOT", "x86_64"), ("25.12.2", ""), ("25.12.2", "../bad"),
                                  ("25.12.2", "aarch64_generic")):
                (root / ".config").write_text(f'CONFIG_VERSION_NUMBER="{version}"\nCONFIG_TARGET_x86_64=y\n'
                                              f'CONFIG_TARGET_ARCH_PACKAGES="{arch}"\n')
                with patch.object(stable, "download") as fetch, self.assertRaises(ValueError):
                    stable.write_passwall_feeds(root)
                fetch.assert_not_called()
                self.assertFalse(feeds.exists())
            for version, series, arch in (("25.12.2", "25.12", "x86_64"), ("26.03.1", "26.03", "aarch64_cortex-a53")):
                self.write_feeds(root, version, arch)
                base = f"https://master.dl.sourceforge.net/project/openwrt-passwall-build/releases/packages-{series}/{arch}"
                self.assertEqual((feeds / "passwall.list").read_text().splitlines(),
                                 [f"@passwall {base}/passwall_luci/packages.adb",
                                  f"{base}/passwall_packages/packages.adb", f"{base}/passwall2/packages.adb"])
                self.assertFalse((feeds / "passwall2.list").exists())
                self.assertFalse((feeds / "customfeeds.list").exists())

    def test_changed_key_or_feed_cannot_be_used_to_select_packages(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_feeds(root)
            key = root / "files" / stable.PASSWALL_KEY
            key.write_bytes(b"previous")
            with patch.object(subprocess, "run", side_effect=curl_fixture), self.assertRaisesRegex(ValueError, "SHA256"):
                stable.write_passwall_feeds(root)
            self.assertEqual(key.read_bytes(), b"previous")
            local = {"ipt2socks": None}
            with patch.object(stable, "download") as fetch:
                with self.assertRaisesRegex(ValueError, "signing key"):
                    stable.passwall_candidates(root, "apk", root, local, {}, set(local))
                (root / "files" / stable.PASSWALL_LIST).write_text("https://example.invalid/packages.adb\n")
                with self.assertRaisesRegex(ValueError, "firmware feeds"):
                    stable.passwall_candidates(root, "apk", root, local, {}, set(local))
                fetch.assert_not_called()

    @unittest.skipUnless(shutil.which(os.environ.get("BUSYBOX", "busybox")), "requires BusyBox ash")
    def test_guest_rejects_missing_stale_or_duplicate_firmware_feeds(self):
        guest = (SCRIPTS / "check-guest-defaults.sh").read_text()
        start = guest.index("stable_feed_urls() {")
        probe = guest[start:guest.index("\n}", start) + 2] + '\nrelease=25.12.2\nstable_feed_urls "$1" "$2"\n'
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_feeds(root)
            apk = root / "files/etc/apk"
            feeds = apk / "repositories.d"
            (feeds / "distfeeds.list").write_text("https://downloads.immortalwrt.org/releases/25.12.2/packages/x86_64/base/packages.adb\n")
            manager = feeds / "terrytyc-adguardhome.list"
            shutil.copyfile(SCRIPTS.parent / "files/etc/apk/repositories.d" / manager.name, manager)
            ordinary = manager.read_text()
            firmware = ordinary.replace("/packages/", "/firmware/")
            main = feeds / "passwall.list"
            original = main.read_text()
            ui, packages, pw2 = original.splitlines(keepends=True)

            def accepted(arch="x86_64"):
                return subprocess.run([os.environ.get("BUSYBOX", "busybox"), "ash", "-c", probe, "test", apk, arch],
                                      capture_output=True).returncode == 0

            self.assertTrue(accepted())
            self.assertFalse(accepted("aarch64_generic"))
            legacy = feeds / "passwall2.list"
            legacy.write_text(pw2)
            self.assertFalse(accepted())
            legacy.unlink()
            manager.unlink()
            self.assertFalse(accepted())
            for broken in ("@terrytyc " + ordinary, firmware):
                manager.write_text(broken)
                self.assertFalse(accepted())
            manager.write_text(ordinary)
            for broken in (ui + packages, ui + pw2, packages + pw2, original.removeprefix("@passwall "),
                           ui + "@passwall " + packages + pw2, original.replace("25.12", "24.10"),
                           original.replace("x86_64", "aarch64")):
                main.write_text(broken)
                self.assertFalse(accepted())
            main.write_text(original)
            for extra, line in ((feeds / "customfeeds.list", ui), (apk / "repositories", packages),
                                (feeds / "customfeeds.list", ordinary), (feeds / "extra.list", firmware)):
                extra.write_text(line)
                self.assertFalse(accepted())
                extra.write_text("# " + line)
                self.assertTrue(accepted())

    def test_signed_release_is_scoped_to_selected_packages_and_uses_both_version_floors(self):
        self.assertEqual(set(stable.PASSWALL), {"luci-app-passwall", "luci-i18n-passwall-zh-cn",
                         "dns2socks", "ipt2socks", "simple-obfs-client",
                         "shadowsocks-rust-sslocal", "sing-box", "v2ray-plugin"})
        name = "ipt2socks"
        old = pkg(name, "1.1.4-r2")
        new = dict(old, version="1.1.4-r10", origin="feeds/passwall_packages/" + name, depends=["libc", "libpthread"])
        row = dict(new, hashes="a" * 64, **{"file-size": 3})
        local = {name: stable.Package(old, Path("local.apk"), "source", "", "")}
        catalog = {("packages/x86_64", "packages", name):
                   stable.Package(dict(old, version="1.1.4-r4"), Path("official.apk"), "official", "", "")}
        selected = {name, "libpthread", "xray-core"}

        def read(args):
            if args[1:3] == ["version", "-t"]:
                return "<" if args[-1].endswith("r11") else ">"
            if args[-1].suffix == ".adb":
                return json.dumps({"packages": [pkg("xray-core"), pkg("sing-box"), row]})
            return json.dumps(dict(payload(("usr/bin", name, 0o755)), info=new))

        def select():
            with tempfile.TemporaryDirectory() as directory:
                root = Path(directory)
                self.write_feeds(root, "26.03.1")
                with patch.object(stable, "PASSWALL_KEY_SHA256", hashlib.sha256(b"apk").hexdigest()), \
                     patch.object(stable.core_releases.github, "get_json", side_effect=AssertionError("Unexpected GitHub lookup")):
                    return stable.passwall_candidates(root, "apk", root, local, catalog, selected)

        verify = Mock()

        def execute(args, **kwargs):
            return (curl_fixture if args[0] == "curl" else verify)(args, **kwargs)

        with patch.object(stable, "run", read), patch.object(subprocess, "run", side_effect=execute):
            result = select()
            self.assertEqual(set(result), {name})
            self.assertTrue(result[name].source.endswith("/releases/packages-26.03/x86_64/passwall_packages/ipt2socks-1.1.4-r10.apk"))
            self.assertEqual(result[name].identity, row["hashes"])
            index, archive = [c.args[0] for c in verify.call_args_list]
            self.assertEqual(index[1], "--keys-dir")
            self.assertNotIn("--allow-untrusted", index)
            self.assertEqual(index[-1].name, "packages.adb")
            self.assertEqual(archive[1:3], ["--allow-untrusted", "verify"])
            for floor in (old, next(iter(catalog.values())).meta):
                with patch.dict(floor, version="1.1.4-r11"):
                    self.assertFalse(select())
            with patch.dict(row, {"file-size": 4}), self.assertRaisesRegex(ValueError, "size mismatch"):
                select()
            verify.side_effect = subprocess.CalledProcessError(1, "apk verify")
            with self.assertRaises(subprocess.CalledProcessError):
                select()

    def luci_release(self):
        asset = {"name": "25.12+_luci-app-passwall-26.12.26-r1.apk", "state": "uploaded", "size": 3,
                 "browser_download_url": "https://github.com/Openwrt-Passwall/openwrt-passwall/releases/download/"
                                         "26.12.26-1/25.12%2B_luci-app-passwall-26.12.26-r1.apk",
                 "digest": "sha256:" + hashlib.sha256(b"apk").hexdigest()}
        return {"tag_name": "26.12.26-1", "draft": False, "prerelease": False,
                "published_at": "2026-12-26T08:29:30Z", "assets": [asset]}

    def select_luci(self, release, *, feed="26.12.13-r1", floor="26.12.10-r1", official=None, change=None,
                    target="25.12.2", pair=False, feed_zh="26.12.13", change_zh=None, extra=None, signed_zh=None):
        name = "luci-app-passwall"
        old = pkg(name, floor, "noarch")
        local = {name: stable.Package(old, Path("local.apk"), "source", "", "")}
        catalog = {}
        if official:
            catalog[("packages/x86_64", "luci", name)] = stable.Package(
                dict(old, version=official), Path("official.apk"), "official", "", "")
        row = dict(old, version=feed, hashes="a" * 64, **{"file-size": 3})
        rows = [row] if feed else []
        zh = "luci-i18n-passwall-zh-cn"
        translation = pkg(zh, "26.358.08250~5dac2a4", "noarch", origin=old["origin"], depends=["libc", name])
        if pair:
            local[zh] = stable.Package(translation, Path("zh.apk"), "source", "", "")
            if feed_zh:
                rows.append(dict(translation, version=feed_zh, hashes="b" * 64, **{"file-size": 3}) | (signed_zh or {}))
            if extra:
                rows.append(extra)

        def read(args):
            if args[1:3] == ["version", "-t"]:
                # All fixture versions use fixed-width dates and a single revision digit.
                return "<" if args[-2] < args[-1] else "=" if args[-2] == args[-1] else ">"
            if args[-1].suffix == ".adb":
                return json.dumps({"packages": rows})
            if args[-1].name.startswith(zh):
                version = args[-1].name.removeprefix(zh + "-").removesuffix(".apk")
                meta = dict(translation, version=version)
                return json.dumps(dict(payload(("usr/lib/lua/luci/i18n", "passwall.zh-cn.lmo", 0o644)),
                                       info=meta | (change_zh or {})))
            meta = (dict(old, version="26.12.26-r1", origin="/feed/" + name)
                    if args[-1].name == "luci-app-passwall-26.12.26-r1.apk" else row)
            return json.dumps(dict(payload(("usr/lib/lua/luci/controller", "passwall.lua", 0o644)),
                                   info=meta | (change or {})))

        def execute(args, **kwargs):
            if args[0] == "curl":
                curl_fixture(args)

        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            self.write_feeds(root, target)
            with (patch.object(stable, "PASSWALL_KEY_SHA256", hashlib.sha256(b"apk").hexdigest()),
                  patch.object(stable.core_releases.github, "get_json", side_effect=[release]) as query,
                  patch.object(subprocess, "run", side_effect=execute),
                  patch.object(stable, "run", read)):
                result = stable.passwall_candidates(root, "apk", root, local, catalog, set(local) | {"libc"})
                backup = root / ".terry-passwall-luci.adb"
                if pair:
                    self.assertEqual(backup.read_bytes(), b"apk")
                else:
                    self.assertFalse(backup.exists())
                if target == "24.10.1":
                    query.assert_not_called()
                else:
                    query.assert_called_once_with("Openwrt-Passwall/openwrt-passwall", "releases/latest")
                return result if pair else result.get(name)

    def test_passwall_pair_uses_one_release_and_the_main_version_floor(self):
        release = self.luci_release()
        asset = release["assets"][0]
        zh = "25.12+_luci-i18n-passwall-zh-cn-26.12.26.apk"
        release["assets"].append(dict(asset, name=zh, browser_download_url=
            asset["browser_download_url"].rsplit("/", 1)[0] + "/" + zh.replace("+", "%2B")))
        for invalid in (dict(feed=None), dict(feed_zh=None), dict(feed_zh="26.12.27"),
                        dict(extra=pkg("unrelated")), dict(signed_zh={"arch": "x86_64"}),
                        dict(signed_zh={"depends": ["libc"]}), dict(signed_zh={"origin": "other"})):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                self.select_luci(release, pair=True, **invalid)
        pair = self.select_luci(release, pair=True)
        self.assertEqual(pair[stable.PASSWALL_MAIN].meta["version"], "26.12.26-r1")
        self.assertEqual(pair[stable.PASSWALL_ZH].meta["version"], "26.12.26")
        for item in pair.values():
            self.assertIn("/releases/download/26.12.26-1/", item.source)
            self.assertFalse(item.identity)
        for change in ({"version": "26.12.13"}, {"depends": ["libc"]}, {"origin": "feeds/other"}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.select_luci(release, pair=True, change_zh=change)
        with self.assertRaisesRegex(ValueError, "downgrade"):
            self.select_luci(release, pair=True, official="26.12.27-r1")
        release["assets"][1]["digest"] = "sha256:" + "0" * 64
        with self.assertRaisesRegex(ValueError, "SHA256"):
            self.select_luci(release, pair=True)

    def test_missing_github_translation_uses_only_a_complete_matching_signed_pair(self):
        release = self.luci_release()
        pair = self.select_luci(release, pair=True)
        self.assertEqual(pair[stable.PASSWALL_MAIN].identity, "a" * 64)
        self.assertEqual(pair[stable.PASSWALL_ZH].identity, "b" * 64)
        for item in pair.values():
            self.assertIn("/passwall_luci/", item.source)
        for version in (None, "26.12.12"):
            with self.subTest(version=version), self.assertRaises(ValueError):
                self.select_luci(release, pair=True, feed_zh=version)

    def test_prefer_latest_luci_asset_without_reusing_signed_feed_identity(self):
        release = self.luci_release()
        asset = release["assets"][0]
        release["assets"] += [dict(asset, name=n) for n in ("25.12+_luci-i18n-passwall-zh-cn-26.12.26.apk",
                                                            "23.05-24.10_luci-app-passwall_26.12.26-r1_all.ipk")]
        for feed in ("26.12.13-r1", "26.12.26-r1", None):
            with self.subTest(feed=feed):
                chosen = self.select_luci(release, feed=feed)
                self.assertEqual(chosen.source, asset["browser_download_url"])
                self.assertEqual(chosen.meta["version"], "26.12.26-r1")
                self.assertEqual(chosen.path.name, "luci-app-passwall-26.12.26-r1.apk")
                self.assertEqual(chosen.identity, "")
                self.assertEqual(chosen.sha256, asset["digest"][7:])
        self.assertIsNone(self.select_luci(release, floor="26.12.27-r1"))
        self.assertIsNone(self.select_luci(release, official="26.12.27-r1"))
        self.assertEqual(self.select_luci(release, feed="26.12.27-r1").meta["version"], "26.12.27-r1")

    def test_unavailable_or_inapplicable_luci_asset_keeps_signed_feed(self):
        release = self.luci_release()
        for change in ({"draft": True}, {"prerelease": True}, {"published_at": None}, {"tag_name": "nightly"},
                       {"tag_name": "26.12.26-2"}, {"assets": []},
                       {"assets": [dict(release["assets"][0], state="starter")]}):
            with self.subTest(change=change):
                chosen = self.select_luci(release | change)
                self.assertIn("/passwall_luci/luci-app-passwall-26.12.13-r1.apk", chosen.source)
                self.assertEqual(chosen.identity, "a" * 64)
        self.assertEqual(self.select_luci(release, target="24.10.1").identity, "a" * 64)
        self.assertEqual(self.select_luci(HTTPError("", 404, "", {}, None)).identity, "a" * 64)
        with self.assertRaisesRegex(ValueError, "Missing PassWall package"):
            self.select_luci(dict(release, assets=[]), feed=None)
        with self.assertRaises(stable.github.NetworkError):
            self.select_luci(stable.github.NetworkError("timed out"))

    def test_damaged_api_body_returns_75_without_switching_to_older_passwall_feed(self):
        gh = stable.core_releases.github
        with (tempfile.TemporaryDirectory() as directory, patch.object(gh.time, "sleep"),
              patch.object(gh, "request", side_effect=lambda *a, **kw: io.BytesIO(b'{"tag')) as fetch,
              patch.object(stable, "prefer", lambda root: stable.passwall_luci_release(root, root, stable.PASSWALL_UI)),
              redirect_stderr(io.StringIO())):
            (Path(directory) / ".config").write_text('CONFIG_VERSION_NUMBER="25.12.2"\n')
            self.assertEqual(stable.main([directory]), 75)
            self.assertEqual(fetch.call_count, 3)

    def test_invalid_luci_release_does_not_fall_back_to_signed_feed(self):
        release = self.luci_release()
        asset = release["assets"][0]
        for change in ({"browser_download_url": "https://example.test/app.apk"}, {"digest": None},
                       {"digest": "sha256:" + "b" * 64}, {"size": 4}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.select_luci(dict(release, assets=[asset | change]))
        with self.assertRaisesRegex(ValueError, "Ambiguous"):
            self.select_luci(dict(release, assets=[asset, asset]))
        for change in ({"version": "26.12.13-r1"}, {"arch": "x86_64"}, {"origin": "/feed/other"},
                       {"depends": ["libc", "smartdns"]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                self.select_luci(release, change=change)

    def test_passwall_fallback_cannot_restore_disabled_helpers(self):
        local = pkg("luci-app-passwall", "1", "noarch", depends=["libc", "shadowsocks-rust-sslocal"])
        selected = set(local["depends"]) | {"dnsmasq-full"}
        allowed = dict(local, depends=local["depends"] + ["dnsmasq-full"])
        self.assertEqual(stable.compatible(local, allowed, selected), "")
        for helper in ("haproxy", "smartdns", "shadowsocks-rust-ssserver"):
            candidate = dict(local, depends=local["depends"] + [helper])
            with self.subTest(helper=helper):
                self.assertIn("unselected", stable.compatible(local, candidate, selected))
                with self.assertRaisesRegex(ValueError, "dependencies"):
                    stable.check_passwall("x86_64", local, {"info": candidate}, selected)

    def test_only_selected_dependency_changes_and_matching_recipes_and_entry_points(self):
        old = pkg("luci-app-passwall", "1", "noarch", depends=["libc", "smartdns"])
        new = dict(old, version="2", depends=["libc", "dnsmasq-full"])
        ui = dict(payload(("usr/lib/lua/luci/controller", "passwall.lua", 0o644)), info=new)
        selected = {"dnsmasq-full", "smartdns"}
        stable.check_passwall("x86_64", old, ui, selected)
        for missing in selected:
            with self.assertRaisesRegex(ValueError, "dependencies"):
                stable.check_passwall("x86_64", old, ui, selected - {missing})
        with self.assertRaisesRegex(ValueError, "LuCI entry"):
            stable.check_passwall("x86_64", old, dict(ui, paths=[]), selected)
        old = pkg("simple-obfs-client", "1", origin="net/simple-obfs", provides=["simple-obfs=1"])
        new = dict(old, version="2", provides=["simple-obfs=2"])
        archive = dict(payload(("usr/bin", "obfs-local", 0o755)), info=new)
        stable.check_passwall("x86_64", old, archive, selected)
        for change in ({"provides": ["simple-obfs=3"]}, {"arch": "arm"}, {"origin": "wrong"},
                       {"tags": ["openwrt:abiversion=3"]}):
            with self.subTest(change=change), self.assertRaises(ValueError):
                stable.check_passwall("x86_64", old, dict(archive, info=dict(new, **change)), selected)
        with self.assertRaisesRegex(ValueError, "commands"):
            stable.check_passwall("x86_64", old, dict(archive, **payload(("usr/bin", "other", 0o755))), selected)

    def test_only_sing_box_any_can_omit_priority_100(self):
        for name in ("sing-box", "ipt2socks"):
            new = pkg(name, provides=[name + "-any"])
            old = {**new, "provider-priority": 100}
            archive = dict(payload(("usr/bin", name, 0o755)), info=new)
            if name == "sing-box":
                stable.check_passwall("x86_64", old, archive, set())
                for previous, candidate in (({**old, "provider-priority": 99}, new),
                                            (old, {**new, "provider-priority": 0}),
                                            (new, old),
                                            (dict(old, provides=["other"]), dict(new, provides=["other"]))):
                    with self.assertRaisesRegex(ValueError, "ABI"):
                        stable.check_passwall("x86_64", previous, dict(archive, info=candidate), set())
            else:
                with self.assertRaisesRegex(ValueError, "ABI"):
                    stable.check_passwall("x86_64", old, archive, set())

    def test_rejects_solver_fallback_and_mismatched_signed_identity(self):
        name = "sing-box"
        old, new = pkg(name, "1"), pkg(name, "2")
        local = {name: stable.Package(old, Path("local.apk"), "source", "", "")}
        candidate = stable.Package(new, Path("passwall.apk"), "third-party", "", "", identity="a" * 64)
        for conflict in (True, False):
            def solve(apk, work, packages, requested):
                return subprocess.CompletedProcess("", int(conflict and packages[name] is candidate), stderr="conflict")
            mismatched = json.dumps({"packages": [dict(new, hashes="b" * 64)]})
            with tempfile.TemporaryDirectory() as directory, patch.object(stable, "solve", solve), \
                 patch.object(stable, "run", return_value=mismatched), \
                 self.assertRaisesRegex(ValueError, "Unsatisfied PassWall" if conflict else "identity mismatch"):
                stable.apply(Path(directory), "apk", Path(directory), local, {name: candidate}, [name])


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
            old_app, released = pkg(version="1-r2"), pkg(version="1-r10")
            self.assertTrue(stable.older(apk, old_app["version"], released["version"]))
            self.assertFalse(stable.older(apk, released["version"], old_app["version"]))
            original, previous, published = make(base, old, b"base"), make(old_app, old, b"old"), make(released, new, b"published")
            local = {m["name"]: stable.Package(m, p, "source", "recipe", "source")
                     for m, p in ((base, original), (old_app, previous))}
            sha = stable.digest(published)
            work = root / "work"
            work.mkdir()
            candidate = stable.Package(released, published, "official", "https://example.test/xray.apk", "verified", sha)
            with patch.object(stable, "solve", wraps=stable.solve) as simulate:
                stable.apply(root, apk, work, local, {"xray-core": candidate}, ["xray-core", "libc=1"])
                simulate.assert_called_once()
            rows = {row["name"]: row for row in json.loads((root / ".terry-apk-origins.json").read_bytes())["packages"]}
            self.assertEqual(rows["xray-core"]["sha256"], sha)
            self.assertEqual(rows["xray-core"]["kind"], "official")
            self.assertEqual(rows["xray-core"]["version"], "1-r10")
            self.assertRegex(rows["xray-core"]["index_hash"], "^[0-9a-f]{64}$")
            self.assertFalse(previous.exists())
            self.assertEqual(stable.digest(root / rows["xray-core"]["path"]), sha)
            self.assertEqual(rows["libc"]["kind"], "source")


if __name__ == "__main__":
    unittest.main()
