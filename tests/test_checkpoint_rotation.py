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
                          "/git/ref/heads/main": {"ref": "refs/heads/main", "object": {"type": "commit", "sha": "d" * 40}},
                          "/actions/artifacts": {"artifacts": self.artifacts}}
        self.deleted = []
        self.active_checks, self.busy_after_listing = 0, False
        self.output = self.enterContext(redirect_stdout(io.StringIO()))
        self.enterContext(patch.object(storage, "api", side_effect=self.api))
        self.delete_tag = self.enterContext(patch.object(storage, "delete_tag"))
        self.tip = self.enterContext(patch.object(storage.resolver, "checkout_revision", return_value="d" * 40))
        self.compatible = self.enterContext(patch.object(storage.resolver, "compatible_revision", return_value=True))

    def api(self, path="", *, method="GET", missing_ok=False, attempts=3, revalidate=None):
        if method == "DELETE":
            self.deleted.append(path)
            return
        self.assertEqual(method, "GET")
        if path.startswith("/actions/runs?"):
            self.active_checks += 1
            busy = self.busy_after_listing and self.active_checks > len(storage.ACTIVE_STATES)
            runs = [dict(id=7, head_branch="main", event="schedule", status="requested",
                         path=storage.resolver.PREBUILD)] if busy else []
            return {"total_count": len(runs), "workflow_runs": runs}
        endpoint = path.split("?")[0]
        if endpoint.startswith("/actions/runs/") and "/attempts/" not in endpoint and endpoint not in self.responses:
            prefix = endpoint + "/attempts/"
            return max((r for url, r in self.responses.items() if url.startswith(prefix)
                        and url[len(prefix):].isdigit() and r), key=lambda r: r["run_attempt"], default=None)
        self.assertIn(endpoint, self.responses)
        result = self.responses[endpoint]
        if endpoint.endswith(("/jobs", "/artifacts")):
            key = endpoint.rsplit("/", 1)[-1]
            return {"total_count": len(result[key]), **result}
        return result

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
        if prebuild and stage == "packages":
            steps[-1] = "Validate the precompiled packages"
        job = next((j for j in jobs if j["name"] == name), None)
        if job is None:
            job = {"id": len(jobs) + 1, "name": name, "head_sha": sha, "head_branch": "main",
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
        return self.plan().keys()

    def plan(self):
        return storage.checkpoint_rotation(self.releases, self.artifacts, 123, NOW)

    def latest(self):
        return storage.latest_checkpoints(self.releases, self.artifacts, 123, NOW, storage.attempt_reader())

    def fail_validation(self, number, *, retry=False, attempt=1):
        path = f"/actions/runs/{number}/attempts/{attempt}"
        run = self.responses[path]
        job = next(j for j in self.responses[path + "/jobs"]["jobs"] if j["name"].endswith(STEPS["packages"][0]))
        run["conclusion"] = job["conclusion"] = "failure"
        steps = job["steps"]
        steps[-1]["conclusion"] = "failure"
        steps.insert(1, dict(steps[0], name=storage.resolver.PACK))
        if run["event"] == "workflow_dispatch":
            source = next((r["id"] for r in self.releases
                           if r["tag_name"].startswith(f"terry-ci-checkpoint-source-{number}-")), 99)
            outcome = "success" if retry else "skipped"
            steps.append(dict(steps[0], name=f"Retry inputs source release/{source} packages none", conclusion=outcome))
            steps.append(dict(steps[0], name=storage.resolver.RETRY_MARKER, conclusion=outcome))
        return run, job

    def test_newer_save_from_rewritten_history_cannot_win_or_displace_a_current_copy(self):
        self.add("rust", 1, 101, age=7)
        self.add("rust", 2, 102, age=3, artifact=True)
        self.add("llvm", 2, 103, age=3)
        self.compatible.side_effect = lambda prior, current: prior != f"{2:040x}" and current == "d" * 40
        self.assertEqual(self.latest(), {"rust": NOW - timedelta(hours=7)})
        self.assertFalse(self.rotation())
        self.add("rust", 3, 104, age=1, prebuild=True)
        self.assertEqual(self.rotation(), {("release", 101)})
        self.tip.side_effect = ValueError("shallow checkout")
        with self.assertRaises(ValueError):
            self.plan()
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()

    def test_old_retry_still_pins_inputs_in_current_history(self):
        self.add("toolchain", 1, 10, age=6)
        self.add("packages", 2, 20, age=4)
        _, job = self.fail_validation(2, retry=True)
        job["steps"].append(dict(name="Verified toolchain 1/1 release/10", conclusion="skipped"))
        self.add("toolchain", 3, 30)
        self.compatible.side_effect = lambda prior, current: prior != f"{2:040x}"
        self.assertFalse(self.rotation())
        self.assertEqual(self.latest(), {"toolchain": NOW - timedelta(hours=1)})

    def test_scheduled_and_formal_builds_share_rotation_and_read_only_save_times(self):
        # The newest run ID belongs to the earliest *save*. Neither the run nor the
        # last stage to finish may refresh a compiler reused by a later build.
        for index, stage in enumerate(STEPS):
            self.add(stage, 9, 90 + index, age=10)
            self.add(stage, 4, 40 + index, age=3, prebuild=True, artifact=stage == "rust")
        self.add("packages", 5, 50, age=1, artifact=True)
        self.add("source", 5, 51, age=1)
        self.assertEqual(self.latest(), {s: NOW - timedelta(hours=1 if s == "packages" else 3)
                                         for s in STEPS if s != "source"})
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()
        self.assertEqual(self.rotation(), {("release", i) for i in (40, 44, 90, 91, 92, 93, 94)})
        storage.cleanup(self.releases, 123, NOW, self.plan())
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

    def test_source_survives_one_day_but_rotates_on_a_new_verified_snapshot(self):
        self.add("source", 1, 10, age=6 * 24, prebuild=True)
        with patch.object(storage, "api") as api:
            self.assertEqual(self.latest(), {})
            api.assert_not_called()
        storage.cleanup(self.releases, 123, NOW, self.plan())
        self.assertFalse(self.deleted)
        self.add("source", 2, 20, age=24, artifact=True)
        with patch.object(storage, "api") as api:
            self.assertEqual(self.latest(), {})
            api.assert_not_called()
        self.assertEqual(self.rotation(), {("release", 10)})

    def test_daily_check_rejects_expired_ambiguous_or_replaced_copies(self):
        self.add("source", 1, 10, age=7 * 24, prebuild=True)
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
        # A failed job without evidence of a failed validation is ambiguous.
        self.add("toolchain", 3, 30)
        self.add("packages", 3, 31)
        self.assertEqual(self.rotation(), {("release", 10), ("release", 11), ("release", 20)})

    def test_failed_packages_are_only_retired_after_verified_replacement(self):
        failed = self.add("packages", 1, 10, age=4)
        self.fail_validation(1)
        self.add("packages", 2, 20, age=3, artifact=True, prebuild=True)
        self.fail_validation(2)
        self.assertFalse(self.latest())
        self.assertFalse(self.rotation())
        self.add("toolchain", 3, 30, age=2)
        self.assertFalse(self.rotation())
        winner = self.add("packages", 4, 40, artifact=True)
        self.assertEqual(self.latest()["packages"], NOW - timedelta(hours=1))
        self.assertEqual(self.rotation(), {("release", 10), ("artifact", 20)})
        with patch.dict(self.responses, {"/actions/artifacts/40": dict(winner, digest="changed")}):
            self.assertFalse(self.rotation())
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            storage.main(dry_run=True)
            self.assertIn(failed["tag_name"], self.output.getvalue())
            self.assertFalse(self.deleted)
            self.active_checks, self.busy_after_listing = 0, True
            storage.main()
            self.assertFalse(self.deleted)
            self.delete_tag.assert_not_called()
            self.active_checks, self.busy_after_listing = 0, False
            storage.main()
            self.assertCountEqual(self.deleted, ["/releases/10", "/actions/artifacts/20"])
            self.delete_tag.assert_called_once_with(failed["tag_name"], failed["target_commitish"])

    def test_failed_package_evidence_must_be_unambiguous(self):
        old = self.add("packages", 1, 10, age=4)
        run, job = self.fail_validation(1)
        steps = job["steps"]
        self.add("packages", 2, 20, prebuild=True)
        self.assertEqual(self.rotation(), {("release", 10)})
        for obj, fields in (
                (run, {"head_branch": "other"}), (run, {"status": "queued"}), (run, {"conclusion": "cancelled"}),
                (run, {"updated_at": (NOW - timedelta(hours=1)).isoformat()}),
                (job, {"run_attempt": 2}), (job, {"head_sha": "f" * 40}), (job, {"conclusion": "cancelled"}),
                (job, {"steps": steps[:-1]}), (job, {"steps": steps + [dict(steps[-1], conclusion="success")]}),
                (steps[0], {"conclusion": "skipped"}), (steps[1], {"conclusion": "failure"}),
                (steps[2], {"conclusion": "skipped"}), (steps[2], {"started_at": NOW.isoformat()}),
                (steps[3], {"conclusion": "success"}), (steps[4], {"conclusion": "failure"}),
                (old, {"body": "changed"}), (old, {"assets": []})):
            with self.subTest(fields=fields), patch.dict(obj, fields):
                self.assertFalse(self.rotation())
        jobs = self.responses["/actions/runs/1/attempts/1/jobs"]
        with patch.dict(jobs, jobs=[job, dict(job, id=2)]):
            self.assertFalse(self.rotation())

    def test_retryable_download_keeps_packages_sources_and_compiler_refs(self):
        self.add("toolchain", 1, 10, age=6)
        self.add("rust", 1, 11, age=6, artifact=True)
        self.add("source", 2, 20, age=4)
        self.add("packages", 2, 21, age=4)
        _, job = self.fail_validation(2, retry=True)
        for ref in ("Verified toolchain 1/1 release/10", "Verified rust 1/1 artifact/11"):
            job["steps"].append(dict(name=ref, conclusion="skipped"))
        for i, stage in enumerate(("source", "toolchain", "rust", "packages")):
            self.add(stage, 3, 30 + i)
        self.assertFalse(self.rotation())
        self.assertEqual(self.latest(), {s: NOW - timedelta(hours=1) for s in ("toolchain", "rust", "packages")})

        # A retry of this run, not the unrelated success above, releases the pins.
        self.add("packages", 2, 22, age=2, attempt=2, artifact=True)
        latest = self.responses["/actions/runs/2/attempts/2"]
        self.responses["/actions/runs/2"] = latest
        for change in ({"conclusion": "failure"}, {"status": "in_progress"}, {"head_sha": "e" * 40}):
            with self.subTest(change=change), patch.dict(latest, change):
                self.assertFalse(self.rotation())
        self.assertEqual(self.rotation(), {("release", 10), ("artifact", 11), ("release", 20),
                                           ("release", 21), ("artifact", 22)})

    def test_failed_save_is_rechecked_before_deleting_its_tag_or_release(self):
        old = self.add("packages", 1, 10, age=5)
        self.fail_validation(1)
        self.add("packages", 2, 20)
        plan = self.plan()
        self.assertEqual(plan.keys(), {("release", 10)})
        for path, changed in (("/git/ref/tags/" + old["tag_name"], None),
                              ("/releases/10", dict(old, assets=[]))):
            with self.subTest(path=path), patch.dict(self.responses, {path: changed}):
                storage.cleanup(self.releases, 123, NOW, plan)
                self.assertFalse(self.deleted)
                self.delete_tag.assert_not_called()

    def test_one_retry_does_not_pin_unrelated_failed_attempts(self):
        self.add("source", 1, 10, age=6)
        self.add("packages", 1, 11, age=6)
        self.fail_validation(1, retry=True)
        self.add("source", 1, 12, age=4, attempt=2)
        self.add("packages", 1, 13, age=4, attempt=2, artifact=True)
        latest, _ = self.fail_validation(1, attempt=2)
        self.responses["/actions/runs/1"] = latest
        self.add("source", 2, 20)
        self.add("packages", 2, 21)
        self.assertEqual(self.rotation(), {("release", 12), ("artifact", 13)})

    def test_download_retry_requires_a_single_unambiguous_source_marker(self):
        self.add("source", 1, 10, age=6)
        self.add("packages", 1, 11, age=6)
        self.fail_validation(1)
        self.add("packages", 1, 13, age=4, attempt=2)
        later, job = self.fail_validation(1, retry=True, attempt=2)
        self.responses["/actions/runs/1"] = later
        for ref in ("Verified toolchain 7/1 release/70", "Verified rust 7/1 release/71"):
            job["steps"].append(dict(name=ref, conclusion="skipped"))
        self.add("source", 2, 20)
        self.add("packages", 2, 21)
        self.assertEqual(self.rotation(), {("release", 11)})
        steps = job["steps"]
        for bad in (steps[:4] + steps[5:], steps + [steps[4]], steps[:4] + [dict(steps[4], conclusion="skipped")] + steps[5:]):
            with patch.dict(job, steps=bad):
                self.assertFalse(self.rotation())

    def failed_download_without_save(self):
        self.add("toolchain", 1, 10, age=6)
        self.add("rust", 1, 11, age=6, artifact=True)
        self.add("packages", 1, 12, age=6)
        self.add("source", 2, 20, age=4)
        self.add("packages", 2, 21, age=4)
        failed, job = self.fail_validation(2)
        self.releases.pop()  # No new package archive to find on the next pass.
        steps = job["steps"]
        for step in steps[:3]:
            step["conclusion"] = "skipped"
        steps.pop(4)  # Replace the generated input marker with an actual cache hit below.
        steps.insert(0, dict(name="Restore the compiled packages", conclusion="success"))
        steps.extend([dict(name="Retry inputs source release/20 packages release/12", conclusion="success"),
                      dict(name="Verified toolchain 1/1 release/10", conclusion="skipped"),
                      dict(name="Verified rust 1/1 artifact/11", conclusion="skipped")])
        for i, stage in enumerate(("source", "toolchain", "rust", "packages")):
            self.add(stage, 3, 30+i)
        return failed, job

    def test_partial_rebuild_without_a_confirmed_save_pins_its_parent(self):
        failed, job = self.failed_download_without_save()
        steps = job["steps"]
        steps[0]["name"] = storage.resolver.REBUILT_PACKAGES
        steps[2]["conclusion"] = "success"
        steps.insert(0, dict(name="Record the compiler tree before building packages", conclusion="success"))
        origin = storage.resolver.Origin(2, 1, failed["head_sha"])
        for status in ("failure", "skipped", "success"):  # Includes a missing output despite step success.
            with self.subTest(status=status), patch.dict(steps[4], conclusion=status):
                self.assertFalse(self.rotation())
                self.assertFalse(storage.resolver.producers([job], origin, retry=True))
        with patch.dict(steps[-3], name="Retry inputs source release/20 packages none"):
            self.assertEqual(self.rotation(), {("release", 12)})

    def test_rerun_of_image_alone_pins_inputs_even_after_success_or_cancellation(self):
        first, job = self.failed_download_without_save()
        latest = self.responses["/actions/runs/2"] = dict(first, run_attempt=2)
        retry = dict(job, run_attempt=2, steps=[dict(s) for s in job["steps"]])
        self.responses["/actions/runs/2/attempts/2/jobs"] = {"jobs": [retry]}
        job["steps"][-3]["conclusion"] = "skipped"
        for status in ("success", "cancelled", "failure"):
            with self.subTest(status=status):
                first["conclusion"] = job["conclusion"] = job["steps"][4]["conclusion"] = status
                self.assertFalse(self.rotation())
                with patch.dict(latest, conclusion="success"):
                    self.assertIn(("release", 12), self.rotation())

    def test_missing_or_inconsistent_latest_attempt_defers_early_rotation_only(self):
        self.add("source", 1, 10, age=4)
        self.add("source", 2, 20)
        self.add("rust", 3, 30, age=5, artifact=True)
        self.add("rust", 4, 40, artifact=True)
        self.assertEqual(self.rotation(), {("release", 10), ("artifact", 30)})
        first = self.responses["/actions/runs/1/attempts/1"]
        for latest in (None, {}, dict(first, run_attempt=0), dict(first, conclusion="cancelled"),
                       dict(first, head_sha="f" * 40), dict(first, run_attempt=2, status="in_progress"),
                       dict(first, run_attempt=2, conclusion=None)):
            with self.subTest(latest=latest), patch.dict(self.responses, {"/actions/runs/1": latest}):
                self.assertFalse(self.rotation())
                self.assertEqual(self.latest(), {"rust": NOW - timedelta(hours=1)})

    def test_unverifiable_download_inputs_never_retire_external_copies(self):
        first, job = self.failed_download_without_save()
        path = "/actions/runs/2/attempts/1"
        self.responses["/actions/runs/2"] = first
        tag = "/git/ref/tags/" + self.responses["/releases/20"]["tag_name"]
        listing = self.responses[path + "/jobs"]
        steps = job["steps"]
        self.add("source", 4, 40, age=7 * 24)
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        for reason, target, change in (
                ("missing original attempt", self.responses, {path: None}),
                ("changed source tag", self.responses[tag]["object"], {"sha": "f" * 40}),
                ("wrong revision", self.responses, {path: dict(first, head_sha="f" * 40)}),
                ("absent image job", listing, {"jobs": listing["jobs"][:1]}),
                ("duplicate image job", listing, {"jobs": [*listing["jobs"], dict(job, id=88)]}),
                ("wrong attempt", job, {"run_attempt": 2}),
                ("missing steps", job, {"steps": None}),
                ("empty steps", job, {"steps": []}),
                ("truncated steps", job, {"steps": steps[:5]}),
                ("missing inputs", job, {"steps": [*steps[:-3], *steps[-2:]]}),
                ("incomplete inputs", job, {"steps": [*steps[:-3], dict(steps[-3], conclusion=None)]})):
            with self.subTest(reason=reason), patch.dict(target, change), patch.dict(os.environ, env), \
                    patch.object(storage, "datetime", wraps=datetime) as clock:
                clock.now.return_value = NOW
                self.deleted.clear()
                self.delete_tag.reset_mock()
                storage.main()
                # Early retirement is deferred, including the Actions copy,
                # while the unrelated seven-day expiry remains in effect.
                self.assertEqual(self.deleted, ["/releases/40"])
                self.delete_tag.assert_called_once()

    def test_image_only_rerun_without_steps_defers_rotation(self):
        first, job = self.failed_download_without_save()
        job["steps"][-3]["conclusion"] = "skipped"
        self.responses["/actions/runs/2"] = dict(first, run_attempt=2)
        endpoint = "/actions/runs/2/attempts/2/jobs"
        for jobs in ([], [dict(job, run_attempt=2, steps=[])],
                     [dict(job, id=i, run_attempt=2) for i in (8, 9)]):
            with self.subTest(count=len(jobs)), patch.dict(self.responses, {endpoint: {"jobs": jobs}}):
                self.assertFalse(self.rotation())
        # A proven upstream failure could never have started the image job.
        upstream = dict(job, name="rust / rust", run_attempt=2)
        self.responses[endpoint] = {"jobs": [upstream]}
        self.assertEqual(len(self.rotation()), 4)

    def test_last_success_clears_only_earlier_download_failures(self):
        first, job = self.failed_download_without_save()
        path = "/actions/runs/2"
        success = dict(first, run_attempt=2, conclusion="success")
        self.responses[path] = self.responses[path + "/attempts/2"] = success
        released = {("release", 10), ("artifact", 11), ("release", 12), ("release", 20)}
        self.assertEqual(self.rotation(), released)
        self.responses[path] = dict(first, run_attempt=3)
        steps = [dict(step) for step in job["steps"]]
        steps[-3].update(name="Retry inputs source release/20 packages none", conclusion="skipped")
        self.responses[path + "/attempts/3/jobs"] = {"jobs": [dict(job, run_attempt=3, steps=steps)]}
        self.assertEqual(self.rotation(), released)
        # If #3 also lost a download, protect exactly its own dependencies.
        with patch.dict(steps[-3], conclusion="success"):
            self.assertEqual(self.rotation(), {("release", 12)})
        for bad in (None, dict(success, head_sha="f" * 40), dict(success, status="queued"),
                    dict(success, path=".github/workflows/build.yml"), dict(success, run_attempt=3)):
            with self.subTest(invalid=bad), patch.dict(self.responses, {path + "/attempts/2": bad}):
                self.assertFalse(self.rotation())

    def test_exact_hit_pins_external_inputs_but_never_authorizes_a_failed_package(self):
        failed, job = self.failed_download_without_save()
        steps = job["steps"]
        self.assertFalse(self.rotation())
        origin = storage.resolver.Origin(2, 1, failed["head_sha"])
        self.assertFalse(storage.resolver.producers([job], origin, retry=True))
        # Missing compiler IDs are not evidence that older compilers are unused.
        with patch.dict(job, steps=steps[:-2]):
            self.assertFalse(self.rotation())
        with patch.dict(job, steps=steps + [dict(steps[-1], name="Verified rust 1/1 release/99")]):
            with self.assertRaises(ValueError):
                self.rotation()
        # Only an interrupted download activates the pin.
        with patch.dict(steps[-3], conclusion="skipped"):
            self.assertEqual(self.rotation(), {("release", 10), ("artifact", 11), ("release", 12), ("release", 20)})
            # No new save in a subsequent failed-jobs-only attempt.
            latest = dict(failed, run_attempt=2)
            self.responses["/actions/runs/2"] = latest
            retry_steps = [dict(s) for s in steps]
            retry_steps[-3]["conclusion"] = "success"
            self.responses["/actions/runs/2/attempts/2/jobs"] = {
                "jobs": [dict(job, run_attempt=2, steps=retry_steps)]}
            self.assertFalse(self.rotation())
            # A third attempt fails for a different reason without saving
            # anything. The middle attempt is still waiting for a retry.
            self.responses["/actions/runs/2/attempts/2"] = latest
            self.responses["/actions/runs/2"] = dict(failed, run_attempt=3)
            self.responses["/actions/runs/2/attempts/3/jobs"] = {"jobs": [dict(job, run_attempt=3)]}
            self.assertFalse(self.rotation())
            with patch.dict(self.responses, {"/actions/runs/2/attempts/2": None}):
                self.assertFalse(self.rotation())
            self.responses["/actions/runs/2"]["conclusion"] = "success"
            self.assertIn(("release", 12), self.rotation())

    def test_verified_failure_after_validation_requires_a_later_saved_success(self):
        self.add("packages", 1, 10, age=4)
        _, job = self.fail_validation(1)
        steps = job["steps"]
        steps[3]["conclusion"] = "success"
        failed = dict(name="Save a temporary Actions artifact if publication failed", conclusion="failure")
        steps.append(failed)
        self.assertFalse(self.rotation())
        self.add("packages", 2, 20, artifact=True)
        self.assertEqual(self.rotation(), {("release", 10)})
        for fields in ({"conclusion": "cancelled"}, {"name": "unknown"},
                       {"name": "Publish the verified firmware to GitHub Releases"}):
            with patch.dict(failed, fields):
                self.assertFalse(self.rotation())
        with patch.dict(job, steps=[failed, *steps[:-1]]):
            self.assertFalse(self.rotation())

    def test_resume_only_confirmed_untagged_removal_with_a_newer_winner(self):
        old = self.add("packages", 1, 10, age=6)
        self.fail_validation(1)
        tag_path = "/git/ref/tags/" + old["tag_name"]
        original = self.responses[tag_path]
        winner = self.add("packages", 2, 20, age=2)
        plan = self.plan()
        def interrupted(path, *, method="GET", **kwargs):
            if method == "DELETE":
                raise OSError("simulated interruption")
            return self.api(path, method=method, **kwargs)
        with patch.object(storage, "api", side_effect=interrupted), self.assertRaises(RuntimeError):
            storage.cleanup(self.releases, 123, NOW, plan)
        self.delete_tag.assert_called_once()
        self.responses[tag_path] = None
        self.delete_tag.reset_mock()
        with patch.dict(self.responses, {"/releases/20": dict(winner, assets=[])}):
            self.assertFalse(self.rotation())
        with patch.dict(old, immutable=True):
            self.assertFalse(self.rotation())
        plan = self.plan()
        self.assertEqual(plan.keys(), {("untagged", 10)})
        with patch.dict(self.responses, {tag_path: original}):
            storage.cleanup(self.releases, 123, NOW, plan)
            self.assertFalse(self.deleted)
        storage.cleanup(self.releases, 123, NOW, plan)
        self.assertEqual(self.deleted, ["/releases/10"])
        self.delete_tag.assert_not_called()

    def test_untagged_success_is_never_a_winner(self):
        self.add("rust", 1, 10, age=6)
        missing = self.add("rust", 2, 20, age=4)
        self.responses["/git/ref/tags/" + missing["tag_name"]] = None
        self.assertFalse(self.rotation())
        self.assertEqual(self.latest(), {"rust": NOW - timedelta(hours=6)})
        self.add("rust", 3, 30)
        self.assertEqual(self.rotation(), {("release", 10), ("untagged", 20)})

    def test_incomplete_jobs_abort_cleanup_before_any_deletion(self):
        self.add("toolchain", 1, 10, age=6)
        self.add("source", 2, 20, age=4)
        self.add("packages", 2, 21, age=4)
        self.fail_validation(2, retry=True)
        self.add("source", 3, 30)
        self.add("toolchain", 3, 31)
        listing = self.responses["/actions/runs/2/attempts/1/jobs"]
        listing.update(total_count=2, jobs=listing["jobs"][:1])
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "datetime", wraps=datetime) as clock, \
                patch.object(storage.time, "sleep") as delay:
            clock.now.return_value = NOW
            with self.assertRaisesRegex(ValueError, "Incomplete Actions"):
                storage.main()
            self.assertEqual(delay.call_count, 2)
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()

    def test_artifact_pagination_restarts_on_overlap(self):
        first = dict(total_count=101, artifacts=[dict(id=i) for i in range(1, 101)])
        overlap = dict(total_count=101, artifacts=[dict(id=100)])
        final = dict(total_count=101, artifacts=[dict(id=101)])
        with patch.object(storage, "api", side_effect=[first, overlap, first, final]) as api, \
                patch.object(storage.time, "sleep") as delay:
            rows = list(storage.pages("/actions/artifacts", "artifacts"))
        self.assertEqual([r["id"] for r in rows], list(range(1, 102)))
        self.assertEqual(api.call_count, 4)
        delay.assert_called_once()

    def test_same_run_retry_must_publish_a_verified_successor_before_rotation(self):
        self.add("packages", 1, 10, age=5)
        failed, _ = self.fail_validation(1, retry=True)
        winner = self.add("packages", 1, 11, age=1, attempt=2)
        self.responses["/actions/runs/1"] = self.responses["/actions/runs/1/attempts/2"]
        failed["updated_at"] = self.responses["/actions/runs/1"]["updated_at"]
        self.assertEqual(self.rotation(), {("release", 10)})
        with patch.dict(self.responses, {"/releases/11": dict(winner, assets=[])}):
            self.assertFalse(self.rotation())
        with patch.dict(self.responses["/actions/runs/1/attempts/2/jobs"]["jobs"][0]["steps"][-1], conclusion="skipped"):
            self.assertFalse(self.rotation())

    def test_failure_newer_than_last_valid_package_waits_for_next_success(self):
        self.add("packages", 1, 10, age=5)
        self.add("packages", 2, 20, age=3, artifact=True)
        _, job = self.fail_validation(2)
        job["steps"][0]["name"] = storage.resolver.REBUILT_PACKAGES
        job["steps"].insert(0, dict(job["steps"][0], name="Record the compiler tree before building packages"))
        self.assertFalse(self.rotation())
        self.assertEqual(self.latest(), {"packages": NOW - timedelta(hours=5)})
        self.add("packages", 3, 30)
        self.assertEqual(self.rotation(), {("release", 10), ("artifact", 20)})

    def test_retry_accepts_only_consumed_compilers_at_original_age(self):
        url = "/actions/runs/2"
        for i, stage in enumerate(("toolchain", "llvm", "rust")):
            self.add(stage, 1, 10 + i, age=29 * 24)
            self.add(stage, 2, 20 + i, age=25 * 24, artifact=stage == "rust")
        self.add("source", 2, 23, age=25 * 24)
        self.add("packages", 2, 24, age=25 * 24)
        self.responses[url + "/attempts/1"]["conclusion"] = "failure"
        original = self.responses[url + "/attempts/1/jobs"]["jobs"]
        rust = next(j for j in original if j["name"] == "rust / rust")
        rust["steps"].append(dict(rust["steps"][0], name="Restore llvm 2/1 release/21"))
        self.add("packages", 2, 25, age=25 * 24 - 1, attempt=2)
        self.responses[url] = self.responses[url + "/attempts/2"]
        retried = self.responses[url + "/attempts/2/jobs"]["jobs"][0]
        retried["steps"].extend(dict(retried["steps"][0], name=s) for s in (
            "Restore sources and compilers", "Verify the restored Rust compiler",
            "Verified toolchain 2/1 release/20", "Verified rust 2/1 artifact/22"))
        self.assertEqual(self.latest(), {"packages": NOW - timedelta(hours=25 * 24 - 1),
                                        **{stage: NOW - timedelta(days=25) for stage in ("toolchain", "llvm", "rust")}})
        self.assertEqual(self.rotation(), {("release", i) for i in (10, 11, 12, 24)})
        for change in ({"conclusion": "failure"}, {"head_sha": "b" * 40}, {"status": "in_progress"}):
            with patch.dict(self.responses[url], change):
                self.assertEqual(self.latest()["rust"], NOW - timedelta(days=29))
                self.assertFalse(self.rotation() & {("release", i) for i in (10, 11, 12)})
        with patch.dict(rust, conclusion="failure"):
            self.assertEqual(self.latest()["llvm"], NOW - timedelta(days=29))
            self.assertEqual(self.latest()["rust"], NOW - timedelta(days=29))
        with patch.dict(retried["steps"][-2], name="Verified toolchain 2/1 artifact/20"):
            self.assertEqual(self.latest()["toolchain"], NOW - timedelta(days=29))
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()

    def test_missing_winner_tag_after_listing_keeps_the_old_checkpoint(self):
        self.add("rust", 1, 10, age=5, artifact=True)
        winner = self.add("rust", 2, 20)
        path = "/git/ref/tags/" + winner["tag_name"]

        def disappear(endpoint="", **kwargs):
            if endpoint == "/releases/20":
                self.responses[path] = None
            return self.api(endpoint, **kwargs)

        with patch.object(storage, "api", side_effect=disappear):
            self.assertFalse(self.rotation())
        self.assertIsNone(self.responses[path])
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()

    def test_retry_chooses_the_verified_fallback_even_when_release_exists(self):
        # Release publication succeeded, but confirmation failed and save-state
        # returned its Actions fallback to the downstream jobs.
        self.add("rust", 1, 10, age=5)
        self.add("rust", 2, 20, age=3)
        self.add("rust", 2, 21, age=3 - 1 / 120, artifact=True)
        url = "/actions/runs/2"
        self.responses[url + "/attempts/1"]["conclusion"] = "failure"
        self.add("packages", 2, 25, age=2, attempt=2)
        self.responses[url] = self.responses[url + "/attempts/2"]
        retry = self.responses[url + "/attempts/2/jobs"]["jobs"][0]
        retry["steps"].extend(dict(retry["steps"][0], name=name) for name in (
            "Restore sources and compilers", "Verify the restored Rust compiler", "Verified rust 2/1 artifact/21"))
        self.assertEqual(self.latest()["rust"], NOW - timedelta(hours=3) + timedelta(seconds=30))
        self.assertEqual(self.rotation(), {("release", 10), ("release", 20)})
        with patch.dict(retry["steps"][-1], name="Verified rust 2/1 release/20"):
            self.assertEqual(self.latest()["rust"], NOW - timedelta(hours=3))
            self.assertEqual(self.rotation(), {("release", 10), ("artifact", 21)})
        with patch.dict(retry["steps"][-1], name="Verified rust 2/1 release/21"):
            self.assertEqual(self.latest()["rust"], NOW - timedelta(hours=5))
            self.assertFalse(self.rotation())
        # Never silently substitute the release if the actual survivor changed.
        with patch.dict(self.responses, {"/actions/artifacts/21": None}):
            self.assertNotIn("rust", self.latest())
            self.assertFalse(self.rotation())

    def test_ignore_only_download_counts_during_inventory_rotation_and_removal(self):
        old = self.add("rust", 1, 10, age=5)
        new = self.add("rust", 2, 20, age=4)
        for r in (old, new):
            for asset in r["assets"]:
                asset["download_count"] = 0
            self.responses[f"/releases/{r['id']}"] = dict(r, assets=[dict(a, download_count=1) for a in r["assets"]])
        self.assertEqual(self.latest(), {"rust": NOW - timedelta(hours=4)})
        plan = self.plan()
        self.assertEqual(plan.keys(), {("release", 10)})
        for change in ({"digest": "sha256:" + "d" * 64}, {"id": 12}, {"name": "other"},
                       {"size": 124}, {"state": "new"}, {"uploader": dict(BOT, id=12)}):
            with self.subTest(change=change), patch.dict(self.responses["/releases/20"]["assets"][1], change):
                self.assertFalse(self.latest())
                self.assertFalse(self.rotation())
            with patch.dict(self.responses["/releases/10"]["assets"][0], change):
                storage.cleanup(self.releases, 123, NOW, plan)
                self.assertFalse(self.deleted)
                self.delete_tag.assert_not_called()
        storage.cleanup(self.releases, 123, NOW, plan)
        self.assertEqual(self.deleted, ["/releases/10"])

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
        with patch.dict(run, path=".github/workflows/build.yml"):
            self.assertFalse(self.rotation())
        with patch.dict(job, name="build / firmware / firmware"):
            self.assertFalse(self.rotation())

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

    def test_only_unchanged_checkpoint_artifacts_are_removed(self):
        old = self.add("rust", 1, 10, age=7, artifact=True)
        self.add("rust", 2, 20, age=5, artifact=True)
        self.add("rust", 3, 30)
        self.responses["/actions/artifacts/10"] = dict(old, digest="changed")
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            storage.main()
        self.assertEqual(self.deleted, ["/actions/artifacts/20"])

    def test_replacements_changed_during_last_busy_check_prevent_deletion(self):
        self.add("source", 1, 10, age=4)
        self.add("rust", 1, 11, age=4, artifact=True)
        self.add("source", 2, 20)
        newest = self.add("rust", 2, 21, artifact=True)
        first_pass = len(storage.ACTIVE_STATES)

        def change(path="", **kwargs):
            if path.startswith("/actions/runs?") and self.active_checks >= first_pass:
                self.responses["/releases/20"] = None
                self.responses["/actions/artifacts/21"] = dict(newest, expired=True)
            return self.api(path, **kwargs)

        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "datetime", wraps=datetime) as clock, \
                patch.object(storage, "api", side_effect=change):
            clock.now.return_value = NOW
            storage.main()
        self.assertGreater(self.active_checks, first_pass)
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()
        self.assertEqual(self.output.getvalue().count("Skipping removal"), 2)

    def test_old_cleanup_rerun_cannot_remove_the_last_shared_checkpoints(self):
        # Both saves belong to the rerun checkout, but only run 1 is an
        # ancestor of the rewritten main. The old plan must not be applied.
        self.add("rust", 1, 10, age=5)
        self.add("toolchain", 1, 11, age=5, artifact=True)
        self.add("rust", 2, 20)
        self.add("toolchain", 2, 21)
        self.tip.return_value = f"{2:040x}"
        self.assertEqual(self.rotation(), {("release", 10), ("artifact", 11)})
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            with self.assertRaisesRegex(ValueError, "tip of main"):
                storage.main()
            self.artifacts.clear()
            with self.assertRaisesRegex(ValueError, "tip of main"):
                storage.main()
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()

    def test_main_changes_after_first_artifact_before_expired_release(self):
        self.add("rust", 1, 10, age=5, artifact=True)
        self.add("rust", 2, 20)
        self.add("source", 3, 30, age=7 * 24)

        def change(path="", **kwargs):
            result = self.api(path, **kwargs)
            if self.deleted:
                self.responses["/git/ref/heads/main"]["object"]["sha"] = "e" * 40
            return result

        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "datetime", wraps=datetime) as clock, \
                patch.object(storage, "api", side_effect=change):
            clock.now.return_value = NOW
            with self.assertRaisesRegex(ValueError, "tip of main"):
                storage.main()
        self.assertEqual(self.deleted, ["/actions/artifacts/10"])
        self.delete_tag.assert_not_called()

    def test_failed_branch_lookup_stops_the_whole_release_batch(self):
        self.add("source", 1, 10, age=7 * 24)
        self.add("source", 2, 20, age=7 * 24)

        def fail(path, **kwargs):
            if path == "/git/ref/heads/main":
                raise TimeoutError()
            return self.api(path, **kwargs)

        with patch.object(storage, "api", side_effect=fail) as calls, self.assertRaisesRegex(RuntimeError, "main"):
            storage.cleanup(self.releases, 123, NOW)
        self.assertNotIn("/releases/20", [c.args[0] for c in calls.call_args_list])
        self.assertFalse(self.deleted)
        self.delete_tag.assert_not_called()

    def test_dry_run_and_build_starting_after_listing_prevent_all_writes(self):
        old_source = self.add("source", 1, 10, age=5)
        old_rust = self.add("rust", 1, 11, age=5, artifact=True)
        self.add("source", 2, 20)
        self.add("rust", 2, 21)
        env = {"GITHUB_REPOSITORY": storage.REPO, "GITHUB_REPOSITORY_ID": "123"}
        with patch.dict(os.environ, env), patch.object(storage, "datetime", wraps=datetime) as clock:
            clock.now.return_value = NOW
            with patch.object(storage, "require_current_main") as check:
                storage.main(dry_run=True)
                check.assert_not_called()
            self.assertIn(old_source["tag_name"], self.output.getvalue())
            self.assertIn(old_rust["name"], self.output.getvalue())
            self.assertFalse(self.deleted)
            self.delete_tag.assert_not_called()
            self.active_checks, self.busy_after_listing = 0, True
            storage.main()
            self.assertGreater(self.active_checks, len(storage.ACTIVE_STATES))
            self.assertFalse(self.deleted)
            self.delete_tag.assert_not_called()
            self.active_checks, self.busy_after_listing = 0, False
            storage.main()
            self.assertCountEqual(self.deleted, ["/releases/10", "/actions/artifacts/11"])
            self.delete_tag.assert_called_once()

    def test_old_items_expire_without_a_successor_and_fresh_items_are_rechecked(self):
        self.add("source", 1, 10, age=7 * 24)
        self.add("llvm", 2, 20, age=30 * 24)
        old = self.add("rust", 3, 30, age=8)
        self.add("rust", 4, 40)
        plan = self.plan()
        self.assertEqual(plan.keys(), {("release", 30)})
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
