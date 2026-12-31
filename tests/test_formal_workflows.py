"""Check the single manual entry point and the boundary between download and delivery."""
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
    def test_only_router_dispatch_enters_the_formal_build(self):
        workflows = ROOT / ".github/workflows"
        self.assertFalse((workflows / "build.yml").exists())
        router = (workflows / "build-router.yml").read_text()
        self.assertIn("  workflow_dispatch:", router)
        self.assertNotIn("  workflow_call:", router)
        cleanup = (workflows / "cleanup-storage.yml").read_text()
        name = router.splitlines()[0].removeprefix("name: ")
        self.assertIn(f'workflows: ["{name}"]', cleanup)
        preflight = router.split("  check-request:", 1)[1].split("  check-fixes:", 1)[0]
        self.assertIn("run: python3 scripts/provision-pppoe.py --check", preflight)
        self.assertIn("needs: [check-request, check-fixes]", router.split("  toolchain:", 1)[1].split("  rust:", 1)[0])
        self.assertIn("\nconcurrency:\n  group: immortalwrt-formal-build\n  cancel-in-progress: false\n",
                      router.split("\njobs:")[0])
        self.assertIn("\npermissions:\n  contents: read\n", router.split("\njobs:")[0])
        for stage in ("toolchain", "rust", "firmware"):
            job = router.split(f"\n  {stage}:\n")[1].split("\n\n", 1)[0]
            self.assertIn("permissions:\n      actions: read\n      contents: write", job)
            self.assertIn(f"uses: ./.github/workflows/{stage}.yml", job)
            self.assertEqual("secrets.PACKAGE_CHECKPOINT_KEY" in job, stage == "firmware")

    def test_direct_cloud_preflight_only_accepts_pinned_main_and_valid_settings(self):
        workflow = (ROOT / ".github/workflows/check-fixes.yml").read_text()
        step = workflow.split("      - name: Check the pinned cloud build settings")[1].split("      - name:")[0]
        self.assertIn("github.event_name == 'workflow_dispatch' && inputs.expected_sha != ''", step)
        self.assertNotIn("uses: ./.github/workflows/build", workflow)
        shell = textwrap.dedent(step.split("run: |\n")[1])
        with tempfile.TemporaryDirectory() as tmp:
            event = Path(tmp, "event.json")
            event.write_text('{"inputs":{}}')
            env = dict(GITHUB_REPOSITORY_ID="1489333502", GITHUB_ACTOR_ID="62924565",
                       GITHUB_REF="refs/heads/main", GITHUB_SHA="a" * 40, EXPECTED_SHA="a" * 40,
                       GITHUB_EVENT_PATH=str(event), PACKAGE_CHECKPOINT_KEY="b" * 64)
            for override in ({}, dict(GITHUB_SHA="c" * 40), dict(GITHUB_REF="refs/heads/topic"),
                             dict(GITHUB_ACTOR_ID="0"), dict(GITHUB_REPOSITORY_ID="1"), dict(PACKAGE_CHECKPOINT_KEY="")):
                result = subprocess.run(["bash", "-eo", "pipefail", "-c", shell], cwd=ROOT, env=env | override,
                                        capture_output=True)
                self.assertEqual(result.returncode == 0, not override)
                self.assertNotIn(b"b" * 64, result.stdout + result.stderr)

    def test_formal_and_scheduled_preflight_refuse_invalid_package_keys(self):
        label = "      - name: Check package checkpoint encryption is configured"
        for file in ("build-router", "prebuild"):
            workflow = (ROOT / f".github/workflows/{file}.yml").read_text()
            block = workflow.split(label)[1].split("\n\n", 1)[0]
            self.assertIn("secrets.PACKAGE_CHECKPOINT_KEY", block)
            self.assertLess(workflow.index(label), workflow.index("  check-fixes:"))
            shell = textwrap.dedent(block.split("run: |\n")[1])
            for value in ("", "1" * 63, "G" * 64, "aF" * 32, "1" * 65):
                process = subprocess.run(["bash", "-eo", "pipefail", "-c", shell],
                                         env=dict(PACKAGE_CHECKPOINT_KEY=value), capture_output=True)
                self.assertEqual(process.returncode == 0, value == "aF" * 32)
                if value:
                    self.assertNotIn(value.encode(), process.stdout + process.stderr)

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

    def test_retry_report_distinguishes_current_build_and_previous_attempt(self):
        report = STEPS["Compare verified components with the previous firmware"]
        for stage in ("base", "rust"):
            ref = f"fromJSON(inputs.{stage}-ref)"
            self.assertIn(f"{stage.upper()}_REUSED: " + "${{ " +
                          f"{ref}.run != github.run_id || {ref}.attempt != github.run_attempt", report)
            self.assertIn(f"{stage.upper()}_SOURCE_ATTEMPT: " + "${{ " +
                          f"{ref}.run == github.run_id && {ref}.attempt != github.run_attempt && {ref}.attempt || ''", report)

    def test_only_exit_75_can_mark_previous_attempt_for_retry(self):
        assembly = (ROOT / ".github/actions/assemble-firmware/action.yml").read_text()
        select = assembly.split("    - name: Select and verify published stable APKs and PassWall Geo data\n")[1].split("\n    - name:")[0]
        script = textwrap.dedent(select.split("run: |\n")[1])
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            (root / "scripts").mkdir()
            for kind, path in (("APK", "prefer-stable-apks"), ("Geo", "passwall_geodata")):
                (root / f"scripts/{path}.py").write_text(
                    f'import os, sys\nprint("{kind}")\nsys.exit(int(os.environ["{kind}"]))\n')
            envfile = root / "environment"
            for kind in ("APK", "Geo"):
                for status in (0, 1, 75):
                    envfile.write_text("")
                    env = dict(PATH=os.environ["PATH"], GITHUB_ENV=str(envfile), SOURCE_DIR=directory,
                               RUNNER_TEMP=directory, GITHUB_STEP_SUMMARY=str(root / "summary"), APK="0", Geo="0")
                    env[kind] = str(status)
                    result = subprocess.run(["bash", "-eo", "pipefail", "-c", script], cwd=root, env=env,
                                            capture_output=True, text=True, timeout=5)
                    self.assertEqual(result.returncode, status)
                    self.assertEqual("Geo" in result.stdout, not (kind == "APK" and status))
                    self.assertEqual(envfile.read_text(), f"TERRY_TRANSFER_FAILED={kind}\n" if status == 75 else "")
        marker = STEPS[resolver.RETRY_MARKER]
        [(record, inputs)] = [(name, step) for name, step in STEPS.items() if name.startswith("Retry inputs ")]
        self.assertIn("source ${{ fromJSON(inputs.source-ref).backend }}/${{ fromJSON(inputs.source-ref).id }}", record)
        self.assertIn("steps.exact.outputs.restored == 'true'", record)
        self.assertIn("(steps.rebuilt.outputs.restored == 'true' && "
                      "(steps.save.outcome != 'success' || steps.save.outputs.ref == ''))", record)
        self.assertIn("format('{0}/{1}', steps.packages.outputs.backend, steps.packages.outputs.packages-id)", record)
        self.assertNotIn("steps.save", inputs)
        for guard in ("failure()", "steps.delivery.outcome == 'failure'",
                      "(env.TERRY_TRANSFER_FAILED == 'APK' || env.TERRY_TRANSFER_FAILED == 'Geo')"):
            self.assertIn(guard, inputs)
            self.assertIn(guard, marker)
        for guard in ("steps.save.outcome == 'success'", "steps.save.outputs.ref != ''"):
            self.assertIn(guard, marker)

    @unittest.skipUnless(shutil.which("zstd"), "zstd CLI is required")
    def test_same_run_retry_seals_a_fresh_receipt_before_provisioning(self):
        self.assertIn("steps.packages.outputs.run-id == github.run_id", STEPS[resolver.RETRY_BASELINE])
        self.assertIn("steps.packages.outputs.download-retry == 'true'", STEPS[resolver.RETRY_BASELINE])
        self.assertLess(list(STEPS).index(resolver.RETRY_BASELINE), list(STEPS).index("Restore the compiled packages"))
        self.assertIn("steps.resume.outcome == 'success' && steps.exact.outputs.restored == 'true'", STEPS[PACK])
        fixture = fixtures.PackageCheckpointTest()
        fixture.setUp()
        self.addCleanup(fixture.doCleanups)
        fixture.env.update(GITHUB_EVENT_NAME="workflow_dispatch",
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
