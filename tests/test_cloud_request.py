import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/cloud-request.sh"
REPO = "terrytyc/Terry-s-immortalwrt"
SHA = "a" * 40
BUILD = "refs/heads/codex-cloud/request-firmware"
CHECK = "refs/heads/codex-cloud/check-firmware"
MOCK_GH = r"""#!/bin/bash
echo "$*" >> calls
case "$*" in
  *"/runs?branch=main&event=workflow_dispatch"*)
    if [[ -n "$ACTIVE" && "$2" == */"$ACTIVE"/runs\?* ]]; then echo https://github.com/example/runs/17; fi ;;
  *"/git/ref/heads/main "*) echo "${MAIN_SHA:-$GITHUB_SHA}" ;;
  *"/git/ref/${GITHUB_REF#refs/} "*) echo "${REF_SHA:-$GITHUB_SHA}" ;;
  "api --method POST "*) echo "${RUN_ID-42}"; exit "${POST_STATUS:-0}" ;;
  *) exit 90 ;;
esac
"""


class CloudRequestTest(unittest.TestCase):
    def invoke(self, success=True, **overrides):
        with tempfile.TemporaryDirectory() as tmp:
            gh = Path(tmp, "gh")
            gh.write_text(MOCK_GH)
            gh.chmod(0o755)
            calls = Path(tmp, "calls")
            calls.touch()
            env = dict(PATH=f"{tmp}:/usr/bin:/bin", GITHUB_STEP_SUMMARY="summary",
                       GITHUB_REPOSITORY=REPO, GITHUB_REPOSITORY_ID="1489333502",
                       GITHUB_ACTOR_ID="62924565", GITHUB_EVENT_NAME="create",
                       GITHUB_RUN_ATTEMPT="1", GITHUB_REF=BUILD, GITHUB_SHA=SHA)
            result = subprocess.run(["bash", SCRIPT], cwd=tmp, env=env | overrides,
                                    text=True, capture_output=True, timeout=5)
            self.assertEqual(result.returncode == 0, success, result.stdout + result.stderr)
            self.calls = calls.read_text().splitlines()
            self.posts = [call for call in self.calls if "POST" in call]
            return result.stdout

    def test_dispatch_one_matching_workflow(self):
        for branch, workflow in [(CHECK, "check-fixes.yml"), (BUILD, "build.yml")]:
            with self.subTest(branch=branch):
                self.assertIn(f"https://github.com/{REPO}/actions/runs/42", self.invoke(GITHUB_REF=branch))
                self.assertEqual(len(self.posts), 1)
                post = self.posts[0]
                self.assertIn(f"repos/{REPO}/actions/workflows/{workflow}/dispatches ", post)
                fields = ["ref=main"] + ([f"inputs[expected_sha]={SHA}"] if branch == BUILD else [])
                self.assertEqual([part.split()[0] for part in post.split(" -f ")[1:]], fields)

    def test_unauthorized_or_replayed_event_never_calls_github(self):
        for key, value in dict(GITHUB_ACTOR_ID="100", GITHUB_REPOSITORY_ID="1",
                               GITHUB_REPOSITORY="other/fork", GITHUB_RUN_ATTEMPT="2",
                               GITHUB_EVENT_NAME="push", GITHUB_REF=BUILD + "-other").items():
            with self.subTest(key=key):
                self.invoke(False, **{key: value})
                self.assertEqual(self.calls, [])

    def test_changed_commit_stops_dispatch(self):
        for key in ("MAIN_SHA", "REF_SHA"):
            with self.subTest(key=key):
                self.invoke(False, **{key: "b" * 40})
                self.assertEqual(self.posts, [])

    def test_reuse_active_build_from_either_entry(self):
        for workflow in ("build.yml", "build-router.yml"):
            with self.subTest(workflow=workflow):
                self.assertIn("/runs/17", self.invoke(ACTIVE=workflow))
                self.assertEqual(self.posts, [])

    def test_ambiguous_post_never_retried(self):
        for args in (dict(RUN_ID=""), dict(RUN_ID="null"), dict(POST_STATUS="1")):
            with self.subTest(args=args):
                self.invoke(False, **args)
                self.assertEqual(len(self.posts), 1)


if __name__ == "__main__":
    unittest.main()
