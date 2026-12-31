"""Scheduled refresh decisions use publication dates, never last cache access."""
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
from urllib.parse import parse_qs, urlsplit
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("plan", ROOT / "scripts/prebuild-plan.py")
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)
NOW = datetime(2026, 12, 25, 19, 17, tzinfo=timezone.utc)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.active = False
        self.state = "queued"
        self.stamps = {s: NOW - timedelta(days=25) + timedelta(seconds=1) for s in plan.STAGES}
        def api(path="", **kwargs):
            if path == "":
                return {"id": 1489333502, "full_name": plan.storage.REPO}
            self.assertTrue(path.startswith("/actions/runs?branch=main&status="))
            state = parse_qs(urlsplit(path).query)["status"][0]
            runs = [dict(id=10, path=plan.storage.resolver.FORMAL, event="workflow_dispatch", head_branch="main",
                         status=state)] if self.active and state == self.state else []
            return {"total_count": len(runs), "workflow_runs": runs}
        self.enterContext(patch.object(plan.storage, "api", side_effect=api))
        self.tip = self.enterContext(patch.object(plan.storage.resolver, "checkout_revision", return_value="b" * 40))
        self.compatible = self.enterContext(patch.object(plan.storage.resolver, "compatible_revision", return_value=True))
        self.path = plan.storage.resolver.PREBUILD
        self.history = []
        self.jobs = []
        def pages(path, key=None):
            if key == "workflow_runs":
                query = parse_qs(urlsplit(path).query)
                self.assertEqual(query["branch"], ["main"])
                if query["status"] != ["success"]:
                    return self.read_pages(path, key)
                self.assertEqual(query["status"], ["success"])
                self.since = query["created"]
                return self.history
            if key == "jobs":
                self.assertEqual(path, "/actions/runs/44/attempts/2/jobs")
                return self.jobs
            return []
        self.read_pages = plan.storage.pages
        self.pages = self.enterContext(patch.object(plan.storage, "pages", side_effect=pages))
        self.add_history(self.path, "toolchain", "Compute stage fingerprints")
        self.latest = self.enterContext(patch.object(plan.storage, "latest_checkpoints", return_value=self.stamps))

    def add_history(self, path, stage, label):
        scheduled = path == self.path
        common = dict(run_attempt=2, head_branch="main", head_sha="a" * 40, status="completed", conclusion="success")
        repo = dict(id=1489333502)
        self.history[:] = [dict(common, id=44, path=path, event="schedule" if scheduled else "workflow_dispatch",
                                repository=repo, head_repository=repo, created_at="2026-12-24T15:55:00Z",
                                updated_at="2026-12-24T16:05:00Z")]
        name = plan.storage.resolver.PRODUCERS[stage][0]
        step = dict(name=label, conclusion="success", completed_at="2026-12-24T16:00:00Z")
        self.jobs[:] = [dict(common, id=45, run_id=44, name=name, steps=[step])]

    def test_history_rewrite_invalidates_weekly_check(self):
        self.compatible.return_value = False
        self.assertTrue(plan.plan(plan.DAILY, NOW)[0])
        self.compatible.assert_called_once_with("a" * 40, "b" * 40)
        self.assertFalse(any("/jobs" in call.args[0] for call in self.pages.call_args_list))
        self.tip.side_effect = ValueError("history unavailable")
        with self.assertRaises(ValueError):
            plan.plan(plan.DAILY, NOW)

    def test_inventory_and_weekly_jobs_fetch_full_history(self):
        for name in ("prebuild", "cleanup-storage", "firmware", "toolchain"):
            with self.subTest(name=name):
                text = (ROOT / f".github/workflows/{name}.yml").read_text()
                self.assertIn("fetch-depth: 0", text)

    def test_inventory_and_weekly_check_share_jobs_only_within_one_plan(self):
        path = "/actions/runs/44/attempts/2/jobs"

        def inventory(releases, artifacts, repo_id, now, get):
            self.assertEqual(get(path, "jobs"), self.jobs)
            return self.stamps

        self.latest.side_effect = inventory
        self.assertFalse(plan.plan(plan.DAILY, NOW)[0])
        self.jobs.clear()
        self.assertTrue(plan.plan(plan.DAILY, NOW)[0])
        self.assertEqual(sum(call.args[0] == path for call in self.pages.call_args_list), 2)

    def test_daily_backfills_a_skipped_week_without_counting_plan_only_or_stale_jobs(self):
        self.assertFalse(plan.plan(plan.DAILY, NOW)[0])
        self.assertEqual(self.since, [">=2026-11-22T16:00:00Z"])
        for record, values in ((self.jobs[0]["steps"][0], {"completed_at": "2026-12-24T15:59:59Z"}),
                               (self.jobs[0]["steps"][0], {"completed_at": None}),
                               (self.jobs[0]["steps"][0], {"completed_at": "2026-12-24T16:05:01Z"}),
                               (self.history[0], {"created_at": "2026-12-24T16:00:01Z"}),
                               (self.history[0], {"conclusion": "failure"}),
                               (self.history[0], {"head_repository": {"id": 1}}),
                               (self.jobs[0], {"name": "plan"}), (self.jobs[0], {"run_attempt": 1}),
                               (self.jobs[0]["steps"][0], {"conclusion": "skipped"})):
            with self.subTest(values=values), patch.dict(record, values):
                self.assertTrue(plan.plan(plan.DAILY, NOW)[0])
        self.history.clear()
        self.assertTrue(plan.plan(plan.DAILY, NOW)[0])
        self.add_history(plan.storage.resolver.FORMAL, "toolchain", "Compute stage fingerprints")
        self.assertFalse(plan.plan(plan.DAILY, NOW)[0])
        self.assertTrue(plan.plan(plan.WEEKLY, NOW)[0])

    def test_incomplete_run_history_never_triggers_a_catch_up_build(self):
        self.pages.side_effect = self.read_pages
        read = plan.storage.api.side_effect
        responses = []

        def api(path="", **kwargs):
            if path == "/releases?per_page=100&page=1":
                return []
            if path == "/actions/artifacts?per_page=100&page=1":
                return {"total_count": 0, "artifacts": []}
            if path == "/actions/runs/44/attempts/2/jobs?per_page=100&page=1":
                return {"total_count": 1, "jobs": self.jobs}
            if path.startswith("/actions/runs?") and "status=success" in path:
                return responses.pop(0)
            return read(path)

        missing = {"total_count": 1, "workflow_runs": []}
        duplicate = {"total_count": 2, "workflow_runs": self.history * 2}
        capped = {"total_count": 1001, "workflow_runs": []}
        with patch.object(plan.storage, "api", side_effect=api), patch.object(plan.storage.time, "sleep"):
            for invalid in (missing, duplicate, capped):
                responses[:] = [invalid] * 3
                with self.subTest(total=invalid["total_count"]), self.assertRaises(ValueError):
                    plan.plan(plan.DAILY, NOW)
                self.assertFalse(responses)
            responses[:] = [missing, {"total_count": 1, "workflow_runs": self.history}]
            self.assertFalse(plan.plan(plan.DAILY, NOW)[0])
            self.assertFalse(responses)
            responses[:] = [{"total_count": 0, "workflow_runs": []}]
            self.assertTrue(plan.plan(plan.DAILY, NOW)[0])

    def test_workflow_run_pages_must_be_complete_before_exposing_any_result(self):
        first = {"total_count": 101, "workflow_runs": [{"id": i} for i in range(1, 101)]}
        last = {"total_count": 101, "workflow_runs": [{"id": 101}]}
        with patch.object(plan.storage, "api", side_effect=[first, last]) as get:
            rows = list(self.read_pages("/actions/runs?branch=main", "workflow_runs"))
            self.assertEqual([run["id"] for run in rows], list(range(1, 102)))
            self.assertEqual([call.args[0] for call in get.call_args_list],
                             [f"/actions/runs?branch=main&per_page=100&page={i}" for i in (1, 2)])
        overlap = dict(last, workflow_runs=[{"id": 1}])
        with patch.object(plan.storage, "api", side_effect=[first, overlap] * 3) as get, \
                patch.object(plan.storage.time, "sleep"), self.assertRaises(ValueError):
            next(self.read_pages("/actions/runs?branch=main", "workflow_runs"))
        self.assertEqual(get.call_count, 6)

    def test_friday_resets_upstream_even_across_years(self):
        monday = datetime(2026, 12, 27, 16, tzinfo=timezone.utc)
        friday = datetime(2026, 12, 31, 16, tzinfo=timezone.utc)
        self.stamps.update({s: NOW for s in plan.STAGES})
        self.assertFalse(plan.plan(plan.DAILY, monday)[0])
        self.assertFalse(plan.plan(plan.DAILY, friday - timedelta(seconds=1))[0])
        self.assertEqual(self.since, [">=2026-11-22T16:00:00Z"])
        self.assertTrue(plan.plan(plan.DAILY, friday + timedelta(days=1))[0])
        self.assertEqual(self.since, [">=2026-11-29T16:00:00Z"])

    def test_late_reruns_and_cross_midnight_steps_count_in_the_week_completed(self):
        self.add_history(plan.storage.resolver.FORMAL, "toolchain", "Compute stage fingerprints")
        boundary = plan.week_start(NOW)
        run, step = self.history[0], self.jobs[0]["steps"][0]
        run["updated_at"] = (boundary + timedelta(minutes=11)).isoformat()
        for age in (timedelta(minutes=5), timedelta(days=29)):
            run["created_at"] = (boundary - age).isoformat()
            step["completed_at"] = (boundary + timedelta(minutes=10)).isoformat()
            with self.subTest(age=age):
                self.assertTrue(plan.completed_this_week(NOW, plan.storage.attempt_reader()))
                step["completed_at"] = (boundary - timedelta(seconds=1)).isoformat()
                self.assertFalse(plan.completed_this_week(NOW, plan.storage.attempt_reader()))
        run["updated_at"] = (boundary - timedelta(seconds=1)).isoformat()
        self.pages.reset_mock()
        self.assertFalse(plan.completed_this_week(NOW, plan.storage.attempt_reader()))
        self.pages.assert_called_once()

    def test_check_only_when_fresh_and_recheck_upstream_weekly(self):
        self.assertFalse(plan.plan(plan.DAILY, NOW)[0])
        self.assertTrue(plan.plan(plan.WEEKLY, NOW)[0])
        self.latest.assert_called_once()
        schedule = (ROOT / ".github/workflows/prebuild.yml").read_text()
        self.assertEqual(plan.WEEKLY, "17 19 * * THU")
        self.assertEqual(plan.DAILY, "17 19 * * SUN-WED,FRI-SAT")
        self.assertEqual(schedule.count("- cron:"), 2)
        for value in (plan.DAILY, plan.WEEKLY):
            self.assertIn(f"- cron: '{value}'", schedule)
        self.assertNotIn("PPPOE", schedule)
        self.assertNotIn("workflow_dispatch:", schedule)

    def test_missing_or_25_days_old(self):
        for stage in plan.STAGES:
            with self.subTest(stage=stage):
                stamp = self.stamps.pop(stage)
                self.assertTrue(plan.plan(plan.DAILY, NOW)[0])
                self.stamps[stage] = NOW - timedelta(days=25)
                self.assertTrue(plan.plan(plan.DAILY, NOW)[0])
                self.stamps[stage] = stamp
        self.assertFalse(plan.plan(plan.DAILY, NOW)[0])

    def test_dispatch_leaving_queue_between_status_reads_is_still_detected(self):
        read = plan.storage.api.side_effect
        self.active = True
        def move(path="", **kwargs):
            response = read(path, **kwargs)
            if "status=requested" in path:
                self.state = "in_progress"
            return response
        with patch.object(plan.storage, "api", side_effect=move):
            self.assertFalse(plan.plan(plan.WEEKLY, NOW)[0])
        self.latest.assert_not_called()

    def test_dispatch_during_inventory_prevents_refresh(self):
        def inventory(*args):
            self.active = True
            return {}
        self.latest.side_effect = inventory
        self.assertFalse(plan.plan(plan.DAILY, NOW)[0])
        self.latest.assert_called_once()

    def test_active_build_or_catalog_error(self):
        self.active = True
        for self.state in ("queued", "in_progress", "pending", "waiting", "requested"):
            for trigger in (plan.DAILY, plan.WEEKLY):
                self.assertFalse(plan.plan(trigger, NOW)[0])
        self.latest.assert_not_called()
        self.active = False
        self.latest.side_effect = OSError
        with self.assertRaises(OSError):
            plan.plan(plan.DAILY, NOW)


if __name__ == "__main__":
    unittest.main()
