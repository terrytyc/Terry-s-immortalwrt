"""Conservative cold-build shortcuts for audited, independent x86_64 commands."""

import json
import re


# Recipe, single installed command, expected shared-library dependencies.
# Never skip a recipe used as a build input (including tools and host variants).
TOOLS = {
    "geoview": ("net/geoview", "usr/bin/geoview", {"libc"}),
    "tcping": ("net/tcping", "usr/bin/tcping", {"libc"}),
    "htop": ("admin/htop", "usr/bin/htop", {"libc", "libncurses6"}),
    "arp-scan": ("net/arp-scan", "usr/bin/arp-scan", {"libc", "libpcap1"}),
    "smartmontools": ("utils/smartmontools", "usr/sbin/smartctl", {"libc", "libstdcpp6"}),
}
MARKER = ".terry-standalone.json"


def eligible(root, sources, leaves, config, options):
    result = {}
    enabled = set(config.splitlines())
    contents = (root / "tmp/.packageinfo").read_text(errors="surrogateescape")
    for name, (recipe, _, _) in TOOLS.items():
        target = "package/feeds/packages/" + name
        if (target not in leaves or f"CONFIG_PACKAGE_{name}=y" not in enabled
                or sources[target] & options != {name}
                or (root / target).resolve() != root / "feeds/packages" / recipe):
            continue
        if name == "htop" and "CONFIG_HTOP_LMSENSORS=y" not in enabled:
            continue
        makefile = (root / target / "Makefile").read_text()
        if re.search(r"Build/InstallDev|BUILD_VARIANT|DEFAULT_VARIANT|ABI_VERSION|HOST_BUILD", makefile):
            continue
        # DUMP metadata contains the final APK version, including git-date recipes.
        blocks = re.findall(r"^Package: " + re.escape(name) +
                            r"\n(.*?)(?=^Package: |^Source-Makefile: |^@@|\Z)", contents, re.M | re.S)
        versions = re.findall(r"^Version: ([0-9][a-zA-Z0-9.+_~-]*)$", blocks[0], re.M) if len(blocks) == 1 else []
        if len(versions) == 1:
            result[name] = versions[0]
    return result


def compatible(name, version, meta):
    recipe, _, deps = TOOLS[name]
    origin = "feeds/packages/" + recipe
    return (meta["name"] == name and meta["arch"] == "x86_64" and meta["version"] == version
            and meta["origin"] in (origin, "feeds/packages/" + origin)
            and set(meta.get("depends", ())) == deps and meta.get("provides") == [name + "-any"]
            and not any(meta.get(k) for k in ("replaces", "install-if", "recommends", "tags",
                                             "provider-priority", "replaces-priority", "layer")))


def single_command(name, archive):
    # No symlinks, init scripts, configuration, plugins, or other payloads.
    paths = set()
    for folder in archive.get("paths", []):
        directory = folder.get("name", "")
        for entry in folder.get("files", []):
            path = directory + "/" + entry["name"]
            if path == "lib/apk/packages/" + name + ".list":
                continue
            if entry.get("target") or not entry.get("acl", {}).get("mode", 0) & 0o111:
                return False
            paths.add(path)
    return paths == {TOOLS[name][1]}


def make_flags(names, *, published=()):
    if not names and not published:
        return []
    if not set(names) <= TOOLS.keys():
        raise ValueError("Unknown standalone package target")
    skip = " ".join(["feeds/packages/" + n for n in sorted(names)] +
                    [target.removeprefix("package/") for target in sorted(published)])
    return ["package/builddirs-compile=$(filter-out " + skip + ",$(package/builddirs-default))"]


def install(root, pkginfo, chosen):
    output = root / "bin/packages/x86_64/packages"
    receipts = {}
    for name, item in chosen.items():
        selector = pkginfo / (name + ".default.install")
        if selector.exists() or any(output.glob(name + "-[0-9]*.apk")):
            # A new build-system dependency may still have explicitly compiled it.
            continue
        output.mkdir(parents=True, exist_ok=True)
        item.path.replace(output / item.path.name)
        selector.write_text(name + "\n")
        receipts[name] = [item.sha256, item.identity]
    if receipts:
        (pkginfo / MARKER).write_text(json.dumps(receipts, sort_keys=True) + "\n")
    return sorted(receipts)


def restored(root, packages, release, digest):
    markers = list(root.glob("staging_dir/target-*/pkginfo/" + MARKER))
    if not markers:
        return
    marker, = markers
    allowed = json.loads((root / ".terry-package-inputs.json").read_bytes())["standalone"]
    for name, (checksum, identity) in json.loads(marker.read_bytes()).items():
        item = packages[name]
        if (name not in allowed or not compatible(name, allowed[name], item.meta)
                or item.path.parent != root / "bin/packages/x86_64/packages"
                or digest(item.path) != checksum or not re.fullmatch("[a-f0-9]{64}", identity)):
            raise ValueError("Invalid standalone package checkpoint: " + name)
        item.sha256, item.identity, item.kind = checksum, identity, "official"
        item.source = release + "/packages/x86_64/packages/" + item.path.name
        item.reason = "verified stable APK used directly for an independent command"
