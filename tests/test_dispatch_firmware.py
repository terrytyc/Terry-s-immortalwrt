"""Exercise Codex dispatch offline, including an ambiguous POST response."""
import json
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest

sys.path.append(str(Path.home() / ".local/lib/terry-pyyaml"))  # Non-root setup-cloud.sh.
import yaml


SCRIPT = Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/scripts/dispatch_firmware.py"
SHA = "abc12345" * 5
REPO = "terrytyc/Terry-s-immortalwrt"
FAKE_GH = r'''#!/usr/bin/python3 -I
import json, os, sys
from pathlib import Path

with open("calls", "a") as stream:
    print(json.dumps([sys.argv[1:], json.load(sys.stdin)]), file=stream)
assert os.environ["GH_TOKEN"] == "fixture-login"
assert not any(v == "fixture-private" for v in os.environ.values())
print("fixture-debug", file=sys.stderr)
print(Path("response").read_text())
sys.exit(int(Path("status").read_text()))
'''


class DispatchTest(unittest.TestCase):
    def invoke(self, *args, response='{"workflow_run_id":123}', status=0):
        with tempfile.TemporaryDirectory() as tmp:
            gh = Path(tmp, "gh")
            gh.write_text(FAKE_GH)
            gh.chmod(0o700)
            calls = Path(tmp, "calls")
            calls.touch()
            Path(tmp, "response").write_text(response)
            Path(tmp, "status").write_text(str(status))
            env = dict.fromkeys(("ID_RSA", "VPS_SSH", "VPS_SSH_PASSPHRASE", "GH_DEBUG", "GH_HOST",
                                 "PPPOE_USERNAME", "PPPOE_PASSWORD", "PPPOE_CREDENTIALS"), "fixture-private")
            env.update(PATH=tmp, GH_TOKEN="fixture-login")
            result = subprocess.run([sys.executable, "-I", SCRIPT, *args], cwd=tmp, env=env,
                                    capture_output=True, text=True, timeout=5)
            self.calls = [json.loads(line) for line in calls.read_text().splitlines()]
            self.assertNotIn("fixture-", result.stdout + result.stderr)
            return result

    def test_request_only_contains_pinned_main(self):
        result = self.invoke(SHA)
        self.assertEqual(result.returncode, 0)
        self.assertEqual(result.stdout.strip(), f"https://github.com/{REPO}/actions/runs/123")
        self.assertEqual(result.stderr, "")
        self.assertEqual(self.calls, [[
            ["api", "--hostname", "github.com", "--method", "POST",
             f"repos/{REPO}/actions/workflows/build-router.yml/dispatches",
             "-H", "X-GitHub-Api-Version: 2026-03-10", "--input", "-"],
            {"ref": "main", "inputs": {"expected_sha": SHA}},
        ]])

    def test_cloud_preflight_runs_only_the_offline_workflow(self):
        result = self.invoke("--check", SHA)
        self.assertEqual(result.returncode, 0)
        [(args, body)] = self.calls
        self.assertIn(f"repos/{REPO}/actions/workflows/check-fixes.yml/dispatches", args)
        self.assertEqual(body, {"ref": "main", "inputs": {"preflight_sha": SHA}})

    def test_reused_offline_job_cannot_reenter_standalone_preflight(self):
        workflows = Path(__file__).resolve().parents[1] / ".github/workflows"

        def load(name):
            return yaml.load((workflows / name).read_text(), Loader=yaml.BaseLoader)

        checks = load("check-fixes.yml")
        build = load("build-router.yml")
        fields = set(checks["on"]["workflow_dispatch"]["inputs"])
        self.assertEqual(fields, {"preflight_sha"})
        self.assertTrue(fields.isdisjoint(build["on"]["workflow_dispatch"]["inputs"]))
        for caller in (build, load("prebuild.yml")):
            job = caller["jobs"]["check-fixes"]
            self.assertEqual(job["uses"], "./.github/workflows/check-fixes.yml")
            self.assertNotIn("secrets", job)

        # Reusable workflows see the original dispatch event, including its inputs.
        step, = (s for s in checks["jobs"]["offline"]["steps"] if "PACKAGE_CHECKPOINT_KEY" in s.get("env", {}))
        self.assertEqual(step["if"], "github.event_name == 'workflow_dispatch' && github.event.inputs.preflight_sha != ''")
        self.assertEqual(step["env"]["EXPECTED_SHA"], "${{ github.event.inputs.preflight_sha }}")
        for args, expected in (((SHA,), ""), (("--check", SHA), SHA)):
            self.assertEqual(self.invoke(*args).returncode, 0)
            self.assertEqual(self.calls[0][1]["inputs"].get("preflight_sha", ""), expected)

    def test_unpinned_or_extra_arguments_never_reach_github(self):
        for args in ((), ("--check",), ("--check", "main"), ("--other", SHA), ("main",), (SHA[:-1],), (SHA.upper(),), (SHA, "fixture-private")):
            result = self.invoke(*args)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(self.calls, [])

    def test_ambiguous_or_failed_request_never_retried(self):
        for response, status in [('{"workflow_run_id":123}', 1), ("fixture-private", 0),
                                 ("null", 0), ("{}", 0), ('{"workflow_run_id":true}', 0),
                                 ('{"workflow_run_id":0}', 0), ('{"workflow_run_id":"fixture-private"}', 0)]:
            result = self.invoke(SHA, response=response, status=status)
            self.assertNotEqual(result.returncode, 0)
            self.assertEqual(result.stdout, "")
            self.assertIn("不要自动重试", result.stderr)
            self.assertEqual(len(self.calls), 1)


if __name__ == "__main__":
    unittest.main()
