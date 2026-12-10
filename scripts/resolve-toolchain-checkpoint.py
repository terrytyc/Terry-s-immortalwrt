"""Select compatible build checkpoints from trusted GitHub Actions runs."""
import argparse
import hashlib
import json
import os
import re
import subprocess
from datetime import datetime, timezone
from functools import lru_cache
from pathlib import Path


LEGACY_BUILD = "dc6781db8b9258e31ab1e6746cd7c748225a7755"
LEGACY_SOURCES = "e3254ded5bc84e27c6023ca7503b0af567213dc6c5de8fbe385ae70bfd52a7ec"
# Both audited readers replace the archived first-boot network script before use.
LEGACY_RECIPES = {
    "ec0c264ad1ba09d74a186fa4622a10650b6b07a2da4eacf831b16d7ca32067e3",
    "69381c1eb84104e6a8f95ebe9bc1ece0cc97c2966d5492e839737ba6d1a2a77b",  # lightweight Rust recovery
}
WORKFLOW_PREFIX = {".github/workflows/build.yml": "", ".github/workflows/build-router.yml": "build / "}
NAME = re.compile(r"checkpoint-(toolchain|llvm|rust|packages)-([1-9]\d*)-([1-9]\d*)(?:-([a-f0-9]{64}))?")


def api(endpoint, collection=None):
    args = ["gh", "api", endpoint]
    if collection:
        args += ["--paginate", "--slurp"]
    result = json.loads(subprocess.check_output(args, stderr=subprocess.DEVNULL, timeout=60))
    return [item for page in result for item in page[collection]] if collection else result


def git_ok(*args):
    return subprocess.run(["git", *args], stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL).returncode == 0


def audited_legacy_recipe(current):
    # ls-tree records names, object types, modes and blob/tree IDs without checkout filters.
    entries = subprocess.check_output(["git", "ls-tree", "--full-tree", "-z", current, "--",
                                       ".github/workflows/rust.yml", ".github/workflows/toolchain.yml",
                                       ".github/actions/save-state", ".github/actions/restore-state",
                                       "scripts/checkpoint-key.sh", "scripts/rebind-checkpoint.sh",
                                       "scripts/restore-base-checkpoint.sh"])
    return hashlib.sha256(entries).hexdigest() in LEGACY_RECIPES


@lru_cache(maxsize=None)
def compatible_revision(prior, current, legacy):
    if not git_ok("merge-base", "--is-ancestor", prior, current):
        return False
    if not legacy:
        return True
    # Only the audited, originally cold-built revision can migrate unkeyed archives.
    if prior != LEGACY_BUILD or not git_ok("diff", "--quiet", prior, current, "--", "configs", "files",
                                          ".github/actions/runner-setup", "scripts/build-rust-stage.sh",
                                          "scripts/prepare-source.sh", "scripts/configure-firmware.sh",
                                          ":(exclude)files/etc/uci-defaults/zz-terry-network-defaults"):
        return False
    return audited_legacy_recipe(current)


def legacy_inputs_match(source_dir, image_version):
    if image_version != "20261129.29.1":
        return False
    sources = (Path(source_dir) / ".terry-source-versions").read_bytes()
    return hashlib.sha256(sources).hexdigest() == LEGACY_SOURCES


def candidate_groups(artifacts, repo_id, current_run, key, allow_legacy=False, *, packages=False):
    groups = {}
    now = datetime.now(timezone.utc)
    for item in artifacts:
        match = NAME.fullmatch(item.get("name", ""))
        if not match:
            continue
        stage, run_id, attempt, artifact_key = match.groups()
        if (stage == "packages") != packages or (packages and artifact_key is None):
            continue
        run = item.get("workflow_run") or {}
        sha = run.get("head_sha") or ""
        if (run_id == current_run or str(run.get("id")) != run_id or run.get("head_branch") != "main"
                or str(run.get("repository_id")) != repo_id or str(run.get("head_repository_id")) != repo_id
                or not re.fullmatch(r"[0-9a-f]{40}", sha) or not re.fullmatch(r"[1-9]\d*", str(item["id"]))
                or item.get("expired") is not False or item.get("size_in_bytes", 0) <= 0
                or not re.fullmatch(r"sha256:[a-f0-9]{64}", item.get("digest") or "")):
            continue
        legacy = artifact_key is None
        if (legacy and (not allow_legacy or sha != LEGACY_BUILD)) or (not legacy and artifact_key != key):
            continue
        expires = datetime.fromisoformat(item["expires_at"].replace("Z", "+00:00"))
        if expires <= now:
            continue
        group = (int(run_id), int(attempt), sha, legacy)
        stages = groups.setdefault(group, {})
        # Artifact names must resolve to a single immutable ID for a producing attempt.
        stages[stage] = None if stage in stages else item["id"]
    return groups


def trusted_run(run, run_id, attempt, sha, repo_id):
    return (run.get("id") == run_id and run.get("run_attempt", 0) >= attempt
            and run.get("status") == "completed" and run.get("event") == "workflow_dispatch"
            and run.get("head_sha") == sha and run.get("head_branch") == "main"
            and run.get("path") in WORKFLOW_PREFIX
            and str((run.get("repository") or {}).get("id")) == repo_id and run["repository"].get("private") is True
            and str((run.get("head_repository") or {}).get("id")) == repo_id)


def producers(jobs, group, prefix):
    run_id, attempt, sha, legacy = group
    stages = set()
    for job in jobs:
        if (job.get("run_id") != run_id or job.get("run_attempt") != attempt or job.get("head_sha") != sha
                or job.get("head_branch") != "main" or job.get("conclusion") != "success"):
            continue
        name = job.get("name")
        steps = {step["name"]: step.get("conclusion") for step in job.get("steps", [])}
        if name == prefix + "toolchain / toolchain" and steps.get("Run ./.github/actions/save-state") == "success":
            if not legacy or (steps.get("Resolve stable feeds and configure the firmware") == "success"
                              and steps.get("Download sources and compile tools, cross-toolchain and kernel") == "success"
                              and steps.get("Restore and check the prior toolchain build tree") == "skipped"):
                stages.add("toolchain")
        if name == prefix + "rust / rust" and steps.get("Compile and install the Rust toolchain") == "success":
            if (not legacy and steps.get("Save the compiled Rust checkpoint") == "success"
                    or legacy and steps.get("Run ./.github/actions/save-state") == "success"
                    and steps.get("Restore and rebind the verified prior Rust checkpoint") == "skipped"):
                stages.add("rust")
        if name == prefix + "rust / llvm":
            compiled = steps.get("Compile the bundled LLVM") == "success"
            restored = steps.get("Restore and rebind the prior LLVM checkpoint") == "success"
            if (legacy and compiled and steps.get("Run ./.github/actions/save-state") == "success"
                    or not legacy and (compiled or restored) and steps.get("Save the LLVM checkpoint") == "success"):
                stages.add("llvm")
        if (not legacy and name == prefix + "rust / llvm"
                and steps.get("Restore and rebind the prior Rust checkpoint") == "success"
                and steps.get("Save the reused Rust checkpoint") == "success"):
            stages.add("rust")
        if (name == prefix + "firmware / firmware"
                and steps.get("Compile the firmware packages from source") == "success"
                and steps.get("Validate and collect the firmware") == "success"
                and steps.get("Save the compiled packages checkpoint") == "success"):
            stages.add("packages")
    return stages


def select_checkpoint(repo, repo_id, current_run, current_sha, key, allow_legacy=False, *, packages=False):
    endpoint = f"repos/{repo}/actions"
    groups = candidate_groups(api(f"{endpoint}/artifacts?per_page=100", "artifacts"), repo_id,
                              current_run, key, allow_legacy, packages=packages)
    best = None
    for group in sorted(groups, reverse=True):
        run_id, attempt, sha, legacy = group
        ids = groups[group]
        if not ids.get("packages" if packages else "toolchain") or not compatible_revision(sha, current_sha, legacy):
            continue
        url = f"{endpoint}/runs/{run_id}"
        attempt_url = f"{url}/attempts/{attempt}"
        run = api(attempt_url if packages else url)
        if not trusted_run(run, run_id, attempt, sha, repo_id):
            continue
        if packages and (run.get("run_attempt") != attempt or run.get("conclusion") != "success"):
            continue
        jobs = api(f"{attempt_url}/jobs?per_page=100", "jobs")
        stages = producers(jobs, group, WORKFLOW_PREFIX[run["path"]])
        if packages:
            if "packages" in stages:
                return {"run-id": run_id, "attempt": attempt, "sha": sha, "packages-id": ids["packages"]}
            continue
        if "toolchain" not in stages:
            continue
        selected = {"run-id": run_id, "attempt": attempt, "sha": sha,
                    "base-id": ids["toolchain"], "llvm-id": (ids.get("llvm") or "") if "llvm" in stages else "",
                    "rust-id": "", "legacy": str(legacy).lower()}
        if ids.get("rust") and "rust" in stages:
            selected["rust-id"] = ids["rust"]
            return selected
        if best is None or (not best["llvm-id"] and selected["llvm-id"]):
            best = selected
    return best


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--packages", action="store_true", help="select a previously verified package build")
    packages = parser.parse_args().packages
    key = os.environ["CACHE_KEY"]
    if not re.fullmatch(r"[0-9a-f]{64}", key):
        raise SystemExit("Invalid checkpoint key")
    selected = None
    if os.environ["GITHUB_REF"] == "refs/heads/main":
        try:
            allow_legacy = not packages and legacy_inputs_match(os.environ["SOURCE_DIR"], os.getenv("ImageVersion"))
            selected = select_checkpoint(os.environ["GITHUB_REPOSITORY"], os.environ["GITHUB_REPOSITORY_ID"],
                                         os.environ["GITHUB_RUN_ID"], os.environ["GITHUB_SHA"], key, allow_legacy,
                                         packages=packages)
        except (OSError, subprocess.SubprocessError, ValueError, KeyError, TypeError):
            print("Could not verify checkpoint metadata; continuing with a clean build.")
    empty = {"run-id": "", "attempt": "", "sha": ""}
    empty.update({"packages-id": ""} if packages else
                 {"base-id": "", "llvm-id": "", "rust-id": "", "legacy": "false"})
    values = selected or empty
    with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
        for field, value in values.items():
            print(f"{field}={value}", file=output)
    if packages:
        kind = "packages"
    else:
        kind = "base + Rust" if values["rust-id"] else "base + LLVM" if values["llvm-id"] else "base only"
    print("Checkpoint candidate:", values["run-id"] or "none", kind if selected else "(clean build)")


if __name__ == "__main__":
    main()
