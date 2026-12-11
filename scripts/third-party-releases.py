#!/usr/bin/env python3
"""Pin the four configured upstreams to stable releases and authenticate their public APK bytes."""

import argparse
import hashlib
import json
import os
import re
import sys
import tempfile
from pathlib import Path
from urllib.error import HTTPError, URLError
from urllib.parse import urlsplit
from urllib.request import HTTPRedirectHandler, Request, build_opener


RECEIPT = ".terry-third-party-releases.json"
PROJECTS = {
    "adguardhome": ("terrytyc/luci-app-adguardhome", r"v\d+(?:\.\d+)+(?:-r\d+)?"),
    "oaf": ("destan19/OpenAppFilter", r"v\d+(?:\.\d+)+(?:-r\d+)?"),
    "onliner": ("danchexiaoyang/luci-app-onliner", r"(?:luci-app-onliner-)?v?\d+(?:\.\d+)*(?:-r\d+)?"),
    "pushbot": ("zzsj0928/luci-app-pushbot", r"luci-app-pushbot-v\d+(?:\.\d+)+(?:-r\d+)?"),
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
    names = ("luci-app-" + key, "luci-i18n-" + key + "-zh-cn")
    return (*names, "appfilter") if key == "oaf" else names


def apk_name(package, name):
    return match(re.escape(package) + r"(?:[-_]\d[A-Za-z0-9.+~_-]*)?\.apk", name)


def onliner_witness(name):
    return apk_name("luci-app-onliner", name) or match(r"luci-app-onliner_[0-9][A-Za-z0-9.+~-]*_all\.ipk", name)


def belongs(key, tag, witness):
    if not safe_tag(tag):
        return False
    if key == "onliner":
        # This mixed-product repository once attached the Onliner IPK to a Kodexplore tag.
        return bool(onliner_witness(witness) or (tag.startswith("luci-app-onliner-") and match(PROJECTS[key][1], tag)))
    return bool(match(PROJECTS[key][1], tag))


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


def get_json(repo, path):
    with request(API + repo + "/" + path, api=True) as response:
        return json.load(response)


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
    names = [a["name"] for a in release["assets"] if a.get("state") == "uploaded"]
    witness = next((n for n in names if onliner_witness(n)), "") if key == "onliner" else ""
    if not belongs(key, tag, witness):
        return None
    require(positive(release["id"]), "Invalid release ID")
    found = {"repo": repo, "release_id": release["id"], "tag": tag, "assets": {}}
    if witness:
        found["witness"] = witness
    for package in packages(key):
        candidates = [a for a in release["assets"] if a.get("state") == "uploaded" and apk_name(package, a["name"])]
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
        require(record["repo"] == repo and belongs(key, tag, record.get("witness", ""))
                and positive(record["release_id"]) and match(SHA, record["commit"]),
                f"Invalid {key} release receipt")
        require(isinstance(record["assets"], dict), "Invalid APK list")
        for package, asset in record["assets"].items():
            name = asset["name"]
            require(package in packages(key) and apk_name(package, name) and match(SAFE_NAME, name)
                    and asset["url"] == public_url(repo, tag, name) and positive(asset["id"])
                    and positive(asset["size"]) and match(DIGEST, asset["sha256"]), "Invalid release APK receipt")
    return receipt


def save_receipt(path, receipt):
    validate(receipt)
    with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=path.parent, delete=False) as temp:
        scratch = Path(temp.name)
        try:
            json.dump(receipt, temp, sort_keys=True, indent=2)
            temp.write("\n")
            temp.close()
            os.replace(scratch, path)
        finally:
            scratch.unlink(missing_ok=True)


def download(receipt, package, dest, fetch=request):
    records = [r["assets"][package] for r in validate(receipt)["sources"].values() if package in r["assets"]]
    require(len(records) == 1, "No unique stable APK for " + package)
    asset = records[0]
    with fetch(asset["url"]) as body, tempfile.NamedTemporaryFile(dir=dest.parent, delete=False) as temp:
        scratch = Path(temp.name)
        try:
            digest = hashlib.sha256()
            size = 0
            for chunk in iter(lambda: body.read(1024 * 1024), b""):
                if not size:
                    require(chunk[:4] in (b"ADB.", b"ADBd", b"ADBc"), "Asset is not an APK v3 container")
                size += len(chunk)
                require(size <= asset["size"], "Release APK exceeds recorded size")
                digest.update(chunk)
                temp.write(chunk)
            require(size == asset["size"] and digest.hexdigest() == asset["sha256"], "Release APK digest/size mismatch")
            temp.close()
            os.replace(scratch, dest)
        finally:
            temp.close()
            scratch.unlink(missing_ok=True)


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    for name in ("resolve", "sources", "download"):
        sub = commands.add_parser(name)
        sub.add_argument("source_dir", type=Path)
        if name == "download":
            sub.add_argument("package")
            sub.add_argument("output", type=Path)
    args = parser.parse_args()
    path = args.source_dir / RECEIPT
    if args.command == "resolve":
        receipt = {"schema": 1, "sources": {key: resolve_project(key) for key in PROJECTS}}
        save_receipt(path, receipt)
    else:
        receipt = validate(json.loads(path.read_text(encoding="utf-8")))
    if args.command == "download":
        download(receipt, args.package, args.output)
    else:
        for key in PROJECTS:
            source = receipt["sources"][key]
            print(key, source["repo"], "refs/tags/" + source["tag"], source["commit"], sep="\t")


if __name__ == "__main__":
    try:
        main()
    except HTTPError as error:
        sys.exit(f"GitHub returned HTTP {error.code}")
    except (URLError, TimeoutError):
        sys.exit("Failed to contact GitHub")
    except (ValueError, KeyError, TypeError, OSError) as error:
        sys.exit(f"Third-party release error: {error}")
