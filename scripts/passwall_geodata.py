"""Fetch PassWall's two Loyalsoldier data files at image assembly time."""

import argparse
from pathlib import Path
import tempfile

from core_releases import fetch, github, require


# PassWall labels the second source "Loyalsoldier/geosite" in LuCI.
SOURCES = {
    "geoip.dat": "Loyalsoldier/geoip",
    "geosite.dat": "Loyalsoldier/v2ray-rules-dat",
}


def asset(release, repo, name, limit):
    matches = [a for a in release["assets"] if a["name"] == name]
    require(len(matches) == 1, f"Expected one {repo} release asset named {name}")
    item = matches[0]
    url = github.public_url(repo, release["tag_name"], name)
    require(item["state"] == "uploaded" and item["browser_download_url"] == url
            and github.positive(item["size"]) and item["size"] <= limit
            and github.match("sha256:" + github.DIGEST, item.get("digest")),
            f"Invalid {repo} release metadata for {name}")
    return dict(url=url, size=item["size"], sha256=item["digest"][7:])


def prepare(output):
    # Resolve each project only once. Pin its data and checksum to the same release.
    versions = []
    with tempfile.TemporaryDirectory(dir=output.parent) as temp:
        staging = Path(temp)
        for name, repo in SOURCES.items():
            release = github.get_json(repo, "releases/latest")
            tag = release["tag_name"]
            require(release.get("draft") is False and release.get("prerelease") is False
                    and release.get("published_at") and github.match(r"[0-9]{12}", tag),
                    f"Unexpected stable release for {repo}")
            data = asset(release, repo, name, 64 * 1024**2)
            checksum = asset(release, repo, name + ".sha256sum", 1024)
            require(fetch(checksum).split() == [data["sha256"].encode(), name.encode()],
                    f"Publisher checksum mismatch for {name}")
            (staging / name).write_bytes(fetch(data))
            versions.append(f"{name} {data['url']} {tag} sha256={data['sha256']}\n")
        (staging / "version.txt").write_text("".join(versions), encoding="ascii")
        staging.rename(output)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("output", type=Path)
    args = parser.parse_args(argv)
    try:
        prepare(args.output)
    except github.NetworkError:
        print("PassWall Geo download failed after retries.")
        return 75
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
