import importlib.util
import os
from datetime import datetime, timedelta, timezone
from pathlib import Path
import subprocess
import tempfile
import unittest
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "scripts" / "cleanup-release-storage.py"
spec = importlib.util.spec_from_file_location("cleanup_storage", path)
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)
NOW = datetime(2026, 12, 11, tzinfo=timezone.utc)
SHA = "a" * 40


def release(stage="firmware", days=32, draft=False):
    tag = ("terry-ci-firmware-17-2" if stage == "firmware" else "terry-ci-checkpoint-" + stage + "-17-2-" + "a" * 64)
    if stage == "packages":
        tag += "-" + "b" * 64
    created = NOW - timedelta(days=days)
    return {"id": 57, "name": tag, "tag_name": tag, "prerelease": True, "draft": draft, "target_commitish": SHA,
            "author": {"login": "github-actions[bot]", "type": "Bot", "id": 41898282},
            "created_at": created.isoformat(), "published_at": None if draft else (created + timedelta(minutes=5)).isoformat(),
            "body": f"terry-ci-private-payload-v1 repo={storage.REPO} run=17 attempt=2 sha={SHA} tag={tag}"}


def origin(record):
    created = datetime.fromisoformat(record["created_at"])
    return {"id": 17, "run_attempt": 2, "head_sha": SHA, "status": "completed", "repository": {"id": 123},
            "event": "workflow_dispatch", "head_branch": "main",
            "head_repository": {"id": 123}, "run_started_at": (created - timedelta(minutes=2)).isoformat(),
            "updated_at": (created + timedelta(hours=1)).isoformat()}


class CleanupTest(unittest.TestCase):
    def test_exact_retention_windows(self):
        for stage, days in storage.DAYS.items():
            for draft in (True, False):
                r = release(stage, days, draft)
                stamp = datetime.fromisoformat(r["published_at"] or r["created_at"])
                self.assertIsNone(storage.expired(r, stamp + timedelta(days=days, seconds=-1)))
                self.assertIsNotNone(storage.expired(r, stamp + timedelta(days=days)))

    def test_wrong_bot_identity_marker_tag_and_release_type_are_preserved(self):
        for update in ({"prerelease": False}, {"draft": None}, {"published_at": None}, {"name": "custom"},
                       {"body": "user notes"}, {"target_commitish": "main"}, {"created_at": "bad"},
                       {"author": {"login": "github-actions[bot]", "id": 123, "type": "Bot"}},
                       {"tag_name": "terry-ci-checkpoint-packages-17-2-" + "a" * 64},
                       {"tag_name": "terry-ci-firmware-17-2-" + "b" * 64}):
            with self.subTest(update=update):
                self.assertIsNone(storage.expired(dict(release(), **update), NOW))
        r = release(draft=True)
        self.assertIsNone(storage.expired(dict(r, published_at=r["created_at"]), NOW))

    def simulate(self, r, run=None, changes=None, latest=None, *, tag_exists=True):
        run = origin(r) if run is None else run
        tag = r["tag_name"]
        ref = {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": SHA}}
        if changes:
            ref.update(changes)
        actions = []

        def api(path, *, method="GET", missing_ok=False):
            if method == "DELETE":
                self.assertEqual(path, "/releases/57")
                actions.append("release")
                return
            if path == "/releases/57":
                return r if latest is None else latest
            if path == "/actions/runs/17/attempts/2":
                return run
            self.assertEqual(path, "/git/ref/tags/" + tag)
            return ref if tag_exists else None

        with patch.object(storage, "api", side_effect=api), patch.object(storage, "delete_tag", side_effect=lambda t, s: actions.append((t, s))):
            storage.cleanup([r], 123, NOW)
        return actions

    def test_drafts_and_published_releases(self):
        ordinary = release()
        expected = (ordinary["tag_name"], SHA)
        self.assertEqual(self.simulate(ordinary), [expected, "release"])
        current = dict(ordinary, body=ordinary["body"].replace("terry-ci-private-payload-v1", "terry-ci-payload-v1"))
        self.assertEqual(self.simulate(current), [expected, "release"])
        self.assertEqual(self.simulate(dict(ordinary, immutable=True)), ["release", expected])
        self.assertEqual(self.simulate(release("source", 3, draft=True), tag_exists=False), ["release"])

    def test_edited_release_moved_tag_or_wrong_run_are_preserved(self):
        r = release()
        self.assertEqual(self.simulate(r, latest=dict(r, body="edited by project")), [])
        self.assertEqual(self.simulate(r, changes={"object": {"type": "tag", "sha": SHA}}), [])
        self.assertEqual(self.simulate(r, changes={"object": {"type": "commit", "sha": "c" * 40}}), [])
        for fields in ({"id": 18}, {"run_attempt": 1}, {"head_sha": "f" * 40}, {"repository": {"id": 42}},
                       {"head_repository": {"id": 42}}, {"status": "in_progress"},
                       {"event": "pull_request"}, {"head_branch": "feature"},
                       {"updated_at": (NOW - timedelta(days=40)).isoformat()}, {"run_started_at": NOW.isoformat()}):
            self.assertEqual(self.simulate(r, run=dict(origin(r), **fields)), [])

    def test_public_repository_cleanup_and_foreign_repository_rejection(self):
        with patch.dict(os.environ, {"GITHUB_REPOSITORY": "elsewhere/fork"}), patch.object(storage, "api") as api:
            with self.assertRaises(ValueError):
                storage.main()
            api.assert_not_called()
        repo = {"id": 123, "private": False, "full_name": storage.REPO}
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "api", side_effect=[repo, []]) as api:
            storage.main()
            self.assertEqual(api.call_count, 2)
        with patch.dict(os.environ, env), patch.object(storage, "api", return_value=dict(repo, id=124)) as api:
            with self.assertRaises(ValueError):
                storage.main()
            api.assert_called_once_with()

    def test_atomic_tag_lease_preserves_concurrent_replacement(self):
        # Redirect the production HTTPS URL to an isolated bare repository; no network traffic.
        with tempfile.TemporaryDirectory() as temp:
            root = Path(temp)
            remote = root / "remote.git"
            work = root / "work"
            subprocess.run(["git", "init", "-q", "--bare", remote], check=True)
            subprocess.run(["git", "init", "-q", work], check=True)
            git = ["git", "-C", str(work)]
            for key, value in (("user.name", "QA"), ("user.email", "qa@example.invalid"), ("commit.gpgSign", "false"),
                               ("url." + remote.as_uri() + ".insteadOf", "https://github.com/" + storage.REPO + ".git")):
                subprocess.run([*git, "config", key, value], check=True)
            tag = "terry-ci-firmware-17-2"
            ref = "refs/tags/" + tag
            def commit():
                subprocess.run([*git, "commit", "-qm", "test", "--allow-empty"], check=True)
                return subprocess.check_output([*git, "rev-parse", "HEAD"], text=True).strip()
            old = commit()
            new = commit()
            subprocess.run([*git, "push", "-q", str(remote), new + ":" + ref], check=True)
            with patch.dict(os.environ, {"GIT_DIR": str(work / ".git"), "GIT_ALLOW_PROTOCOL": "file"}):
                with self.assertRaises(subprocess.CalledProcessError):
                    storage.delete_tag(tag, old)
                self.assertEqual(subprocess.check_output(["git", "ls-remote", str(remote), ref], text=True).split()[0], new)
                storage.delete_tag(tag, new)
                self.assertEqual(subprocess.check_output(["git", "ls-remote", str(remote), ref]), b"")


if __name__ == "__main__":
    unittest.main()
