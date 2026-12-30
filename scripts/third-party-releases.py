#!/usr/bin/env python3
"""Pin configured upstreams to stable releases and authenticate their public APK bytes."""

import argparse
from functools import wraps
import hashlib
from http.client import IncompleteRead
import json
import os
import re
import ssl
import sys
import tempfile
import time
import zlib
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


RECEIPT = ".terry-third-party-releases.json"
PROJECTS = {
    "adguardhome": ("terrytyc/luci-app-adguardhome", r"v(?:[4-9]|[1-9]\d+)\.\d+\.\d+"),
    "oaf": ("destan19/OpenAppFilter", r"v\d+(?:\.\d+)+(?:-r\d+)?"),
    "pushbot": ("zzsj0928/luci-app-pushbot", r"luci-app-pushbot-v\d+(?:\.\d+)+(?:-r\d+)?"),
    "pushbot-bark-crypto": ("zzsj0928/pushbot-bark-crypto", r"pushbot-bark-crypto-v\d+(?:\.\d+)+(?:-r\d+)?"),
}
API = "https://api.github.com/repos/"
SAFE_NAME = r"[A-Za-z0-9][A-Za-z0-9_.+~-]*"
SHA = r"[0-9a-f]{40}"
DIGEST = r"[0-9a-f]{64}"


def require(condition, message):
    if not condition:
        raise ValueError(message)


def match(pattern, value):
    return isinstance(value, str) and re.fullmatch(pattern, value, re.ASCII)


def positive(value):
    return type(value) is int and value > 0


def safe_tag(tag):
    return match(r"[A-Za-z0-9][A-Za-z0-9_.-]*", tag) and ".." not in tag and not tag.endswith((".", ".lock"))


def packages(key):
    if key == "adguardhome":
        return ("luci-app-adguardhome-manager", "luci-i18n-adguardhome-manager-zh-cn")
    if key == "pushbot-bark-crypto":
        return (key,)
    names = ("luci-app-" + key, "luci-i18n-" + key + "-zh-cn")
    return (*names, "appfilter") if key == "oaf" else names


MANAGER_MAIN, MANAGER_ZH = packages("adguardhome")
MANAGER_URL = "https://terrytyc.github.io/luci-app-adguardhome/firmware/packages.adb"
MANAGER_INDEX = ".terry-adguardhome-manager.adb"


def manager_asset(package, version):
    if package == MANAGER_MAIN:
        return f"{package}-{version}-r1-x86_64-full.apk"
    require(package == MANAGER_ZH, "Unexpected manager package")
    return f"{package}-{version}.apk"


def apk_name(package, name):
    if package == "pushbot-bark-crypto":
        # The standalone release contains several native APKs and IPKs.
        return match(r"pushbot-bark-crypto-\d+(?:\.\d+)+(?:-r\d+)?_x86_64\.apk", name)
    return match(re.escape(package) + r"(?:[-_]\d[A-Za-z0-9.+~_-]*)?\.apk", name)


def belongs(key, tag):
    return bool(safe_tag(tag) and match(PROJECTS[key][1], tag))


def public_url(repo, tag, name):
    return f"https://github.com/{repo}/releases/download/{tag}/{name}"


class GithubRedirect(HTTPRedirectHandler):
    def redirect_request(self, req, fp, code, msg, headers, url):
        target = urlsplit(url)
        require(target.scheme == "https" and target.username is None and target.password is None
                and target.port in (None, 443) and target.hostname in {
                    "github.com", "api.github.com", "release-assets.githubusercontent.com",
                    "objects.githubusercontent.com", "github-releases.githubusercontent.com",
                }, "Unexpected GitHub redirect destination")
        # Drop all credentials even on a redirect back to the API.
        return Request(url, headers={"User-Agent": "terry-stable-apks", "Accept": req.get_header("Accept", "*/*")})


def request(url, api=False):
    headers = {"User-Agent": "terry-stable-apks", "Accept": "application/vnd.github+json" if api else "*/*"}
    req = Request(url, headers=headers)
    if api:
        require(url.startswith(API), "Unexpected API origin")
        token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
        if token:
            req.add_unredirected_header("Authorization", "Bearer " + token)
    return build_opener(GithubRedirect()).open(req, timeout=60)


class NetworkError(RuntimeError):
    pass


class InvalidResponse(Exception):
    """HTTP succeeded, but the response body cannot be read as API data."""


def retry_github(fetch):
    """Retry the whole response, including interrupted reads, before publishing it."""
    @wraps(fetch)
    def wrapped(*args, **kwargs):
        for attempt in range(3):
            try:
                return fetch(*args, **kwargs)
            except (URLError, TimeoutError, ConnectionError, IncompleteRead, InvalidResponse) as error:
                # Keep permanent HTTP errors (including "latest" 404 fallback)
                # and invalid certificates distinct from temporary outages.
                if isinstance(error, HTTPError) and error.code < 500 and error.code not in (408, 429):
                    raise
                if isinstance(error, URLError) and isinstance(error.reason, ssl.SSLCertVerificationError):
                    raise
                if attempt == 2:
                    reason = f"HTTP {error.code}" if isinstance(error, HTTPError) else type(error).__name__
                    raise NetworkError(f"GitHub download failed after 3 attempts ({reason})") from error
                time.sleep(2 ** attempt)
    return wrapped


@retry_github
def get_json(repo, path):
    with request(API + repo + "/" + path, api=True) as response:
        try:
            data = json.load(response)
        except (json.JSONDecodeError, UnicodeDecodeError) as error:
            raise InvalidResponse() from error
        if not isinstance(data, (dict, list)):
            raise InvalidResponse()
        return data


@retry_github
def manager_snapshot():
    # The firmware feed only has the two APKs. Bound the public response
    # independently of its headers. Do not send the API token to Pages.
    limit = 1024 * 1024
    with request(MANAGER_URL) as body:
        data = body.read(limit + 1)
        size = getattr(body, "headers", {}).get("Content-Length")
        if not data or (size and size.isdigit() and len(data) < int(size) <= limit):
            raise IncompleteRead(b"")
    require(len(data) <= limit and data[:4] in (b"ADB.", b"ADBd", b"ADBc"), "Invalid manager index")
    return data


def manager_version_present(data, version):
    # Before host APK exists, detect a lagging Pages deployment in plain or
    # default deflated indexes. Only native APK can authenticate the snapshot
    # and verify the two exact records. Leave other codecs to that check.
    if data.startswith(b"ADBd"):
        stream = zlib.decompressobj(-15)
        try:
            data = stream.decompress(data[4:], 2 * 1024**2)
        except zlib.error as error:
            raise ValueError("Malformed manager index") from error
        require(stream.eof, "Truncated or oversized manager index")
    elif data.startswith(b"ADBc"):
        return True
    return data.startswith(b"ADB.indx") and (version + "-r1").encode("ascii") in data


def resolve_manager():
    # Resolve both mutable endpoints in one short interval. Later jobs use
    # these bytes even if the public repository rolls over during compilation.
    for attempt in range(3):
        project = resolve_project("adguardhome")
        data = manager_snapshot()
        if manager_version_present(data, project["tag"][1:]):
            project["index_sha256"] = hashlib.sha256(data).hexdigest()
            return project, data
        if attempt < 2:
            time.sleep(2 ** attempt)
    raise ValueError("AdGuard Home Manager index does not match the resolved release")


def release_tag_commit(repo, tag, get):
    obj = get(repo, "git/ref/tags/" + tag)["object"]
    for _ in range(8):
        sha = obj["sha"]
        require(match(SHA, sha), "Invalid release Git object")
        if obj["type"] == "commit":
            return sha
        require(obj["type"] == "tag", "Release tag does not reference a commit")
        obj = get(repo, "git/tags/" + sha)["object"]
    raise ValueError("Too many annotated tag indirections")


def release_source(key, release):
    if (release.get("draft") is not False or release.get("prerelease") is not False
            or not release.get("published_at")):
        return None
    repo = PROJECTS[key][0]
    tag = release["tag_name"]
    if not belongs(key, tag):
        return None
    require(positive(release["id"]), "Invalid release ID")
    found = {"repo": repo, "release_id": release["id"], "tag": tag, "assets": {}}
    for package in packages(key):
        candidates = [a for a in release["assets"] if a.get("state") == "uploaded" and apk_name(package, a["name"])
                      and (key != "adguardhome" or a["name"] == manager_asset(package, tag[1:]))]
        if len(candidates) != 1:
            continue  # Missing or ambiguous binary: retain this exact release's source recipe.
        asset = candidates[0]
        name = asset["name"]
        require(asset["browser_download_url"] == public_url(repo, tag, name), "Unexpected asset URL")
        digest = asset.get("digest")
        if not match("sha256:" + DIGEST, digest):
            continue  # Older releases can lack a GitHub digest.
        require(positive(asset["id"]) and positive(asset["size"]), "Invalid asset ID or size")
        found["assets"][package] = {"id": asset["id"], "name": name, "size": asset["size"],
                                    "sha256": digest[7:], "url": asset["browser_download_url"]}
    return found


def resolve_project(key, get=get_json):
    repo = PROJECTS[key][0]
    try:
        source = release_source(key, get(repo, "releases/latest"))
    except HTTPError as error:
        if error.code != 404:
            raise
        source = None
    page = 1
    while source is None:
        releases = get(repo, f"releases?per_page=100&page={page}")
        require(isinstance(releases, list), "Invalid release list")
        for release in releases:
            source = release_source(key, release)
            if source:
                break
        if len(releases) < 100:
            break
        page += 1
    require(source is not None, f"No identifiable stable {key} release")
    source["commit"] = release_tag_commit(repo, source["tag"], get)
    return source


def validate(receipt):
    require(receipt.get("schema") == 1 and isinstance(receipt.get("sources"), dict)
            and set(receipt["sources"]) == set(PROJECTS), "Incomplete third-party release receipt")
    for key, (repo, _) in PROJECTS.items():
        record = receipt["sources"][key]
        tag = record["tag"]
        require(record["repo"] == repo and belongs(key, tag)
                and positive(record["release_id"]) and match(SHA, record["commit"]),
                f"Invalid {key} release receipt")
        require(isinstance(record["assets"], dict), "Invalid APK list")
        if key == "adguardhome":
            require(match(DIGEST, record.get("index_sha256")), "Missing AdGuard Home Manager index digest")
            require(set(record["assets"]) == set(packages(key)) and
                    all(a["name"] == manager_asset(p, tag[1:]) for p, a in record["assets"].items()),
                    "Expected the signed full AdGuard Home Manager and matching Chinese APK")
        for package, asset in record["assets"].items():
            name = asset["name"]
            require(package in packages(key) and apk_name(package, name) and match(SAFE_NAME, name)
                    and asset["url"] == public_url(repo, tag, name) and positive(asset["id"])
                    and positive(asset["size"]) and match(DIGEST, asset["sha256"]), "Invalid release APK receipt")
    return receipt


def save_receipt(path, receipt, index):
    validate(receipt)
    with tempfile.TemporaryDirectory(dir=path.parent) as directory:
        scratch = Path(directory) / path.name
        snapshot = Path(directory) / MANAGER_INDEX
        scratch.write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n", encoding="utf-8")
        snapshot.write_bytes(index)
        # Publish the receipt last. An interrupted update can never authorize
        # different index bytes because the reader checks the recorded digest.
        snapshot.replace(path.parent / MANAGER_INDEX)
        scratch.replace(path)


@retry_github
def download(receipt, package, dest, fetch=request):
    records = [r["assets"][package] for r in validate(receipt)["sources"].values() if package in r["assets"]]
    require(len(records) == 1, "No unique stable APK for " + package)
    asset = records[0]
    with fetch(asset["url"]) as body, tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as temp:
        scratch = Path(temp.name)
        try:
            digest = hashlib.sha256()
            size = 0
            header = b""
            for chunk in iter(lambda: body.read(1024 * 1024), b""):
                if len(header) < 4:
                    header += chunk[:4 - len(header)]
                size += len(chunk)
                require(size <= asset["size"], "Release APK exceeds recorded size")
                digest.update(chunk)
                temp.write(chunk)
            # HTTPResponse.read(n) can return EOF without raising IncompleteRead.
            # Retry only a short transport, never a complete but wrong asset.
            declared = getattr(body, "headers", {}).get("Content-Length")
            if size < asset["size"] and declared == str(asset["size"]):
                raise IncompleteRead(b"", asset["size"] - size)
            require(header in (b"ADB.", b"ADBd", b"ADBc"), "Asset is not an APK v3 container")
            require(size == asset["size"] and digest.hexdigest() == asset["sha256"], "Release APK digest/size mismatch")
            temp.close()
            os.replace(scratch, dest)
        finally:
            temp.close()
            scratch.unlink(missing_ok=True)


def run(argv):
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("resolve", "sources", "download"):
        sub = commands.add_parser(name)
        sub.add_argument("source_dir", type=Path)
        if name == "download":
            sub.add_argument("package")
            sub.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    path = args.source_dir / RECEIPT
    if args.command == "resolve":
        sources = {k: resolve_project(k) for k in PROJECTS if k != "adguardhome"}
        sources["adguardhome"], index = resolve_manager()
        receipt = {"schema": 1, "sources": sources}
        save_receipt(path, receipt, index)
    else:
        receipt = validate(json.loads(path.read_text(encoding="utf-8")))
    if args.command == "download":
        download(receipt, args.package, args.output)
    else:
        for key in PROJECTS:
            source = receipt["sources"][key]
            print(key, source["repo"], "refs/tags/" + source["tag"], source["commit"], sep="\t")


def main(argv=None):
    try:
        run(argv)
    except NetworkError as error:
        print(error, file=sys.stderr)
        return 75
    except HTTPError as error:
        print(f"GitHub returned HTTP {error.code}", file=sys.stderr)
        return 1
    except (ValueError, KeyError, TypeError, OSError) as error:
        print(f"Third-party release error: {error}", file=sys.stderr)
        return 1
    return 0


if __name__ == "__main__":
    sys.exit(main())
