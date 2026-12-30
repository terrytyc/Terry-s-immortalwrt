"""Keep one verified firmware archive and the latest good checkpoint of each stage."""

import argparse
import http.client
import importlib.util
import json
import os
import re
import subprocess
import time
from datetime import datetime, timedelta, timezone
from functools import lru_cache
from pathlib import Path
from typing import NamedTuple
from urllib.error import HTTPError, URLError
from urllib.request import Request, urlopen


# Cleanup must recognize the same producers and complete archives as the build.
spec = importlib.util.spec_from_file_location("resolver", Path(__file__).with_name("resolve-toolchain-checkpoint.py"))
resolver = importlib.util.module_from_spec(spec)
spec.loader.exec_module(resolver)
REPO = "terrytyc/Terry-s-immortalwrt"
HEX = r"[0-9a-f]{64}"
TAG = re.compile(rf"terry-ci-(?:(?:checkpoint-(source|toolchain|llvm|rust|packages))|(firmware))-"
                 rf"([1-9][0-9]*)-([1-9][0-9]*)(?:-({HEX}))?(?:-({HEX}))?")
DAYS = {"source": 7, "toolchain": 30, "llvm": 30, "rust": 30, "packages": 30, "firmware": 7}
BUILD_PATHS = tuple(resolver.WORKFLOW_PREFIX)
FIRMWARE_PATHS = tuple(path for path in BUILD_PATHS if path != resolver.PREBUILD)
ARTIFACT_FIELDS = ("id", "name", "digest", "workflow_run", "created_at", "expired", "expires_at", "size_in_bytes")
RELEASE_FIELDS = ("id", "tag_name", "target_commitish", "published_at", "name", "draft",
                  "prerelease", "author", "body")
BEIJING = timezone(timedelta(hours=8))
FIRMWARE = re.compile(
    r"(?:immortalwrt-x86-64-uefi-[0-9]{4}-[0-9]{2}-[0-9]{2}-(?P<number>[1-9][0-9]*)"
    r"|terry-immortalwrt-[0-9]+\.[0-9]+\.[0-9]+-x86_64_ext4_efi-(?P<date>[0-9]{8}))"
    r"(?:-attempt-(?P<attempt>[1-9][0-9]*))?"
)


def read_with_retries(read, attempts=3):
    for attempt in range(attempts):
        try:
            return read()
        except (URLError, TimeoutError, ConnectionError, http.client.HTTPException, ValueError) as exc:
            if isinstance(exc, HTTPError) and exc.code not in (408, 429) and not 500 <= exc.code < 600:
                raise
            if attempt + 1 == attempts:
                raise
            time.sleep(2 ** attempt)


def api(path="", *, method="GET", missing_ok=False, attempts=3, revalidate=None):
    request = Request("https://api.github.com/repos/" + REPO + path, method=method, headers={
        "Authorization": "Bearer " + os.environ["GH_TOKEN"], "Accept": "application/vnd.github+json",
        "X-GitHub-Api-Version": "2022-11-28", "User-Agent": "terry-ci-storage-cleanup",
    })
    # Authenticated conditional GETs returning 304 avoid spending the primary
    # rate limit on repeated checks of the same branch during a large cleanup.
    previous = revalidate.get(path) if revalidate is not None and method == "GET" else None
    if previous:
        request.add_header("If-None-Match", previous[0])

    def send():
        try:
            with urlopen(request, timeout=30) as response:
                if response.status == 204 and method != "GET":
                    return None
                result = json.load(response)
                if method == "GET" and result is None:
                    raise http.client.HTTPException("Missing GitHub response.")
                if revalidate is not None and method == "GET":
                    etag = response.headers.get("ETag")
                    revalidate[path] = (etag, result) if etag else None
                return result
        except HTTPError as exc:
            exc.close()
            if exc.code == 304 and previous:
                return previous[1]
            if missing_ok and exc.code == 404:
                return None
            raise

    # Never replay a mutation after an uncertain response.
    return read_with_retries(send, attempts) if method == "GET" else send()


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


def catalog_pages(path, key):
    page = 1
    sep = "&" if "?" in path else "?"
    while True:
        # Actions retries cover the entire catalog. Release pages are
        # independent lists without a total_count and retry individually.
        result = api(f"{path}{sep}per_page=100&page={page}", attempts=1 if key else 3)
        if key:
            total = result.get("total_count") if isinstance(result, dict) else None
            if type(total) is not int or total < 0:
                raise ValueError("Invalid Actions catalog count.")
            # Filtered workflow run searches cannot expose more than 1,000.
            if key == "workflow_runs" and total > 1000:
                raise ValueError("Incomplete Actions history: workflow run search limit exceeded.")
        items = result.get(key) if key else result
        if not isinstance(items, list) or len(items) > 100:
            raise ValueError("Malformed GitHub catalog page.")
        yield result
        if len(items) < 100 or (key and total <= page * 100):
            return
        page += 1


def pages(path, key=None):
    if key is None:
        for page in catalog_pages(path, key):
            yield from page
        return

    def read_catalog():
        return resolver.actions_items(list(catalog_pages(path, key)), key)

    # Count, identity, JSON and transport failures share the same budget.
    # Do not expose any entries until the entire Actions listing is verified.
    yield from read_with_retries(read_catalog)


def same_assets(current, listed):
    # Downloads between the listing and the ID lookup do not change the
    # archive. Still require every other field of every asset to match.
    def stable(asset):
        return {key: value for key, value in asset.items() if key != "download_count"}

    left, right = current.get("assets"), listed.get("assets")
    if left == right:
        return True
    return (isinstance(left, list) and isinstance(right, list) and len(left) == len(right)
            and all(isinstance(a, dict) and isinstance(b, dict) and stable(a) == stable(b)
                    for a, b in zip(left, right)))


def matches_tag(ref, tag, sha):
    target = ref.get("object") if isinstance(ref, dict) else None
    return (isinstance(target, dict) and ref.get("ref") == "refs/tags/" + tag
            and target.get("type") == "commit" and target.get("sha") == sha)


def unchanged_copy(backend, listed):
    """Recheck the surviving copy by immutable ID before retiring anything."""
    if backend == "release":
        path, fields = "/releases/", RELEASE_FIELDS
    else:
        path, fields = "/actions/artifacts/", ARTIFACT_FIELDS
    current = api(path + str(listed["id"]), missing_ok=True)
    if not current or any(current.get(k) != listed.get(k) for k in fields):
        return False
    if backend != "release":
        return True
    # Release metadata can survive a deleted or moved Git tag.
    tag = listed["tag_name"]
    return same_assets(current, listed) and matches_tag(
        api("/git/ref/tags/" + tag, missing_ok=True), tag, listed["target_commitish"])


class Checkpoint(NamedTuple):
    tag: str
    saved: datetime
    item: dict
    untagged: bool


def failed_package_save(steps, *, prebuild, retried):
    """Require positive evidence of an unusable save, never just an absent success."""
    _, save, validation = resolver.PRODUCERS["packages"][1]
    if prebuild:
        validation = resolver.PREBUILD_VALIDATION
    by_name = {}
    for step in steps:
        name = step.get("name")
        if not name or name in by_name:
            return None
        by_name[name] = step
    expected_marker = "success" if retried else "skipped"
    if not prebuild and by_name.get(resolver.RETRY_MARKER, {}).get("conclusion") != expected_marker:
        return None
    completed = {name for name, step in by_name.items() if step.get("conclusion") == "success"}
    if not {resolver.PACK, save} <= completed or not resolver.package_build_step(completed, prebuild=prebuild):
        return None
    if by_name.get(validation, {}).get("conclusion") == "failure":
        return by_name[save]
    # The Release step alone can fail on a successful fallback. Only a failed
    # mandatory downstream step in a failed job proves an unusable publication.
    if not prebuild and not retried and validation in completed:
        downstream = {"Compare verified components with the previous firmware", "Report package reuse",
                      "Name the verified firmware bundle", "Save a temporary Actions artifact if publication failed",
                      "Link the firmware bundle"}
        if any(s["name"] in downstream and s.get("conclusion") == "failure"
               for s in steps[steps.index(by_name[validation]) + 1:]):
            return by_name[save]


def retry_inputs(steps):
    """Only pins copies. The resolver still requires a separate successful save marker."""
    refs = {}
    marked = False
    for step in steps:
        name = step.get("name") or ""
        # Compiler names include the selected IDs even on skipped steps.
        ref = re.fullmatch(r"Verified (toolchain|rust) [1-9]\d*/[1-9]\d* (release|artifact)/([1-9]\d*)", name)
        if ref:
            if ref[1] in refs:
                raise ValueError("Ambiguous compiler references.")
            refs[ref[1]] = (ref[2], int(ref[3]))
        if step.get("conclusion") != "success":
            continue
        if name == resolver.RETRY_MARKER:
            marked = True
        if name.startswith("Retry inputs "):
            marked = True
            record = re.fullmatch(r"Retry inputs source (release|artifact)/([1-9]\d*) "
                                  r"packages (?:none|(release|artifact)/([1-9]\d*))", name)
            if not record or "source" in refs:
                raise ValueError("Incomplete download retry references.")
            refs["source"] = (record[1], int(record[2]))
            if record[3]:
                refs["packages"] = (record[3], int(record[4]))
    return refs if marked else None


def checkpoint_winners(releases, artifacts, repo_id, now, *, rotate=False):
    """Only a successful build can supersede older products of the same stage."""
    retry_origins, retry_refs, unknown_inputs = set(), set(), set()
    legacy_sources = {}

    @lru_cache(maxsize=None)
    def get(path, collection=None):
        if collection:
            return list(pages(path, collection))
        return api(path, missing_ok=True)

    def defer_rotation(reason):
        # An unknown dependency may belong to a different run. Do not
        # suppress inventory, natural expiry or the independent firmware plan.
        if not unknown_inputs.issuperset(resolver.PRODUCERS):
            print("Deferring checkpoint rotation:", reason)
        unknown_inputs.update(resolver.PRODUCERS)

    @lru_cache(maxsize=None)
    def failed_steps(origin, prefix):
        """None means insufficient evidence. An empty list rules out a failed image job."""
        jobs = get(f"/actions/runs/{origin.run}/attempts/{origin.attempt}/jobs", "jobs")
        firmware = [j for j in jobs if j.get("name") == prefix + resolver.PRODUCERS["packages"][0]]
        if not firmware:
            # GitHub may omit the nested image job when a prerequisite failed.
            upstream = {prefix + resolver.PRODUCERS[s][0] for s in resolver.COMPILERS}
            if any(j.get("name") in upstream and resolver.completed_job(j, origin, "failure") for j in jobs):
                return []
        if len(firmware) != 1:
            return None
        job = firmware[0]
        if not resolver.completed_job(job, origin, "failure"):
            if any(resolver.completed_job(job, origin, result) for result in ("skipped", "success", "cancelled")):
                return []
            return None
        steps = job.get("steps")
        if not isinstance(steps, list) or not steps or any(
                not isinstance(s, dict) or not isinstance(s.get("name"), str)
                or not s["name"] or not s.get("conclusion") for s in steps):
            return None
        return steps

    def pending_inputs(steps):
        if steps is None:
            defer_rotation("missing or ambiguous firmware job.")
            return None
        if not steps:
            return None
        # A skipped save receipt alone cannot rule out a failed download
        # after a cache hit. Require the input marker or evidence of a save.
        _, save, validation = resolver.PRODUCERS["packages"][1]
        results = [s["conclusion"] for s in steps if s["name"] == validation]
        if len(results) != 1:
            defer_rotation("missing or ambiguous validation step.")
            return None
        if results[0] != "failure":
            return None
        # Legacy jobs have only the save receipt. It suffices when we can
        # prove that the job saved a new archive before validation.
        markers = [s["conclusion"] for s in steps if s["name"] == resolver.RETRY_MARKER]
        inputs = [s["conclusion"] for s in steps if s["name"].startswith("Retry inputs ")]
        saved = any(s["name"] == save and s["conclusion"] == "success" for s in steps)
        valid = (["success"], ["skipped"])
        if markers not in valid or (inputs not in valid and (inputs or not saved)):
            defer_rotation("incomplete download retry evidence.")
            return None
        return retry_inputs(steps)

    def pin(origin, refs):
        if refs is not None:
            retry_origins.add(origin)
            retry_refs.update(refs.values())
            # Older failed-job retries referenced an earlier source without
            # recording its ID. Limit this fallback to that run's prior sources.
            if "source" not in refs:
                key = (origin.run, origin.sha)
                legacy_sources[key] = max(legacy_sources.get(key, 0), origin.attempt)
            # Missing usage evidence must not cause an external compiler to rotate.
            unknown_inputs.update({"toolchain", "rust"} - refs.keys())

    @lru_cache(maxsize=None)
    def producer(origin):
        path = f"/actions/runs/{origin.run}/attempts/{origin.attempt}"
        run = get(path)
        # matches_run has already verified the repository, run, attempt, SHA and time.
        prebuild = run["path"] == resolver.PREBUILD
        failed = rotate and run.get("conclusion") == "failure"
        if not (failed and prebuild) and not resolver.trusted_run(run, origin, str(repo_id)):
            return run, {}
        jobs = get(path + "/jobs", "jobs")
        prefix = resolver.WORKFLOW_PREFIX[run["path"]]
        stages = resolver.producers(jobs, origin, prefix, prebuild=prebuild)
        settled = False
        if rotate and not prebuild:
            history = resolver.retry_history(run, origin, str(repo_id), get)
            if history is None:
                defer_rotation("missing or inconsistent attempt history.")
            else:
                settled = history.success is not None
                # An image-only retry can fail without saving any archive.
                for later in history.failures:
                    pin(later, pending_inputs(failed_steps(later, prefix)))
        if not failed:
            return run, stages
        # A successful image job in a failed run is ambiguous until a later
        # attempt of the same run succeeds. Failed jobs need explicit evidence.
        if not settled:
            stages.pop("packages", None)
        steps = failed_steps(origin, prefix)
        refs = None
        if not prebuild:
            refs = retry_inputs(steps or []) if settled else pending_inputs(steps)
        if refs is not None and not settled:
            pin(origin, refs)
        elif save := failed_package_save(steps or [], prebuild=prebuild, retried=refs is not None):
            # Retirement only. Failed runs can never win packages.
            stages["packages"] = [save]
        return run, stages

    @lru_cache(maxsize=None)
    def accepted(origin):
        return resolver.retry_compilers(producer(origin)[0], origin, str(repo_id), get)

    groups = {}
    for backend, items in (("release", releases), ("artifact", artifacts)):
        for item in items:
            release = backend == "release"
            untagged = False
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
                # A failed DELETE can leave an untagged Release. It may be
                # retired after a newer save, but never count as a replacement.
                untagged = rotate and ref is None and not item.get("immutable")
            else:
                sha = resolver.artifact_sha(item, number, str(repo_id), now)
                if not isinstance(sha, str) or not re.fullmatch(r"[0-9a-f]{40}", sha):
                    continue
            origin = resolver.Origin(int(number), int(attempt), sha)
            run = get(f"/actions/runs/{number}/attempts/{attempt}")
            if not run or not matches_run(run, repo_id, (number, attempt, sha, now),
                                          {"created_at": stamp, "published_at": stamp}, checkpoint=True):
                if rotate:
                    defer_rotation("missing or inconsistent original attempt.")
                continue
            _, stages = producer(origin)
            # The run may still depend on external inputs even if its own
            # Release lost its tag. Never elect such a copy as a replacement.
            if release and not untagged and not matches_tag(ref, tag, sha):
                continue
            if stage not in stages or not resolver.during_save(saved, stages[stage]):
                continue
            copies = groups.setdefault(stage, {}).setdefault(origin, {})
            # A second same-backend object or a conflicting fingerprint is ambiguous.
            copies[backend] = None if backend in copies else Checkpoint(tag, saved, item, untagged)

    if not groups:
        return
    current = resolver.checkout_revision()
    for stage, attempts in groups.items():
        versions, successful = {}, {}
        for origin, copies in attempts.items():
            # Inspect every producer above so even an old run can pin inputs
            # for its retry. Only comparable revisions can win or be rotated.
            if not resolver.compatible_revision(origin.sha, current):
                continue
            if None in copies.values() or len({copy.tag for copy in copies.values()}) != 1:
                continue
            available = [kind for kind, copy in copies.items() if not copy.untagged]
            if not available:
                versions[origin] = (copies["release"].saved, origin)
                continue
            backend = "release" if "release" in available else "artifact"
            if producer(origin)[0].get("conclusion") == "success":
                successful[origin] = backend
            elif stage in resolver.COMPILERS:
                # An unconfirmed Release publish can also leave an Actions
                # fallback. A successful retry proves only the ID it used.
                verified = accepted(origin)
                for kind, copy in copies.items():
                    if not copy.untagged and (stage, kind, copy.item["id"]) in verified:
                        successful[origin] = backend = kind
                        break
            versions[origin] = (copies[backend].saved, origin)
        if not successful or stage in unknown_inputs:
            continue
        newest = max(successful, key=versions.get)
        kept = attempts[newest]
        backend = successful[newest]
        # A later failed run cannot evict a good checkpoint. Its successful stages
        # can themselves be retired once a newer verified replacement exists.
        older = set()
        for origin, version in versions.items():
            if version > versions[newest] or origin in retry_origins:
                continue
            if stage == "source" and origin.attempt <= legacy_sources.get((origin.run, origin.sha), 0):
                continue
            run = producer(origin)[0]
            if stage == "packages" and run.get("conclusion") == "failure":
                # A rerun can update the old attempt's updated_at. Order retries by attempt.
                if origin.run == newest.run:
                    if origin.attempt >= newest.attempt or version[0] >= kept[backend].saved:
                        continue
                elif utc(run["updated_at"]) >= kept[backend].saved:
                    continue
            for kind, copy in attempts[origin].items():
                if (origin, kind) == (newest, backend) or (kind, copy.item["id"]) in retry_refs:
                    continue
                if copy.untagged and copy.saved >= kept[backend].saved:
                    continue
                older.add(("untagged" if copy.untagged else kind, copy.item["id"]))
        yield stage, newest, backend, kept[backend], older


def latest_checkpoints(releases, artifacts, repo_id, now):
    """Read the actual save times of verified, unexpired stage winners without rotating anything."""
    return {stage: winner.saved
            for stage, _, backend, winner, _ in checkpoint_winners(releases, artifacts, repo_id, now)
            if unchanged_copy(backend, winner.item)}


def checkpoint_rotation(releases, artifacts, repo_id, now):
    # Carry the actual replacement with each candidate. The busy check and
    # retiring other items can take long enough for a surviving copy to change.
    superseded = {}
    for stage, newest, backend, winner, older in checkpoint_winners(releases, artifacts, repo_id, now, rotate=True):
        print(f"Retaining {stage}: {newest.run}/{newest.attempt} ({backend})")
        if not older:
            continue
        if unchanged_copy(backend, winner.item):
            superseded.update(dict.fromkeys(older, ((backend, winner.item),)))
        else:
            print(f"Skipping {stage} rotation: replacement changed or disappeared.")
    return superseded


def firmware_rotation(releases, artifacts, repo_id, now):
    # A release and an Actions artifact for the same run/attempt are one version.
    versions, copies, runs = {}, {}, {}
    untagged, orphaned = {}, {}

    def verified(number, attempt, sha, stamp, *, include_failed=False):
        key = (number, attempt)
        if key not in runs:
            runs[key] = api(f"/actions/runs/{number}/attempts/{attempt}", missing_ok=True)
        run = runs[key]
        if (run and (run.get("conclusion") == "success" or
                     include_failed and run.get("conclusion") in ("failure", "cancelled"))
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
        run = verified(number, attempt, sha, r["published_at"], include_failed=True)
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
            if run["conclusion"] == "success":
                untagged["release", r["id"]] = (utc(r["published_at"]), int(number), int(attempt))
            else:
                orphaned["release", r["id"]] = utc(r["published_at"])
            continue
        if not matches_tag(ref, r["tag_name"], sha):
            continue
        if run["conclusion"] != "success":
            # The final steps can fail after publication. Never use such a copy as a winner.
            orphaned["release", r["id"]] = utc(r["published_at"])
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
        return {}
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
        superseded.update(item for item, stamp in orphaned.items() if stamp < rank(durable)[0])
    superseded.update(set(copies) - keep)
    survivors = []
    for backend, item_id in sorted(keep):
        number, attempt = copies[backend, item_id]
        print(f"Retaining firmware: {number}/{attempt} ({backend} {item_id})")
        if superseded:
            items = releases if backend == "release" else artifacts
            winner = next(item for item in items if item.get("id") == item_id)
            if not unchanged_copy(backend, winner):
                print("Skipping firmware rotation: replacement changed or disappeared.")
                return {}
            survivors.append((backend, winner))
    return dict.fromkeys(superseded, tuple(survivors))


def replacements_intact(survivors):
    """Last GETs before removing a tag, Release or Actions artifact."""
    if survivors and all(unchanged_copy(backend, winner) for backend, winner in survivors):
        return True
    print("Skipping removal: replacement changed or disappeared.")
    return False


def require_current_main(cache):
    """A queued job or rerun can still have a matching HEAD and stale GITHUB_SHA."""
    try:
        expected = resolver.checkout_revision()
        ref = api("/git/ref/heads/main", revalidate=cache)
    except OSError as exc:
        # Release cleanup normally continues after a per-item network error.
        # A failed branch check invalidates the entire remaining plan.
        raise RuntimeError("Cannot verify current main. Stopping cleanup.") from exc
    target = ref.get("object") if isinstance(ref, dict) else None
    if (not isinstance(target, dict) or ref.get("ref") != "refs/heads/main"
            or target.get("type") != "commit" or target.get("sha") != expected):
        raise ValueError("Cannot confirm cleanup revision is still the tip of main.")


def cleanup(releases, repo_id, now, superseded=None, *, dry_run=False, main_cache=None):
    superseded = superseded or {}
    if main_cache is None:
        main_cache = {}
    failed = removed = 0
    for listed in releases:
        untagged = ("untagged", listed.get("id")) in superseded
        rotate = untagged or ("release", listed.get("id")) in superseded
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
                    or (rotate and not same_assets(release, listed))):
                continue
            number, attempt, sha, _ = identity
            run = api(f"/actions/runs/{number}/attempts/{attempt}", missing_ok=True)
            checkpoint = tag.startswith("terry-ci-checkpoint-")
            if not run or not matches_run(run, repo_id, identity, release, checkpoint=checkpoint):
                continue
            ref = api("/git/ref/tags/" + tag, missing_ok=True)
            if untagged:
                if not checkpoint or ref is not None or release.get("immutable"):
                    continue
            elif (ref is not None or (rotate and checkpoint)) and not matches_tag(ref, tag, sha):
                print("Preserving release with a changed tag:", tag)
                continue
            if rotate:
                key = ("untagged" if untagged else "release", listed["id"])
                if not replacements_intact(superseded[key]):
                    continue
            if dry_run:
                print("Would remove release:", tag)
                continue
            require_current_main(main_cache)
            # Removing the tag first leaves the provenance record available if a normal release deletion has to be retried.
            # GitHub protects the tag until its immutable release has been removed.
            immutable = release.get("immutable") is True
            if ref and not immutable:
                delete_tag(tag, sha)
            api(release_path, method="DELETE", missing_ok=True)
            if ref and immutable:
                try:
                    delete_tag(tag, sha)
                except (OSError, subprocess.CalledProcessError):
                    # This release is no longer discoverable by the next
                    # rotation. Do not retry a possibly moved tag blindly.
                    print(f"::warning::Immutable release removed. Check remaining tag {tag} against {sha}.")
                    raise
            removed += 1
            print("Superseded:" if rotate else "Expired:", tag)
        except (OSError, subprocess.CalledProcessError) as exc:
            failed += 1
            print(f"::warning::Cleanup failed for {tag}: {exc}")
    print(f"Removed {removed} CI releases.")
    if failed:
        raise RuntimeError(f"Cleanup failed for {failed} releases.")


ACTIVE_STATES = ("requested", "waiting", "pending", "queued", "in_progress")


def build_active(*, formal_only=False):
    # Read in_progress last so dispatches leaving the queue remain visible.
    # Filter on the service, including reruns of old workflows.
    for state in ACTIVE_STATES:
        for path in FIRMWARE_PATHS if formal_only else BUILD_PATHS:
            workflow = path.rsplit("/", 1)[-1]
            event = "schedule" if path == resolver.PREBUILD else "workflow_dispatch"
            url = f"/actions/workflows/{workflow}/runs?branch=main&event={event}&status={state}&per_page=1"
            if path == resolver.PREBUILD:
                active = api(url, missing_ok=True)
                if active is None:  # New workflow may not yet be registered.
                    continue
            else:
                active = api(url)
            count = active.get("total_count")
            if type(count) is not int or count < 0:
                raise ValueError("Missing active build count.")
            if count or active.get("workflow_runs"):
                print("Build active, deferring scheduled work.")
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
    main_cache = {}
    for a in artifacts:
        if ("artifact", a["id"]) not in superseded:
            continue
        path = f"/actions/artifacts/{a['id']}"
        current = api(path, missing_ok=True)
        if (current and all(current.get(k) == a.get(k) for k in ARTIFACT_FIELDS)
                and replacements_intact(superseded["artifact", a["id"]])):
            if dry_run:
                print("Would remove artifact:", a["name"])
                continue
            require_current_main(main_cache)
            api(path, method="DELETE", missing_ok=True)
            print("Removed old artifact:", a["name"])
    cleanup(releases, repository["id"], now, superseded, dry_run=dry_run, main_cache=main_cache)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--dry-run", action="store_true", help="Report removals without changing releases, tags or artifacts")
    main(dry_run=parser.parse_args().dry_run)
