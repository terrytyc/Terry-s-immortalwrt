"""Check the LuCI runtime against the exact feed selected by the release."""

import re


def member(name):
    return name in {"luci-base", "luci-compat", "luci-lua-runtime"} or name.startswith(
        ("luci-lib-", "luci-mod-", "luci-proto-", "luci-i18n-base-"))


def verify(root, packages):
    # An installed APK's version must identify the selected feed commit. Package
    # revisions can differ, so compare each candidate with its own recipe too.
    group = [row for row in packages if member(row["name"])]
    if not group:
        return
    versions = (root / ".terry-source-versions").read_text()
    matches = re.findall(
        r"^src-git(?:-full)? luci https://github\.com/immortalwrt/luci\.git\^([0-9a-f]{40})$", versions, re.M)
    if len(matches) != 1 or not any(row["name"] == "luci-base" for row in group):
        raise ValueError("Cannot confirm the stable LuCI feed and luci-base")
    commit = matches[0]
    for row in group:
        version = row["version"]
        suffix = re.search(r"~([0-9a-f]{7,40})(?:-r\d+)?$", version)
        if not suffix or not commit.startswith(suffix[1]) or row["kind"] not in {"official", "source"}:
            raise ValueError(f"LuCI feed mismatch: {row['name']} {version}, expected {commit}")
    print(f"Verified {len(group)} LuCI runtime packages from {commit}.")
