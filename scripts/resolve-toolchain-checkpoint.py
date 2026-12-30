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
PARTIAL_QUERY_LIMIT = 12  # Run attempts examined, not downloaded archives.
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
    manifest: Optional[str] = None


def actions_items(pages, collection):
    """Reject truncated or overlapping Actions pages before treating absence as a miss."""
    items = []
    ids = set()
    if not pages:
        raise ValueError("Missing Actions catalog pages.")
    for page in pages:
        if (not isinstance(page, dict) or not isinstance(page.get(collection), list)
                or type(page.get("total_count")) is not int):
            raise ValueError("Invalid Actions catalog page.")
        for item in page[collection]:
            if not isinstance(item, dict) or not positive(item.get("id")) or item["id"] in ids:
                raise ValueError("Missing or duplicate Actions item ID.")
            ids.add(item["id"])
            items.append(item)
    if any(page["total_count"] != len(items) for page in pages):
        raise ValueError("Incomplete Actions catalog.")
    return items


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
            if collection != "releases":
                return actions_items(result, collection)
            if any(not isinstance(page, list) for page in result):
                raise ValueError("Invalid checkpoint catalog.")
            return [item for page in result for item in page]
        except API_ERRORS as exc:
            if (isinstance(exc, subprocess.CalledProcessError) and b"(HTTP 404)" in (exc.stderr or b"")
                    and ("/attempts/" in endpoint or "/git/ref/tags/" in endpoint
                         or re.search(r"/actions/runs/[0-9]+$", endpoint))):
                # An old release can outlive its Actions run or its Git tag.
                return [] if collection else {}
            if attempt == 2:
                raise
            time.sleep(2 ** attempt)


def git_ok(*args):
    return subprocess.run(["git", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def checkout_revision():
    """Do not treat a shallow or mismatched checkout as proof of a history rewrite."""
    result = subprocess.run(["git", "rev-parse", "--is-shallow-repository", "HEAD"],
                            capture_output=True, text=True)
    fields = result.stdout.splitlines()
    if (result.returncode or len(fields) != 2 or fields[0] != "false"
            or not re.fullmatch(r"[0-9a-f]{40}", fields[1])
            or fields[1] != os.environ.get("GITHUB_SHA", fields[1])):
        raise ValueError("Cannot verify complete Git history for this workflow revision.")
    return fields[1]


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
            return "局部复用基础指纹不同，无法只重建独立包"
        if domain == os.getenv("PARTIAL_KEY"):
            return "整包指纹不同但局部复用基础一致，可尝试只重建变化的独立包"
        return "整包指纹不同"
    return {"toolchain": "工具链或内核输入指纹不同", "llvm": "LLVM 或其构建依赖指纹不同",
            "rust": "Rust 或其构建依赖指纹不同"}[stage]


def original_manifest(item, published):
    # Sealed parts and manifest were uploaded before publishing. A modified or
    # undated asset cannot rely on the producer's earlier full restore.
    manifest = None
    for asset in item["assets"]:
        created = timestamp(asset.get("created_at"))
        updated = timestamp(asset.get("updated_at"))
        if not created or not updated or not created <= updated <= published:
            return None
        if asset["name"] == "manifest.json":
            manifest = asset["digest"]
    return manifest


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
        if run_id == current_run:
            # Only formal reruns may use an earlier attempt. Check the result
            # of that attempt below before considering a partial rebuild.
            if (os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"
                    or int(attempt) >= int(os.getenv("GITHUB_RUN_ATTEMPT", "1"))):
                continue
            if not (mode == "compilers" and stage in COMPILERS or
                    mode in ("exact", "partial") and stage == "packages" and domain == os.getenv("PARTIAL_KEY")):
                continue
        if mode == "partial" and full_key == os.getenv("PACKAGES_KEY"):
            # Exact lookup already handled these. A same-key archive is not
            # eligible for a partial restore, even before checking its producer.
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
        if (refresh or run_id == current_run) and (not published or published > now):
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
            item["id"], full_key, backend, published, tag if backend == "release" else None,
            original_manifest(item, published) if backend == "release" else None)
    return groups


def catalog(repo, repo_id, backend):
    endpoint = f"repos/{repo}"
    if backend == "release":
        repository = api(endpoint)
        if (not isinstance(repository, dict) or str(repository.get("id")) != repo_id
                or not isinstance(repository.get("full_name"), str)
                or repository["full_name"].casefold() != repo.casefold()):
            raise ValueError("Checkpoint catalog repository identity mismatch.")
        return api(f"{endpoint}/releases?per_page=100", "releases")
    return api(f"{endpoint}/actions/artifacts?per_page=100", "artifacts")


def trusted_run(run, origin, repo_id):
    prebuild = run.get("path") == PREBUILD
    return (isinstance(origin.sha, str) and re.fullmatch(r"[0-9a-f]{40}", origin.sha) is not None
            and run.get("id") == origin.run and run.get("run_attempt") == origin.attempt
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
REBUILT_PACKAGES = ("Rebuild changed independent packages from a verified checkpoint",
                    "Rebuild changed LuCI packages from a verified checkpoint")
RETRY_MARKER = "Confirm a retryable APK or Geo download failure"
RETRY_BASELINE = "Record the compiler tree for a download retry"
PACK = "Pack the compiled packages before provisioning"
PREBUILD_VALIDATION = "Validate the precompiled packages"


def completed_job(job, origin, conclusion="success"):
    return (job.get("run_id") == origin.run and job.get("run_attempt") == origin.attempt
            and job.get("head_sha") == origin.sha and job.get("head_branch") == "main"
            and job.get("status") == "completed" and job.get("conclusion") == conclusion)


class RetryHistory(NamedTuple):
    success: Optional[Origin]
    failures: tuple[Origin, ...]


def retry_history(run, origin, repo_id, get):
    """Return the last later success and only failures since it, or None if uncertain."""
    if run.get("event") != "workflow_dispatch" or not trusted_run(run, origin, repo_id):
        return None
    path = f"/actions/runs/{origin.run}"
    latest = get(path) or {}
    last = latest.get("run_attempt")
    if not positive(last) or last < origin.attempt or not run.get("conclusion"):
        return None
    failures = []
    # A subsequent failure cannot reopen a download already resolved by a
    # successful retry. No need to query attempts older than that success.
    for number in range(last, origin.attempt - 1, -1):
        current = origin._replace(attempt=number)
        record = latest if number == last else get(f"{path}/attempts/{number}") or {}
        result = record.get("conclusion")
        if (not result or record.get("path") != run["path"] or not trusted_run(record, current, repo_id)
                or (current == origin and result != run.get("conclusion"))):
            return None
        if current == origin:
            break
        if result == "success":
            return RetryHistory(current, tuple(failures))
        if result == "failure":
            failures.append(current)
    return RetryHistory(None, tuple(failures))


def retry_compilers(run, origin, repo_id, get):
    """Return only original compiler copies proven by a successful formal retry.

    The caller still validates each original producer, save window, tag and
    archive identity. The retry proves consumption, never a new save time.
    """
    if run.get("conclusion") != "failure":
        return set()
    history = retry_history(run, origin, repo_id, get)
    if not history or not history.success:
        return set()
    final = history.success
    path = f"/actions/runs/{origin.run}"
    prefix = WORKFLOW_PREFIX[run["path"]]

    def steps(at, stage):
        jobs = get(f"{path}/attempts/{at.attempt}/jobs", "jobs")
        matches = [job for job in jobs if job.get("name") == prefix + PRODUCERS[stage][0]
                   and completed_job(job, at)]
        if len(matches) != 1:
            return []
        return [s.get("name", "") for s in matches[0].get("steps", []) if s.get("conclusion") == "success"]

    used = steps(final, "packages")
    if not {"Restore sources and compilers", "Verify the restored Rust compiler", PRODUCERS["packages"][1][-1]} <= set(used):
        return set()

    def ref(names, label):
        records = [s for s in names if s.startswith(label + " ")]
        if len(records) == 1:
            match = re.fullmatch(rf"{label} {origin.run}/([1-9][0-9]*) (release|artifact)/([1-9][0-9]*)", records[0])
            if match:
                return int(match[1]), match[2], int(match[3])

    result = set()
    base = ref(used, "Verified toolchain")
    rust = ref(used, "Verified rust")
    for stage, item in (("toolchain", base), ("rust", rust)):
        if item and item[0] == origin.attempt:
            result.add((stage, *item[1:]))

    # LLVM is consumed by the Rust producer, not by the image job. Require
    # the exact successful Rust job that supplied this retry, not a probe.
    if rust and origin.attempt <= rust[0] <= final.attempt:
        rust_origin = origin._replace(attempt=rust[0])
        if rust_origin not in (origin, final):
            middle = get(f"{path}/attempts/{rust[0]}") or {}
            if (not trusted_run(middle, rust_origin, repo_id) or middle["path"] != run["path"]
                    or middle.get("conclusion") != "failure"):
                return result
        built = steps(rust_origin, "rust")
        llvm = ref(built, "Restore llvm")
        if llvm and llvm[0] == origin.attempt and set(PRODUCERS["rust"][1]) <= set(built):
            result.add(("llvm", *llvm[1:]))
    return result


def package_build_step(completed, *, prebuild):
    """Identify a full build, a partial rebuild or an authenticated download retry."""
    compile_step = PRODUCERS["packages"][1][0]
    if compile_step in completed:
        return compile_step
    if PACK in completed:
        rebuilt = [step for step in REBUILT_PACKAGES if step in completed]
        if len(rebuilt) == 1 and "Record the compiler tree before building packages" in completed:
            return rebuilt[0]
        if not prebuild and RETRY_BASELINE in completed and "Restore the compiled packages" in completed:
            return RETRY_BASELINE


def producers(jobs, origin, prefix, *, prebuild=False, retry=False):
    stages = {}
    for job in jobs:
        if not completed_job(job, origin, "failure" if retry else "success"):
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
                required = (*required[:2], PREBUILD_VALIDATION)
            if stage == "packages":
                built = package_build_step(completed, prebuild=prebuild)
                if not built:
                    continue
                required = (built, *required[1:])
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


def already_applied(jobs, origin, run, stage, obj, current_sha):
    """Only an exact restore by the original successful producer can replace a full probe."""
    if (not obj.manifest or stage not in {"toolchain", "rust"} or run.get("conclusion") != "success"
            or os.getenv("GITHUB_EVENT_NAME") != "workflow_dispatch"):
        return False
    prebuild = run["path"] == PREBUILD
    job_name = WORKFLOW_PREFIX[run["path"]] + PRODUCERS["packages"][0]
    matches = [j for j in jobs if j.get("name") == job_name and completed_job(j, origin)]
    if len(matches) != 1:
        return False
    required = {"Restore sources and compilers", "Verify the restored Rust compiler",
                "Validate the precompiled packages" if prebuild else "Validate and collect the firmware",
                f"Verified {stage} {origin.run}/{origin.attempt} release/{obj.id}"}
    steps = [s.get("name") for s in matches[0].get("steps", []) if s.get("conclusion") == "success"]
    return (all(steps.count(name) == 1 for name in required)
            and git_ok("diff", "--quiet", origin.sha, current_sha, "--", "scripts/stage-state.sh"))


def priority(entry):
    origin, stages = entry
    # Prefer co-located artifacts, then prefer a base + Rust pair and the newest matching attempt.
    return len(stages), "toolchain" in stages, "rust" in stages, origin


def select_checkpoint(repo, repo_id, current_run, current_sha, keys, mode, failures=None, misses=None, *,
                      read_catalog=catalog):
    @lru_cache(maxsize=None)
    def get(path, collection=None):
        suffix = "?per_page=100" if collection else ""
        return api(f"repos/{repo}{path}{suffix}", collection)

    refresh = os.getenv("GITHUB_EVENT_NAME") == "schedule"
    groups = {}
    if failures is None:
        failures = {}
    if misses is None:
        misses = defaultdict(Counter)
    for backend in ("release", "artifact"):
        try:
            items = read_catalog(repo, repo_id, backend)
            candidates = candidate_groups(items, repo, repo_id, current_run, keys, mode, backend, misses)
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
    # Do not let a few recent failures hide a valid signed parent. Bound
    # remote work, skip incompatible revisions for free, and still fetch
    # only one archive after the producer and tag have been validated.
    attempts_left = PARTIAL_QUERY_LIMIT
    verified = []
    fallback = []
    found = set()
    for origin, members in candidates:
        if not members or not compatible_revision(origin.sha, current_sha):
            for stage in members:
                misses[stage]["提交不在当前历史中或指纹格式不兼容"] += 1
            continue
        if mode == "partial":
            if not attempts_left:
                misses["packages"]["已用完局部候选查询预算"] += 1
                break
            attempts_left -= 1
        attempt_url = f"/actions/runs/{origin.run}/attempts/{origin.attempt}"
        try:
            run = get(attempt_url)
            if not trusted_run(run, origin, repo_id):
                for stage in members:
                    misses[stage]["原工作流记录缺失、未完成或来源不符"] += 1
                continue
            accepted = None
            same_run = str(origin.run) == current_run
            download_retry = False
            if same_run:
                if origin.sha != current_sha or run["event"] != "workflow_dispatch":
                    continue
                if run.get("conclusion") == "failure" and mode == "compilers":
                    # The current attempt cannot yet prove these copies. Require
                    # successful producer jobs, save windows and a full probe.
                    accepted = set()
                elif run.get("conclusion") == "failure" and mode == "exact":
                    download_retry = True
                elif run.get("conclusion") != "success":
                    continue
            elif run.get("conclusion") != "success":
                if mode == "compilers" and run.get("conclusion") == "failure":
                    accepted = retry_compilers(run, origin, repo_id, get)
                if accepted is None or (refresh and not accepted):
                    for stage in members:
                        misses[stage]["原固件构建未成功"] += 1
                    continue
            jobs = get(f"{attempt_url}/jobs", "jobs")
            stages = producers(jobs, origin, WORKFLOW_PREFIX[run["path"]], prebuild=run["path"] == PREBUILD,
                               retry=download_retry)
        except API_ERRORS:
            failures[f"run {origin.run}/{origin.attempt}"] = set(members)
            continue
        matched, reserve = {}, {}
        for stage, copies in members.items():
            for obj in copies:
                proven = accepted is None or (stage, obj.backend, obj.id) in accepted
                if not proven and refresh:
                    misses[stage]["重试未验收此检查点"] += 1
                    continue
                if stage not in stages or not published_during_save(obj, stages[stage], refresh=refresh or same_run or accepted is not None):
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
                if not proven:
                    # Keep a successful intermediate job as a last resort only.
                    # Search both backends for an actually consumed retry first.
                    reserve.setdefault(stage, obj._replace(manifest=None))
                    continue
                if obj.manifest and not already_applied(jobs, origin, run, stage, obj, current_sha):
                    obj = obj._replace(manifest=None)
                matched[stage] = obj
                break
        if reserve:
            fallback.append((origin, reserve))
        if mode != "compilers" and "packages" in matched:
            artifact = matched["packages"]
            result = {"run-id": origin.run, "attempt": origin.attempt, "sha": origin.sha,
                      "packages-id": artifact.id, "candidate-key": artifact.key, "backend": artifact.backend}
            if download_retry:
                result["download-retry"] = "true"
            return result
        if matched:
            verified.append((origin, matched))
            found.update(matched)
            if found == keys.keys() and len(matched) == len(members):
                break

    selected = {}
    ordered = sorted(verified, key=priority, reverse=True)
    ordered.extend(sorted(fallback, key=priority, reverse=True))
    for origin, members in ordered:
        for stage, artifact in members.items():
            field = "base-id" if stage == "toolchain" else stage + "-id"
            if field in selected:
                continue
            prefix = "" if stage == "toolchain" else stage + "-"
            selected.update({field: artifact.id, prefix + "run-id": origin.run, prefix + "attempt": origin.attempt,
                             prefix + "sha": origin.sha})
            ref = {"id": str(artifact.id), "run": str(origin.run), "sha": origin.sha,
                   "attempt": str(origin.attempt), "key": artifact.key, "stage": stage, "backend": artifact.backend}
            if artifact.manifest:
                ref["manifest"] = artifact.manifest
            selected[field.removesuffix("-id") + "-ref"] = json.dumps(ref, separators=(",", ":"))
    return selected


def lookup(keys, mode, read_catalog):
    failures = {}
    misses = defaultdict(Counter)
    values = select_checkpoint(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REPOSITORY_ID"],
                               os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_SHA"], keys, mode,
                               failures, misses, read_catalog=read_catalog)
    hits = {stage for stage in keys if values.get("base-id" if stage == "toolchain" else stage + "-id")}
    missing = set(keys) - hits
    unavailable = missing & set().union(*failures.values())
    # A formal build can defer the LLVM decision until the Rust probe. A
    # scheduled refresh must verify both stages even when Rust is reusable.
    if "rust" in hits and os.getenv("GITHUB_EVENT_NAME") != "schedule":
        if "llvm" in unavailable:
            values["llvm-unavailable"] = "true"
            unavailable.remove("llvm")
        missing.discard("llvm")
    summary = [f"检查点查询（{mode}）"]
    if hits:
        summary.append("已验证 " + "、".join(sorted(hits)))
    if failures:
        summary.append("未能核实 " + "、".join(sorted(failures)))
    if values.get("llvm-unavailable") == "true":
        summary.append("LLVM 尚未核实，只有 Rust 探测通过才能跳过 LLVM 检查")
    if unavailable:
        summary.append("查询不完整，停止本次任务以避免无依据的重编。请重试失败的作业。")
    elif missing:
        summary.append("无匹配检查点 " + "、".join(sorted(missing)))
    if values.get("download-retry") == "true":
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
    return values


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    modes = parser.add_mutually_exclusive_group()
    modes.add_argument("--packages", action="store_const", dest="mode", const="exact", help="select an exact package build")
    modes.add_argument("--partial-packages", action="store_const", dest="mode", const="partial",
                       help="select a candidate requiring offline package dependency verification")
    modes.add_argument("--package-candidate", action="store_const", dest="mode", const="auto",
                       help="prefer an exact package build, then look for a partial candidate in the same listings")
    mode = parser.parse_args().mode or "compilers"
    if mode == "compilers":
        keys = {s: os.getenv(k, "") for s, k in zip(COMPILERS, ("CACHE_KEY", "RUST_KEY", "LLVM_KEY"))}
        values = {"base-id": "", "run-id": "", "attempt": "", "sha": "", "base-ref": "",
                  "rust-id": "", "rust-run-id": "", "rust-attempt": "", "rust-sha": "", "rust-ref": "",
                  "llvm-id": "", "llvm-run-id": "", "llvm-attempt": "", "llvm-sha": "", "llvm-ref": "",
                  "llvm-unavailable": "false"}
    else:
        keys = {"packages": os.getenv("PACKAGES_KEY" if mode == "auto" else "CACHE_KEY", "")}
        values = {"run-id": "", "attempt": "", "sha": "", "packages-id": "", "candidate-key": "", "backend": ""}
    if (os.environ["GITHUB_REF"] != "refs/heads/main" or not all(re.fullmatch(KEY, key) for key in keys.values())
            or mode == "auto" and not re.fullmatch(KEY, os.getenv("PARTIAL_KEY", ""))):
        raise SystemExit("Invalid checkpoint keys or branch.")

    # Never reuse listings across invocations. An incomplete exact query must
    # stop here, before considering a partial candidate or a source build.
    read_catalog = lru_cache(maxsize=2)(catalog)
    if mode == "auto":
        mode = "exact"
        result = lookup(keys, mode, read_catalog)
        if not result:
            mode = "partial"
            result = lookup({"packages": os.environ["PARTIAL_KEY"]}, mode, read_catalog)
        values["mode"] = mode if result else ""
        values.update(result)
    else:
        values.update(lookup(keys, mode, read_catalog))
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for field, value in values.items():
            print(f"{field}={value}", file=output)


if __name__ == "__main__":
    main()
