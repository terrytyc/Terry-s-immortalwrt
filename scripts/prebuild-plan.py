"""Choose when to re-resolve stable sources without provisioning a firmware image."""
from datetime import datetime, timezone
import importlib.util
import os
from pathlib import Path

spec = importlib.util.spec_from_file_location("storage", Path(__file__).with_name("cleanup-release-storage.py"))
storage = importlib.util.module_from_spec(spec)
spec.loader.exec_module(storage)
STAGES = ("toolchain", "llvm", "rust", "packages")
WEEKLY = "17 19 * * 0"
DAILY = "17 19 * * 1-6"


def plan(schedule, now):
    if schedule not in {WEEKLY, DAILY}:
        raise ValueError("Unexpected schedule")
    repo = storage.api()
    if repo["id"] != 1489333502 or repo["full_name"] != storage.REPO:
        raise ValueError("Wrong repository")
    for workflow in ("build.yml", "build-router.yml"):
        # Re-running an old dispatch does not move it to the first page.
        path = f"/actions/workflows/{workflow}/runs?branch=main&event=workflow_dispatch"
        for status in ("in_progress", "queued", "waiting", "pending", "requested"):
            if storage.api(f"{path}&status={status}&per_page=1")["workflow_runs"]:
                return False, "已有正式打包任务，跳过本次预编译。"
    if schedule == WEEKLY:
        return True, "每周重新解析稳定版上游和依赖，按阶段指纹复用或重编。"
    latest = storage.latest_checkpoints(list(storage.pages("/releases")),
                                        list(storage.pages("/actions/artifacts", "artifacts")), repo["id"], now)
    due = [stage for stage in STAGES if stage not in latest or now - latest[stage] >= storage.resolver.REFRESH_AFTER]
    if due:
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
