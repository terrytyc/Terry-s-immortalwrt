"""Select immutable build checkpoints from trusted jobs in this repository."""
import argparse
import json
import os
import re
import subprocess
import time
from collections import Counter, defaultdict
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple, Optional


PREBUILD = ".github/workflows/prebuild.yml"
WORKFLOW_PREFIX = {".github/workflows/build.yml": "", ".github/workflows/build-router.yml": "build / ", PREBUILD: ""}
KEY = r"[0-9a-f]{64}"
NAME = re.compile(rf"checkpoint-(toolchain|llvm|rust|packages)-([1-9][0-9]*)-([1-9][0-9]*)-({KEY})(?:-({KEY}))?")
COMPILERS = ("toolchain", "rust", "llvm")
PARTIAL_CANDIDATE_LIMIT = 3
RELEASE_LIFETIME = timedelta(days=30)
REFRESH_AFTER = timedelta(days=25)
BOT = "github-actions[bot]"
CHUNK_SIZE = 1024 ** 3
API_ERRORS = (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError)


class Origin(NamedTuple):
    run: int
    attempt: int
    sha: str


class Artifact(NamedTuple):
    id: int
    key: str
    backend: str
    published: Optional[datetime]
    tag: Optional[str] = None


def api(endpoint, collection=None):
    args = ["gh", "api", endpoint]
    if collection:
        args += ["--paginate", "--slurp"]
    for attempt in range(3):
        try:
            result = json.loads(subprocess.check_output(args, stderr=subprocess.PIPE, timeout=30))
            if not collection:
                if not isinstance(result, dict):
                    raise ValueError("Invalid checkpoint metadata.")
                return result
            # GitHub releases return an array per page, Actions uses a named array.
            if not isinstance(result, list) or not result:
                raise ValueError("Missing checkpoint catalog pages.")
            pages = result if collection == "releases" else [page[collection] for page in result]
            if any(not isinstance(page, list) for page in pages):
                raise ValueError("Invalid checkpoint catalog.")
            return [item for page in pages for item in page]
        except API_ERRORS as exc:
            if (isinstance(exc, subprocess.CalledProcessError) and b"(HTTP 404)" in (exc.stderr or b"")
                    and ("/attempts/" in endpoint or "/git/ref/tags/" in endpoint)):
                # An old release can outlive its Actions run or its Git tag.
                return [] if collection else {}
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def git_ok(*args):
    return subprocess.run(["git", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


@lru_cache(maxsize=None)
def compatible_revision(prior, current):
    # Before this helper existed compiler artifacts used a single, different fingerprint format.
    return (git_ok("merge-base", "--is-ancestor", prior, current)
            and git_ok("cat-file", "-e", f"{prior}:scripts/checkpoint-inputs.py"))


def timestamp(raw):
    try:
        parsed = datetime.fromisoformat(raw.replace("Z", "+00:00"))
        return parsed if parsed.tzinfo else None
    except (ValueError, AttributeError):
        return None


def positive(value):
    return type(value) is int and value > 0


def digest(value):
    return isinstance(value, str) and re.fullmatch(r"sha256:[0-9a-f]{64}", value)


def is_bot(user):
    return isinstance(user, dict) and user.get("login") == BOT


def artifact_sha(item, run_id, repo_id, now):
    run = item.get("workflow_run")
    expires = timestamp(item.get("expires_at"))
    if (isinstance(run, dict) and str(run.get("id")) == run_id and run.get("head_branch") == "main"
            and str(run.get("repository_id")) == repo_id and str(run.get("head_repository_id")) == repo_id
            and item.get("expired") is False and positive(item.get("size_in_bytes"))
            and digest(item.get("digest")) and expires and expires > now):
        return run.get("head_sha")


def sealed_assets(assets):
    if not isinstance(assets, list):
        return False
    sizes = {}
    ids = set()
    for asset in assets:
        if not isinstance(asset, dict):
            return False
        name, asset_id = asset.get("name"), asset.get("id")
        if (not isinstance(name, str) or name in sizes or not positive(asset_id) or asset_id in ids
                or asset.get("state") != "uploaded" or not positive(asset.get("size"))
                or not digest(asset.get("digest")) or not is_bot(asset.get("uploader"))):
            return False
        sizes[name] = asset["size"]
        ids.add(asset_id)
    if "manifest.json" not in sizes:
        return False
    del sizes["manifest.json"]
    if set(sizes) == {"state.tar.zst"}:
        return sizes["state.tar.zst"] <= CHUNK_SIZE
    # Reject gaps and unfinished parts in the listing. The downloader verifies the manifest and the complete payload.
    if not 2 <= len(sizes) <= 999:
        return False
    names = [f"state.tar.zst.part{number:04d}" for number in range(1, len(sizes) + 1)]
    return (set(sizes) == set(names) and all(sizes[name] == CHUNK_SIZE for name in names[:-1])
            and sizes[names[-1]] <= CHUNK_SIZE)


def release_sha(item, tag, repo, run_id, attempt, published, now):
    sha = item.get("target_commitish")
    origin = f"repo={repo} run={run_id} attempt={attempt} sha={sha} tag={tag}"
    if (item.get("name") == tag and is_bot(item.get("author"))
            and item.get("draft") is False and item.get("prerelease") is True
            and published and now - RELEASE_LIFETIME < published <= now
            and item.get("body") in (f"terry-ci-payload-v1 {origin}", f"terry-ci-private-payload-v1 {origin}")
            and sealed_assets(item.get("assets"))):
        return sha


def fingerprint_miss(stage, mode, domain):
    if stage == "packages":
        if mode == "partial":
            return "局部复用基础指纹不同，无法只重编 LuCI 资源"
        if domain == os.getenv("PARTIAL_KEY"):
            return "整包指纹不同但局部复用基础一致，可尝试单独重编 LuCI 资源"
        return "整包指纹不同"
    return {"toolchain": "工具链或内核输入指纹不同", "llvm": "LLVM 或其构建依赖指纹不同",
            "rust": "Rust 或其构建依赖指纹不同"}[stage]


def candidate_groups(items, repo, repo_id, current_run, keys, mode, backend, misses):
    groups = {}
    now = datetime.now(timezone.utc)
    refresh = os.getenv("GITHUB_EVENT_NAME") == "schedule"
    for item in items:
        if not isinstance(item, dict) or not positive(item.get("id")):
            continue
        if backend == "release":
            tag = item.get("tag_name")
            name = tag[len("terry-ci-"):] if isinstance(tag, str) and tag.startswith("terry-ci-") else ""
        else:
            name = item.get("name")
        match = NAME.fullmatch(name) if isinstance(name, str) else None
        if not match:
            continue
        stage, run_id, attempt, full_key, domain = match.groups()
        if stage not in keys or (stage == "packages") != (domain is not None):
            continue
        # Only an exact package receipt from an earlier attempt of this formal
        # run may be considered for resuming an interrupted APK download.
        if run_id == current_run and not (
                mode == "exact" and stage == "packages" and os.getenv("GITHUB_EVENT_NAME") == "workflow_dispatch"
                and int(attempt) < int(os.getenv("GITHUB_RUN_ATTEMPT", "1")) and domain == os.getenv("PARTIAL_KEY")):
            continue
        published = timestamp(item.get("published_at" if backend == "release" else "created_at"))
        if published and published <= now - RELEASE_LIFETIME:
            misses[stage]["Release 超过 30 天" if backend == "release" else "Actions 产物超过 30 天"] += 1
            continue
        if backend == "artifact" and (item.get("expired") is True or
                                      (expires := timestamp(item.get("expires_at"))) and expires <= now):
            misses[stage]["Actions 产物已过期"] += 1
            continue
        # Reusing a checkpoint never changes its original publication time.
        if refresh and (not published or published > now):
            misses[stage]["无法确认检查点保存时间"] += 1
            continue
        if refresh and published <= now - REFRESH_AFTER:
            misses[stage]["检查点已满 25 天，需重新编译"] += 1
            continue
        if (domain if mode == "partial" else full_key) != keys[stage]:
            misses[stage][fingerprint_miss(stage, mode, domain)] += 1
            continue
        sha = (release_sha(item, tag, repo, run_id, attempt, published, now) if backend == "release"
               else artifact_sha(item, run_id, repo_id, now))
        if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
            misses[stage]["来源、元数据或文件完整性校验未通过"] += 1
            continue
        stages = groups.setdefault(Origin(int(run_id), int(attempt), sha), {})
        # A producing attempt must identify exactly one object for this stage on each backend.
        if stage in stages:
            misses[stage]["同一构建重复发布"] += 1
        stages[stage] = None if stage in stages else Artifact(
            item["id"], full_key, backend, published, tag if backend == "release" else None)
    return groups


def catalog(repo, repo_id, current_run, keys, mode, backend, misses):
    endpoint = f"repos/{repo}"
    if backend == "release":
        repository = api(endpoint)
        if (not isinstance(repository, dict) or str(repository.get("id")) != repo_id
                or not isinstance(repository.get("full_name"), str)
                or repository["full_name"].casefold() != repo.casefold()):
            raise ValueError("Checkpoint catalog repository identity mismatch.")
        items = api(f"{endpoint}/releases?per_page=100", "releases")
    else:
        items = api(f"{endpoint}/actions/artifacts?per_page=100", "artifacts")
    return candidate_groups(items, repo, repo_id, current_run, keys, mode, backend, misses)


def trusted_run(run, origin, repo_id):
    prebuild = run.get("path") == PREBUILD
    return (run.get("id") == origin.run and run.get("run_attempt") == origin.attempt
            and run.get("status") == "completed" and run.get("event") == ("schedule" if prebuild else "workflow_dispatch")
            and (not prebuild or run.get("conclusion") == "success")
            and run.get("head_sha") == origin.sha and run.get("head_branch") == "main"
            and run.get("path") in WORKFLOW_PREFIX
            and str((run.get("repository") or {}).get("id")) == repo_id
            and str((run.get("head_repository") or {}).get("id")) == repo_id)


# Only jobs that actually published a build qualify. Cache-only runs keep pointing at the original IDs.
PRODUCERS = {
    "source": ("toolchain / toolchain", ("Snapshot this run's resolved sources", "Save the current sources for downstream jobs")),
    "toolchain": ("toolchain / toolchain", ("Download sources and compile tools, cross-toolchain and kernel",
                                           "Run ./.github/actions/save-state")),
    "rust": ("rust / rust", ("Compile and install the Rust toolchain", "Save the compiled Rust checkpoint")),
    "llvm": ("rust / llvm", ("Compile the bundled LLVM", "Save the LLVM checkpoint")),
    "packages": ("firmware / firmware", ("Compile the firmware packages from source", "Save the compiled packages checkpoint",
                                        "Validate and collect the firmware")),
}
REBUILT_PACKAGES = "Rebuild changed LuCI packages from a verified checkpoint"
RETRY_MARKER = "Confirm a retryable stable APK download failure"
RETRY_BASELINE = "Record the compiler tree for a download retry"
PACK = "Pack the compiled packages before provisioning"


def producers(jobs, origin, prefix, *, prebuild=False, retry=False):
    stages = {}
    for job in jobs:
        if (job.get("run_id") != origin.run or job.get("run_attempt") != origin.attempt
                or job.get("head_sha") != origin.sha or job.get("head_branch") != "main"
                or job.get("status") != "completed" or job.get("conclusion") != ("failure" if retry else "success")):
            continue
        name = job.get("name", "")
        completed = {step["name"]: step for step in job.get("steps", []) if step.get("conclusion") == "success"}
        for stage, (producer, required) in PRODUCERS.items():
            if name != prefix + producer:
                continue
            if retry:
                if (stage != "packages" or prebuild or PACK not in completed or
                        not any(s.get("name") == required[-1] and s.get("conclusion") == "failure"
                                for s in job.get("steps", []))):
                    continue
                required = (*required[:2], RETRY_MARKER)
            elif stage == "packages" and prebuild:
                required = (*required[:2], "Validate the precompiled packages")
            if stage == "packages" and required[0] not in completed and PACK in completed:
                if REBUILT_PACKAGES in completed and "Record the compiler tree before building packages" in completed:
                    required = (REBUILT_PACKAGES, *required[1:])
                elif not prebuild and RETRY_BASELINE in completed and "Restore the compiled packages" in completed:
                    required = (RETRY_BASELINE, *required[1:])
            if all(step in completed for step in required):
                # Each stage names its save step second. A single job may publish multiple stages.
                stages.setdefault(stage, []).append(completed[required[1]])
    return stages


def during_save(stamp, saves):
    if stamp is None:
        return False
    for step in saves:
        start, end = timestamp(step.get("started_at")), timestamp(step.get("completed_at"))
        if start and end and start <= stamp <= end:
            return True
    return False


def published_during_save(obj, saves, *, refresh=False):
    # Manual builds can rely on the native artifact's run binding. A refresh
    # must also match the save window used by the daily checkpoint inventory.
    return (obj.backend == "artifact" and not refresh) or during_save(obj.published, saves)


def priority(entry):
    origin, stages = entry
    # Prefer co-located artifacts, then prefer a base + Rust pair and the newest matching attempt.
    return len(stages), "toolchain" in stages, "rust" in stages, origin


def select_checkpoint(repo, repo_id, current_run, current_sha, keys, mode, failures=None, misses=None):
    endpoint = f"repos/{repo}/actions"
    refresh = os.getenv("GITHUB_EVENT_NAME") == "schedule"
    groups = {}
    if failures is None:
        failures = {}
    if misses is None:
        misses = defaultdict(Counter)
    for backend in ("release", "artifact"):
        try:
            candidates = catalog(repo, repo_id, current_run, keys, mode, backend, misses)
        except API_ERRORS:
            failures[backend] = set(keys)
            continue
        for origin, stages in candidates.items():
            # Prefer the sealed release when both catalogs offer a valid copy.
            members = groups.setdefault(origin, {})
            for stage, obj in stages.items():
                if obj:
                    members.setdefault(stage, []).append(obj)
    candidates = [(origin, stages) for origin, stages in groups.items() if stages]
    candidates.sort(key=priority, reverse=True)
    if mode == "partial":
        # Only inspect recent candidates; the caller downloads at most one for offline dependency checks.
        if len(candidates) > PARTIAL_CANDIDATE_LIMIT:
            misses["packages"]["超出最近候选检查范围"] += len(candidates) - PARTIAL_CANDIDATE_LIMIT
        candidates = candidates[:PARTIAL_CANDIDATE_LIMIT]
    verified = []
    found = set()
    for origin, members in candidates:
        if not members or not compatible_revision(origin.sha, current_sha):
            for stage in members:
                misses[stage]["提交不在当前历史中或指纹格式不兼容"] += 1
            continue
        attempt_url = f"{endpoint}/runs/{origin.run}/attempts/{origin.attempt}"
        try:
            run = api(attempt_url)
            if not trusted_run(run, origin, repo_id):
                for stage in members:
                    misses[stage]["原工作流记录缺失、未完成或来源不符"] += 1
                continue
            retry = str(origin.run) == current_run
            if retry:
                if origin.sha != current_sha or run["event"] != "workflow_dispatch" or run.get("conclusion") != "failure":
                    continue
            elif (refresh or mode != "compilers") and run.get("conclusion") != "success":
                for stage in members:
                    misses[stage]["原固件构建未成功"] += 1
                continue
            jobs = api(f"{attempt_url}/jobs?per_page=100", "jobs")
            stages = producers(jobs, origin, WORKFLOW_PREFIX[run["path"]], prebuild=run["path"] == PREBUILD,
                               retry=retry)
        except API_ERRORS:
            failures[f"run {origin.run}/{origin.attempt}"] = set(members)
            continue
        matched = {}
        for stage, copies in members.items():
            for obj in copies:
                if stage not in stages or not published_during_save(obj, stages[stage], refresh=refresh or retry):
                    misses[stage]["发布时间与保存步骤不符" if stage in stages else "缺少成功的编译、保存或验收步骤"] += 1
                    continue
                if obj.tag:
                    # Require the same lightweight tag as the rotation inventory.
                    # A transport failure is not evidence of a deleted tag.
                    try:
                        ref = api(f"repos/{repo}/git/ref/tags/{obj.tag}")
                    except API_ERRORS:
                        failures.setdefault("Release tag", set()).add(stage)
                        continue
                    target = ref.get("object") or {}
                    if (ref.get("ref") != "refs/tags/" + obj.tag or not isinstance(target, dict)
                            or target.get("type") != "commit" or target.get("sha") != origin.sha):
                        misses[stage]["Release 标签丢失或与原提交不符"] += 1
                        continue
                matched[stage] = obj
                break
        if mode != "compilers" and "packages" in matched:
            artifact = matched["packages"]
            return {"run-id": origin.run, "attempt": origin.attempt, "sha": origin.sha,
                    "packages-id": artifact.id, "candidate-key": artifact.key, "backend": artifact.backend}
        if matched:
            verified.append((origin, matched))
            found.update(matched)
            if found == keys.keys() and len(matched) == len(members):
                break

    selected = {}
    for origin, members in sorted(verified, key=priority, reverse=True):
        for stage, artifact in members.items():
            field = "base-id" if stage == "toolchain" else stage + "-id"
            if field in selected:
                continue
            prefix = "" if stage == "toolchain" else stage + "-"
            selected.update({field: artifact.id, prefix + "run-id": origin.run, prefix + "attempt": origin.attempt,
                             prefix + "sha": origin.sha})
            ref = {"id": str(artifact.id), "run": str(origin.run), "sha": origin.sha,
                   "attempt": str(origin.attempt), "key": artifact.key, "stage": stage, "backend": artifact.backend}
            selected[field.removesuffix("-id") + "-ref"] = json.dumps(ref, separators=(",", ":"))
    return selected


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--packages", action="store_const", dest="mode", const="exact", help="select an exact package build")
    modes.add_argument("--partial-packages", action="store_const", dest="mode", const="partial",
                       help="select a candidate requiring offline package dependency verification")
    mode = parser.parse_args().mode or "compilers"
    if mode == "compilers":
        keys = {s: os.getenv(k, "") for s, k in zip(COMPILERS, ("CACHE_KEY", "RUST_KEY", "LLVM_KEY"))}
        values = {"base-id": "", "run-id": "", "attempt": "", "sha": "", "base-ref": "",
                  "rust-id": "", "rust-run-id": "", "rust-attempt": "", "rust-sha": "", "rust-ref": "",
                  "llvm-id": "", "llvm-run-id": "", "llvm-attempt": "", "llvm-sha": "", "llvm-ref": ""}
    else:
        keys = {"packages": os.getenv("CACHE_KEY", "")}
        values = {"run-id": "", "attempt": "", "sha": "", "packages-id": "", "candidate-key": "", "backend": ""}
    if not all(re.fullmatch(KEY, key) for key in keys.values()) or os.environ["GITHUB_REF"] != "refs/heads/main":
        raise SystemExit("Invalid checkpoint keys or branch.")
    failures = {}
    misses = defaultdict(Counter)
    values.update(select_checkpoint(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REPOSITORY_ID"],
                                    os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_SHA"], keys, mode, failures, misses))
    hits = {stage for stage in keys if values["base-id" if stage == "toolchain" else stage + "-id"]}
    missing = set(keys) - hits
    # Only a scheduled refresh needs to renew LLVM independently of Rust.
    if "rust" in hits and os.getenv("GITHUB_EVENT_NAME") != "schedule":
        missing.discard("llvm")
    unavailable = missing & set().union(*failures.values())
    summary = [f"检查点查询（{mode}）"]
    if hits:
        summary.append("已验证 " + "、".join(sorted(hits)))
    if failures:
        summary.append("未能核实 " + "、".join(sorted(failures)))
    if unavailable:
        summary.append("查询不完整，停止本次任务以避免无依据的重编。请重试失败的作业。")
    elif missing:
        summary.append("无匹配检查点 " + "、".join(sorted(missing)))
    if str(values["run-id"]) == os.environ["GITHUB_RUN_ID"] and mode == "exact":
        summary.append("仅恢复同一运行下载中断前的软件包，仍须重新验收")
    message = "，".join(summary)
    if missing and not unavailable:
        # Only emit fixed reason strings. Never put repository metadata in workflow commands.
        for stage in sorted(missing):
            detail = "、".join(f"{label}（{n}）" for label, n in misses[stage].most_common())
            message += f"\n- {stage} — {detail or '未找到该阶段的历史检查点'}"
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as f:
            print(message, file=f)
    if unavailable:
        raise SystemExit("::error::" + message)
    print(("::warning::" if failures else "") + message)
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for field, value in values.items():
            print(f"{field}={value}", file=output)


if __name__ == "__main__":
    main()
