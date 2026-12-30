"""Exercise the runner script with synthetic df readings and no privileged commands."""
import os
from pathlib import Path
import subprocess
import tempfile
import textwrap
import unittest


ACTION = Path(__file__).resolve().parents[1] / ".github/actions/runner-setup/action.yml"
SHELL = textwrap.dedent(ACTION.read_text().split("      run: |\n", 1)[1])


class RunnerSpace(unittest.TestCase):
    def simulate(self, readings, *, hosted=True, event="workflow_dispatch", success=True):
        with tempfile.TemporaryDirectory() as tmp:
            space = Path(tmp, "free")
            space.write_text("".join(str(gib * 1024**3) + "\n" for gib in readings))
            # Never execute a real sudo, rm, docker or package manager.
            env = dict(PATH=tmp, GITHUB_REPOSITORY_ID="1489333502", GITHUB_REF="refs/heads/main",
                       GITHUB_WORKSPACE=tmp, GITHUB_STEP_SUMMARY="summary", GITHUB_ENV="result",
                       GITHUB_JOB="firmware", GITHUB_EVENT_NAME=event,
                       RUNNER_ENVIRONMENT="github-hosted" if hosted else "self-hosted")
            mocks = """
                exec 3<free
                df() { read -r size <&3 && echo "  $size"; }
                tail() { read -r line && echo "$line"; }
                nproc() { echo 4; }
                sudo() { echo "$*" >> calls; }
                docker() { exit 87; }
                google-chrome() { echo chrome >> calls; }
            """
            r = subprocess.run(["/bin/bash", "-eo", "pipefail", "-c", mocks + SHELL], cwd=tmp, env=env,
                               capture_output=True, timeout=5, text=True)
            self.assertEqual(r.returncode == 0, success, r.stderr)
            self.assertEqual(Path(tmp, "result").exists(), success)
            return Path(tmp, "calls").read_text()

    def test_sufficient_space_skips_pruning(self):
        calls = self.simulate([30, 25])
        self.assertNotIn("rm -rf", calls)
        self.assertNotIn("docker", calls)
        self.assertIn("chrome", calls)

    def test_check_after_install_and_stop_as_soon_as_possible(self):
        calls = self.simulate([26, 24, 28])
        self.assertLess(calls.index("apt-get install"), calls.index("rm -rf"))
        self.assertNotIn("docker", calls)
        calls = self.simulate([15, 26, 24, 27])
        self.assertEqual(calls.count("/usr/local/lib/android"), 1)
        self.assertIn("docker image prune", calls)
        self.assertNotIn("/opt/microsoft", calls)

    def test_keep_chrome_and_fail_on_persistent_shortage(self):
        calls = self.simulate([15, 17, 18, 29, 27])
        self.assertIn("/opt/microsoft", calls)
        self.assertNotIn("/opt/google/chrome", calls)
        self.assertIn("/opt/google/chrome", self.simulate([15, 17, 18, 20, 19], event="schedule", success=False))
        self.assertNotIn("rm -rf", self.simulate([24, 23], hosted=False, success=False))
