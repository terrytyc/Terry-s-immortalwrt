"""Select immutable build checkpoints from trusted jobs in this private repository."""
import argparse
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple


WORKFLOW_PREFIX = {".github/workflows/build.yml": "", ".github/workflows/build-router.yml": "build / "}
KEY = r"[0-9a-f]{64}"
NAME = re.compile(rf"checkpoint-(toolchain|llvm|rust|packages)-([1-9][0-9]*)-([1-9][0-9]*)-({KEY})(?:-({KEY}))?")
COMPILERS = ("toolchain", "rust", "llvm")
PARTIAL_CANDIDATE_LIMIT = 3


class Origin(NamedTuple):
    run: int
    attempt: int
    sha: str


class Artifact(NamedTuple):
    id: int
    key: str


def api(endpoint, collection=None):
    args = ["gh", "api", endpoint]
    if collection:
        args += ["--paginate", "--slurp"]
    result = json.loads(subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=60))
    return [item for page in result for item in page[collection]] if collection else result


def git_ok(*args):
    return subprocess.run(["git", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


@lru_cache(maxsize=None)
def compatible_revision(prior, current):
    # Before this helper existed compiler artifacts used a single, different fingerprint format.
    return (git_ok("merge-base", "--is-ancestor", prior, current)
            and git_ok("cat-file", "-e", f"{prior}:scripts/checkpoint-inputs.py"))


def candidate_groups(artifacts, repo_id, current_run, keys, mode):
    groups = {}
    now = datetime.now(timezone.utc)
    for item in artifacts:
        match = NAME.fullmatch(item.get("name", ""))
        if not match:
            continue
        stage, run_id, attempt, full_key, domain = match.groups()
        if stage not in keys or (stage == "packages") != (domain is not None):
            continue
        if (domain if mode == "partial" else full_key) != keys[stage]:
            continue
        run = item.get("workflow_run") or {}
        sha = run.get("head_sha") or ""
        if (run_id == current_run or str(run.get("id")) != run_id or run.get("head_branch") != "main"
                or str(run.get("repository_id")) != repo_id or str(run.get("head_repository_id")) != repo_id
                or not re.fullmatch(r"[0-9a-f]{40}", sha) or not re.fullmatch(r"[1-9][0-9]*", str(item.get("id")))
                or item.get("expired") is not False or item.get("size_in_bytes", 0) <= 0
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", item.get("digest") or "")):
            continue
        expires = datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00"))
        if expires <= now:
            continue
        stages = groups.setdefault(Origin(int(run_id), int(attempt), sha), {})
        # A producing attempt must identify exactly one immutable artifact for this stage.
        stages[stage] = None if stage in stages else Artifact(int(item["id"]), full_key)
    return groups


def trusted_run(run, origin, repo_id):
    return (run.get("id") == origin.run and run.get("run_attempt") == origin.attempt
            and run.get("status") == "completed" and run.get("event") == "workflow_dispatch"
            and run.get("head_sha") == origin.sha and run.get("head_branch") == "main"
            and run.get("path") in WORKFLOW_PREFIX
            and str((run.get("repository") or {}).get("id")) == repo_id and run["repository"].get("private") is True
            and str((run.get("head_repository") or {}).get("id")) == repo_id)


# Only jobs that actually published a build qualify. Cache-only runs keep pointing at the original IDs.
PRODUCERS = {
    "toolchain / toolchain": ("toolchain", ("Download sources and compile tools, cross-toolchain and kernel",
                                           "Run ./.github/actions/save-state")),
    "rust / rust": ("rust", ("Compile and install the Rust toolchain", "Save the compiled Rust checkpoint")),
    "rust / llvm": ("llvm", ("Compile the bundled LLVM", "Save the LLVM checkpoint")),
    "firmware / firmware": ("packages", ("Compile the firmware packages from source", "Save the compiled packages checkpoint",
                                        "Validate and collect the firmware")),
}


def producers(jobs, origin, prefix):
    stages = set()
    for job in jobs:
        if (job.get("run_id") != origin.run or job.get("run_attempt") != origin.attempt
                or job.get("head_sha") != origin.sha or job.get("head_branch") != "main"
                or job.get("status") != "completed" or job.get("conclusion") != "success"):
            continue
        name = job.get("name", "")
        if not name.startswith(prefix) or name[len(prefix):] not in PRODUCERS:
            continue
        stage, required = PRODUCERS[name[len(prefix):]]
        completed = {step["name"] for step in job.get("steps", []) if step.get("conclusion") == "success"}
        if all(step in completed for step in required):
            stages.add(stage)
    return stages


def priority(entry):
    origin, stages = entry
    # Prefer co-located artifacts, then prefer a base + Rust pair and the newest matching attempt.
    return len(stages), "toolchain" in stages, "rust" in stages, origin


def select_checkpoint(repo, repo_id, current_run, current_sha, keys, mode):
    endpoint = f"repos/{repo}/actions"
    artifacts = api(f"{endpoint}/artifacts?per_page=100", "artifacts")
    groups = candidate_groups(artifacts, repo_id, current_run, keys, mode)
    candidates = [(origin, {s: artifact for s, artifact in members.items() if artifact})
                  for origin, members in groups.items()]
    candidates.sort(key=priority, reverse=True)
    if mode == "partial":
        # Only inspect recent candidates; the caller downloads at most one for offline dependency checks.
        candidates = candidates[:PARTIAL_CANDIDATE_LIMIT]
    verified = []
    found = set()
    for origin, members in candidates:
        if not members or not compatible_revision(origin.sha, current_sha):
            continue
        attempt_url = f"{endpoint}/runs/{origin.run}/attempts/{origin.attempt}"
        run = api(attempt_url)
        if not trusted_run(run, origin, repo_id) or (mode != "compilers" and run.get("conclusion") != "success"):
            continue
        jobs = api(f"{attempt_url}/jobs?per_page=100", "jobs")
        stages = producers(jobs, origin, WORKFLOW_PREFIX[run["path"]])
        matched = {stage: obj for stage, obj in members.items() if stage in stages}
        if mode != "compilers" and "packages" in matched:
            artifact = matched["packages"]
            return {"run-id": origin.run, "attempt": origin.attempt, "sha": origin.sha,
                    "packages-id": artifact.id, "candidate-key": artifact.key}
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
                   "attempt": str(origin.attempt), "key": artifact.key, "stage": stage}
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
        values = {"run-id": "", "attempt": "", "sha": "", "packages-id": "", "candidate-key": ""}
    keys = {stage: key for stage, key in keys.items() if re.fullmatch(KEY, key)}
    if keys and os.environ["GITHUB_REF"] == "refs/heads/main":
        try:
            values.update(select_checkpoint(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REPOSITORY_ID"],
                                            os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_SHA"], keys, mode))
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            print("Could not verify checkpoint metadata; continuing with a clean build.")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for field, value in values.items():
            print(f"{field}={value}", file=output)
    hit = [field for field in ("base-id", "rust-id", "llvm-id", "packages-id") if values.get(field)]
    print(f"Checkpoint candidates ({mode}):", ", ".join(hit) if hit else "none")


if __name__ == "__main__":
    main()
