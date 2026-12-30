import json
import subprocess
import tempfile
import unittest
from pathlib import Path


SCRIPT = Path(__file__).resolve().parents[1] / "scripts/cloud-request.sh"
CLEANUP = SCRIPT.with_name("cleanup-cloud-request.sh")
REPO = "terrytyc/Terry-s-immortalwrt"
SHA = "a" * 40
BUILD = "refs/heads/codex-cloud/request-firmware"
CHECK = "refs/heads/codex-cloud/check-firmware"
MOCK_GH = r"""#!/bin/bash
echo "$*" >> calls
case "$*" in
  *"/runs?branch=main&event=workflow_dispatch"*)
    [[ "$2" == */runs\?branch=main\&event=workflow_dispatch\&status=*\&per_page=1 ]] || exit 91
    [[ "$3" == --jq ]] || exit 92
    if [[ "$2" == */"$ACTIVE"/runs\?*\&status="$STATE"\&* ]]; then
      jq -r "$4" <<< "$LIST_RESPONSE" || exit 93
      exit "${LIST_STATUS:-0}"
    fi
    jq -r "$4" <<< '{"total_count":0,"workflow_runs":[]}' ;;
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
                       LIST_RESPONSE='{"total_count":1,"workflow_runs":[{"id":17}]}',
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
            for state in ("requested", "waiting", "pending", "queued", "in_progress"):
                with self.subTest(workflow=workflow, state=state):
                    # A re-run may be older than the first 100 dispatches.
                    self.assertIn(f"https://github.com/{REPO}/actions/runs/17",
                                  self.invoke(ACTIVE=workflow, STATE=state))
                    self.assertEqual(self.posts, [])

    def test_failed_or_ambiguous_active_listing_stops_before_dispatch(self):
        for args in (dict(LIST_STATUS="1"), dict(LIST_RESPONSE='{"total_count":1,"workflow_runs":[]}'),
                     dict(LIST_RESPONSE="{}"), dict(LIST_RESPONSE="")):
            with self.subTest(args=args):
                self.invoke(False, ACTIVE="build-router.yml", STATE="in_progress", **args)
                self.assertEqual(self.posts, [])

    def test_ambiguous_post_never_retried(self):
        for args in (dict(RUN_ID=""), dict(RUN_ID="null"), dict(POST_STATUS="1")):
            with self.subTest(args=args):
                self.invoke(False, **args)
                self.assertEqual(len(self.posts), 1)


class RequestCleanupTest(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.env = dict(PATH=f"{self.root}:/usr/bin:/bin", GIT_ALLOW_PROTOCOL="file",
                        GITHUB_REPOSITORY=REPO, GITHUB_REPOSITORY_ID="1489333502",
                        GITHUB_REF="refs/heads/main", GITHUB_RUN_ATTEMPT="1",
                        GITHUB_EVENT_NAME="workflow_run", GITHUB_EVENT_PATH="event.json")
        self.git("init", "-q", "-b", "main")
        self.git("init", "-q", "--bare", "remote.git")
        self.git("remote", "add", "origin", "remote.git")
        self.git("config", "user.name", "QA")
        self.git("config", "user.email", "qa@example.invalid")
        self.git("commit", "--allow-empty", "-qm", "original request")
        self.sha = self.git("rev-parse", "HEAD")
        self.git("commit", "--allow-empty", "-qm", "advance main")
        self.main = self.git("rev-parse", "HEAD")
        self.git("push", "-q", "origin", "main", self.sha + ":" + BUILD, self.sha + ":" + CHECK)
        gh = self.root / "gh"
        gh.write_text(r"""#!/bin/bash
set -eu
[[ "$1" == api && "$2" == "repos/$GITHUB_REPOSITORY/actions/workflows/cloud-request.yml/runs?event=create&branch=$BRANCH&per_page=1" ]]
if [[ -n "${RACE:-}" ]]; then git --git-dir=remote.git update-ref "refs/heads/$BRANCH" "$RACE"; fi
printf '%s\t1\t%s\n' "$LATEST" "$SHA"
""")
        gh.chmod(0o755)

    def git(self, *args):
        return subprocess.check_output(["git", *args], cwd=self.root, env=self.env, text=True).strip()

    def cleanup(self, ref=BUILD, latest="17", race="", **updates):
        branch = ref.removeprefix("refs/heads/")
        run = dict(id=17, run_attempt=1, path=".github/workflows/cloud-request.yml", event="create",
                   head_branch=branch, head_sha=self.sha, display_title="Codex Cloud · " + ref,
                   actor={"id": 62924565}, head_repository={"id": 1489333502},
                   status="completed", conclusion="failure")
        (self.root / "event.json").write_text(json.dumps({"workflow_run": run | updates}))
        result = subprocess.run(["bash", CLEANUP], cwd=self.root, capture_output=True, timeout=5,
                                env=self.env | dict(BRANCH=branch, LATEST=latest, SHA=self.sha, RACE=race))
        self.assertEqual(result.returncode == 0, not race, result.stderr)
        return self.git("ls-remote", "--heads", "origin", ref).split("\t")[0]

    def test_failed_pin_after_main_advance_and_cancelled_request(self):
        self.assertEqual(self.cleanup(), "")
        self.assertEqual(self.cleanup(), "")  # Already removed by the original job.
        self.assertEqual(self.cleanup(CHECK, conclusion="cancelled"), "")
        self.assertEqual(self.git("ls-remote", "origin", "refs/heads/main").split("\t")[0], self.main)

    def test_preserves_recreated_moved_or_unrelated_request(self):
        for update in (dict(latest="18"), dict(run_attempt=2), dict(actor={"id": 1}),
                       dict(head_repository={"id": 1}), dict(event="push"), dict(conclusion="success"),
                       dict(display_title="Codex Cloud · refs/tags/codex-cloud/request-firmware")):
            with self.subTest(update=update):
                self.assertEqual(self.cleanup(**update), self.sha)
        self.assertEqual(self.cleanup(race=self.main), self.main)
        self.assertEqual(self.cleanup(), self.main)


if __name__ == "__main__":
    unittest.main()
