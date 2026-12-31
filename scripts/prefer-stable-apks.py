"""Select authenticated stable APKs for the existing x86_64 image installation world."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from itertools import combinations, islice
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
from urllib.error import HTTPError
from urllib.parse import quote

from apk_catalog import (HEX, OFFICIAL, PKG, DownloadError, Package, digest, download, filename,
                         official_catalog, require, run, stable_release, stable_version)
from core_releases import github
from luci_patch_files import PatchSet
import argon_theme
import core_releases
import luci_cohort
import msd_lite
import passwall_pair
import standalone_apks
import ucode_uloop


PASSWALL_KEY_URL = "https://master.dl.sourceforge.net/project/openwrt-passwall-build/apk.pub"
PASSWALL_KEY_SHA256 = "52802b143489214e13b78f96599a147a638205cc22d9dd6d71229504e38ddc00"
PASSWALL_KEY = Path("etc/apk/keys/openwrt-passwall-build.pem")
PASSWALL_LIST = Path("etc/apk/repositories.d/passwall.list")
PASSWALL_REPO = "Openwrt-Passwall/openwrt-passwall"
PASSWALL_MAIN = "luci-app-passwall"
PASSWALL_ZH = "luci-i18n-passwall-zh-cn"
PASSWALL_UI = {PASSWALL_MAIN, PASSWALL_ZH}
# Explicitly select only these recipes and entry points from PassWall.
PASSWALL = {
    PASSWALL_MAIN: (PASSWALL_MAIN, "usr/lib/lua/luci/controller/passwall.lua"),
    PASSWALL_ZH: (PASSWALL_MAIN, "usr/lib/lua/luci/i18n/passwall.zh-cn.lmo"),
    "dns2socks": ("dns2socks", "usr/bin/dns2socks"),
    "ipt2socks": ("ipt2socks", "usr/bin/ipt2socks"),
    "shadowsocks-rust-sslocal": ("shadowsocks-rust", "usr/bin/sslocal"),
    "simple-obfs-client": ("simple-obfs", "usr/bin/obfs-local"),
    "sing-box": ("sing-box", "usr/bin/sing-box"),
    "v2ray-plugin": ("v2ray-plugin", "usr/bin/v2ray-plugin"),
}
THIRD = {name: project for project in github.PROJECTS for name in github.packages(project)}
THIRD["kmod-oaf"] = "oaf"  # Always built from this project's source for the current kernel.
PROTECTED = {"kernel", "base-files", "libc", "openwrt-keyring"}
RELATIONS = ("provides", "replaces", "install-if", "recommends", "tags", "provider-priority", "replaces-priority", "layer")


def info(apk, path):
    return json.loads(run([apk, "adbdump", "--format", "json", path]))["info"]


def local_packages(root, apk, third):
    result = {}
    paths = sorted((root / "bin/packages/x86_64").glob("*/*.apk")) + sorted((root / "bin/targets/x86/64/packages").glob("*.apk"))
    for path in paths:
        meta = info(apk, path)
        name = meta["name"]
        require(not path.is_symlink() and path.name == filename(meta) and name not in result, "Unexpected local APK: " + str(path))
        repo = third.get(THIRD.get(name), {})
        source = (f"https://github.com/{repo['repo']}/tree/{repo['commit']}" if repo
                  else "ImmortalWrt source-versions.txt: " + meta["origin"])
        result[name] = Package(meta, path, "source", source, "no matching stable release APK")
    require(PROTECTED.issubset(result), "Incomplete x86_64 package build")
    return result


def protected(meta):
    name = meta["name"]
    return (name in PROTECTED or name.startswith(("kmod-", "default-settings"))
            or meta["origin"].endswith(("/toolchain", "/default-settings", "/base-files")))


def abi_field(meta, name):
    value = meta.get(name)
    if name == "tags":
        # SDKs can add a UI category independently of the package's ABI.
        return sorted(v for v in value or [] if not v.startswith("openwrt:section="))
    return sorted(value) if isinstance(value, list) else value


def command_files(package):
    """Recognize standalone commands with no library, plugin or SDK surface."""
    commands = set()
    for directory in package.get("paths", ()):
        folder = directory.get("name", "")
        for item in directory.get("files", ()):
            name = item["name"]
            if folder == "lib/apk/packages":
                continue
            if folder in ("bin", "sbin", "usr/bin", "usr/sbin"):
                if item.get("target") or not item.get("acl", {}).get("mode", 0) & 0o111:
                    return set()
                commands.add(folder + "/" + name)
            elif (not folder.startswith(("etc/", "usr/share/", "var/")) and folder not in ("etc", "usr/share", "var")
                  or re.search(r"\.(?:so(?:\.|$)|a$|ko(?:\.|$)|h$)", name)):
                return set()
    return commands


def compatible(local, candidate, selected, standalone=False):
    # The release includes the native bootstrap archive. The source recipe
    # contributes its noarch replacement to the image dependency solver.
    bootstrap = (local["name"] == github.MANAGER_MAIN and local["arch"] == "noarch"
                 and candidate["arch"] == "x86_64" and candidate["version"] == local["version"] + "-r1")
    if local["name"] != candidate["name"] or (not bootstrap and local["arch"] != candidate["arch"]) or local["arch"] not in ("x86_64", "noarch"):
        return "different package or target architecture"
    name = local["name"]
    if name in THIRD:
        # A release published by the designated project may use a different SDK feed prefix.
        if local["origin"].split("/")[-1] != candidate["origin"].split("/")[-1]:
            return "different upstream package recipe"
    elif local["origin"] != candidate["origin"]:
        return "different upstream package recipe"
    if any(abi_field(local, k) != abi_field(candidate, k) for k in RELATIONS):
        return "different ABI, virtual provides or install rules"
    ui = (local["arch"] == "noarch" and name.startswith(("luci-app-", "luci-i18n-"))
          and not luci_cohort.member(name))
    if luci_cohort.member(name) and local["version"] != candidate["version"]:
        return "different stable LuCI runtime version"
    if local["version"] != candidate["version"] and not (ui or standalone):
        return "different native or system package version"
    previous, proposed = set(local.get("depends", ())), set(candidate.get("depends", ()))
    # The distribution's prebuilt UI can add helpers disabled in the local PassWall recipe.
    if name == "luci-app-passwall" and not (proposed - previous).issubset(selected):
        return "PassWall would add unselected dependencies"
    # Removed simple dependencies must still be selected by the image. Added constraints are checked by apk's solver.
    if previous != proposed and (bootstrap or not ui or not (previous - proposed).issubset(selected)):
        return "different runtime dependencies or ABI"
    return ""


def older(apk, version, floor):
    result = run([apk, "version", "-t", version, floor]).strip()
    require(result in ("<", "=", ">"), "Unexpected APK version comparison")
    return result == "<"


def check_passwall(arch, local, archive, selected):
    name = local["name"]
    recipe, entry = PASSWALL[name]
    meta = archive["info"]
    ui = name in PASSWALL_UI
    require(meta["name"] == name and meta["arch"] == local["arch"] == ("noarch" if ui else arch),
            "Wrong PassWall package or architecture: " + name)
    for record in (local, meta):
        require(record["origin"].split("/")[-1] == recipe, "Wrong PassWall recipe: " + name)

    def relation(record, key):
        value = abi_field(record, key)
        # The PassWall build omits ImmortalWrt's priority for this exact provider.
        if (name == "sing-box" and key == "provider-priority" and record is local and value == 100
                and key not in meta and local.get("provides") == meta.get("provides") == ["sing-box-any"]):
            return None
        if name == "simple-obfs-client" and key == "provides":
            # Only the version carried by this exact self-alias follows the release.
            return ["simple-obfs=@self" if v == "simple-obfs=" + record["version"] else v for v in value or []]
        return value

    require(all(relation(local, k) == relation(meta, k) for k in RELATIONS), "Changed PassWall ABI: " + name)
    changed = set(local.get("depends", ())) ^ set(meta.get("depends", ()))
    require(changed <= selected, "Changed PassWall dependencies outside the image: " + name)
    if name == PASSWALL_ZH:
        require(PASSWALL_MAIN in meta.get("depends", ()), "Missing PassWall translation dependency")
    if ui:
        require(any(d.get("name", "") + "/" + f["name"] == entry and not f.get("target")
                    for d in archive["paths"] for f in d.get("files", ())), "Missing PassWall LuCI entry")
    else:
        require(command_files(archive) == {entry}, "Unexpected PassWall commands: " + name)


def passwall_feeds(root):
    """Render only the release series and the target APK architecture from defconfig."""
    config = (root / ".config").read_text()
    series = stable_release(config).rsplit(".", 1)[0]
    architectures = re.findall(r'^CONFIG_TARGET_ARCH_PACKAGES="([^"]*)"$', config, re.M)
    require(len(architectures) == 1 and re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9_+.-]*", architectures[0]),
            "Missing or invalid target APK architecture")
    arch = architectures[0]
    require("CONFIG_TARGET_x86_64=y" not in config.splitlines() or arch == "x86_64",
            "Target APK architecture disagrees with x86_64")
    template = (Path(__file__).resolve().parents[1] / "files" / PASSWALL_LIST).read_text()
    urls = template.replace("@SERIES@", series).replace("@ARCH@", arch).splitlines()
    names = ("passwall_luci", "passwall_packages", "passwall2")
    base = f"https://master.dl.sourceforge.net/project/openwrt-passwall-build/releases/packages-{series}/{arch}"
    require(urls == [f"@passwall {base}/passwall_luci/packages.adb",
                     f"{base}/passwall_packages/packages.adb", f"{base}/passwall2/packages.adb"],
            "Unexpected PassWall feed template")
    return arch, dict(zip(names, urls))


def write_passwall_feeds(root):
    """Download once, then share the verified key between assembly and installed APK."""
    _, urls = passwall_feeds(root)
    key = root / "files" / PASSWALL_KEY
    key.parent.mkdir(parents=True, exist_ok=True)
    download(PASSWALL_KEY_URL, key, PASSWALL_KEY_SHA256)
    key.chmod(0o644)
    feeds = root / "files" / PASSWALL_LIST
    feeds.parent.mkdir(parents=True, exist_ok=True)
    feeds.write_text("\n".join(urls.values()) + "\n")
    feeds.chmod(0o644)


def passwall_luci_release(root, folder, names):
    """Resolve the LuCI APKs together from one immutable release response."""
    release = stable_release((root / ".config").read_text())
    if tuple(map(int, release.split(".")[:2])) < (25, 12):
        return None
    try:
        latest = github.get_json(PASSWALL_REPO, "releases/latest")
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    tag = latest.get("tag_name")
    if (latest.get("draft") is not False or latest.get("prerelease") is not False
            or not latest.get("published_at") or not github.match(r"\d+\.\d+\.\d+-\d+", tag)):
        return None
    versions = {PASSWALL_MAIN: tag.replace("-", "-r"), PASSWALL_ZH: tag.split("-")[0]}
    result = {}
    for name in sorted(names):
        meta = {"name": name, "version": versions[name], "arch": "noarch"}
        path = folder / filename(meta)
        asset_name = "25.12+_" + path.name
        assets = [a for a in latest["assets"] if a["name"] == asset_name and a["state"] == "uploaded"]
        if not assets:
            return None
        require(len(assets) == 1, "Ambiguous PassWall release APK")
        asset = assets[0]
        url = github.public_url(PASSWALL_REPO, tag, quote(asset_name))
        require(asset["browser_download_url"] == url and github.positive(asset["size"])
                and github.match("sha256:" + github.DIGEST, asset.get("digest")), "Invalid PassWall release asset")
        meta["file-size"] = asset["size"]
        result[name] = Package(meta, path, "third-party", url, "PassWall GitHub release SHA256", asset["digest"][7:])
    return result


def passwall_sources(root, apk, folder, names, entries, base):
    signed = {}
    for row in entries:
        name = row["name"]
        if name not in names:
            continue
        require(name not in signed, "Ambiguous PassWall package: " + name)
        path = folder / filename(row)
        require(HEX.fullmatch(row["hashes"]) and row["file-size"] > 0, "Invalid PassWall index: " + name)
        signed[name] = Package(row, path, "third-party", base + "/" + quote(path.name),
                               "signed PassWall release index", identity=row["hashes"])
    if PASSWALL_ZH in names:
        # The recovery command exposes the entire signed index. Validate
        # that snapshot even when the actual APKs will come from GitHub.
        require(names == PASSWALL_UI and len(entries) == 2 and names == signed.keys(),
                "PassWall recovery index must contain exactly the main and translation packages")
        passwall_pair.require_pair([dict(p.meta, kind=p.kind, source=p.source) for p in signed.values()])
        require(all(p.meta["origin"].split("/")[-1] == PASSWALL_MAIN for p in signed.values())
                and PASSWALL_MAIN in signed[PASSWALL_ZH].meta.get("depends", ()),
                "Unexpected PassWall recovery package origin or translation dependency")
    if names & PASSWALL_UI:
        require(PASSWALL_MAIN in names, "PassWall translation requires the main package")
        latest = passwall_luci_release(root, folder, names)
        if latest and (PASSWALL_MAIN not in signed or not older(
                apk, latest[PASSWALL_MAIN].meta["version"], signed[PASSWALL_MAIN].meta["version"])):
            return latest
    require(names == signed.keys(), "Missing PassWall package: " + ", ".join(sorted(names - signed.keys())))
    return signed


def passwall_candidates(root, apk, work, local, catalog, selected):
    wanted = PASSWALL.keys() & selected
    if not wanted:
        return {}
    require(wanted <= local.keys(), "Missing local PassWall package")
    arch, urls = passwall_feeds(root)
    require((root / "files" / PASSWALL_LIST).read_text().splitlines() == list(urls.values()),
            "PassWall firmware feeds differ from the target")
    key = root / "files" / PASSWALL_KEY
    require(digest(key) == PASSWALL_KEY_SHA256, "Unexpected PassWall signing key")
    keys = work / "passwall-keys"
    keys.mkdir()
    (keys / key.name).write_bytes(key.read_bytes())
    result = {}
    for feed in ("luci", "packages"):
        names = wanted & PASSWALL_UI if feed == "luci" else wanted - PASSWALL_UI
        if not names:
            continue
        index_url = urls["passwall_" + feed].removeprefix("@passwall ")
        base = index_url.rsplit("/", 1)[0]
        folder = work / ("passwall_" + feed)
        folder.mkdir()
        index = folder / "packages.adb"
        download(index_url, index, verify=[apk, "--keys-dir", keys, "verify"])
        entries = json.loads(run([apk, "adbdump", "--format", "json", index]))["packages"]
        candidates = passwall_sources(root, apk, folder, names, entries, base)
        for name in sorted(names):
            candidate = candidates[name]
            expected = candidate.meta
            official = catalog.get((f"packages/{arch}", feed, name))
            # LuCI dates translations by feed commit. Only the main package
            # version is comparable to the PassWall release version.
            if name != PASSWALL_ZH and any(p and older(apk, expected["version"], p.meta["version"])
                                           for p in (local[name], official)):
                require(PASSWALL_ZH not in names, "Refusing to downgrade the PassWall main/translation pair")
                print(f"::warning::Skipping older PassWall release {candidate.path.name}")
                continue
            # GitHub binds the archive bytes. Only the signed feed binds an mkndx
            # identity, checked in apply() before installation.
            download(candidate.source, candidate.path, candidate.sha256 or None, size=expected["file-size"],
                     verify=[apk, "--allow-untrusted", "verify"])
            archive = json.loads(run([apk, "adbdump", "--format", "json", candidate.path]))
            meta = archive["info"]
            require(all(meta[k] == expected[k] for k in ("name", "version", "arch"))
                    and (not candidate.identity or meta["origin"] == expected["origin"]),
                    "PassWall archive disagrees with its release: " + name)
            check_passwall(arch, local[name].meta, archive, selected)
            if name in PASSWALL_UI:
                print(f"Verified {candidate.path.name} from {candidate.source}")
            candidate.meta = meta
            candidate.sha256 = candidate.sha256 or digest(candidate.path)
            result[name] = candidate
        if feed == "luci" and names == PASSWALL_UI:
            # Keep the original signature and bytes. This is not a live feed.
            index.replace(root / ".terry-passwall-luci.adb")
    return result


def manager_index(root, apk, work, project):
    """Bind the two GitHub release assets to the same signed APK feed."""
    keys = work / "manager-keys"
    keys.mkdir()
    key = root / "files/etc/apk/keys/terrytyc-adguardhome.pem"
    require(digest(key) == "c9ce1f37a110ad98e2e6f67a4a4a4c6473919286cddb0790d0c8692d2f43a525",
            "Unexpected AdGuard Home Manager signing key")
    (keys / key.name).write_bytes(key.read_bytes())
    index = root / github.MANAGER_INDEX
    require(index.is_file() and not index.is_symlink() and digest(index) == project["index_sha256"],
            "Missing or changed AdGuard Home Manager index snapshot")
    subprocess.run([apk, "--keys-dir", keys, "verify", index], check=True)
    entries = json.loads(run([apk, "adbdump", "--format", "json", index]))["packages"]
    names = core_releases.MANAGER
    require(len(entries) == len(names) and {row["name"] for row in entries} == set(project["assets"]) == names,
            "Missing or ambiguous AdGuard Home Manager APKs")
    require(github.belongs("adguardhome", project["tag"]), "Unexpected manager release")
    for row in entries:
        name, version = row["name"], project["tag"][1:]
        asset = project["assets"][name]
        main = name == github.MANAGER_MAIN
        require(row["arch"] == ("x86_64" if main else "noarch") and
                row["version"] == version + ("-r1" if main else "") and
                row["file-size"] == asset["size"] and HEX.fullmatch(row["hashes"]) and
                github.manager_asset(name, version) == asset["name"],
                "AdGuard Home Manager feed differs from the release")
    return {row["name"]: row["hashes"] for row in entries}


def release_apk(apk, work, name, asset, manager):
    folder = work / ("third-" + name)
    folder.mkdir()
    dest = folder / "upstream.apk"
    github.download(asset, dest)
    if name in manager:
        subprocess.run([apk, "--keys-dir", work / "manager-keys", "verify", dest], check=True)
    meta = info(apk, dest)
    require(meta["name"] == name, "Wrong release APK: " + name)
    dest = dest.rename(folder / filename(meta))
    package = Package(meta, dest, "third-party", asset["url"], "designated release asset SHA256", asset["sha256"])
    if name in manager:
        package.identity = manager[name]
        package.reason = "signed AdGuard Home firmware index, APK signature and release SHA256"
    return package


def published_manager(root, apk, work, project, manager):
    """Use the locked, signed pair directly, without compiling a comparison APK."""
    inputs = json.loads((root / ".terry-package-inputs.json").read_bytes())
    deps = core_releases.check_published(root, inputs.get("published"), tag=project["tag"])
    result = {}
    for name, expected in deps.items():
        item = release_apk(apk, work, name, project["assets"][name], manager)
        meta = item.meta
        main = name == github.MANAGER_MAIN
        require(meta["version"] == project["tag"][1:] + ("-r1" if main else "")
                and meta["arch"] == ("x86_64" if main else "noarch")
                and meta["origin"].endswith("/luci-app-adguardhome")
                and sorted(meta.get("depends", ())) == expected
                and meta.get("provides") == [name + "-any"]
                and not any(abi_field(meta, k) for k in RELATIONS if k != "provides"),
                "Incompatible signed AdGuard Home Manager package: " + name)
        result[name] = item
    return result


def world(root):
    target, = root.glob("staging_dir/target-*")
    pkginfo = target / "pkginfo"
    selectors = {name for file in pkginfo.glob("*.install") for name in file.read_text().split()}
    require(bool(selectors), "Missing selected package installation list")
    selected = set()
    for name in selectors:
        abi = pkginfo / (name + ".version")
        suffix = "" if not abi.is_file() or name.startswith("kmod-") else abi.read_text().strip()
        selected.add(name + ("-" if suffix and name[-1].isdigit() else "") + suffix)
    # Dependency metadata names the actual APKs, including their ABI suffixes.
    result = selected.copy()
    for name in ("base-files", "libc", "kernel"):
        result.add(name + "=" + (target / (name + ".version")).read_text().strip())
    return sorted(result), selected


def solve(apk, work, packages, requested):
    index = work / "image.adb"
    subprocess.run([apk, "--allow-untrusted", "mkndx", "--output", index, *(p.path for p in packages.values())],
                   check=True, stdout=subprocess.DEVNULL)
    args = [apk, "--root", work / "root", "--arch", "x86_64", "--repositories-file", "/dev/null", "--no-network",
            "--allow-untrusted", "--repository", index, "add", "--simulate", "--initdb", "--no-scripts", *requested]
    return subprocess.run(args, capture_output=True, text=True)


def rescue_groups(fixed, candidates, error):
    """Propose optional removals only. APK remains the authority on each trial."""
    optional = candidates.keys() - fixed.keys()
    if len(optional) <= 2:
        return  # The binary split already covered every combination.
    # Prioritize concrete conflicts from apk's diagnostic. Never use an
    # untrusted diagnostic to add a package or to waive a requirement.
    tokens = set(PKG.findall(error))
    mentioned = {name for name in optional if name in tokens or name + "-" + candidates[name].meta["version"] in tokens}
    ordered = sorted(optional, key=lambda name: (name not in mentioned, name))
    for name in ordered:
        yield (name,)
    if len(ordered) >= 4:
        # Check pairs even if two helpers landed in different halves. Bound
        # the extra simulations on a large image or an impossible request.
        yield from islice(combinations(ordered, 2), min(32, 2 * len(ordered)))
    # A package may require several helpers while many unrelated upgrades
    # conflict. Preserve its transitive dependency group as a last resort.
    keep, pending = set(fixed), list(fixed)
    while pending:
        for dependency in candidates[pending.pop()].meta.get("depends", ()):
            name = re.split(r"[=<>~]", dependency, maxsplit=1)[0]
            if name in candidates and name not in keep:
                keep.add(name)
                pending.append(name)
    if len(keep) > len(fixed) and len(candidates) - len(keep) >= 2:
        yield candidates.keys() - keep


def select_solvable(local, candidates, check, *, required=()):
    if not candidates:
        return {}
    full = check(local | candidates)
    if full.returncode == 0:
        return candidates
    # Keep the signed manager pair and designated PassWall updates together.
    # An optional UI may otherwise pin an old backend before its replacement is tried.
    fixed = {name: p for name, p in candidates.items() if name in required}
    if len(fixed) == len(candidates):
        return {}
    if not fixed:
        baseline = check(local)
        require(baseline.returncode == 0, "Source-built packages do not resolve: " + baseline.stderr[-1400:])
    accepted, rejected = {}, {}

    def attempt(items, result=None):
        proposed = dict(items)
        if result is None:
            result = check(local | fixed | accepted | proposed)
        if result.returncode == 0:
            accepted.update(proposed)
        elif len(items) == 1:
            name, = proposed
            rejected[name] = result.stderr.strip()[:300]
        else:
            mid = len(items) // 2
            attempt(items[:mid])
            attempt(items[mid:])

    # A later accepted dependency (for example ucode) can make an earlier UI upgrade solvable.
    pending = sorted((name, p) for name, p in candidates.items() if name not in fixed)
    while pending:
        count = len(accepted)
        # Fixed, accepted and pending still make up the initial failed set.
        attempt(pending, full)
        if len(accepted) == count:
            break
        pending = [(name, candidate) for name, candidate in pending if name not in accepted]
    chosen = fixed | accepted
    # Every accepted trial already includes the mandatory updates. Try
    # those alone only if no combination with optional packages worked.
    if not accepted and fixed and check(local | fixed).returncode != 0:
        for group in rescue_groups(fixed, candidates, full.stderr):
            chosen = candidates.copy()
            for name in group:
                del chosen[name]
            if check(local | chosen).returncode == 0:
                for name in group:
                    rejected[name] = full.stderr.strip()[:300]
                break
        else:
            return {}
    for name, error in rejected.items():
        if name not in chosen:
            local[name].reason = "published APK conflicts with the selected image dependencies"
            print(f"{name}: {local[name].reason}; {error}")
    return chosen


def apply(root, apk, work, local, candidates, requested):
    # In simulate mode apk opens a pre-existing empty database and never initializes it.
    for name in ("lib/apk/db/installed", "etc/apk/world"):
        file = work / "root" / name
        file.parent.mkdir(parents=True)
        file.touch()
    required = {n for n, p in candidates.items() if n in PASSWALL and p.kind == "third-party"}
    manager = core_releases.MANAGER & (set(requested) | local.keys())
    added = candidates.keys() - local.keys()
    require(not added or added == manager == core_releases.MANAGER, "Unexpected APK without a local build")
    # solve() replaces image.adb. Reuse only the most recent successful
    # simulation for precisely these package objects, never a stale index.
    solved = None

    def check(packages):
        nonlocal solved
        result = solve(apk, work, packages, requested)
        solved = packages if result.returncode == 0 else None
        return result

    chosen = select_solvable(local, candidates, check, required=required | manager)
    require(required <= chosen.keys(), "Unsatisfied PassWall packages: " + ", ".join(sorted(required - chosen.keys())))
    require(manager <= chosen.keys(), "Unsatisfied signed AdGuard Home Manager APKs")
    final = local | chosen
    # Read identities from the same population consumed by the offline solver and the image installer.
    if (solved is None or solved.keys() != final.keys()
            or any(solved[name] is not p for name, p in final.items())):
        result = check(final)
        require(result.returncode == 0, "Final APK solver failure: " + result.stderr[-1400:])
    metadata = json.loads(run([apk, "adbdump", "--format", "json", work / "image.adb"]))["packages"]
    identities = {(p["name"], p["version"]): p["hashes"] for p in metadata}
    rows, destinations = [], {}
    for name, package in sorted(final.items()):
        folder = local[name].path.parent if name in local else root / "bin/targets/x86/64/packages"
        dest = folder / filename(package.meta)
        identity = identities[name, package.meta["version"]]
        require(HEX.fullmatch(identity) and (not package.identity or package.identity == identity),
                "APK identity mismatch: " + name)
        require((name in local and dest == local[name].path) or not (dest.exists() or dest.is_symlink()),
                "Destination already exists: " + str(dest))
        destinations[name] = dest
        rows.append(dict(name=name, version=package.meta["version"], arch=package.meta["arch"], kind=package.kind,
                         source=package.source, reason=package.reason, sha256=package.sha256 or digest(package.path),
                         index_hash=identity, path=dest.relative_to(root).as_posix()))
    luci_cohort.verify(root, rows)
    report = work / "origins.json"
    report.write_text(json.dumps({"schema": 1, "packages": rows}, ensure_ascii=False, indent=2) + "\n")
    old = work / "source-apks"
    old.mkdir()
    moved = []
    try:
        for name, candidate in chosen.items():
            previous = local[name].path if name in local else None
            destination = destinations[name]
            if previous:
                previous.replace(old / previous.name)
            moved.append((previous, destination))
            candidate.path.replace(destination)
        report.replace(root / ".terry-apk-origins.json")
    except BaseException:
        for previous, destination in reversed(moved):
            destination.unlink(missing_ok=True)
            if previous:
                (old / previous.name).replace(previous)
        raise
    print(f"Selected {sum(p.kind == 'official' for p in final.values())} official APKs and "
          f"{sum(p.kind == 'upstream-core' for p in final.values())} repackaged upstream cores.")


def mark_cores(local, records):
    for name, record in records.items():
        pkg = local[name]
        meta = pkg.meta
        origin = "feeds/packages/net/" + name
        require(meta["arch"] == "x86_64" and meta["version"] == record["version"]
                and meta["origin"] in (origin, "feeds/packages/" + origin),
                "Incorrect APK for upstream core: " + name)
        pkg.kind = "upstream-core"
        pkg.source = record["url"]
        pkg.reason = ("stable upstream binary packaged by ImmortalWrt recipe, asset sha256="
                      + record["sha256"] + ", binary sha256=" + record["binary_sha256"])


def pin_projects(root):
    # Apply after package/install, including when the APKs came from a checkpoint.
    # The official date-versioned appfilter sorts above the incompatible upstream release.
    world, = root.glob("build_dir/target-*/root-x86/etc/apk/world")
    patches = PatchSet(root)
    receipt = json.loads(patches.read_bytes(root / ".terry-apk-origins.json"))
    selected = [p for p in receipt["packages"] if THIRD.get(p["name"]) in {"oaf", "adguardhome"}]
    rows = {p["name"]: p for p in selected}
    require(len(rows) == len(selected), "Duplicate project APK provider")
    content = patches.read_text(world)
    database = world.parents[2] / "lib/apk/db/installed"
    passwall_pair.check_installed(content, receipt["packages"], patches.read_text(database))
    for name, project in THIRD.items():
        if project == "adguardhome":
            require(rows.get(name, {}).get("kind") == "third-party", "Missing signed AdGuard Home Manager APK")
            entries = re.findall(rf"^{re.escape(name)}(?:[@=<>~].*)?$", content, flags=re.M)
            require(entries == [name], "Unexpected AdGuard Home Manager APK world entry")
            continue
        if project != "oaf":
            continue
        row = rows.get(name)
        require(row and row["kind"] in {"source", "third-party"}
                and row["source"].startswith("https://github.com/destan19/OpenAppFilter/")
                and PKG.fullmatch(row["version"]), "Missing or invalid OpenAppFilter provider: " + name)
        version = row["version"]
        require(name != "appfilter" or not re.match(r"\d{4}\.", version), "Unexpected date-versioned appfilter")
        pattern = rf"^({re.escape(name)}(?:@[\w.+-]+)?)(?:[=<>~].*)?$"
        content, count = re.subn(pattern, rf"\g<1>={version}", content, flags=re.M)
        require(count == 1, "Expected one APK world entry for " + name)
    patches.write(world, content, mode=world.stat().st_mode & 0o777)
    patches.commit()


def prefer(root):
    root = root.resolve(strict=True)
    apk = root / "staging_dir/host/bin/apk"
    release = stable_version(root)
    sources = github.read_sources(root)
    requested, selected = world(root)
    require(not selected & core_releases.LEGACY, "Legacy AdGuard Home package selected")
    local = local_packages(root, apk, sources)
    mark_cores(local, core_releases.selected(root))
    standalone_apks.restored(root, local, OFFICIAL + "/" + release, digest)
    with tempfile.TemporaryDirectory(dir=root, prefix=".terry-apks-") as scratch:
        work = Path(scratch)
        manager, direct = {}, {}
        config = set((root / ".config").read_text().splitlines())
        if core_releases.MANAGER & (selected | local.keys()) or any(
                f"CONFIG_PACKAGE_{n}=y" in config for n in core_releases.MANAGER):
            require(core_releases.MANAGER <= selected, "Missing AdGuard Home Manager packages")
            manager = manager_index(root, apk, work, sources["adguardhome"])
            if core_releases.MANAGER.isdisjoint(local):
                direct = published_manager(root, apk, work, sources["adguardhome"], manager)
            else:
                require(core_releases.MANAGER <= local.keys(), "Incomplete local AdGuard Home Manager pair")
        catalog = official_catalog(root, apk, work, release)
        passwall = passwall_candidates(root, apk, work, local, catalog, selected)

        def lookup(pkg):
            name = pkg.meta["name"]
            if pkg.kind == "upstream-core":
                return None
            if name == ucode_uloop.MODULE and ucode_uloop.backported(root):
                pkg.reason = ucode_uloop.REASON
                return None
            if name in argon_theme.PACKAGES and argon_theme.backported(root):
                require(name != "luci-theme-argon" or pkg.meta["version"] == argon_theme.VERSION,
                        "Unexpected Argon APK version")
                pkg.source, pkg.reason = argon_theme.SOURCE, argon_theme.REASON
                return None
            if name == msd_lite.PACKAGE and msd_lite.backported(root):
                require(pkg.meta["version"] == msd_lite.VERSION, "Unexpected msd_lite APK version")
                pkg.source, pkg.reason = msd_lite.SOURCE, msd_lite.REASON
                return None
            if name in passwall:
                return passwall[name]
            if protected(pkg.meta):
                pkg.reason = "source-built image customization, toolchain or kernel ABI"
                return None
            if name in THIRD:
                asset = sources[THIRD[name]]["assets"].get(name)
                if not asset:
                    pkg.reason = "designated release has no standalone compatible APK"
                    return None
                candidate = release_apk(apk, work, name, asset, manager)
            else:
                area = "targets/x86/64" if pkg.path.is_relative_to(root / "bin/targets") else "packages/x86_64"
                candidate = catalog.get((area, pkg.path.parent.name, name))
                if not candidate:
                    return None
                if pkg.kind == "official" and candidate.sha256 == pkg.sha256:
                    require(candidate.identity == pkg.identity, "Stable index changed for " + name)
                    return None
                if candidate.meta["version"] != pkg.meta["version"] and older(
                        apk, candidate.meta["version"], pkg.meta["version"]):
                    pkg.reason = "local package is newer than the official stable APK"
                    return None
            standalone = False
            if (pkg.meta["arch"] == "x86_64" and pkg.meta["version"] != candidate.meta["version"]
                    and not abi_field(pkg.meta, "tags") and not abi_field(candidate.meta, "tags") and name not in THIRD):
                old_files = json.loads(run([apk, "adbdump", "--format", "json", pkg.path]))
                commands = command_files(old_files)
                if commands:
                    download(candidate.source, candidate.path, candidate.sha256, size=candidate.meta.get("file-size"))
                    new_files = json.loads(run([apk, "adbdump", "--format", "json", candidate.path]))
                    standalone = commands == command_files(new_files)
            why = compatible(pkg.meta, candidate.meta, selected, standalone)
            if why:
                pkg.reason = why + ": " + candidate.source
                return None
            if candidate.kind == "official" and not candidate.path.exists():
                download(candidate.source, candidate.path, candidate.sha256, size=candidate.meta.get("file-size"))
            return candidate

        with ThreadPoolExecutor(max_workers=6) as pool:
            candidates = {name: candidate for name, candidate in zip(local, pool.map(lookup, local.values())) if candidate}
        apply(root, apk, work, local, candidates | direct, requested)
        if direct:
            versions = "、".join(name + " " + p.meta["version"] for name, p in direct.items())
            message = f"直接采用本次发布的签名 APK，跳过本地编译的包有 {versions}。"
            print(message)
            if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
                with Path(summary).open("a", encoding="utf-8") as stream:
                    print(message, file=stream)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write-passwall-feeds", dest="action", action="store_const", const=write_passwall_feeds,
                      help="Write stable PassWall and PassWall 2 update feeds into the firmware overlay")
    mode.add_argument("--pin-projects", dest="action", action="store_const", const=pin_projects,
                      help="Validate PassWall source tags, pin OAF and keep AdGuard Home Manager unpinned")
    parser.set_defaults(action=prefer)
    args = parser.parse_args(argv)
    try:
        args.action(args.source)
    except (DownloadError, github.NetworkError) as error:
        print(f"::error::{error}", file=sys.stderr)
        return 75
    return 0


if __name__ == "__main__":
    sys.exit(main())
