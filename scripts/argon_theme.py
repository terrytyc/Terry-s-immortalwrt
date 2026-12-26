"""Backport the integrated ImmortalWrt Argon theme without advancing LuCI."""
from pathlib import Path
import re
import subprocess
import sys


REPO = "https://github.com/immortalwrt/luci"
THEME = "themes/luci-theme-argon"
COMMIT = "d350e7c51abb1a82488bc9c90ba65e4c5604e8b9"
OLD_TREE = "5d36bcb3bb185e707033c881a563b5bc47d0140f"
NEW_TREE = "deeaf13645cfeab183d8e6f1e036f1f3e320ae0f"
VERSION = "3.2.3-r20261222"
PACKAGES = {"luci-theme-argon", "luci-i18n-argon-config-zh-cn"}
SOURCE = f"{REPO}/tree/{COMMIT}/{THEME}"
REASON = "source-built Argon theme and matching configuration translation"
RECORD = f"luci-theme-argon {REPO} {THEME} {COMMIT}"


def backported(root):
    records = [line for line in (root / ".terry-source-versions").read_text().splitlines()
               if line.startswith("luci-theme-argon ")]
    if records and records != [RECORD]:
        raise ValueError("Unexpected Argon source record")
    return bool(records)


def prepare(root):
    feed = root / "feeds/luci"

    def git(*args):
        return subprocess.check_output(["git", *args], cwd=feed, text=True).strip()

    if backported(root):
        git("diff", "--quiet", COMMIT, "--", THEME)
        return
    if git("status", "--porcelain", "--ignored", "--", THEME):
        raise ValueError("Refusing to overwrite local Argon changes")
    if git("rev-parse", "HEAD:" + THEME) != OLD_TREE:
        recipe = (feed / THEME / "Makefile").read_text()
        versions = re.findall(r"^PKG_VERSION:=(\d+\.\d+\.\d+)$", recipe, re.M)
        target = tuple(map(int, VERSION.split("-")[0].split(".")))
        if len(versions) == 1 and tuple(map(int, versions[0].split("."))) >= target:
            return  # Stable already includes this version or a newer one.
        raise ValueError("Unknown older Argon tree, review its local adaptations")

    # Only this directory changes in the index and worktree. Keeping HEAD and
    # all refs intact preserves LuCI's git-derived versions for every package.
    git("fetch", "--quiet", "--no-tags", "--no-write-fetch-head", "--depth=1", REPO + ".git", COMMIT)
    if git("rev-parse", COMMIT + ":" + THEME) != NEW_TREE:
        raise ValueError("Unexpected upstream Argon tree")
    git("restore", "--source=" + COMMIT, "--staged", "--worktree", "--", THEME)
    with (root / ".terry-source-versions").open("a") as versions:
        print(RECORD, file=versions)


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
