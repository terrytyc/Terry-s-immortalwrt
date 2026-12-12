"""Keep the current and previous verified firmware, and expire build checkpoints."""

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
BUILD_PATHS = {".github/workflows/build-router.yml", ".github/workflows/build.yml"}
BEIJING = timezone(timedelta(hours=8))
FIRMWARE = re.compile(
    r"(?:immortalwrt-x86-64-uefi-[0-9]{4}-[0-9]{2}-[0-9]{2}-(?P<number>[1-9][0-9]*)"
    r"|terry-immortalwrt-[0-9]+\.[0-9]+\.[0-9]+-x86_64_ext4_efi-(?P<date>[0-9]{8}))"
    r"(?:-attempt-(?P<attempt>[1-9][0-9]*))?"
)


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


def expired(release, now, *, rotate=False):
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
    deadline = now if rotate and firmware else now - timedelta(days=DAYS[stage])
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


def pages(path, key=None):
    page = 1
    while True:
        result = api(f"{path}?per_page=100&page={page}")
        items = result[key] if key else result
        yield from items
        if len(items) < 100:
            return
        page += 1


def firmware_rotation(releases, artifacts, repo_id, now):
    # A release and an Actions artifact for the same run/attempt are one version.
    versions, copies, runs = {}, {}, {}

    def verified(number, attempt, sha, stamp):
        key = (number, attempt)
        if key not in runs:
            runs[key] = api(f"/actions/runs/{number}/attempts/{attempt}", missing_ok=True)
        run = runs[key]
        if (run and run.get("path") in BUILD_PATHS and run.get("conclusion") == "success"
                and matches_run(run, repo_id, (number, attempt, sha, now),
                                {"created_at": stamp, "published_at": stamp})):
            return run
        return None

    def matches_name(name, run, stamp, *, release=False):
        m = FIRMWARE.fullmatch(name)
        if not m:
            return False
        if m["number"]:
            return int(m["number"]) == run.get("run_number") and int(m["attempt"] or 1) == run["run_attempt"]
        # New release ZIPs carry the attempt only in the verified tag.
        if release:
            if m["attempt"]:
                return False
        elif int(m["attempt"] or 1) != run["run_attempt"]:
            return False
        try:
            date = datetime.strptime(m["date"], "%Y%m%d").date()
        except ValueError:
            return False
        return (utc(run["run_started_at"]).astimezone(BEIJING).date() <= date
                <= utc(stamp).astimezone(BEIJING).date())

    for r in releases:
        if not (r.get("tag_name") or "").startswith("terry-ci-firmware-") or r.get("draft"):
            continue
        identity = expired(r, now, rotate=True)
        if not identity:
            continue
        number, attempt, sha, _ = identity
        run = verified(number, attempt, sha, r["published_at"])
        if not run:
            continue
        assets = r.get("assets", [])
        if (len(assets) != 2 or not any(a.get("name") == "manifest.json" for a in assets)
                or not any(a.get("name", "").endswith(".zip")
                           and matches_name(a["name"][:-4], run, r["published_at"], release=True) for a in assets)
                or not all(a.get("state") == "uploaded" and a.get("size", 0) > 0
                           and (a.get("uploader") or {}).get("id") == 41898282
                           and re.fullmatch("sha256:" + HEX, a.get("digest") or "") for a in assets)):
            continue
        ref = api("/git/ref/tags/" + r["tag_name"], missing_ok=True)
        if not ref or ref.get("object", {}).get("sha") != sha or ref["object"].get("type") != "commit":
            continue
        key = (number, attempt)
        versions[key] = utc(r["published_at"])
        copies["release", r["id"]] = key

    for a in artifacts:
        origin = a.get("workflow_run") or {}
        match = FIRMWARE.fullmatch(a.get("name") or "")
        if (not match or a.get("expired") is not False or not utc(a.get("created_at"))
                or not re.fullmatch("sha256:" + HEX, a.get("digest") or "") or a.get("size_in_bytes", 0) <= 0
                or type(a.get("id")) is not int or type(origin.get("id")) is not int
                or origin.get("repository_id") != repo_id or origin.get("head_repository_id") != repo_id
                or origin.get("head_branch") != "main"):
            continue
        key = (str(origin["id"]), match["attempt"] or "1")
        run = verified(*key, origin.get("head_sha"), a["created_at"])
        if not run or not matches_name(a["name"], run, a["created_at"]):
            continue
        versions.setdefault(key, utc(a["created_at"]))
        copies["artifact", a["id"]] = key

    keep = set(sorted(versions, key=versions.get, reverse=True)[:2])
    # Actions archives expire on their own. Never lose the last durable recovery copy.
    durable = [key for (kind, _), key in copies.items() if kind == "release"]
    if durable:
        keep.add(max(durable, key=versions.get))
    print("Retaining firmware run/attempt:", sorted(keep))
    return {copy for copy, key in copies.items() if key not in keep}


def cleanup(releases, repo_id, now, superseded=frozenset()):
    failed = removed = 0
    for listed in releases:
        rotate = ("release", listed.get("id")) in superseded
        if ((listed.get("tag_name") or "").startswith("terry-ci-firmware-")
                and not listed.get("draft") and not rotate):
            continue
        identity = expired(listed, now, rotate=rotate)
        if not identity or type(listed.get("id")) is not int:
            continue
        release_path = "/releases/" + str(listed["id"])
        tag = listed["tag_name"]
        try:
            # Re-read the release by immutable ID: a replaced or edited release cannot borrow this decision.
            release = api(release_path, missing_ok=True)
            if (not release or release.get("id") != listed["id"] or release.get("tag_name") != tag
                    or expired(release, now, rotate=rotate) != identity
                    or (rotate and release.get("assets") != listed.get("assets"))):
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
    # An older compiler checkpoint may still be in use by a newer build.
    for path in BUILD_PATHS:
        active = api(f"/actions/workflows/{path.split('/')[-1]}/runs?branch=main&status=in_progress&per_page=1")
        if active["total_count"]:
            print("Build in progress, deferring cleanup.")
            return
    releases = list(pages("/releases"))
    artifacts = list(pages("/actions/artifacts", "artifacts"))
    now = datetime.now(timezone.utc)
    superseded = firmware_rotation(releases, artifacts, repository["id"], now)
    for a in artifacts:
        if ("artifact", a["id"]) not in superseded:
            continue
        path = f"/actions/artifacts/{a['id']}"
        current = api(path, missing_ok=True)
        if current and all(current.get(k) == a[k] for k in ("id", "name", "digest", "workflow_run", "created_at")):
            api(path, method="DELETE", missing_ok=True)
            print("Removed old firmware artifact:", a["name"])
    cleanup(releases, repository["id"], now, superseded)


if __name__ == "__main__":
    main()
