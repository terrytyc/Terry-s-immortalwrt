"""Choose when to re-resolve stable sources without provisioning a firmware image."""
from datetime import datetime, timedelta, timezone
import http.client
import importlib.util
import os
from pathlib import Path
import sys
from urllib.parse import urlencode

spec = importlib.util.spec_from_file_location("storage", Path(__file__).with_name("cleanup-release-storage.py"))
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)
STAGES = ("toolchain", "llvm", "rust", "packages")
WEEKLY = "17 19 * * 4"
DAILY = "17 19 * * 0-3,5-6"
WEEKLY_BOOT = "Verified weekly second boot"


def week_start(now, *, boot=False):
    local = now.astimezone(storage.BEIJING)
    # Formal second-boot tests use calendar weeks. Upstream checks start on Friday.
    first_day = 0 if boot else 4
    days = (local.weekday() - first_day) % 7
    return (local - timedelta(days=days)).replace(hour=0, minute=0, second=0, microsecond=0)


def completed_this_week(now, *, boot=False):
    """A plan-only success provides no evidence that the upstream was checked."""
    start = week_start(now, boot=boot)
    # GitHub filters by the original creation time, even for a rerun up to
    # 30 days later. Allow two more days for a build crossing the boundary.
    since = (start - timedelta(days=32)).astimezone(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")
    query = urlencode({"branch": "main", "status": "success", "created": ">=" + since})
    stage = "packages" if boot else "toolchain"
    label = WEEKLY_BOOT if boot else "Compute stage fingerprints"
    current = storage.resolver.checkout_revision()
    for run in storage.pages("/actions/runs?" + query, "workflow_runs"):
        path = run.get("path")
        if path not in (storage.FIRMWARE_PATHS if boot else storage.BUILD_PATHS):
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
        name = storage.resolver.WORKFLOW_PREFIX[path] + storage.resolver.PRODUCERS[stage][0]
        jobs = storage.pages(f"/actions/runs/{origin.run}/attempts/{origin.attempt}/jobs", "jobs")
        for job in jobs:
            if job.get("name") != name or not storage.resolver.completed_job(job, origin):
                continue
            for step in job.get("steps") or []:
                if step.get("name") == label and step.get("conclusion") == "success":
                    finished = storage.utc(step.get("completed_at"))
                    if finished and max(start, created) <= finished <= updated:
                        return True
    return False


def reboot_due(now):
    try:
        return not completed_this_week(now, boot=True)
    except (OSError, http.client.HTTPException, ValueError, KeyError, TypeError):
        print("::warning::Weekly boot history unavailable. Running the extra boot check.")
        return True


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
    latest = storage.latest_checkpoints(list(storage.pages("/releases")),
                                        list(storage.pages("/actions/artifacts", "artifacts")), repo["id"], now)
    due = [stage for stage in STAGES if stage not in latest or now - latest[stage] >= storage.resolver.REFRESH_AFTER]
    if due or not completed_this_week(now):
        # Inventory may have taken many API calls. Recheck only if about to start.
        if storage.build_active(formal_only=True):
            return False, busy
        if not due:
            return True, "最近一次周五以来尚未完成上游核对，补做一次稳定版和依赖解析。"
        return True, "检查点缺失或已满 25 天，需刷新 " + "、".join(due) + "。"
    return False, "四个长期检查点均未满 25 天，今天无需编译。"


if __name__ == "__main__" and sys.argv[1:] == ["--reboot"]:
    if (os.environ["GITHUB_REPOSITORY"] != storage.REPO or os.environ["GITHUB_EVENT_NAME"] != "workflow_dispatch"
            or os.environ["GITHUB_REF"] != "refs/heads/main"):
        raise SystemExit("Expected trusted formal build.")
    with open(os.environ["GITHUB_ENV"], "a", encoding="utf-8") as out:
        print("TERRY_REBOOT_TEST=" + str(int(reboot_due(datetime.now(timezone.utc)))), file=out)
elif __name__ == "__main__":
    if (os.environ["GITHUB_REPOSITORY"] != storage.REPO or os.environ["GITHUB_EVENT_NAME"] != "schedule"
            or os.environ["GITHUB_REF"] != "refs/heads/main"):
        raise SystemExit("Expected trusted main schedule.")
    enabled, message = plan(os.environ["SCHEDULE"], datetime.now(timezone.utc))
    print(message)
    with open(os.environ["GITHUB_STEP_SUMMARY"], "a", encoding="utf-8") as out:
        print(message, file=out)
    with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
        print("build=" + str(enabled).lower(), file=out)
