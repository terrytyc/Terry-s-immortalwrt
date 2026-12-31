import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "package-checkpoint.py"
spec = importlib.util.spec_from_file_location("package_checkpoint", SCRIPT)
checkpoint = importlib.util.module_from_spec(spec)
spec.loader.exec_module(checkpoint)


@unittest.skipUnless(shutil.which("zstd"), "zstd CLI is required")
class PackageCheckpointTest(unittest.TestCase):
    def setUp(self):
        self.scratch = tempfile.TemporaryDirectory()
        self.addCleanup(self.scratch.cleanup)
        self.temp = Path(self.scratch.name)
        self.root = self.temp / "source"
        self.archive = self.temp / "state.tar.zst"
        self.target = "staging_dir/target-x86_64_musl/"
        self.kernel = "build_dir/target-x86_64_musl/linux-x86_64/linux-6.12.103/"
        self.env = dict(os.environ, SOURCE_DIR=str(self.root), RUNNER_TEMP=str(self.temp),
                        PACKAGE_CHECKPOINT_KEY="a1" * 32, PACKAGES_KEY="a" * 64,
                        GITHUB_SHA="b" * 40, GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1",
                        PRIOR_SHA="b" * 40, PRIOR_RUN_ID="123", PRIOR_ATTEMPT="1")
        self.env.pop("PARTIAL_KEY", None)
        self.env["GITHUB_STEP_SUMMARY"] = str(self.temp / "fixture-summary")
        self.env["GITHUB_OUTPUT"] = str(self.temp / "fixture-output")
        self.write(".config", "CONFIG_USE_APK=y\nCONFIG_SIGNED_PACKAGES=y\n")
        self.write(".terry-source-versions", "stable")
        self.write("staging_dir/host/bin/unchanged", "original host tool")
        self.write("staging_dir/host/bin/removed", "old host tool")
        for name in (".config", ".vermagic", "Module.symvers"):
            self.write(self.kernel + name, name)
        (self.root / self.target).mkdir(parents=True)
        self.run_step("baseline")

    def write(self, name, text):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(text)

    def compile(self):
        (self.root / "staging_dir/host/bin/removed").unlink()
        for name in ("public-key.pem", "private-key.pem", "staging_dir/host/bin/apk",
                     "staging_dir/hostpkg/lib/libapk.so.3", "id_rsa", "dl/secret", self.kernel + "new.o"):
            self.write(name, name)
        for name in ("base-files.version", "libc.version", "kernel.version", "stamp/.package_compile",
                     "pkginfo/base-files.default.install", "image/grub2/boot.img", "image/grub2/gpt-core.img",
                     "image/grub2/bootx64.efi", "root-x86/boot/microcode.bin", "root-x86/lib/modules/oaf.ko"):
            self.write(self.target + name, name)
        for name in ("kernel", "base-files", "libc", "kmod-oaf"):
            self.write("bin/targets/x86/64/packages/" + name + "-1.apk", name)

    def run_step(self, *args, success=True):
        p = subprocess.run([sys.executable, str(SCRIPT), *args], env=self.env, capture_output=True, text=True)
        self.assertEqual(p.returncode == 0, success, p.stdout + p.stderr)
        return p.stdout + p.stderr

    def test_round_trip_and_rollback_on_invalid_input(self):
        self.compile()
        self.run_step("save", self.archive)
        for name in ["staging_dir/host/bin/apk", "private-key.pem", "staging_dir/hostpkg/lib/libapk.so.3",
                     self.kernel + "new.o", "id_rsa", "dl/secret"]:
            (self.root / name).unlink()
        self.write("staging_dir/host/bin/unchanged", "from independently restored base")
        self.write("staging_dir/host/bin/removed", "from base")
        self.write("bin/targets/x86/64/packages/extra-1.apk", "stale")
        self.env["PRIOR_ATTEMPT"] = "2"
        self.run_step("restore", self.archive, success=False)
        self.env["PRIOR_ATTEMPT"] = "1"
        self.write(self.kernel + "/.vermagic", "different ABI")
        self.run_step("restore", self.archive, success=False)
        self.write(self.kernel + "/.vermagic", ".vermagic")
        damaged = self.temp / "bad.tar.zst"
        damaged.write_bytes(self.archive.read_bytes()[:-4])
        self.run_step("restore", damaged, success=False)
        self.assertFalse((self.root / "private-key.pem").exists())
        self.assertTrue((self.root / "staging_dir/host/bin/removed").exists())
        self.run_step("restore", self.archive)
        for name in ("staging_dir/host/bin/apk", "staging_dir/hostpkg/lib/libapk.so.3", self.kernel + "new.o", "private-key.pem"):
            self.assertEqual((self.root / name).read_text(), name)
        self.assertEqual((self.root / "staging_dir/host/bin/unchanged").read_text(), "from independently restored base")
        for name in ("id_rsa", "dl/secret", "staging_dir/host/bin/removed", "bin/targets/x86/64/packages/extra-1.apk"):
            self.assertFalse((self.root / name).exists(), name)

    def test_archive_authenticates_before_restoring_signing_material(self):
        self.compile()
        self.write("key-build", "usign secret")
        self.write("key-build.pub", "usign public")
        self.write("key-build.ucert", "usign cert")
        self.run_step("save", self.archive)
        sealed = self.archive.read_bytes()
        self.assertNotEqual(sealed[:4], b"\x28\xb5\x2f\xfd")
        self.run_step("save", self.archive)
        self.assertNotEqual(sealed[:12], self.archive.read_bytes()[:12])
        for name in ("private-key.pem", "key-build"):
            (self.root / name).unlink()
        self.env["PACKAGE_CHECKPOINT_KEY"] = "b2" * 32
        self.assertIn("authentication failed", self.run_step("restore", self.archive, success=False))
        self.env["PACKAGE_CHECKPOINT_KEY"] = "a1" * 32
        self.archive.write_bytes(sealed[:-1] + bytes([sealed[-1] ^ 1]))
        self.assertIn("authentication failed", self.run_step("restore", self.archive, success=False))
        for name in ("private-key.pem", "key-build"):
            self.assertFalse((self.root / name).exists())
        self.archive.write_bytes(sealed)
        self.run_step("restore", self.archive)
        self.assertEqual((self.root / "private-key.pem").read_text(), "private-key.pem")
        self.assertEqual((self.root / "key-build").read_text(), "usign secret")

    def test_rejects_missing_artifacts_missing_secret_or_provisioned_builds(self):
        self.compile()
        grub = self.target + "image/grub2/bootx64.efi"
        (self.root / grub).unlink()
        self.run_step("save", self.archive, success=False)
        self.write(grub, "efi")
        with patch.dict(self.env, GITHUB_REPOSITORY_VISIBILITY="private"):
            del self.env["PACKAGE_CHECKPOINT_KEY"]
            self.assertIn("checkpoint secret", self.run_step("save", self.archive, success=False))
        self.write("files/etc/uci-defaults/99-terry-pppoe-local", "test data")
        self.run_step("save", self.archive, success=False)
        self.assertFalse(self.archive.exists())

    def test_workflow_only_allows_fallback_for_rejected_candidate_before_merge(self):
        self.compile()
        self.run_step("save", self.archive)
        result, summary = self.temp / "outputs", self.temp / "summary"
        self.env.update(GITHUB_OUTPUT=str(result), GITHUB_STEP_SUMMARY=str(summary))
        self.write("staging_dir/host/bin/apk", "clean tool")
        self.write(self.kernel + ".vermagic", "different ABI")
        self.run_step("try-restore", self.archive)
        self.assertEqual(result.read_text(), "restored=false\n")
        self.assertIn("kernel ABI", summary.read_text(encoding="utf-8"))
        self.assertEqual((self.root / "staging_dir/host/bin/apk").read_text(), "clean tool")
        result.unlink()
        self.write(self.kernel + ".vermagic", ".vermagic")
        for mode in ("try-restore", "try-restore-partial"):
            with self.subTest(mode=mode):
                self.run_step(mode, self.temp / "not-downloaded", success=False)
                with patch.dict(self.env, GITHUB_REPOSITORY_VISIBILITY="private"):
                    del self.env["PACKAGE_CHECKPOINT_KEY"]
                    self.assertIn("checkpoint secret", self.run_step(mode, self.archive, success=False))
                self.assertFalse(result.exists())
                self.assertEqual((self.root / "staging_dir/host/bin/apk").read_text(), "clean tool")
        self.run_step("try-restore", self.archive)
        self.assertEqual(result.read_text(), "restored=true\n")
        self.assertEqual((self.root / "staging_dir/host/bin/apk").read_text(), "staging_dir/host/bin/apk")

    def test_incomplete_archive_falls_back_before_any_merge(self):
        self.compile()
        (self.root / self.target / "image/grub2/bootx64.efi").unlink()
        # Simulate an older producer that did not require the EFI file.
        with patch.dict(os.environ, self.env, clear=True):
            tree = checkpoint.Tree()
            with patch.object(tree, "check_complete"):
                checkpoint.save(tree, self.archive, self.temp / ".terry-package-baseline.json")
        self.write("staging_dir/host/bin/apk", "clean tool")
        self.write("staging_dir/host/bin/removed", "from base")
        self.run_step("try-restore", self.archive)
        self.assertEqual(Path(self.env["GITHUB_OUTPUT"]).read_text(), "restored=false\n")
        self.assertIn("EFI boot files", Path(self.env["GITHUB_STEP_SUMMARY"]).read_text())
        self.assertEqual((self.root / "staging_dir/host/bin/apk").read_text(), "clean tool")
        self.assertEqual((self.root / "staging_dir/host/bin/removed").read_text(), "from base")

    def test_disk_space_and_merge_errors_are_fatal(self):
        self.compile()
        self.run_step("save", self.archive)
        with patch.dict(os.environ, self.env, clear=True):
            tree = checkpoint.Tree()
            with patch.object(checkpoint.shutil, "disk_usage") as disk:
                disk.return_value.free = 0
                with self.assertRaisesRegex(ValueError, "Insufficient space"):
                    checkpoint.try_restore(tree, self.archive, partial=False)
            os.environ["PACKAGE_CHECKPOINT_KEY"] = self.env["PACKAGE_CHECKPOINT_KEY"]
            with patch.object(checkpoint.os, "replace", side_effect=OSError("failed to merge")):
                with self.assertRaisesRegex(OSError, "failed to merge"):
                    checkpoint.try_restore(tree, self.archive, partial=False)


if __name__ == "__main__":
    unittest.main()
