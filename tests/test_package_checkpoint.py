import importlib.util
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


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
                        GITHUB_REPOSITORY_VISIBILITY="private", PACKAGES_KEY="a" * 64,
                        GITHUB_SHA="b" * 40, GITHUB_RUN_ID="123", GITHUB_RUN_ATTEMPT="1",
                        PRIOR_SHA="b" * 40, PRIOR_RUN_ID="123", PRIOR_ATTEMPT="1")
        self.env.pop("PACKAGE_CHECKPOINT_KEY", None)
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

    def test_public_archive_authenticates_before_restoring_signing_material(self):
        self.env["GITHUB_REPOSITORY_VISIBILITY"] = "public"
        self.run_step("baseline")
        self.compile()
        self.write("key-build", "usign secret")
        self.write("key-build.pub", "usign public")
        self.write("key-build.ucert", "usign cert")
        self.env["PACKAGE_CHECKPOINT_KEY"] = "a1" * 32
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
        self.env["GITHUB_REPOSITORY_VISIBILITY"] = "public"
        self.run_step("save", self.archive, success=False)
        self.env["GITHUB_REPOSITORY_VISIBILITY"] = "private"
        self.write("files/etc/uci-defaults/99-terry-pppoe-local", "test data")
        self.run_step("save", self.archive, success=False)
        self.assertFalse(self.archive.exists())


if __name__ == "__main__":
    unittest.main()
