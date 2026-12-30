"""Store verified Actions payloads in same-repository GitHub prereleases."""
import argparse
import hashlib
import http.client
import io
import json
import os
from pathlib import Path
import re
import sys
import tempfile
import time
import urllib.error
import urllib.parse
import urllib.request


PART_BYTES = 1024**3
BUFFER = 2**20
MANIFEST = "manifest.json"
BOT = "github-actions[bot]"
MARKER = "terry-ci-payload-v1"
LEGACY_MARKER = "terry-ci-private-payload-v1"
SHA = r"[0-9a-f]{40}"
DIGEST = r"[0-9a-f]{64}"
POSITIVE = r"[1-9][0-9]*"
PREBUILD = ".github/workflows/prebuild.yml"
BUILDS = (".github/workflows/build-router.yml", ".github/workflows/build.yml")


class ValidationError(ValueError):
    """A diagnostic deliberately safe to write to the workflow log."""


class PayloadError(ValidationError):
    """A confirmed content mismatch, distinct from unavailable storage or untrusted provenance."""


def require_payload(ok, message):
    if not ok:
        raise PayloadError(message)


def require(ok, message):
    if not ok:
        raise ValidationError(message)


def canonical(value):
    return (json.dumps(value, sort_keys=True, separators=(",", ":"), ensure_ascii=True) + "\n").encode()


def tag_origin(tag):
    m = re.fullmatch(fr"terry-ci-firmware-({POSITIVE})-({POSITIVE})", tag)
    if m:
        return int(m[1]), int(m[2])
    m = re.fullmatch(fr"terry-ci-checkpoint-(source|toolchain|llvm|rust|packages)-({POSITIVE})-({POSITIVE})-({DIGEST})(?:-({DIGEST}))?", tag)
    require(m and (not m[5] or m[1] == "packages"), "Invalid CI release tag.")
    return int(m[2]), int(m[3])


def filename_ok(name):
    return isinstance(name, str) and re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9._+-]{0,179}", name) and name.lower() != MANIFEST and not name.endswith(".")


def part_name(filename, count, index):
    return filename if count == 1 else f"{filename}.part{index + 1:04d}"


def plan(path, filename):
    require(filename_ok(filename), "Invalid payload filename.")
    size = path.stat().st_size
    count = (size + PART_BYTES - 1) // PART_BYTES
    require(path.is_file() and 1 <= count <= 999, "Invalid release payload size.")
    parts, whole = [], hashlib.sha256()
    with path.open("rb") as src:
        for index in range(count):
            length = min(PART_BYTES, size - index * PART_BYTES)
            left, part = length, hashlib.sha256()
            while left:
                buf = src.read(min(BUFFER, left))
                require(buf, "Payload changed while being hashed.")
                left -= len(buf)
                part.update(buf)
                whole.update(buf)
            parts.append({"name": part_name(filename, count, index), "size": length, "sha256": part.hexdigest()})
        require(not src.read(1), "Payload changed while being hashed.")
    return dict(filename=filename, size=size, sha256=whole.hexdigest(), parts=parts)


class APIError(Exception):
    def __init__(self, status, method="request", path=""):
        # Only the original relative endpoint is included, never the query or final URL.
        super().__init__(f"GitHub {method} {path.partition('?')[0] or '/'} failed (status {status}).")
        self.status = status

    def retryable(self):
        return self.status in (0, 408, 429, 500, 502, 503, 504)


class DownloadsOnly(urllib.request.HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, newurl):
        dest = urllib.parse.urlsplit(newurl)
        require(req.get_method() == "GET" and dest.scheme == "https" and not dest.username and not dest.password
                and dest.port in (None, 443) and dest.hostname and dest.hostname.endswith((".githubusercontent.com", ".blob.core.windows.net")),
                "Rejected unexpected release asset redirect.")
        # Construct a fresh request: never forward the repository token to object storage.
        return urllib.request.Request(newurl, headers={"User-Agent": "terry-ci-release"})


class GitHub:
    def __init__(self, repo, token):
        require(re.fullmatch(r"[A-Za-z0-9._-]+/[A-Za-z0-9._-]+", repo) and all(x not in (".", "..") for x in repo.split("/")), "Invalid repository.")
        require(token, "GH_TOKEN is required.")
        self.repo, self.token = repo, token
        self.opener = urllib.request.build_opener(DownloadsOnly())

    def open(self, method, path, body=None, *, binary=False, length=None):
        upload = length is not None
        host = "uploads.github.com" if upload else "api.github.com"
        url = f"https://{host}/repos/{self.repo}{path}"
        headers = {"User-Agent": "terry-ci-release", "X-GitHub-Api-Version": "2022-11-28",
                   "Accept": "application/octet-stream" if binary else "application/vnd.github+json"}
        if upload:
            headers.update({"Content-Type": "application/octet-stream", "Content-Length": str(length)})
        elif body is not None:
            body = canonical(body)
            headers["Content-Type"] = "application/json"
        req = urllib.request.Request(url, method=method, data=body, headers=headers)
        req.add_unredirected_header("Authorization", "Bearer " + self.token)
        try:
            return self.opener.open(req, timeout=120)
        except urllib.error.HTTPError as exc:
            exc.close()
            raise APIError(exc.code, method, path) from None
        except (OSError, http.client.HTTPException):
            raise APIError(0, method, path) from None

    def api(self, path, method="GET", body=None, **kwargs):
        for attempt in range(3):
            try:
                with self.open(method, path, body, **kwargs) as resp:
                    if method != "GET" and resp.status == 204:
                        return None
                    raw = resp.read(12 * BUFFER + 1)
                    declared = resp.headers.get("Content-Length")
                require(len(raw) <= 12 * BUFFER, "Oversized GitHub API response.")
                # A bounded HTTP read may silently stop early. An empty or null
                # GET must never look like a confirmed 404 to optional().
                try:
                    if declared is not None and len(raw) != int(declared):
                        raise ValueError
                    data = json.loads(raw.decode("utf-8"))
                    if not isinstance(data, (dict, list)):
                        raise ValueError
                    return data
                except ValueError:
                    if method != "GET":
                        raise ValidationError("Invalid GitHub API write response.") from None
                    raise APIError(0, method, path) from None
            except (APIError, OSError, http.client.HTTPException) as exc:
                if method != "GET" or attempt == 2 or (isinstance(exc, APIError) and not exc.retryable()):
                    raise
                time.sleep(2 ** attempt)

    def pages(self, path):
        for page in range(1, 10001):
            items = self.api(f"{path}?per_page=100&page={page}")
            require(isinstance(items, list), "Invalid GitHub listing.")
            yield from items
            if len(items) < 100:
                return
        raise ValidationError("Release listing limit exceeded.")

    def optional(self, path):
        try:
            return self.api(path)
        except APIError as exc:
            if exc.status != 404:
                raise
            return None


def source(api, tag, sha, *, previous_firmware=False):
    run, attempt = tag_origin(tag)
    require(isinstance(sha, str) and re.fullmatch(SHA, sha), "Invalid producer commit.")
    data = api.api(f"/actions/runs/{run}/attempts/{attempt}")
    require(data["id"] == run and data["run_attempt"] == attempt and data["head_sha"] == sha and
            data.get("head_branch") == "main" and
            all((data.get(k) or {}).get("full_name", "").lower() == api.repo.lower() for k in ("repository", "head_repository")),
            "Release producer does not match its repository, commit or attempt.")
    successful = data.get("status") == "completed" and data.get("conclusion") == "success"
    formal = data.get("event") == "workflow_dispatch" and data.get("path") in BUILDS
    checkpoint = tag.startswith("terry-ci-checkpoint-")
    if previous_firmware and (not formal or not successful or checkpoint):
        return None
    if not formal:
        # An active prebuild must pass its own snapshots to downstream jobs.
        # Other runs may only consume checkpoints after the whole attempt succeeds.
        current = (data.get("status") == "in_progress" and str(run) == os.getenv("GITHUB_RUN_ID")
                   and str(attempt) == os.getenv("GITHUB_RUN_ATTEMPT") and sha == os.getenv("GITHUB_SHA"))
        require(checkpoint and data.get("path") == PREBUILD and data.get("event") == "schedule"
                and (current or successful), "Untrusted release producer or checkpoint attempt.")
    return dict(schema=1, repo=api.repo, tag=tag, run=run, attempt=attempt, sha=sha)


def notes(src, marker=MARKER):
    return "{marker} repo={repo} run={run} attempt={attempt} sha={sha} tag={tag}".format(marker=marker, **src)


def check_release(release, src):
    require(release.get("author", {}).get("login") == BOT and release.get("prerelease") is True
            and release.get("tag_name") == release.get("name") == src["tag"]
            and release.get("target_commitish") == src["sha"] and release.get("body") in (notes(src), notes(src, LEGACY_MARKER))
            and type(release.get("id")) is int and release["id"] > 0 and type(release.get("draft")) is bool,
            "Release provenance or ownership mismatch.")


def check_tag(api, src, published):
    ref = api.optional("/git/ref/tags/" + src["tag"])
    if ref is None:
        require(not published, "Published release has no matching Git tag.")
    else:
        require(ref.get("ref") == "refs/tags/" + src["tag"], "Unexpected Git ref.")
        obj = ref.get("object", {})
        for _ in range(8):
            if obj.get("type") != "tag":
                break
            tag_sha = obj.get("sha", "")
            require(re.fullmatch(SHA, tag_sha), "Invalid annotated tag object.")
            annotated = api.api("/git/tags/" + tag_sha)
            require(annotated.get("sha") == tag_sha, "Unexpected annotated Git tag.")
            obj = annotated.get("object", {})
        require(obj.get("type") == "commit" and obj.get("sha") == src["sha"], "Release tag points to a different commit.")
    return ref is not None


def find_release(api, tag):
    release = api.optional("/releases/tags/" + tag)
    if release is not None:
        return release
    # The tag endpoint may hide drafts even from the installation that created them.
    matches = [r for r in api.pages("/releases") if r["tag_name"] == tag]
    require(len(matches) <= 1, "Ambiguous existing release drafts.")
    return matches[0] if matches else None


def draft(api, src):
    for attempt in range(3):
        release = find_release(api, src["tag"])
        if release is not None:
            check_release(release, src)
            check_tag(api, src, not release["draft"])
            return release
        require(not check_tag(api, src, False), "A pre-existing tag has no owned CI release.")
        body = dict(tag_name=src["tag"], target_commitish=src["sha"], name=src["tag"], body=notes(src),
                    draft=True, prerelease=True, make_latest="false")
        try:
            release = api.api("/releases", "POST", body)
            check_release(release, src)
            require(release["draft"], "GitHub did not create a release draft.")
            return release
        except APIError as exc:
            if attempt == 2 or not (exc.retryable() or exc.status == 422):
                raise
            time.sleep(2 ** attempt)


def assets(api, release_id):
    result = {}
    for asset in api.pages(f"/releases/{release_id}/assets"):
        name = asset["name"]
        require(name not in result and asset.get("uploader", {}).get("login") == BOT
                and type(asset["id"]) is int and asset["id"] > 0, "Unexpected or duplicate release asset.")
        result[name] = asset
    return result


def asset_ok(asset, expected):
    require(asset.get("uploader", {}).get("login") == BOT, "Release asset uploader mismatch.")
    require_payload(asset.get("state") == "uploaded" and asset["name"] == expected["name"]
                    and asset.get("size") == expected["size"] and asset.get("digest") == "sha256:" + expected["sha256"],
                    "Release asset hash or size mismatch.")


def push_asset(api, rid, expected, body, existing):
    name = expected["name"]
    for attempt in range(4):
        if existing:
            if existing.get("state") == "starter" and existing.get("size") == 0 and not existing.get("digest"):
                # GitHub documents this zero-byte placeholder after a failed upload.
                api.api(f"/releases/assets/{existing['id']}", "DELETE")
            else:
                asset_ok(existing, expected)
                return
        try:
            path = f"/releases/{rid}/assets?" + urllib.parse.urlencode({"name": name})
            result = api.api(path, "POST", body(), length=expected["size"])
            asset_ok(result, expected)
            return
        except (APIError, OSError, http.client.HTTPException) as exc:
            if attempt == 3 or (isinstance(exc, APIError) and not (exc.retryable() or exc.status == 422)):
                raise
            time.sleep(2 ** attempt)
            existing = assets(api, rid).get(name)


def file_slice(path, offset, length):
    with path.open("rb") as src:
        src.seek(offset)
        while length:
            block = src.read(min(length, BUFFER))
            require(block, "Payload changed before upload completed.")
            length -= len(block)
            yield block


def fetch(api, asset, expected, output):
    asset_ok(asset, expected)
    fetch_bytes(api, f"/releases/assets/{asset['id']}", expected, output)


def fetch_bytes(api, path, expected, output):
    """Retry only the current file or part, preserving earlier verified parts."""
    start = output.tell()
    for attempt in range(3):
        output.seek(start)
        output.truncate()
        try:
            with api.open("GET", path, binary=True) as resp:
                total, checksum = 0, hashlib.sha256()
                while block := resp.read(BUFFER):
                    total += len(block)
                    require_payload(total <= expected["size"], "Downloaded asset exceeds its declared size.")
                    checksum.update(block)
                    output.write(block)
            # HTTPResponse.read(amt) can silently return EOF with bytes outstanding.
            if total < expected["size"]:
                raise http.client.IncompleteRead(b"", expected["size"] - total)
            require_payload(checksum.hexdigest() == expected["sha256"], "Downloaded asset failed SHA-256 validation.")
            return
        except (APIError, OSError, http.client.HTTPException) as exc:
            if attempt == 2 or (isinstance(exc, APIError) and not exc.retryable()):
                raise
            time.sleep(2 ** attempt)


def sealed(api, release, src):
    check_release(release, src)
    available = assets(api, release["id"])
    manifest = available.get(MANIFEST, {})
    require_payload(0 < manifest.get("size", 0) <= BUFFER and re.fullmatch("sha256:" + DIGEST, manifest.get("digest") or ""), "Missing sealed manifest.")
    buf = io.BytesIO()
    fetch(api, manifest, dict(name=MANIFEST, size=manifest["size"], sha256=manifest["digest"][7:]), buf)
    try:
        data = json.loads(buf.getvalue())
    except ValueError as exc:
        raise PayloadError("Invalid release manifest JSON.") from exc
    require_payload(isinstance(data, dict) and all(type(data.get(k)) is type(v) and data[k] == v for k, v in src.items())
            and filename_ok(data.get("filename")) and type(data.get("size")) is int and data["size"] > 0
            and isinstance(data.get("sha256"), str) and re.fullmatch(DIGEST, data["sha256"])
            and isinstance(data.get("parts"), list), "Invalid release manifest.")
    parts = data["parts"]
    count = (data["size"] + PART_BYTES - 1) // PART_BYTES
    require_payload(1 <= count <= 999 and len(parts) == count and len(available) == count + 1, "Incomplete release asset set.")
    for i, part in enumerate(parts):
        name = part_name(data["filename"], count, i)
        require_payload(isinstance(part, dict) and part.get("name") == name and name in available and type(part.get("size")) is int
                and part["size"] == min(PART_BYTES, data["size"] - i * PART_BYTES) and isinstance(part.get("sha256"), str)
                and re.fullmatch(DIGEST, part["sha256"]), "Invalid release part manifest.")
        asset_ok(available[name], part)
    return data, available


def upload(api, tag, path, name, components=None):
    run, attempt = tag_origin(tag)
    require(str(run) == os.environ.get("GITHUB_RUN_ID") and str(attempt) == os.environ.get("GITHUB_RUN_ATTEMPT"),
            "Upload tag must belong to the current GitHub run and attempt.")
    src = source(api, tag, os.environ.get("GITHUB_SHA"))
    require(not tag.startswith("terry-ci-checkpoint-") or name == "state.tar.zst",
            "Only a checkpoint archive may be published under a checkpoint tag.")
    data = {**src, **plan(path, name)}
    if components is not None:
        # Keep the baseline in the small, sealed manifest. Checkpoints and
        # pre-existing releases retain their original layout and semantics.
        require(tag.startswith("terry-ci-firmware-") and 0 < components.stat().st_size <= BUFFER,
                "Component baseline requires a firmware release and a small JSON file.")
        baseline = json.loads(components.read_bytes())
        fields = {"schema", "packages", "sources", "fixes", "checkpoints"}
        require(isinstance(baseline, dict) and baseline.keys() - {"payload_sha256", "stage_seconds"} == fields
                and baseline["schema"] == 1 and isinstance(baseline["packages"], dict) and baseline["packages"],
                "Invalid component baseline.")
        hashes, durations = baseline.get("payload_sha256", {}), baseline.get("stage_seconds", {})
        require(isinstance(hashes, dict) and all((key in baseline["packages"] or key in ("GeoIP", "GeoSite"))
                and isinstance(value, str) and re.fullmatch(DIGEST, value) for key, value in hashes.items()),
                "Invalid component hashes.")
        require(isinstance(durations, dict) and all(re.fullmatch(r"[\w ]{1,64}", key)
                and type(value) is int and value >= 0 for key, value in durations.items()),
                "Invalid build durations.")
        data["components"] = baseline
        require(len(canonical(data)) <= BUFFER, "Component baseline exceeds release manifest limit.")
    release = draft(api, src)
    rid = release["id"]
    if release["draft"]:
        existing = assets(api, rid)
        names = {part["name"] for part in data["parts"]} | {MANIFEST}
        require(existing.keys() <= names, "Release draft contains unexpected assets.")
        for index, part in enumerate(data["parts"]):
            push_asset(api, rid, part, lambda i=index, size=part["size"]: file_slice(path, i * PART_BYTES, size), existing.get(part["name"]))
        raw = canonical(data)
        expected = dict(name=MANIFEST, size=len(raw), sha256=hashlib.sha256(raw).hexdigest())
        push_asset(api, rid, expected, lambda: raw, existing.get(MANIFEST))
    received, _ = sealed(api, release, src)
    require(received == data, "Existing release was sealed with different payload bytes.")
    if release["draft"]:
        release = api.api(f"/releases/{rid}")
        check_release(release, src)
        check_tag(api, src, not release["draft"])
    if release["draft"]:
        try:
            release = api.api(f"/releases/{rid}", "PATCH", dict(draft=False, prerelease=True, make_latest="false"))
        except APIError as exc:
            if not exc.retryable():
                raise
            release = api.api(f"/releases/{rid}")
    check_release(release, src)
    require(not release["draft"] and release.get("published_at"), "Release was not published.")
    check_tag(api, src, True)
    url = f"https://github.com/{api.repo}/releases/tag/{tag}"
    if os.environ.get("GITHUB_OUTPUT"):
        with open(os.environ["GITHUB_OUTPUT"], "a", encoding="utf-8") as out:
            out.write(f"release-id={rid}\nrelease-url={url}\n")
    print(f"Verified prerelease {rid} ({data['size']} bytes, {len(data['parts'])} part(s)).")


def download(api, release_id, dest, *, expected_manifest=None, probe_only=False):
    require(re.fullmatch(POSITIVE, release_id), "Invalid release ID.")
    release = api.api(f"/releases/{release_id}")
    require(release["id"] == int(release_id) and release.get("draft") is False and release.get("published_at"),
            "A published release is required.")
    src = source(api, release["tag_name"], release["target_commitish"])
    check_release(release, src)
    check_tag(api, src, True)
    data, available = sealed(api, release, src)
    require(not probe_only or expected_manifest, "Missing compiler manifest identity.")
    if expected_manifest:
        # A previous successful job restored this exact compiler archive.
        # Verify its sealed manifest and every remote part before deferring
        # the single full download and extraction to the consuming runner.
        require(re.fullmatch("sha256:" + DIGEST, expected_manifest)
                and re.fullmatch(rf"terry-ci-checkpoint-(?:rust|toolchain)-{POSITIVE}-{POSITIVE}-{DIGEST}", src["tag"])
                and data["filename"] == "state.tar.zst", "Invalid compiler manifest probe.")
        require_payload(available[MANIFEST]["digest"] == expected_manifest, "Compiler manifest changed after selection.")
    if probe_only:
        print(f"Verified previously restored compiler manifest for release {release_id}.")
        return
    dest.parent.mkdir(parents=True, exist_ok=True)
    fd, tmp = tempfile.mkstemp(dir=dest.parent)
    try:
        with os.fdopen(fd, "w+b") as out:
            for part in data["parts"]:
                fetch(api, available[part["name"]], part, out)
            require_payload(out.tell() == data["size"], "Invalid assembled payload size.")
            out.seek(0)
            require_payload(hashlib.file_digest(out, "sha256").hexdigest() == data["sha256"], "Assembled payload SHA-256 mismatch.")
        os.replace(tmp, dest)
    finally:
        Path(tmp).unlink(missing_ok=True)
    print(f"Verified release {release_id} ({data['size']} bytes).")


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    cmd = parser.add_subparsers(dest="action", required=True)
    up = cmd.add_parser("upload")
    up.add_argument("tag")
    up.add_argument("path", type=Path)
    up.add_argument("--filename")
    up.add_argument("--components", type=Path)
    down = cmd.add_parser("download")
    down.add_argument("release_id")
    down.add_argument("path", type=Path)
    down.add_argument("--expected-manifest")
    down.add_argument("--probe-only", action="store_true")
    args = parser.parse_args()
    api = GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
    repo = api.api("")
    repo_id = os.getenv("GITHUB_REPOSITORY_ID")
    require(repo.get("full_name", "").lower() == api.repo.lower() and (not repo_id or str(repo.get("id")) == repo_id),
            "Repository identity mismatch.")
    if args.action == "upload":
        upload(api, args.tag, args.path, args.filename or args.path.name, args.components)
    else:
        download(api, args.release_id, args.path, expected_manifest=args.expected_manifest, probe_only=args.probe_only)


def cli():
    try:
        main()
        return 0
    except (ValueError, APIError, OSError, http.client.HTTPException, KeyError, TypeError) as exc:
        # Signed storage URLs and API response bodies must never be written to the Actions log.
        print(str(exc) if isinstance(exc, (APIError, ValidationError)) else "Release operation failed.", file=sys.stderr)
        # Only an explicit content rejection permits the compiler to rebuild.
        if isinstance(exc, PayloadError):
            return os.EX_DATAERR
        if isinstance(exc, (APIError, OSError, http.client.HTTPException)):
            return os.EX_TEMPFAIL
        return 1


if __name__ == "__main__":
    sys.exit(cli())
