"""Expire firmware and checkpoint releases created by this repository's Actions bot."""

import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from urllib.error import HTTPError
from urllib.request import Request, urlopen


REPO = "terrytyc/Terry-s-immortalwrt"
HEX = r"[0-9a-f]{64}"
TAG = re.compile(rf"terry-ci-(?:(?:checkpoint-(source|toolchain|llvm|rust|packages))|(firmware))-"
                 rf"([1-9][0-9]*)-([1-9][0-9]*)(?:-({HEX}))?(?:-({HEX}))?")
DAYS = {"source": 1, "toolchain": 30, "llvm": 30, "rust": 30, "packages": 30, "firmware": 7}


def api(path="", *, method="GET", missing_ok=False):
    request = Request("https://api.github.com/repos/" + REPO + path, method=method, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"], "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "terry-ci-storage-cleanup",
    })
    try:
        with urlopen(request, timeout=30) as response:
            return None if response.status == 204 else json.load(response)
    except HTTPError as exc:
        if missing_ok and exc.code == 404:
            return None
        raise


def utc(value):
    try:
        t = datetime.fromisoformat(value.replace("Z", "+00:00"))
        return t if t.tzinfo is not None else None
    except (AttributeError, ValueError):
        return None


def expired(release, now):
    tag = release.get("tag_name") or ""
    match = TAG.fullmatch(tag)
    if not match:
        return None
    checkpoint, firmware, run, attempt, key, partial = match.groups()
    stage = checkpoint or firmware
    if bool(key) != bool(checkpoint) or bool(partial) != (stage == "packages"):
        return None
    sha = release.get("target_commitish") or ""
    origin = f"repo={REPO} run={run} attempt={attempt} sha={sha} tag={tag}"
    author = release.get("author") or {}
    if (author.get("login") != "github-actions[bot]" or author.get("id") != 41898282 or author.get("type") != "Bot"
            or release.get("body") not in (f"terry-ci-payload-v1 {origin}", f"terry-ci-private-payload-v1 {origin}")
            or release.get("name") != tag or not re.fullmatch(r"[0-9a-f]{40}", sha)
            or release.get("prerelease") is not True or type(release.get("draft")) is not bool):
        return None
    created = utc(release.get("created_at"))
    published = utc(release.get("published_at"))
    if created is None or (release["draft"] and release.get("published_at") is not None) or (not release["draft"] and not published):
        return None
    deadline = now - timedelta(days=DAYS[stage])
    if max(created, published or created) > deadline:
        return None
    return run, attempt, sha, deadline


def matches_run(run, repo_id, identity, release):
    number, attempt, sha, deadline = identity
    started = utc(run.get("run_started_at"))
    ended = utc(run.get("updated_at"))
    created = utc(release["created_at"])
    published = utc(release.get("published_at"))
    return (run.get("id") == int(number) and run.get("run_attempt") == int(attempt) and run.get("head_sha") == sha
            and run.get("event") == "workflow_dispatch" and run.get("head_branch") == "main"
            and run.get("status") == "completed" and started is not None and started <= deadline
            and ended is not None and created <= ended and (published is None or started <= published <= ended)
            and (run.get("repository") or {}).get("id") == repo_id and (run.get("head_repository") or {}).get("id") == repo_id)


def delete_tag(tag, sha):
    ref = "refs/tags/" + tag
    # The remote compares SHA atomically, including if a tag moved since the REST check.
    subprocess.run(["git", "push", "--force-with-lease=" + ref + ":" + sha,
                    "https://github.com/" + REPO + ".git", ":" + ref], check=True)


def cleanup(releases, repo_id, now):
    failed = removed = 0
    for listed in releases:
        identity = expired(listed, now)
        if not identity or type(listed.get("id")) is not int:
            continue
        release_path = "/releases/" + str(listed["id"])
        tag = listed["tag_name"]
        try:
            # Re-read the release by immutable ID: a replaced or edited release cannot borrow this decision.
            release = api(release_path, missing_ok=True)
            if not release or release.get("id") != listed["id"] or release.get("tag_name") != tag or expired(release, now) != identity:
                continue
            number, attempt, sha, _ = identity
            run = api(f"/actions/runs/{number}/attempts/{attempt}", missing_ok=True)
            if not run or not matches_run(run, repo_id, identity, release):
                continue
            ref = api("/git/ref/tags/" + tag, missing_ok=True)
            if ref is not None and (ref.get("ref") != "refs/tags/" + tag or (ref.get("object") or {}).get("type") != "commit"
                                    or ref["object"].get("sha") != sha):
                print("Preserving release with a changed tag:", tag)
                continue
            # Removing the tag first leaves the provenance record available if a normal release deletion has to be retried.
            # GitHub protects the tag until its immutable release has been removed.
            immutable = release.get("immutable") is True
            if ref and not immutable:
                delete_tag(tag, sha)
            api(release_path, method="DELETE", missing_ok=True)
            if ref and immutable:
                delete_tag(tag, sha)
            removed += 1
            print("Expired:", tag)
        except (OSError, subprocess.CalledProcessError) as exc:
            failed += 1
            print(f"::warning::Cleanup failed for {tag}: {exc}")
    print(f"Expired {removed} CI releases.")
    if failed:
        raise RuntimeError(f"Cleanup failed for {failed} releases.")


def main():
    if os.environ.get("GITHUB_REPOSITORY") != REPO:
        raise ValueError("Unexpected repository.")
    repository = api()
    if (repository.get("full_name") != REPO
            or str(repository.get("id")) != os.environ.get("GITHUB_REPOSITORY_ID")):
        raise ValueError("Repository identity mismatch.")
    releases = []
    page = 1
    # Finish pagination before deleting anything, so page boundaries cannot move.
    while True:
        batch = api(f"/releases?per_page=100&page={page}")
        releases.extend(batch)
        if len(batch) < 100:
            break
        page += 1
    cleanup(releases, repository["id"], datetime.now(timezone.utc))


if __name__ == "__main__":
    main()
