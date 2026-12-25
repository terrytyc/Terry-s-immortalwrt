"""Scheduled refresh decisions use publication dates, never last cache access."""
from datetime import datetime, timedelta, timezone
import importlib.util
from pathlib import Path
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
spec = importlib.util.spec_from_file_location("plan", ROOT / "scripts/prebuild-plan.py")
plan = importlib.util.module_from_spec(spec)
spec.loader.exec_module(plan)
NOW = datetime(2026, 12, 25, 19, 17, tzinfo=timezone.utc)


class PlanTest(unittest.TestCase):
    def setUp(self):
        self.active = set()
        self.state = "queued"
        self.stamps = {s: NOW - timedelta(days=25) + timedelta(seconds=1) for s in plan.STAGES}
        def api(path=""):
            if path == "":
                return {"id": 1489333502, "full_name": plan.storage.REPO}
            workflow = path.split("/")[3]
            self.assertIn(workflow, {"build.yml", "build-router.yml"})
            self.assertIn("branch=main&event=workflow_dispatch&status=", path)
            status = path.split("&status=")[1].split("&")[0]
            runs = [{"status": status}] if workflow in self.active and status == self.state else []
            return {"workflow_runs": runs}
        self.enterContext(patch.object(plan.storage, "api", side_effect=api))
        self.enterContext(patch.object(plan.storage, "pages", return_value=[]))
        self.latest = self.enterContext(patch.object(plan.storage, "latest_checkpoints", return_value=self.stamps))

    def test_check_only_when_fresh_and_recheck_upstream_weekly(self):
        self.assertFalse(plan.plan(plan.DAILY, NOW)[0])
        self.assertTrue(plan.plan(plan.WEEKLY, NOW)[0])
        self.latest.assert_called_once()
        schedule = (ROOT / ".github/workflows/prebuild.yml").read_text()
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

    def test_active_build_or_catalog_error(self):
        for workflow in ("build.yml", "build-router.yml"):
            self.active = {workflow}
            for state in ("queued", "in_progress", "pending", "waiting", "requested"):
                self.state = state
                for trigger in (plan.DAILY, plan.WEEKLY):
                    self.assertFalse(plan.plan(trigger, NOW)[0])
        self.latest.assert_not_called()
        self.active.clear()
        self.latest.side_effect = OSError
        with self.assertRaises(OSError):
            plan.plan(plan.DAILY, NOW)


if __name__ == "__main__":
    unittest.main()
