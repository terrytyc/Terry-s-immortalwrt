"""Reconcile selected APK bytes with the package manifest of the delivered image."""
import argparse
import hashlib
import json
import os
from pathlib import Path
import re


def require(condition, message):
    if not condition:
        raise ValueError(message)


def collect(root, manifest):
    receipt = json.loads((root / ".terry-apk-origins.json").read_bytes())
    require(receipt.get("schema") == 1, "Unexpected APK origins schema.")
    by_identity = {}
    for row in receipt["packages"]:
        key = (row["name"], row["version"])
        require(row["kind"] in {"source", "official", "third-party"} and row["source"]
                and re.fullmatch(r"[0-9a-f]{64}", row["sha256"]), f"Invalid origin for {key}.")
        old = by_identity.setdefault(key, row)
        require(old["sha256"] == row["sha256"] and old["kind"] == row["kind"],
                f"Conflicting providers for {key}.")
    packages = []
    seen = set()
    for line in manifest.read_text().splitlines():
        name, separator, version = line.partition(" - ")
        require(separator and name and version and name not in seen, "Invalid image package manifest.")
        seen.add(name)
        row = by_identity.get((name, version))
        require(row, f"No matching APK provenance for installed {name} {version}.")
        if path := row.get("path"):
            apk = (root / path).resolve(strict=True)
            require(apk.is_relative_to(root / "bin") and apk.is_file(), f"Invalid installed APK path for {name}.")
            with apk.open("rb") as f:
                require(hashlib.file_digest(f, "sha256").hexdigest() == row["sha256"],
                        f"APK bytes changed during image assembly for {name}.")
        packages.append({k: v for k, v in row.items() if k != "path"})
    require(packages, "Empty firmware manifest.")
    return sorted(packages, key=lambda row: row["name"])


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    for name in ("root", "manifest", "output"):
        parser.add_argument(name, type=Path)
    args = parser.parse_args()
    packages = collect(args.root.resolve(), args.manifest)
    counts = {kind: sum(p["kind"] == kind for p in packages) for kind in ("official", "third-party", "source")}
    result = {"schema": 1, "counts": counts, "packages": packages}
    args.output.write_text(json.dumps(result, indent=2, ensure_ascii=False) + "\n", encoding="utf-8")
    message = ("成品已安装 %d 个包，官方稳定 APK %d 个，指定上游发布 APK %d 个，源码构建 %d 个。"
               % (len(packages), counts["official"], counts["third-party"], counts["source"]))
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            print(message, file=f)


if __name__ == "__main__":
    main()
