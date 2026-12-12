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
            storage.cleanup([r], 123, NOW, {("release", r["id"])} if tag.startswith("terry-ci-firmware-") else set())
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
        idle = {"total_count": 0}
        with patch.dict(os.environ, env), patch.object(storage, "api", side_effect=[repo, idle, idle, [], {"artifacts": []}]) as api:
            storage.main()
            self.assertEqual(api.call_count, 5)
        with patch.dict(os.environ, env), patch.object(storage, "api", side_effect=[repo, {"total_count": 1}]) as api:
            storage.main()
            self.assertEqual(api.call_count, 2)
        with patch.dict(os.environ, env), patch.object(storage, "api", return_value=dict(repo, id=124)) as api:
            with self.assertRaises(ValueError):
                storage.main()
            api.assert_called_once_with()

    def firmware(self, number, days):
        r = release(days=days)
        tag = f"terry-ci-firmware-{number}-2"
        r.update(id=100 + number, name=tag, tag_name=tag,
                 body=r["body"].replace("run=17 ", f"run={number} ").replace("terry-ci-firmware-17-2", tag))
        name = f"immortalwrt-x86-64-uefi-2026-12-10-{number}-attempt-2"
        r["assets"] = [{"name": n, "uploader": {"id": 41898282}, "state": "uploaded",
                        "size": 123, "digest": "sha256:" + "a" * 64} for n in ("manifest.json", name + ".zip")]
        a = {"id": 200 + number, "expired": False, "digest": "sha256:" + "b" * 64, "size_in_bytes": 456,
             "name": name, "created_at": r["created_at"], "workflow_run": {
                 "id": number, "head_sha": SHA, "head_branch": "main", "repository_id": 123, "head_repository_id": 123}}
        run = dict(origin(r), id=number, run_number=number, conclusion="success", path=".github/workflows/build-router.yml")
        return r, a, run

    def test_new_and_rollback_versions_survive_across_backends(self):
        old, previous, new, other = [self.firmware(i, days) for i, days in [(1, 84), (2, 37), (3, 10), (4, 1)]]
        def api(path, **kwargs):
            if path.startswith("/git/ref/"):
                return {"object": {"type": "commit", "sha": SHA}}
            return (old, previous, new, other)[int(path.split("/")[3]) - 1][2]
        with patch.object(storage, "api", side_effect=api):
            r, a, run = other
            run["conclusion"] = "failure"
            # Newest has two copies. The old release and artifact belong to just one superseded build.
            self.assertEqual(storage.firmware_rotation([new[0], r, old[0], previous[0]], [a, new[1], old[1]], 123, NOW),
                             {("release", 101), ("artifact", 201)})
            # Expiring artifacts alone must not displace the last durable copy.
            self.assertFalse(storage.firmware_rotation([old[0]], [previous[1], new[1]], 123, NOW))
            run["conclusion"] = "success"
            r["assets"].pop()
            a["workflow_run"]["head_repository_id"] = 42
            self.assertFalse(storage.firmware_rotation([old[0], previous[0], r], [a], 123, NOW))
        with patch.object(storage, "api") as unused:
            storage.cleanup([old[0], previous[0]], 123, NOW)
            unused.assert_not_called()

    def test_new_names_rotate_by_run_even_on_the_same_day(self):
        builds = [self.firmware(i, days) for i, days in [(1, 8), (2, 1), (3, 0.9), (4, 0.8)]]
        first = builds[1]
        name = "terry-immortalwrt-25.12.2-x86_64_ext4_efi-20261210"
        for r, a, run in builds[1:]:
            r["assets"][1]["name"] = name + ".zip"
            a["name"] = name + "-attempt-2"

        def api(path, **kwargs):
            if path.startswith("/git/ref/"):
                return {"object": {"type": "commit", "sha": SHA}}
            run = builds[int(path.split("/")[3]) - 1][2]
            return run if path.endswith("/" + str(run["run_attempt"])) else None

        def rotation():
            return storage.firmware_rotation([b[0] for b in builds], [b[1] for b in builds], 123, NOW)

        with patch.object(storage, "api", side_effect=api):
            self.assertEqual(rotation(), {("release", 101), ("artifact", 201),
                                          ("release", 102), ("artifact", 202)})
            first[0]["assets"][1]["name"] = name + "-attempt-2.zip"
            first[1]["name"] = name + "-attempt-3"
            self.assertEqual(rotation(), {("release", 101), ("artifact", 201)})
            first[2]["run_attempt"] = 1
            first[1]["name"] = name
            self.assertEqual(rotation(), {("release", 101), ("artifact", 201), ("artifact", 202)})
            for bad in ("20261209", "20261211", "20260230", "2026-12-10"):
                first[1]["name"] = name.replace("20261210", bad)
                self.assertEqual(rotation(), {("release", 101), ("artifact", 201)})

    def test_only_unchanged_old_artifacts_are_removed(self):
        repo = {"id": 123, "full_name": storage.REPO}
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        builds = [self.firmware(i, 5-i) for i in range(1, 5)]
        artifacts = [b[1] for b in builds]
        removed = []
        def api(path="", *, method="GET", **kwargs):
            if not path:
                return repo
            if method == "DELETE":
                removed.append(path)
            elif "/workflows/" in path:
                return {"total_count": 0}
            elif path.startswith("/releases?"):
                return []
            elif path.startswith("/actions/artifacts?"):
                return {"artifacts": artifacts}
            elif path.startswith("/actions/runs/"):
                return builds[int(path.split("/")[3]) - 1][2]
            elif path == "/actions/artifacts/201":
                return artifacts[0]
            elif path == "/actions/artifacts/202":
                return dict(artifacts[1], digest="changed")
            else:
                self.fail(path)
        with patch.dict(os.environ, env), patch.object(storage, "api", side_effect=api):
            storage.main()
        self.assertEqual(removed, ["/actions/artifacts/201"])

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
