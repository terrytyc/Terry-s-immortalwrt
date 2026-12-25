"""Keep one verified firmware archive and the latest good checkpoint of each stage."""

import argparse
import importlib.util
import json
import os
import re
import subprocess
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from urllib.error import HTTPError
from urllib.request import Request, urlopen


# Cleanup must recognize the same producers and complete archives as the build.
spec = importlib.util.spec_from_file_location("resolver", Path(__file__).with_name("resolve-toolchain-checkpoint.py"))
resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver)
REPO = "terrytyc/Terry-s-immortalwrt"
HEX = r"[0-9a-f]{64}"
TAG = re.compile(rf"terry-ci-(?:(?:checkpoint-(source|toolchain|llvm|rust|packages))|(firmware))-"
                 rf"([1-9][0-9]*)-([1-9][0-9]*)(?:-({HEX}))?(?:-({HEX}))?")
DAYS = {"source": 1, "toolchain": 30, "llvm": 30, "rust": 30, "packages": 30, "firmware": 7}
BUILD_PATHS = tuple(resolver.WORKFLOW_PREFIX)
FIRMWARE_PATHS = tuple(path for path in BUILD_PATHS if path != resolver.PREBUILD)
ARTIFACT_FIELDS = ("id", "name", "digest", "workflow_run", "created_at", "expired", "expires_at", "size_in_bytes")
RELEASE_FIELDS = ("id", "tag_name", "target_commitish", "published_at", "assets", "name", "draft",
                  "prerelease", "author", "body")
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
    deadline = now if rotate and not release["draft"] else now - timedelta(days=DAYS[stage])
    if max(created, published or created) > deadline:
        return None
    return run, attempt, sha, deadline


def matches_run(run, repo_id, identity, release, *, checkpoint=False):
    path = run.get("path")
    if path not in (BUILD_PATHS if checkpoint else FIRMWARE_PATHS):
        return False
    event = "schedule" if path == resolver.PREBUILD else "workflow_dispatch"
    number, attempt, sha, deadline = identity
    started = utc(run.get("run_started_at"))
    ended = utc(run.get("updated_at"))
    created = utc(release["created_at"])
    published = utc(release.get("published_at"))
    return (run.get("id") == int(number) and run.get("run_attempt") == int(attempt) and run.get("head_sha") == sha
            and run.get("event") == event and run.get("head_branch") == "main"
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


def unchanged_copy(backend, listed):
    """Recheck the surviving copy by immutable ID before retiring anything."""
    if backend == "release":
        path, fields = "/releases/", RELEASE_FIELDS
    else:
        path, fields = "/actions/artifacts/", ARTIFACT_FIELDS
    current = api(path + str(listed["id"]), missing_ok=True)
    return current and all(current.get(k) == listed.get(k) for k in fields)


class Checkpoint(NamedTuple):
    tag: str
    saved: datetime
    item: dict


def checkpoint_winners(releases, artifacts, repo_id, now):
    """Only a successful build can supersede older products of the same stage."""
    @lru_cache(maxsize=None)
    def producer(origin):
        path = f"/actions/runs/{origin.run}/attempts/{origin.attempt}"
        run = api(path, missing_ok=True)
        if not run or not resolver.trusted_run(run, origin, str(repo_id)):
            return None, {}
        jobs = pages(path + "/jobs", "jobs")
        return run, resolver.producers(jobs, origin, resolver.WORKFLOW_PREFIX[run["path"]],
                                       prebuild=run["path"] == resolver.PREBUILD)

    groups = {}
    for backend, items in (("release", releases), ("artifact", artifacts)):
        for item in items:
            release = backend == "release"
            tag = (item.get("tag_name") or "") if release else "terry-ci-" + (item.get("name") or "")
            match = TAG.fullmatch(tag)
            if not match or not match[1] or not resolver.positive(item.get("id")):
                continue
            stage, _, number, attempt, key, partial = match.groups()
            stamp = item.get("published_at" if release else "created_at")
            saved = utc(stamp)
            if (not key or bool(partial) != (stage == "packages") or not saved
                    or not now - timedelta(days=DAYS[stage]) < saved <= now):
                continue
            if release:
                if (item.get("draft") or not expired(item, now, rotate=True)
                        or not resolver.sealed_assets(item.get("assets"))
                        or any(a["uploader"].get("id") != 41898282 for a in item["assets"])):
                    continue
                sha = item["target_commitish"]
                ref = api("/git/ref/tags/" + tag, missing_ok=True)
                if (not ref or ref.get("ref") != "refs/tags/" + tag or ref.get("object", {}).get("sha") != sha
                        or ref["object"].get("type") != "commit"):
                    continue
            else:
                sha = resolver.artifact_sha(item, number, str(repo_id), now)
                if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                    continue
            origin = resolver.Origin(int(number), int(attempt), sha)
            run, stages = producer(origin)
            if stage not in stages or not matches_run(run, repo_id, (number, attempt, sha, now),
                                                      {"created_at": stamp, "published_at": stamp}, checkpoint=True):
                continue
            if not resolver.during_save(saved, stages[stage]):
                continue
            copies = groups.setdefault(stage, {}).setdefault(origin, {})
            # A second same-backend object or a conflicting fingerprint is ambiguous.
            copies[backend] = None if backend in copies else Checkpoint(tag, saved, item)

    for stage, attempts in groups.items():
        versions = {}
        for origin, copies in attempts.items():
            if None in copies.values() or len({copy.tag for copy in copies.values()}) != 1:
                continue
            preferred = copies.get("release") or copies["artifact"]
            versions[origin] = (preferred.saved, origin)
        successful = [o for o in versions if producer(o)[0].get("conclusion") == "success"]
        if not successful:
            continue
        newest = max(successful, key=versions.get)
        kept = attempts[newest]
        backend = "release" if "release" in kept else "artifact"
        # A later failed run cannot evict a good checkpoint. Its successful stages
        # can themselves be retired once a newer verified replacement exists.
        older = {(kind, copy.item["id"]) for o in versions if versions[o] <= versions[newest]
                 for kind, copy in attempts[o].items() if (o, kind) != (newest, backend)}
        yield stage, newest, backend, kept[backend], older


def latest_checkpoints(releases, artifacts, repo_id, now):
    """Read the actual save times of verified, unexpired stage winners without rotating anything."""
    return {stage: winner.saved
            for stage, _, backend, winner, _ in checkpoint_winners(releases, artifacts, repo_id, now)
            if unchanged_copy(backend, winner.item)}


def checkpoint_rotation(releases, artifacts, repo_id, now):
    superseded = set()
    for stage, newest, backend, winner, older in checkpoint_winners(releases, artifacts, repo_id, now):
        print(f"Retaining {stage}: {newest.run}/{newest.attempt} ({backend})")
        if not older:
            continue
        if unchanged_copy(backend, winner.item):
            superseded.update(older)
        else:
            print(f"Skipping {stage} rotation: replacement changed or disappeared.")
    return superseded


def firmware_rotation(releases, artifacts, repo_id, now):
    # A release and an Actions artifact for the same run/attempt are one version.
    versions, copies, runs = {}, {}, {}
    untagged = {}

    def verified(number, attempt, sha, stamp):
        key = (number, attempt)
        if key not in runs:
            runs[key] = api(f"/actions/runs/{number}/attempts/{attempt}", missing_ok=True)
        run = runs[key]
        if (run and run.get("conclusion") == "success"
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
        if ref is None and not r.get("immutable"):
            # A previous cleanup may have removed the tag before its DELETE failed.
            # Such a copy can be retired, but must never replace a working download.
            untagged["release", r["id"]] = (utc(r["published_at"]), int(number), int(attempt))
            continue
        if (not ref or ref.get("ref") != "refs/tags/" + r["tag_name"]
                or ref.get("object", {}).get("sha") != sha or ref["object"].get("type") != "commit"):
            continue
        key = (number, attempt)
        versions[key] = utc(r["published_at"])
        copies["release", r["id"]] = key

    for a in artifacts:
        origin = a.get("workflow_run") or {}
        match = FIRMWARE.fullmatch(a.get("name") or "")
        expires = utc(a.get("expires_at"))
        if (not match or a.get("expired") is not False or not utc(a.get("created_at"))
                or ("expires_at" in a and (not expires or expires <= now))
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

    if not versions:
        return set()
    # A newer seven-day fallback must never displace the last durable ZIP.
    # Prefer the Release if both backends contain the same run and attempt.
    def rank(copy):
        key = copies[copy]
        return versions[key], int(key[0]), int(key[1]), copy[0] == "release", copy[1]

    keep = {max(copies, key=rank)}
    durable = max((c for c in copies if c[0] == "release"), key=rank, default=None)
    superseded = set()
    if durable:
        keep.add(durable)
        superseded.update(item for item, version in untagged.items() if version < rank(durable)[:3])
    superseded.update(set(copies) - keep)
    for backend, item_id in sorted(keep):
        number, attempt = copies[backend, item_id]
        print(f"Retaining firmware: {number}/{attempt} ({backend} {item_id})")
        if superseded:
            items = releases if backend == "release" else artifacts
            winner = next(item for item in items if item.get("id") == item_id)
            if not unchanged_copy(backend, winner):
                print("Skipping firmware rotation: replacement changed or disappeared.")
                return set()
    return superseded


def cleanup(releases, repo_id, now, superseded=frozenset(), *, dry_run=False):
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
            checkpoint = tag.startswith("terry-ci-checkpoint-")
            if not run or not matches_run(run, repo_id, identity, release, checkpoint=checkpoint):
                continue
            ref = api("/git/ref/tags/" + tag, missing_ok=True)
            if ref is not None and (ref.get("ref") != "refs/tags/" + tag or (ref.get("object") or {}).get("type") != "commit"
                                    or ref["object"].get("sha") != sha):
                print("Preserving release with a changed tag:", tag)
                continue
            if dry_run:
                print("Would remove release:", tag)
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
            print("Superseded:" if rotate else "Expired:", tag)
        except (OSError, subprocess.CalledProcessError) as exc:
            failed += 1
            print(f"::warning::Cleanup failed for {tag}: {exc}")
    print(f"Removed {removed} CI releases.")
    if failed:
        raise RuntimeError(f"Cleanup failed for {failed} releases.")


def build_active():
    for path in BUILD_PATHS:
        active = api(f"/actions/workflows/{path.split('/')[-1]}/runs?branch=main&status=in_progress&per_page=1",
                     missing_ok=path == resolver.PREBUILD)
        if active is None and path == resolver.PREBUILD:
            # A new scheduled workflow may not be registered yet.
            continue
        if active["total_count"]:
            print("Build in progress, deferring cleanup.")
            return True
    return False


def main(*, dry_run=False):
    if os.environ.get("GITHUB_REPOSITORY") != REPO:
        raise ValueError("Unexpected repository.")
    repository = api()
    if (repository.get("full_name") != REPO
            or str(repository.get("id")) != os.environ.get("GITHUB_REPOSITORY_ID")):
        raise ValueError("Repository identity mismatch.")
    # An older compiler checkpoint may still be in use by a newer build.
    if build_active():
        return
    releases = list(pages("/releases"))
    artifacts = list(pages("/actions/artifacts", "artifacts"))
    now = datetime.now(timezone.utc)
    superseded = firmware_rotation(releases, artifacts, repository["id"], now)
    superseded.update(checkpoint_rotation(releases, artifacts, repository["id"], now))
    # A build could have started while we were checking the producer jobs.
    if (superseded or any(expired(r, now) for r in releases)) and build_active():
        return
    for a in artifacts:
        if ("artifact", a["id"]) not in superseded:
            continue
        path = f"/actions/artifacts/{a['id']}"
        current = api(path, missing_ok=True)
        if current and all(current.get(k) == a.get(k) for k in ARTIFACT_FIELDS):
            if dry_run:
                print("Would remove artifact:", a["name"])
                continue
            api(path, method="DELETE", missing_ok=True)
            print("Removed old artifact:", a["name"])
    cleanup(releases, repository["id"], now, superseded, dry_run=dry_run)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Report removals without changing releases, tags or artifacts")
    main(dry_run=parser.parse_args().dry_run)
