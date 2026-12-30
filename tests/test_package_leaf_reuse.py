import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import tarfile
import unittest
from unittest.mock import patch

import test_package_checkpoint as fixtures


checkpoint = fixtures.checkpoint


@unittest.skipUnless(shutil.which("openssl") and shutil.which("zstd"), "openssl and zstd are required")
class LeafReuseTest(unittest.TestCase):
    target = "package/terry/luci-app-demo"
    app_origin = "feeds/base/terry/luci-app-demo"
    names = ["luci-app-demo", "luci-i18n-demo-zh-cn"]

    def setUp(self):
        self.f = fixtures.PackageCheckpointTest()
        self.f.setUp()
        self.addCleanup(self.f.doCleanups)
        self.root = self.f.root
        self.pkginfo = self.root / self.f.target / "pkginfo"
        self.apks = self.root / "bin/targets/x86/64/packages"
        self.receipt = {"schema": 1, "partial_key": "a" * 64,
                        "leaves": {self.target: {"assets": "b" * 64, "packages": self.names}}}
        (self.root / self.target).mkdir(parents=True)
        with (self.root / ".config").open("a") as f:
            for name in self.names:
                print("CONFIG_PACKAGE_" + name + "=y", file=f)
        self.write_receipt()
        self.f.run_step("baseline")
        self.f.compile()
        self.write_apks("original")
        self.apks.joinpath("root-retained-2.0-r5.apk").write_bytes(b"non-leaf")
        subprocess.run(["openssl", "ecparam", "-name", "prime256v1", "-genkey", "-noout",
                        "-out", self.root / "private-key.pem"], check=True)
        subprocess.run(["openssl", "pkey", "-in", self.root / "private-key.pem", "-pubout",
                        "-out", self.root / "public-key.pem"], check=True)
        self.inputs = patch.dict(os.environ, self.f.env)
        self.inputs.start()
        self.addCleanup(self.inputs.stop)
        self.tree = checkpoint.Tree()
        # Use the real inventory, archive, signature and digest code; supply the
        # ADB metadata that the buildroot's Linux apk binary prints for these fixtures.
        self.real_output = subprocess.check_output
        self.real_run = subprocess.run
        self.make_calls = []
        self.damage_other_package = False
        adbdump = patch.object(subprocess, "check_output", side_effect=self.adbdump)
        adbdump.start()
        self.addCleanup(adbdump.stop)
        checkpoint.save(self.tree, self.f.archive, self.f.temp / ".terry-package-baseline.json")
        self.old_inventory = checkpoint.apk_inventory(self.tree)
        os.environ.update(PRIOR_PACKAGES_KEY=os.environ["PACKAGES_KEY"], PACKAGES_KEY="c" * 64)
        self.receipt["leaves"][self.target]["assets"] = "d" * 64
        self.write_receipt()
        (self.root / ".terry-source-versions").write_text("new asset commit")

    def write_receipt(self):
        (self.root / ".terry-package-inputs.json").write_text(json.dumps(self.receipt))

    def write_apks(self, value):
        for n in self.names:
            self.apks.joinpath(n + "-1.0-r1.apk").write_text(value + " " + n)
            self.pkginfo.joinpath(n + ".provides").write_bytes(b"")
        self.pkginfo.joinpath("luci-app-demo.default.install").write_text("\n".join(self.names) + "\n")

    def adbdump(self, args, **kwargs):
        if "adbdump" not in args:
            return self.real_output(args, **kwargs)
        filename = Path(args[-1]).stem
        if filename.startswith("xray-core-"):
            return json.dumps({"info": {"name": "xray-core", "version": filename.removeprefix("xray-core-"),
                                        "arch": self.xray_arch, "origin": "feeds/packages/feeds/packages/net/xray-core"}}).encode()
        names = self.names + ["base-files", "libc", "kernel", "kmod-oaf", "root-retained"]
        name = next(p for p in names if filename.startswith(p + "-"))
        return json.dumps({"info": {"name": name, "version": filename[len(name) + 1:],
                                    "arch": "noarch" if name in self.names else "x86_64",
                                    "origin": self.app_origin if name in self.names
                                    else "feeds/base/" + name}}).encode()

    def make(self, args, **kwargs):
        if args[0] != "make":
            return self.real_run(args, **kwargs)
        self.assertIn("NO_DEPS=1", args)
        self.assertEqual(kwargs["cwd"], self.root)
        self.make_calls.append(args[-2])
        self.assertTrue(all(not self.apks.joinpath(n + "-1.0-r1.apk").exists() for n in self.names))
        if args[-2].endswith("/compile"):
            self.write_apks("new")
            if self.damage_other_package:
                self.apks.joinpath("root-retained-2.0-r5.apk").write_text("changed")

    def test_exact_compatibility_and_targeted_rebuild(self):
        with self.assertRaisesRegex(ValueError, "key"):
            checkpoint.restore(self.tree, self.f.archive)
        summary = self.f.temp / "summary"
        os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
        with patch.object(subprocess, "run", side_effect=self.make):
            checkpoint.restore(self.tree, self.f.archive, partial=True)
        self.assertEqual(self.make_calls, [self.target + "/clean", self.target + "/compile"])
        report = summary.read_text(encoding="utf-8")
        self.assertIn("luci-app-demo", report)
        self.assertIn("5 个 APK", report)
        current = checkpoint.apk_inventory(self.tree)
        for p, old in self.old_inventory.items():
            self.assertEqual(old == current[p], old["name"] not in self.names)

    def test_only_actual_exact_hits_report_reuse_not_the_new_archive_self_check(self):
        os.environ["PACKAGES_KEY"] = os.environ["PRIOR_PACKAGES_KEY"]
        self.receipt["leaves"][self.target]["assets"] = "b" * 64
        self.write_receipt()
        summary = self.f.temp / "summary"
        os.environ["GITHUB_STEP_SUMMARY"] = str(summary)
        checkpoint.restore(self.tree, self.f.archive)
        self.assertFalse(summary.exists())
        self.assertTrue(checkpoint.try_restore(self.tree, self.f.archive, partial=False))
        self.assertIn("已完整恢复 7 个编译阶段 APK，独立重编 0 个", summary.read_text())

    def test_previous_exact_checkpoint_survives_expanded_partial_inputs(self):
        self.receipt["leaves"][self.target]["assets"] = "b" * 64
        self.receipt["exact_inputs"] = {k: self.receipt[k] for k in ("partial_key", "leaves")}
        self.receipt.update(partial_key="e" * 64, leaves={self.target: {"assets": "f" * 64, "packages": self.names}})
        os.environ.update(PACKAGES_KEY=os.environ["PRIOR_PACKAGES_KEY"], PARTIAL_KEY=self.receipt["partial_key"])
        self.write_receipt()
        with patch.object(checkpoint, "rebuild_leaves", side_effect=AssertionError("unexpected rebuild")):
            checkpoint.restore(self.tree, self.f.archive)
        self.receipt["exact_inputs"]["leaves"][self.target]["assets"] = "f" * 64
        self.write_receipt()
        with self.assertRaisesRegex(ValueError, "receipt changed"):
            checkpoint.restore(self.tree, self.f.archive)

    def prepare_version_change(self, prior="1.0-r1"):
        self.receipt["leaves"][self.target].update(version=prior, assets="b" * 64)
        self.write_receipt()
        os.environ["PACKAGES_KEY"] = os.environ["PRIOR_PACKAGES_KEY"]
        self.f.run_step("baseline")
        checkpoint.save(self.tree, self.f.archive, self.f.temp / ".terry-package-baseline.json")
        os.environ["PACKAGES_KEY"] = "c" * 64
        self.receipt["leaves"][self.target].update(version="1.1-r2", assets="d" * 64)
        self.write_receipt()

    def test_explicit_version_bump_rebuilds_app_and_translation_only(self):
        self.prepare_version_change()

        def updated(args, **kwargs):
            result = self.make(args, **kwargs)
            if args[0] == "make" and args[-2].endswith("/compile"):
                (self.apks / "luci-app-demo-1.0-r1.apk").rename(self.apks / "luci-app-demo-1.1-r2.apk")
            return result

        with patch.object(subprocess, "run", side_effect=updated):
            self.assertTrue(checkpoint.try_restore(self.tree, self.f.archive, partial=True))
        self.assertEqual(self.make_calls, [self.target + "/clean", self.target + "/compile"])
        current = checkpoint.apk_inventory(self.tree)
        self.assertEqual({a["name"]: a["version"] for a in current.values() if a["name"] in self.names},
                         dict(zip(self.names, ["1.1-r2", "1.0-r1"])))
        for p, old in self.old_inventory.items():
            if old["name"] not in self.names:
                self.assertEqual(old, current[p])
        self.assertIn("new", (self.apks / "luci-i18n-demo-zh-cn-1.0-r1.apk").read_text())

    def test_signed_git_versions_allow_only_the_expected_app_and_translation(self):
        leaf = self.receipt["leaves"].pop(self.target)
        self.app_origin = "feeds/luci/applications/luci-app-demo"
        directory = self.root / self.app_origin
        directory.mkdir(parents=True)
        self.target = "package/feeds/luci/luci-app-demo"
        link = self.root / self.target
        link.parent.mkdir(parents=True)
        link.symlink_to(directory)
        self.receipt["leaves"][self.target] = leaf
        versions = dict(zip(self.names, ["26.350.10000~abcfabc", "26.345.50001~fede123"]))
        leaf.update(git_versions=versions)

        def rename_outputs():
            for name, version in versions.items():
                (self.apks / f"{name}-1.0-r1.apk").rename(self.apks / f"{name}-{version}.apk")

        rename_outputs()
        self.write_receipt()
        os.environ["PACKAGES_KEY"] = os.environ["PRIOR_PACKAGES_KEY"]
        self.f.run_step("baseline")
        checkpoint.save(self.tree, self.f.archive, self.f.temp / ".terry-package-baseline.json")
        os.environ["PACKAGES_KEY"] = "c" * 64
        versions[self.names[1]] = "26.351.10000~bafcdef"
        leaf["assets"] = "e" * 64
        self.write_receipt()

        def rebuild(args, **kwargs):
            result = self.make(args, **kwargs)
            if args[0] == "make" and args[-2].endswith("/compile"):
                rename_outputs()
            return result

        with patch.object(subprocess, "run", side_effect=rebuild):
            self.assertTrue(checkpoint.try_restore(self.tree, self.f.archive, partial=True))
        current = checkpoint.apk_inventory(self.tree)
        self.assertEqual({p["name"]: p["version"] for p in current.values() if p["name"] in self.names}, versions)
        del versions[self.names[0]]
        self.write_receipt()
        with self.assertRaisesRegex(ValueError, "generated LuCI"):
            checkpoint.source_receipt(self.tree)

    def test_stale_rebuilt_version_fails(self):
        self.prepare_version_change()
        with patch.object(subprocess, "run", side_effect=self.make), self.assertRaisesRegex(ValueError, "unexpected package version"):
            checkpoint.try_restore(self.tree, self.f.archive, partial=True)

    def test_inconsistent_prior_version_falls_back_before_merge(self):
        self.prepare_version_change(prior="1.0-r9")
        marker = self.apks / "root-retained-2.0-r5.apk"
        marker.write_bytes(b"fresh")
        with patch.object(checkpoint, "rebuild_leaves") as rebuild:
            self.assertFalse(checkpoint.try_restore(self.tree, self.f.archive, partial=True))
            rebuild.assert_not_called()
        self.assertEqual(marker.read_bytes(), b"fresh")

    def prepare_xray(self, arch="x86_64"):
        self.xray_arch = arch
        source = self.root / "feeds/packages/net/xray-core"
        source.mkdir(parents=True)
        link = self.root / checkpoint.XRAY
        link.parent.mkdir(parents=True)
        link.symlink_to(source, target_is_directory=True)
        with (self.root / ".config").open("a") as out:
            print("CONFIG_PACKAGE_xray-core=y", file=out)
        self.receipt["leaves"][self.target]["assets"] = "b" * 64
        self.receipt["leaves"][checkpoint.XRAY] = {"packages": ["xray-core"], "version": "2.1.1-r1", "assets": "e" * 64}
        self.write_receipt()
        os.environ["PACKAGES_KEY"] = os.environ["PRIOR_PACKAGES_KEY"]
        self.f.run_step("baseline")
        (self.apks / "xray-core-2.1.1-r1.apk").write_bytes(b"old static core")
        (self.pkginfo / "xray-core.default.install").write_text("xray-core\n")
        checkpoint.save(self.tree, self.f.archive, self.f.temp / ".terry-package-baseline.json")
        os.environ["PACKAGES_KEY"] = "c" * 64
        self.receipt["leaves"][checkpoint.XRAY].update(version="2.1.2-r1", assets="f" * 64)
        self.write_receipt()

    def test_static_xray_update_keeps_all_other_packages(self):
        self.prepare_xray()

        def make(args, **kwargs):
            if args[0] != "make":
                return self.real_run(args, **kwargs)
            self.assertIn("NO_DEPS=1", args)
            self.make_calls.append(args[-2])
            self.assertFalse((self.apks / "xray-core-2.1.1-r1.apk").exists())
            if args[-2].endswith("/compile"):
                (self.apks / "xray-core-2.1.2-r1.apk").write_bytes(b"new static core")
                (self.pkginfo / "xray-core.default.install").write_text("xray-core\n")

        with patch.object(subprocess, "run", side_effect=make):
            self.assertTrue(checkpoint.try_restore(self.tree, self.f.archive, partial=True))
        self.assertEqual(self.make_calls, [checkpoint.XRAY + "/clean", checkpoint.XRAY + "/compile"])
        current = checkpoint.apk_inventory(self.tree)
        self.assertEqual({p: r for p, r in current.items() if r["name"] != "xray-core"}, self.old_inventory)

    def test_wrong_prior_xray_arch_rejects_candidate_before_merge(self):
        self.prepare_xray(arch="noarch")
        with patch.object(checkpoint, "rebuild_leaves") as rebuild:
            self.assertFalse(checkpoint.try_restore(self.tree, self.f.archive, partial=True))
            rebuild.assert_not_called()

    def test_public_partial_rebuild_keeps_checkpoint_secret_out_of_build_tools(self):
        key = "d7" * 32
        os.environ.update(GITHUB_REPOSITORY_VISIBILITY="public", PACKAGE_CHECKPOINT_KEY=key,
                          PACKAGES_KEY=os.environ["PRIOR_PACKAGES_KEY"])
        self.receipt["leaves"][self.target]["assets"] = "b" * 64
        self.write_receipt()
        checkpoint.save(self.tree, self.f.archive, self.f.temp / ".terry-package-baseline.json")
        self.assertNotIn("PACKAGE_CHECKPOINT_KEY", os.environ)
        os.environ.update(PACKAGE_CHECKPOINT_KEY=key, PACKAGES_KEY="c" * 64)
        self.receipt["leaves"][self.target]["assets"] = "d" * 64
        self.write_receipt()
        with patch.object(subprocess, "run", side_effect=self.make):
            checkpoint.restore(self.tree, self.f.archive, partial=True)
        self.assertNotIn("PACKAGE_CHECKPOINT_KEY", os.environ)
        self.assertEqual(self.make_calls, [self.target + "/clean", self.target + "/compile"])

    def test_refresh_preserves_the_clean_delta_and_next_build_uses_exact_encrypted_checkpoint(self):
        # A package host tool and a removal must still be in the new delta.
        tool = self.root / "staging_dir/host/bin/apk"
        removed = self.root / "staging_dir/host/bin/removed"
        tool.unlink()
        removed.write_text("from clean compiler")
        baseline = self.f.temp / ".terry-package-baseline.json"
        self.receipt["exact_inputs"] = {"partial_key": "f" * 64, "leaves": {}}
        self.write_receipt()
        material = json.dumps(["f" * 64, {}],
                              sort_keys=True, separators=(",", ":"))
        new_key = hashlib.sha256(material.encode()).hexdigest()
        self.f.env.update(PACKAGES_KEY=new_key, PARTIAL_KEY=self.receipt["partial_key"],
                          GITHUB_RUN_ID="456", GITHUB_RUN_ATTEMPT="2")
        self.f.run_step("baseline")
        os.environ.update(self.f.env)
        with patch.object(subprocess, "run", side_effect=self.make):
            self.assertTrue(checkpoint.try_restore(self.tree, self.f.archive, partial=True))
        self.assertEqual(self.make_calls, [self.target + "/clean", self.target + "/compile"])
        refreshed = self.f.temp / "refreshed.tar.zst"
        key = "d7" * 32
        os.environ.update(GITHUB_REPOSITORY_VISIBILITY="public", PACKAGE_CHECKPOINT_KEY=key)
        checkpoint.save(self.tree, refreshed, baseline, refresh=True)
        self.assertNotIn("PACKAGE_CHECKPOINT_KEY", os.environ)
        self.assertNotEqual(refreshed.read_bytes()[:4], b"\x28\xb5\x2f\xfd")
        tool.unlink()
        removed.write_text("from another compiler restore")
        self.write_apks("stale")
        os.environ.update(PACKAGE_CHECKPOINT_KEY=key, PRIOR_RUN_ID="456", PRIOR_ATTEMPT="2", GITHUB_RUN_ID="789")
        with patch.object(checkpoint, "rebuild_leaves", side_effect=AssertionError("unexpected repeat build")):
            self.assertTrue(checkpoint.try_restore(self.tree, refreshed, partial=False))
        self.assertEqual(tool.read_text(), "staging_dir/host/bin/apk")
        self.assertFalse(removed.exists())
        for name in self.names:
            self.assertEqual((self.apks / (name + "-1.0-r1.apk")).read_text(), "new " + name)

    def test_refresh_refuses_changed_inputs_and_unsigned_downgrade(self):
        material = json.dumps([self.receipt["partial_key"], self.receipt["leaves"]],
                              sort_keys=True, separators=(",", ":"))
        self.f.env["PACKAGES_KEY"] = os.environ["PACKAGES_KEY"] = hashlib.sha256(material.encode()).hexdigest()
        self.f.run_step("baseline")
        baseline = self.f.temp / ".terry-package-baseline.json"
        refreshed = self.f.temp / "refreshed.tar.zst"
        with patch.object(checkpoint, "apk_inventory", side_effect=ValueError("unsupported APK")):
            with self.assertRaisesRegex(ValueError, "unsupported APK"):
                checkpoint.save(self.tree, refreshed, baseline, refresh=True)
        self.receipt["leaves"][self.target]["assets"] = "e" * 64
        self.write_receipt()
        with self.assertRaisesRegex(ValueError, "full package key"):
            checkpoint.save(self.tree, refreshed, baseline, refresh=True)
        self.assertFalse(refreshed.exists())

    def test_refresh_rejects_modified_partial_inputs_even_when_legacy_key_is_unchanged(self):
        self.receipt["exact_inputs"] = {"partial_key": "f" * 64, "leaves": {}}
        self.write_receipt()
        material = json.dumps(["f" * 64, {}], separators=(",", ":"))
        self.f.env["PACKAGES_KEY"] = os.environ["PACKAGES_KEY"] = hashlib.sha256(material.encode()).hexdigest()
        self.f.run_step("baseline")
        self.receipt["leaves"][self.target]["assets"] = "e" * 64
        self.write_receipt()
        refreshed = self.f.temp / "refreshed.tar.zst"
        with self.assertRaisesRegex(ValueError, "receipt changed"):
            checkpoint.save(self.tree, refreshed, self.f.temp / ".terry-package-baseline.json", refresh=True)
        self.assertFalse(refreshed.exists())

    def test_changed_recipe_owner_rejects_partial_archive_before_merge(self):
        target = self.root / self.target
        moved = target.with_name("luci-app-new-owner")
        target.rename(moved)
        target.symlink_to(moved, target_is_directory=True)
        marker = self.apks / "root-retained-2.0-r5.apk"
        marker.write_bytes(b"clean tree")
        with patch.object(checkpoint, "rebuild_leaves") as rebuild:
            self.assertFalse(checkpoint.try_restore(self.tree, self.f.archive, partial=True))
            rebuild.assert_not_called()
        self.assertEqual(marker.read_bytes(), b"clean tree")
        self.assertIn("unexpected APKs", Path(self.f.env["GITHUB_STEP_SUMMARY"]).read_text())

    def test_unexpected_rebuilt_apks_remain_fatal_after_merge(self):
        with patch.object(subprocess, "run", side_effect=self.make), \
                patch.object(checkpoint, "apk_inventory", return_value={}), \
                self.assertRaisesRegex(ValueError, "unexpected APKs"):
            checkpoint.try_restore(self.tree, self.f.archive, partial=True)
        self.assertEqual(self.make_calls, [self.target + "/clean", self.target + "/compile"])

    def test_partial_make_failure_does_not_fall_back_after_merge(self):
        def fail_make(args, **kwargs):
            if args[0] == "make":
                raise subprocess.CalledProcessError(2, args)
            return self.real_run(args, **kwargs)

        with patch.object(subprocess, "run", side_effect=fail_make), self.assertRaises(subprocess.CalledProcessError):
            checkpoint.try_restore(self.tree, self.f.archive, partial=True)

    def test_incompatible_inputs_kernel_and_unexpected_rebuild(self):
        original = self.receipt["partial_key"]
        self.receipt["partial_key"] = "f" * 64
        self.write_receipt()
        with self.assertRaisesRegex(ValueError, "Incompatible package inputs"):
            checkpoint.restore(self.tree, self.f.archive, partial=True)
        self.receipt["partial_key"] = original
        self.write_receipt()
        abi = self.root / self.f.kernel / ".vermagic"
        abi.write_text("new ABI")
        with self.assertRaisesRegex(ValueError, "kernel ABI"):
            checkpoint.restore(self.tree, self.f.archive, partial=True)
        abi.write_text(".vermagic")
        self.damage_other_package = True
        with patch.object(subprocess, "run", side_effect=self.make), self.assertRaisesRegex(ValueError, "outside"):
            checkpoint.restore(self.tree, self.f.archive, partial=True)

    def test_invalid_signature_or_apk_fails_before_merge(self):
        raw = self.real_output(["zstd", "-dc", self.f.archive])
        with tarfile.open(fileobj=io.BytesIO(raw)) as tar:
            header = json.load(tar.extractfile(checkpoint.HEADER))
            apk = tar.getmember("bin/targets/x86/64/packages/root-retained-2.0-r5.apk")
        sig = header["signature"].encode()
        changes = [raw.replace(sig, (b"1" if sig[:1] == b"0" else b"0") + sig[1:], 1),
                   raw[:apk.offset_data] + bytes([raw[apk.offset_data] ^ 1]) + raw[apk.offset_data + 1:]]
        marker = self.apks / "root-retained-2.0-r5.apk"
        marker.write_bytes(b"fresh")
        for i, damaged in enumerate(changes):
            corrupt = self.f.temp / ("corrupt-" + str(i))
            corrupt.write_bytes(self.real_output(["zstd", "-qc"], input=damaged))
            with self.assertRaises((subprocess.CalledProcessError, ValueError)):
                checkpoint.restore(self.tree, corrupt, partial=True)
            self.assertEqual(marker.read_bytes(), b"fresh")

    def test_exact_checkpoint_survives_unavailable_apk_metadata(self):
        # Keep the exact identity; make ADB decoding unavailable only while producing.
        os.environ["PACKAGES_KEY"] = os.environ["PRIOR_PACKAGES_KEY"]
        self.f.run_step("baseline")
        with patch.object(checkpoint, "apk_inventory", side_effect=ValueError("unsupported APK")):
            checkpoint.save(self.tree, self.f.archive, self.f.temp / ".terry-package-baseline.json")
        with (self.root / ".config").open("a") as f:
            print("# CONFIG_PACKAGE_unused is not set", file=f)
        checkpoint.restore(self.tree, self.f.archive)
        with (self.root / ".config").open("a") as f:
            print("CONFIG_PACKAGE_unused=y", file=f)
        with self.assertRaisesRegex(ValueError, "effective package configuration"):
            checkpoint.restore(self.tree, self.f.archive)
        os.environ["PACKAGES_KEY"] = "c" * 64
        with self.assertRaisesRegex(ValueError, "APK inventory"):
            checkpoint.restore(self.tree, self.f.archive, partial=True)


if __name__ == "__main__":
    unittest.main()
