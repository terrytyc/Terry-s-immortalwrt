"""Retrieve only the pinned final artifact, then verify both GitHub's archive digest and the image checksum."""
import hashlib
import json
import os
import re
import shutil
import subprocess
import sys
import zipfile
from pathlib import Path


def require(ok, message):
    if not ok:
        sys.exit(message)


def metadata(path):
    return json.loads(subprocess.check_output(["gh", "api", path]))


def main():
    os.umask(0o077)
    target = json.loads(Path("tests/delivery-target.json").read_text())
    repo = os.environ["GITHUB_REPOSITORY"]
    src, artifact_id = target["run"], target["artifact"]
    require(type(src) is int and src > 0 and type(artifact_id) is int and artifact_id > 0, "Invalid source or artifact ID")
    require(re.fullmatch("[0-9a-f]{40}", target["commit"]), "Invalid source commit")
    run = metadata(f"repos/{repo}/actions/runs/{src}")
    require(run["id"] == src and run["head_sha"] == target["commit"] and run["head_branch"] == "main"
            and run["repository"]["id"] == int(os.environ["GITHUB_REPOSITORY_ID"])
            and run["head_repository"]["id"] == run["repository"]["id"] and run["event"] == "workflow_dispatch"
            and run["path"] == target["workflow"] and run["status"] == "completed" and run["conclusion"] == "success",
            "Unexpected source repository, workflow, commit, or completion")
    expected = f"immortalwrt-x86-64-uefi-{run['run_number']}"
    if run["run_attempt"] != 1:
        expected += f"-attempt-{run['run_attempt']}"
    item = metadata(f"repos/{repo}/actions/artifacts/{artifact_id}")
    origin = item["workflow_run"]
    require(item["id"] == artifact_id and item["name"] == expected and item["expired"] is False
            and origin["id"] == src and origin["head_sha"] == run["head_sha"]
            and origin["repository_id"] == run["repository"]["id"] and origin["head_repository_id"] == run["repository"]["id"]
            and re.fullmatch("[0-9a-f]{64}", target["sha256"]) and item["digest"] == "sha256:" + target["sha256"],
            "Unexpected artifact identity or provenance")

    root = Path(os.environ["RUNNER_TEMP"]) / "delivery"
    root.mkdir(mode=0o700)
    archive = root / "artifact.zip"
    with archive.open("xb") as output:
        subprocess.run(["gh", "api", f"repos/{repo}/actions/artifacts/{artifact_id}/zip"], stdout=output, check=True)
    with archive.open("rb") as data:
        require(archive.stat().st_size == item["size_in_bytes"] and "sha256:" + hashlib.file_digest(data, "sha256").hexdigest() == item["digest"], "Archive checksum or byte count mismatch")
    with zipfile.ZipFile(archive) as z:
        names = z.namelist()
        require(len(names) == len(set(names)) == 4 and all(re.fullmatch(r"[a-zA-Z0-9._-]+", n) and n not in (".", "..") for n in names),
                "Unexpected archive members")
        images = [n for n in names if re.fullmatch(r"immortalwrt-(\d+\.\d+\.\d+)-x86-64-generic-ext4-combined-efi\.img\.gz", n)]
        manifests = [n for n in names if re.fullmatch(r"immortalwrt-[a-zA-Z0-9._-]+\.manifest", n)]
        require(len(images) == len(manifests) == 1 and {"SHA256SUMS", "source-versions.txt"} <= set(names), "Expected a single firmware, manifest, checksum, and source record")
        for name in names:
            with z.open(name) as data, (root / name).open("xb") as output:
                shutil.copyfileobj(data, output)
    image = root / images[0]
    release = image.name.split("-")[1]
    with image.open("rb") as data:
        image_checksum = hashlib.file_digest(data, "sha256").hexdigest()
    require((root / "SHA256SUMS").read_text().splitlines() == [f"{image_checksum}  {image.name}"], "Image SHA256SUMS mismatch")
    sources = (root / "source-versions.txt").read_text().splitlines()
    require(sources and re.fullmatch(rf"ImmortalWrt v{re.escape(release)} https://github\.com/immortalwrt/immortalwrt\.git [0-9a-f]{{40}}", sources[0]),
            "Core source record and image release do not agree")
    print(f"PASS source run {src} commit {run['head_sha']}, private artifact {artifact_id} ({expected})")
    print(f"PASS verified {archive.stat().st_size} ZIP bytes with {item['digest']}")
    print(f"PASS {image.name}: {image.stat().st_size} bytes, SHA-256 {image_checksum}")
    with Path(os.environ["GITHUB_OUTPUT"]).open("a") as output:
        for key, value in (("image", image), ("manifest", root / manifests[0]), ("release", release)):
            print(f"{key}={value}", file=output)


if __name__ == "__main__":
    main()
