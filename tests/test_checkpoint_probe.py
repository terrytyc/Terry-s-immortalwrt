"""Execute the composite probe's shell with isolated transfer and restore fixtures."""

import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


ROOT = Path(__file__).resolve().parents[1] / ".github"
ACTION = (ROOT / "actions/restore-state/action.yml").read_text()


class CheckpointProbe(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        scripts = self.root / "scripts"
        scripts.mkdir()
        (scripts / "release-payload.py").write_text('import os, sys\nsys.exit(int(os.environ["DOWNLOAD"]))\n')
        (scripts / "stage-state.sh").write_text('touch restored\nexit "$RESTORE"\n')
        self.output = self.root / "output"

    def step(self, name, mode, **values):
        block = ACTION.split(f"    - id: {name}\n")[1].split("\n    - ", 1)[0]
        shell = textwrap.dedent(block.split("      run: |\n", 1)[1])
        self.output.write_text("")
        env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=str(self.root), GITHUB_OUTPUT=str(self.output),
                   GITHUB_STEP_SUMMARY=str(self.root / "summary"), MODE=mode, RELEASE_ID="31",
                   **({"STAGE": "llvm", "REF_STAGE": "llvm"} | values))
        result = subprocess.run(["bash", "-eo", "pipefail", "-c", shell], cwd=self.root, env=env,
                                capture_output=True, timeout=5)
        return result.returncode, self.output.read_text().strip()

    def test_download_only_converts_explicit_probe_rejection(self):
        for mode in ("apply", "probe"):
            for rc in ("0", "1", "65", "75"):
                with self.subTest(mode=mode, rc=rc):
                    result = self.step("release", mode, DOWNLOAD=rc)
                    self.assertEqual(result, (0, "rejected=true") if mode == "probe" and rc == "65" else (int(rc), ""))
        self.assertEqual(self.step("restore", "probe", REJECTED="true", RESTORE="0"), (0, "restored=false"))
        self.assertFalse((self.root / "restored").exists())

    def test_restore_fails_closed_on_io_errors_and_apply(self):
        for mode in ("apply", "probe"):
            for rc in ("0", "1", "2", "65", "75"):
                with self.subTest(mode=mode, rc=rc):
                    result = self.step("restore", mode, REJECTED="", RESTORE=rc)
                    if rc == "0":
                        self.assertEqual(result, (0, "restored=true"))
                    elif rc == "65" and mode == "probe":
                        self.assertEqual(result, (0, "restored=false"))
                    else:
                        self.assertEqual(result, (int(rc), ""))

    def test_only_verified_probe_skips_download_and_extraction(self):
        for stage in ("toolchain", "rust"):
            vars = dict(STAGE=stage, REF_STAGE=stage, MANIFEST="sha256:" + "a" * 64)
            self.assertEqual(self.step("release", "probe", DOWNLOAD="0", **vars), (0, "verified=true"))
            self.assertEqual(self.step("release", "probe", DOWNLOAD="65", **vars), (0, "rejected=true"))
            self.assertEqual(self.step("release", "probe", DOWNLOAD="75", **vars), (75, ""))
            self.assertEqual(self.step("release", "apply", DOWNLOAD="0", **vars), (0, ""))
            self.assertEqual(self.step("restore", "probe", VERIFIED="true", RESTORE="1", **vars),
                             (0, "restored=true"))
            self.assertFalse((self.root / "restored").exists())
            self.assertEqual(self.step("restore", "apply", VERIFIED="true", RESTORE="1", **vars), (1, ""))
            (self.root / "restored").unlink()

    def test_compilers_use_probe_outputs_and_never_ignore_probe_failure(self):
        self.assertIn("value: ${{ steps.restore.outputs.restored }}", ACTION)
        self.assertNotIn("continue-on-error", ACTION)
        for name, ids in (("toolchain", ("base",)), ("rust", ("rust", "llvm"))):
            workflow = (ROOT / f"workflows/{name}.yml").read_text()
            self.assertNotIn("continue-on-error", workflow)
            for step in ids:
                self.assertIn(f"steps.{step}.outputs.restored == 'true'", workflow)
                self.assertNotIn(f"steps.{step}.outcome", workflow)
        self.assertIn("value: ${{ jobs.llvm.outputs.llvm-status }}", workflow)
        self.assertIn("steps.llvm.outputs.restored == 'true' && 'reused' || "
                      "steps.save.outcome == 'success' && 'built' || 'skipped'", workflow)


if __name__ == "__main__":
    unittest.main()
