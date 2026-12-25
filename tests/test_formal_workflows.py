"""Check both manual entry points and the boundary between download and delivery."""
import os
from pathlib import Path
import shutil
import subprocess
import tempfile
import textwrap
import unittest

import test_package_checkpoint as fixtures
from test_prebuild_packages import PACK, ROOT, STEPS, run_step
from test_resolve_checkpoint import resolver


class FormalWorkflowTest(unittest.TestCase):
    def test_direct_and_router_dispatch_share_one_lock(self):
        direct = (ROOT / ".github/workflows/build.yml").read_text()
        router = (ROOT / ".github/workflows/build-router.yml").read_text()
        self.assertIn("  workflow_dispatch:", direct)
        self.assertIn("  workflow_call:", direct)
        self.assertIn("uses: ./.github/workflows/build.yml", router)
        self.assertNotIn("concurrency:", router)
        self.assertIn("\nconcurrency:\n  group: immortalwrt-formal-build\n  cancel-in-progress: false\n",
                      direct.split("\njobs:")[0])

    def test_summary_reports_only_the_provisioning_state_on_both_backends(self):
        step = "Link the firmware bundle"
        self.assertIn("github.event.inputs.pppoe_username != ''", STEPS[step])
        with tempfile.TemporaryDirectory() as directory:
            summary = Path(directory, "summary")
            env = dict(PATH=os.environ["PATH"], FIRMWARE_NAME="image", GITHUB_STEP_SUMMARY=str(summary),
                       GITHUB_SERVER_URL="https://github.com", GITHUB_REPOSITORY="test/repo",
                       GITHUB_RUN_ID="10", GITHUB_RUN_ATTEMPT="2")
            for path in ("releases/tag/terry-ci-firmware-10-2", "actions/runs/10/artifacts/23"):
                for state, label in (("true", "已预置本次"), ("false", "未预置")):
                    with self.subTest(path=path, state=state):
                        summary.write_text("")
                        url = "https://github.com/test/repo/" + path
                        result = run_step(step, directory, env | dict(PROVISIONED=state, DOWNLOAD_URL=url))
                        self.assertEqual(result.returncode, 0, result.stderr)
                        self.assertIn(f"]({url})（{label} PPPoE 账号和密码）", summary.read_text())

    def test_only_exit_75_can_mark_previous_attempt_for_retry(self):
        assembly = (ROOT / ".github/actions/assemble-firmware/action.yml").read_text()
        select = assembly.split("    - name: Select and verify published stable APKs\n")[1].split("\n    - name:")[0]
        script = textwrap.dedent(select.split("run: |\n")[1])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            (root / "scripts/prefer-stable-apks.py").write_text(
                'import os, sys\nsys.exit(int(os.environ["STATUS"]))\n')
            envfile = root / "environment"
            for status in (0, 1, 75):
                envfile.write_text("")
                env = dict(PATH=os.environ["PATH"], GITHUB_ENV=str(envfile), STATUS=str(status), SOURCE_DIR=directory,
                           GITHUB_STEP_SUMMARY=str(root / "summary"))
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=root, env=env,
                                        capture_output=True, timeout=5)
                self.assertEqual(result.returncode, status)
                self.assertEqual(envfile.read_text(), "TERRY_APK_TRANSFER_FAILED=true\n" if status == 75 else "")
        marker = STEPS[resolver.RETRY_MARKER]
        for guard in ("failure()", "steps.delivery.outcome == 'failure'", "env.TERRY_APK_TRANSFER_FAILED == 'true'",
                      "steps.save.outcome == 'success'", "steps.save.outputs.ref != ''"):
            self.assertIn(guard, marker)

    @unittest.skipUnless(shutil.which("zstd"), "zstd CLI is required")
    def test_same_run_retry_seals_a_fresh_receipt_before_provisioning(self):
        self.assertIn("steps.packages.outputs.run-id == github.run_id", STEPS[resolver.RETRY_BASELINE])
        self.assertLess(list(STEPS).index(resolver.RETRY_BASELINE), list(STEPS).index("Restore the compiled packages"))
        self.assertIn("steps.resume.outcome == 'success' && steps.exact.outputs.restored == 'true'", STEPS[PACK])
        fixture = fixtures.PackageCheckpointTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.env.update(GITHUB_EVENT_NAME="workflow_dispatch", GITHUB_REPOSITORY_VISIBILITY="public",
                           PACKAGE_CHECKPOINT_KEY="ab" * 32, SAVE_MODE="save")
        original = fixture.temp / "original"
        shutil.copytree(fixture.root, original)
        fixture.compile()
        previous = fixture.temp / "first.zst"
        fixture.run_step("save", previous)
        fixture.root.rename(fixture.temp / "failed-attempt")
        original.rename(fixture.root)
        fixture.env["GITHUB_RUN_ATTEMPT"] = "2"
        fixture.run_step("baseline")
        fixture.run_step("try-restore", previous)
        self.assertIn("restored=true", Path(fixture.env["GITHUB_OUTPUT"]).read_text())
        result = run_step(PACK, ROOT, fixture.env)
        self.assertEqual(result.returncode, 0, result.stderr)
        fixture.run_step("restore", fixture.archive, success=False)
        fixture.env["PRIOR_ATTEMPT"] = "2"
        fixture.run_step("restore", fixture.archive)


if __name__ == "__main__":
    unittest.main()
