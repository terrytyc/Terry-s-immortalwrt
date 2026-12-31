"""Choose when to re-resolve stable sources without provisioning a firmware image."""
from datetime import datetime, timedelta, timezone
import importlib.util
import os
from pathlib import Path
from urllib.parse import urlencode

spec = importlib.util.spec_from_file_location("storage", Path(__file__).with_name("cleanup-release-storage.py"))
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)
STAGES = ("toolchain", "llvm", "rust", "packages")
WEEKLY = "17 19 * * THU"
DAILY = "17 19 * * SUN-WED,FRI-SAT"


def week_start(now):
    local = now.astimezone(storage.BEIJING)
    days = (local.weekday() - 4) % 7
    return (local - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)


def completed_this_week(now, get):
    """A plan-only success provides no evidence that the upstream was checked."""
    start = week_start(now)
    # GitHub filters by the original creation time, even for a rerun up to
    # 30 days later. Allow two more days for a build crossing the boundary.
    since = (start - timedelta(days=32)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urlencode({"branch": "main", "status": "success", "created": ">=" + since})
    current = storage.resolver.checkout_revision()
    for run in storage.pages("/actions/runs?" + query, "workflow_runs"):
        path = run.get("path")
        if path not in storage.resolver.WORKFLOW_EVENTS:
            continue
        origin = storage.resolver.Origin(run["id"], run["run_attempt"], run["head_sha"])
        created, updated = storage.utc(run.get("created_at")), storage.utc(run.get("updated_at"))
        # Skip older runs without querying their jobs. Only a completed step
        # can earn credit, even if the run itself finished after midnight.
        if (str(origin.run) == os.getenv("GITHUB_RUN_ID") or not created or not updated
                or not max(start, created) <= updated <= now
                or run.get("conclusion") != "success" or not storage.resolver.trusted_run(run, origin, "1489333502")
                or not storage.resolver.compatible_revision(origin.sha, current)):
            continue
        name = storage.resolver.PRODUCERS["toolchain"][0]
        jobs = get(f"/actions/runs/{origin.run}/attempts/{origin.attempt}/jobs", "jobs")
        for job in jobs:
            if job.get("name") != name or not storage.resolver.completed_job(job, origin):
                continue
            for step in job.get("steps") or []:
                if step.get("name") == "Compute stage fingerprints" and step.get("conclusion") == "success":
                    finished = storage.utc(step.get("completed_at"))
                    if finished and max(start, created) <= finished <= updated:
                        return True
    return False


def plan(schedule, now):
    if schedule not in {WEEKLY, DAILY}:
        raise ValueError("Unexpected schedule")
    repo = storage.api()
    if repo["id"] != 1489333502 or repo["full_name"] != storage.REPO:
        raise ValueError("Wrong repository")
    busy = "已有正式打包任务，跳过本次预编译。"
    if storage.build_active(formal_only=True):
        return False, busy
    if schedule == WEEKLY:
        return True, "每周重新解析稳定版上游和依赖，按阶段指纹复用或重编。"
    get = storage.attempt_reader()
    latest = storage.latest_checkpoints(storage.pages("/releases"), storage.pages("/actions/artifacts", "artifacts"),
                                        repo["id"], now, get)
    due = [stage for stage in STAGES if stage not in latest or now - latest[stage] >= storage.resolver.REFRESH_AFTER]
    if due or not completed_this_week(now, get):
        # Inventory may have taken many API calls. Recheck only if about to start.
        if storage.build_active(formal_only=True):
            return False, busy
        if not due:
            return True, "最近一次周五以来尚未完成上游核对，补做一次稳定版和依赖解析。"
        return True, "检查点缺失或已满 25 天，需刷新 " + "、".join(due) + "。"
    return False, "四个长期检查点均未满 25 天，今天无需编译。"


if __name__ == "__main__":
    if (os.environ["GITHUB_REPOSITORY"] != storage.REPO or os.environ["GITHUB_EVENT_NAME"] != "schedule"
            or os.environ["GITHUB_REF"] != "refs/heads/main"):
        raise SystemExit("Expected trusted main schedule.")
    enabled, message = plan(os.environ["SCHEDULE"], datetime.now(timezone.utc))
    print(message)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print(message, file=out)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("build=" + str(enabled).lower(), file=out)
