"""Exercise checkpoint rotation against offline GitHub API responses."""

import importlib.util
import io
import os
import unittest
from contextlib import redirect_stdout
from datetime import datetime, timedelta, timezone
from pathlib import Path
from unittest.mock import patch


path = Path(__file__).resolve().parents[1] / "scripts" / "cleanup-release-storage.py"
spec = importlib.util.spec_from_file_location("checkpoint_storage", path)
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)
NOW = datetime(2026, 12, 13, tzinfo=timezone.utc)
BOT = {"login": "github-actions[bot]", "type": "Bot", "id": 41898282}
STEPS = {
    "source": ("toolchain / toolchain", "Snapshot this run's resolved sources",
               "Save the current sources for downstream jobs"),
    "toolchain": ("toolchain / toolchain", "Download sources and compile tools, cross-toolchain and kernel",
                  "Run ./.github/actions/save-state"),
    "llvm": ("rust / llvm", "Compile the bundled LLVM", "Save the LLVM checkpoint"),
    "rust": ("rust / rust", "Compile and install the Rust toolchain", "Save the compiled Rust checkpoint"),
    "packages": ("firmware / firmware", "Compile the firmware packages from source",
                 "Save the compiled packages checkpoint", "Validate and collect the firmware"),
}


class RotationTest(unittest.TestCase):
    def setUp(self):
        self.releases, self.artifacts = [], []
        self.responses = {"": {"full_name": storage.REPO, "id": 123}, "/releases": self.releases,
                          "/actions/artifacts": {"artifacts": self.artifacts}}
        self.deleted = []
        self.active_checks, self.busy_after_listing = 0, False
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(storage, "api", side_effect=self.api))
        self.delete_tag = self.enterContext(patch.object(storage, "delete_tag"))

    def api(self, path="", *, method="GET", missing_ok=False):
        if method == "DELETE":
            self.deleted.append(path)
            return
        self.assertEqual(method, "GET")
        if path.startswith("/actions/workflows/"):
            self.active_checks += 1
            busy = self.busy_after_listing and self.active_checks > len(storage.BUILD_PATHS)
            return {"total_count": int(busy and "/prebuild.yml/" in path)}
        endpoint = path.split("?")[0]
        self.assertIn(endpoint, self.responses)
        return self.responses[endpoint]

    def add(self, stage, number, item_id, *, age=1, attempt=1, artifact=False, prebuild=False):
        # Simulate the save step and the corresponding Release or upload-artifact fallback.
        stamp = NOW - timedelta(hours=age)
        sha = f"{number:040x}"
        url = f"/actions/runs/{number}/attempts/{attempt}"
        self.responses.setdefault(url, {
            "id": number, "head_sha": sha, "run_attempt": attempt,
            "path": ".github/workflows/prebuild.yml" if prebuild else ".github/workflows/build-router.yml",
            "repository": {"id": 123}, "head_repository": {"id": 123}, "head_branch": "main",
            "event": "schedule" if prebuild else "workflow_dispatch", "status": "completed", "conclusion": "success",
            "run_started_at": (stamp - timedelta(minutes=20)).isoformat(),
            "updated_at": (stamp + timedelta(minutes=10)).isoformat(),
        })
        jobs = self.responses.setdefault(url + "/jobs", {"jobs": []})["jobs"]
        name, *steps = STEPS[stage]
        if not prebuild:
            name = "build / " + name
        elif stage == "packages":
            steps[-1] = "Validate the precompiled packages"
        job = next((j for j in jobs if j["name"] == name), None)
        if job is None:
            job = {"name": name, "head_sha": sha, "head_branch": "main",
                   "run_id": number, "run_attempt": attempt, "status": "completed",
                   "conclusion": "success", "steps": []}
            jobs.append(job)
        if not any(step["name"] == steps[0] for step in job["steps"]):
            job["steps"].extend({"name": step, "conclusion": "success",
                                 "started_at": (stamp - timedelta(minutes=1)).isoformat(),
                                 "completed_at": (stamp + timedelta(minutes=1)).isoformat()} for step in steps)
        key = f"checkpoint-{stage}-{number}-{attempt}-{number:064x}"
        if stage == "packages":
            key += "-" + "b" * 64
        if artifact:
            item = {"name": key, "id": item_id, "expired": False, "created_at": stamp.isoformat(),
                    "expires_at": (stamp + timedelta(days=storage.DAYS[stage])).isoformat(),
                    "size_in_bytes": 1234, "digest": "sha256:" + "a" * 64, "workflow_run": {
                        "id": number, "head_sha": sha, "head_branch": "main",
                        "repository_id": 123, "head_repository_id": 123}}
            self.artifacts.append(item)
            self.responses[f"/actions/artifacts/{item_id}"] = item
            return item
        tag = "terry-ci-" + key
        origin = f"repo={storage.REPO} run={number} attempt={attempt} sha={sha} tag={tag}"
        item = {"tag_name": tag, "name": tag, "author": BOT, "target_commitish": sha,
                "draft": False, "prerelease": True, "id": item_id, "body": "terry-ci-payload-v1 " + origin,
                "created_at": (stamp - timedelta(seconds=20)).isoformat(), "published_at": stamp.isoformat(),
                "assets": [{"id": asset_id, "name": filename, "size": 123, "state": "uploaded",
                            "digest": "sha256:" + "c" * 64, "uploader": BOT}
                           for asset_id, filename in enumerate(("manifest.json", "state.tar.zst"), 1)]}
        self.releases.append(item)
        self.responses[f"/releases/{item_id}"] = item
        self.responses["/git/ref/tags/" + tag] = {"ref": "refs/tags/" + tag, "object": {"type": "commit", "sha": sha}}
        return item

    def rotation(self):
        return storage.checkpoint_rotation(self.releases, self.artifacts, 123, NOW)

    def latest(self):
        return storage.latest_checkpoints(self.releases, self.artifacts, 123, NOW)

    def test_scheduled_and_formal_builds_share_rotation_and_read_only_save_times(self):
        # The newest run ID belongs to the earliest *save*. Neither the run nor the
        # last stage to finish may refresh a compiler reused by a later build.
        for index, stage in enumerate(STEPS):
            self.add(stage, 9, 90 + index, age=10)
            self.add(stage, 4, 40 + index, age=3, prebuild=True, artifact=stage == "rust")
        self.add("packages", 5, 50, age=1, artifact=True)
        self.add("source", 5, 51, age=1)
        self.assertEqual(self.latest(), {s: NOW - timedelta(hours=1 if s in ("packages", "source") else 3)
                                         for s in STEPS})
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()
        self.assertEqual(self.rotation(), {("release", i) for i in (40, 44, 90, 91, 92, 93, 94)})
        storage.cleanup(self.releases, 123, NOW, self.rotation())
        self.assertCountEqual(self.deleted, [f"/releases/{i}" for i in (40, 44, 90, 91, 92, 93, 94)])

    def test_unverified_prebuild_does_not_refresh_or_displace_a_checkpoint(self):
        self.add("packages", 1, 10, age=6)
        self.add("packages", 2, 20, prebuild=True)
        url = "/actions/runs/2/attempts/1"
        run, job = self.responses[url], self.responses[url + "/jobs"]["jobs"][0]
        self.assertEqual(self.rotation(), {("release", 10)})
        for obj, change in [
                (run, {"event": "workflow_dispatch"}), (run, {"path": ".github/workflows/build.yml"}),
                (run, {"conclusion": "failure"}), (run, {"status": "in_progress"}),
                (job["steps"][1], {"conclusion": "skipped"}),
                (job["steps"][2], {"name": "Validate and collect the firmware"}),
                (job["steps"][2], {"conclusion": "failure"})]:
            with self.subTest(change=change), patch.dict(obj, change):
                self.assertFalse(self.rotation())
                self.assertEqual(self.latest(), {"packages": NOW - timedelta(hours=6)})

    def test_daily_check_rejects_expired_ambiguous_or_replaced_copies(self):
        self.add("source", 1, 10, age=24, prebuild=True)
        self.add("llvm", 2, 20, age=30 * 24)
        self.add("toolchain", 3, 30, age=25 * 24, prebuild=True)
        self.add("rust", 4, 40, artifact=True, prebuild=True)
        self.add("packages", 5, 50)
        self.add("packages", 5, 51, artifact=True)
        self.artifacts.append(dict(self.artifacts[-1], id=52))
        self.assertEqual(self.latest(), {"toolchain": NOW - timedelta(days=25), "rust": NOW - timedelta(hours=1)})
        self.responses["/releases/30"] = None
        self.responses["/actions/artifacts/40"] = dict(self.artifacts[0], digest="changed")
        self.assertEqual(self.latest(), {})
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()

    def test_reused_compilers_survive_a_new_package_build(self):
        # Build 16 only produced sources and packages. Its compilers still come from 15.
        for i, stage in enumerate(STEPS):
            self.add(stage, 15, 150 + i, age=4)
            self.add(stage, 14, 140 + i, age=9)
        self.add("source", 16, 160)
        self.add("packages", 16, 164)
        expected = {("release", i) for i in (140, 141, 142, 143, 144, 150, 154)}
        self.assertEqual(self.rotation(), expected)
        self.releases.reverse()
        self.assertEqual(self.rotation(), expected)
        self.assertFalse(self.deleted)

    def test_publication_time_wins_across_attempts_and_backends(self):
        self.add("rust", 3, 30, age=5, artifact=True)
        self.add("rust", 3, 31, age=3, attempt=2)
        self.add("rust", 2, 22, age=1, attempt=3, artifact=True)
        self.assertEqual(self.rotation(), {("artifact", 30), ("release", 31)})
        self.add("rust", 2, 23, age=1, attempt=3)
        self.assertEqual(self.rotation(), {("artifact", 30), ("release", 31), ("artifact", 22)})

    def test_failed_run_does_not_replace_compilers_or_packages(self):
        for number, age in [(1, 6), (2, 3)]:
            self.add("toolchain", number, number * 10, age=age)
            self.add("packages", number, number * 10 + 1, age=age)
        self.responses["/actions/runs/2/attempts/1"]["conclusion"] = "failure"
        self.responses["/actions/runs/2/attempts/1/jobs"]["jobs"][1]["conclusion"] = "failure"
        self.assertFalse(self.rotation())
        # Run 2's successful toolchain job can retire after 3 succeeds. Its failed package job stays untouched.
        self.add("toolchain", 3, 30)
        self.add("packages", 3, 31)
        self.assertEqual(self.rotation(), {("release", 10), ("release", 11), ("release", 20)})

    def test_producer_and_attempt_must_be_verified(self):
        self.add("packages", 1, 10, age=3)
        self.add("packages", 2, 20)
        url = "/actions/runs/2/attempts/1"
        run, job = self.responses[url], self.responses[url + "/jobs"]["jobs"][0]
        self.assertEqual(self.rotation(), {("release", 10)})
        for record, fields in [
                (run, {"head_branch": "feature"}), (run, {"event": "pull_request"}),
                (run, {"path": ".github/workflows/other.yml"}), (run, {"head_repository": {"id": 999}}),
                (run, {"status": "in_progress"}), (run, {"run_attempt": 2}),
                (job, {"head_sha": "e" * 40}), (job, {"run_attempt": 2}), (job, {"conclusion": "failure"}),
                (job["steps"][0], {"conclusion": "skipped"}), (job["steps"][1], {"started_at": NOW.isoformat()}),
                (job["steps"][2], {"conclusion": "failure"})]:
            with self.subTest(fields=fields), patch.dict(record, fields):
                self.assertFalse(self.rotation())
        with patch.dict(run, path=".github/workflows/build.yml"), patch.dict(job, name="firmware / firmware"):
            self.assertEqual(self.rotation(), {("release", 10)})

    def test_tampered_release_does_not_displace_previous_checkpoint(self):
        self.add("toolchain", 1, 10, age=5)
        new = self.add("toolchain", 2, 20)
        manifest, data = new["assets"]
        part1 = dict(data, name="state.tar.zst.part0001", size=1024**3)
        part2 = dict(data, name="state.tar.zst.part0002", id=3)
        with patch.dict(new, assets=[part2, manifest, part1]):
            self.assertEqual(self.rotation(), {("release", 10)})
        ref = self.responses["/git/ref/tags/" + new["tag_name"]]
        for record, fields in [
                (new, {"body": "edited"}), (new, {"draft": True}), (new, {"author": dict(BOT, id=12)}),
                (new, {"assets": [manifest, part2]}), (new, {"assets": [data]}),
                (data, {"digest": ""}), (data, {"state": "new"}), (data, {"uploader": dict(BOT, id=34)}),
                (ref["object"], {"sha": "a" * 40}), (ref["object"], {"type": "tag"})]:
            with self.subTest(fields=fields), patch.dict(record, fields):
                self.assertFalse(self.rotation())

    def test_invalid_fallback_is_not_used_for_rotation(self):
        self.add("llvm", 1, 10, age=4)
        item = self.add("llvm", 2, 20, artifact=True)
        self.assertEqual(self.rotation(), {("release", 10)})
        for fields in ({"expired": True}, {"expires_at": NOW.isoformat()}, {"size_in_bytes": 0},
                       {"digest": "bad"}, {"created_at": None},
                       {"workflow_run": dict(item["workflow_run"], head_repository_id=42)}):
            with self.subTest(fields=fields), patch.dict(item, fields):
                self.assertFalse(self.rotation())

    def test_changed_or_missing_winner_cancels_only_its_own_rotation(self):
        self.add("rust", 1, 10, age=3)
        self.add("toolchain", 1, 11, age=3)
        rust = self.add("rust", 2, 20)
        base = self.add("toolchain", 2, 21, artifact=True)
        self.assertEqual(self.rotation(), {("release", 10), ("release", 11)})
        for replacement in [None, dict(rust, assets=[])]:
            with patch.dict(self.responses, {"/releases/20": replacement}):
                self.assertEqual(self.rotation(), {("release", 11)})
        for replacement in [None, dict(base, digest="sha256:" + "b" * 64)]:
            with patch.dict(self.responses, {"/actions/artifacts/21": replacement}):
                self.assertEqual(self.rotation(), {("release", 10)})

    def test_ambiguous_copies_do_not_trigger_rotation(self):
        self.add("rust", 1, 10, age=5)
        self.add("rust", 2, 20)
        fallback = self.add("rust", 2, 21, artifact=True)
        with patch.dict(fallback, name=fallback["name"][:-64] + "a" * 64):
            self.assertFalse(self.rotation())
        self.artifacts.append(dict(fallback, id=22))
        self.assertFalse(self.rotation())

    def test_dry_run_and_build_starting_after_listing_prevent_all_writes(self):
        old_source = self.add("source", 1, 10, age=5)
        old_rust = self.add("rust", 1, 11, age=5, artifact=True)
        self.add("source", 2, 20)
        self.add("rust", 2, 21)
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            storage.main(dry_run=True)
            self.assertIn(old_source["tag_name"], self.output.getvalue())
            self.assertIn(old_rust["name"], self.output.getvalue())
            self.assertFalse(self.deleted)
            self.delete_tag.assert_not_called()
            self.active_checks, self.busy_after_listing = 0, True
            storage.main()
            self.assertGreater(self.active_checks, len(storage.BUILD_PATHS))
            self.assertFalse(self.deleted)
            self.delete_tag.assert_not_called()
            self.active_checks, self.busy_after_listing = 0, False
            storage.main()
            self.assertCountEqual(self.deleted, ["/releases/10", "/actions/artifacts/11"])
            self.delete_tag.assert_called_once()

    def test_old_items_expire_without_a_successor_and_fresh_items_are_rechecked(self):
        self.add("source", 1, 10, age=24)
        self.add("llvm", 2, 20, age=30 * 24)
        old = self.add("rust", 3, 30, age=8)
        self.add("rust", 4, 40)
        plan = self.rotation()
        self.assertEqual(plan, {("release", 30)})
        self.responses["/releases/30"] = dict(old, assets=[])
        storage.cleanup(self.releases, 123, NOW, plan)
        self.assertEqual(self.deleted, ["/releases/10", "/releases/20"])
        self.assertEqual(self.delete_tag.call_count, 2)
        self.responses["/releases/30"] = old
        storage.cleanup([old], 123, NOW, plan)
        self.assertEqual(self.deleted[-1], "/releases/30")
        self.delete_tag.assert_called_with(old["tag_name"], old["target_commitish"])


if __name__ == "__main__":
    unittest.main()
