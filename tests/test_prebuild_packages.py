"""Run the scheduled package checks offline, without assembly or a GitHub runner."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest

import test_package_checkpoint as fixtures


ROOT = Path(__file__).resolve().parents[1]
WORKFLOW = (ROOT / ".github/workflows/firmware.yml").read_text()
STEPS = dict(step.split("\n", 1) for step in WORKFLOW.split("\n      - name: ")[1:])
CHECK = "Validate the precompiled packages"
PACK = "Pack the compiled packages before provisioning"
SAVE = "Save the compiled packages checkpoint"


def run_step(name, cwd, env):
    script = textwrap.dedent(STEPS[name].split("        run: |\n", 1)[1])
    return subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=cwd, env=env,
                          capture_output=True, text=True, timeout=30)


class PrebuildPackagesTest(unittest.TestCase):
    def test_only_manual_dispatch_can_prepare_or_deliver_images(self):
        self.assertNotIn("PPPOE", WORKFLOW)
        self.assertIn("if: github.event_name == 'schedule'", STEPS[CHECK])
        checkpoint = list(STEPS).index(CHECK)
        self.assertLess(list(STEPS).index(SAVE), checkpoint)
        for index, (name, step) in enumerate(STEPS.items()):
            if "scripts/intel-microcode.py" in step or index > checkpoint:
                self.assertIn("if: github.event_name == 'workflow_dispatch'", step, name)
        for name in ("Record the compiler tree before building packages", PACK, SAVE):
            self.assertIn("continue-on-error: ${{ github.event_name == 'workflow_dispatch' }}", STEPS[name])

    @unittest.skipUnless(shutil.which("zstd"), "zstd CLI is required")
    def test_authenticate_new_archive_before_upload(self):
        fixture = fixtures.PackageCheckpointTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.compile()
        env = dict(fixture.env, GITHUB_EVENT_NAME="schedule", SAVE_MODE="save",
                   GITHUB_REPOSITORY_VISIBILITY="public", PACKAGE_CHECKPOINT_KEY="a1" * 32,
                   GITHUB_RUN_ID="456", GITHUB_RUN_ATTEMPT="2")
        result = run_step(PACK, ROOT, env)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertIn("package files from run 456.", result.stdout)
        env["PACKAGE_CHECKPOINT_KEY"] = ""
        self.assertNotEqual(run_step(PACK, ROOT, env).returncode, 0)

    def test_validation_needs_exact_reuse_or_saved_checkpoint_and_solver_success(self):
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "scripts").mkdir()
            # Stand in for the signed, network-dependent APK selector. Exercise the actual step shell.
            (root / "scripts/prefer-stable-apks.py").write_text(
                "import os, pathlib, sys\n"
                "assert 'PACKAGE_CHECKPOINT_KEY' not in os.environ\n"
                "pathlib.Path(sys.argv[1], '.terry-apk-origins.json').write_text(os.environ['REPORT'])\n"
                "sys.exit(int(os.environ.get('EXIT', 0)))\n")
            base = dict(PATH=os.environ["PATH"], SOURCE_DIR=tmp, GITHUB_STEP_SUMMARY=str(root / "summary"),
                        EXACT="false", SAVED="success", SAVED_REF="saved", REPORT='{"packages":[{}]}')
            for success, overrides in (
                (True, {}), (True, dict(EXACT="true", SAVED="skipped", SAVED_REF="")),
                (False, dict(SAVED="failure")), (False, dict(SAVED="skipped")),
                (False, dict(SAVED_REF="")), (False, dict(EXIT="75")),
                (False, dict(REPORT='{"packages":[]}')), (False, dict(REPORT='{"packages":"invalid"}')),
            ):
                with self.subTest(overrides=overrides):
                    result = run_step(CHECK, root, base | overrides)
                    self.assertEqual(result.returncode == 0, success, result.stderr)


if __name__ == "__main__":
    unittest.main()
