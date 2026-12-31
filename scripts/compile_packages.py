"""Compile image packages, preferring verified standalone commands on cold builds."""

import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from apk_catalog import DownloadError, download, official_catalog, require, run, stable_version
import core_releases
import standalone_apks


def preselect(root, apk, work, planned):
    if not planned:
        return {}
    require(planned.keys() <= standalone_apks.TOOLS.keys(), "Unrecognized preselection target")
    catalog = official_catalog(root, apk, work, stable_version(root), areas=[("packages/x86_64", ("packages",))])
    selected = {}
    for name, version in sorted(planned.items()):
        item = catalog.get(("packages/x86_64", "packages", name))
        if not item or not standalone_apks.compatible(name, version, item.meta):
            continue
        download(item.source, item.path, item.sha256, size=item.meta["file-size"],
                 verify=[apk, "--allow-untrusted", "verify"])
        archive = json.loads(run([apk, "adbdump", "--format", "json", item.path]))
        require(standalone_apks.compatible(name, version, archive["info"]), "Inconsistent signed APK: " + name)
        if standalone_apks.single_command(name, archive):
            selected[name] = item
    return selected


def compile_packages(root):
    root = root.resolve(strict=True)
    target, = root.glob("staging_dir/target-*")
    apk = root / "staging_dir/host/bin/apk"
    inputs = json.loads((root / ".terry-package-inputs.json").read_bytes())
    plan = inputs["standalone"]
    published = inputs.get("published", {})
    if published:
        core_releases.check_published(root, published)
    with tempfile.TemporaryDirectory(dir=root, prefix=".terry-prebuilt-") as scratch:
        try:
            selected = preselect(root, apk, Path(scratch), plan)
        except DownloadError:
            # This is only a shortcut. Authentication and content failures must
            # still stop the build. Assembly will retry the signed repository.
            print("::warning::Standalone download unavailable. Building the affected tools from source.")
            selected = {}
        subprocess.run(["make", "-C", root, "-j" + run(["nproc"]).strip(),
                        *standalone_apks.make_flags(selected, published=published),
                        target / "stamp/.package_compile", "V=s"], check=True)
        used = standalone_apks.install(root, target / "pkginfo", selected)
        for source, packages in published.items():
            selector = target / "pkginfo" / (Path(source).name + ".default.install")
            with selector.open("x") as stream:
                stream.writelines(name + "\n" for name in sorted(packages))
    message = f"独立工具预检 {len(plan)} 个，直接采用已校验的官方 APK {len(used)} 个。"
    if used:
        message += "、".join(used) + " 已跳过源码编译。"
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            print(message, file=f)


if __name__ == "__main__":
    compile_packages(Path(sys.argv[1]))
