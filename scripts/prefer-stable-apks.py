"""Select authenticated stable APKs for the existing x86_64 image installation world."""

import argparse
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
import hashlib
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

from luci_patch_files import PatchSet
import argon_theme
import core_releases
import luci_cohort
import msd_lite
import passwall_pair
import standalone_apks
import ucode_uloop


OFFICIAL = "https://downloads.immortalwrt.org/releases"
FEEDS = ("base", "luci", "packages", "routing", "telephony")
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
THIRD = {
    **dict.fromkeys(core_releases.MANAGER, "adguardhome"),
    "luci-app-oaf": "oaf", "luci-i18n-oaf-zh-cn": "oaf", "appfilter": "oaf", "kmod-oaf": "oaf",
    "luci-app-pushbot": "pushbot", "luci-i18n-pushbot-zh-cn": "pushbot",
    "pushbot-bark-crypto": "pushbot-bark-crypto",
}
PROTECTED = {"kernel", "base-files", "libc", "openwrt-keyring"}
RELATIONS = ("provides", "replaces", "install-if", "recommends", "tags", "provider-priority", "replaces-priority", "layer")
PKG = re.compile(r"[A-Za-z0-9][A-Za-z0-9.+_~-]*")
HEX = re.compile(r"[0-9a-f]{64}")
# Reserve EX_TEMPFAIL for HTTP/transport failures. A fresh compilation cannot
# fix these. Keep local I/O, trust and package validation failures distinct.
CURL_NETWORK_ERRORS = {5, 6, 7, 16, 18, 22, 28, 35, 52, 55, 56, 92, 95, 96, 97}


class DownloadError(RuntimeError):
    pass


def require(ok, message):
    if not ok:
        raise ValueError(message)


def digest(path):
    with path.open("rb") as stream:
        return hashlib.file_digest(stream, "sha256").hexdigest()


def run(args):
    return subprocess.check_output(args, encoding="utf-8")


def download(url, dest, expected=None, *, size=None, verify=()):
    """Preserve the previous file until all checks on the staged download pass."""
    options = ["curl", "-q", "-fsSL", "--proto", "=https", "--proto-redir", "=https",
               "--connect-timeout", "15", "--max-time", "120", "--retry", "3",
               "--retry-all-errors", "--retry-max-time", "240"]
    if size is not None:
        require(type(size) is int and size > 0, "Invalid signed archive size: " + url)
        options.extend(["--max-filesize", str(size)])
    with tempfile.TemporaryDirectory(dir=dest.parent) as directory:
        staged = Path(directory) / dest.name
        try:
            # A final attempt can begin just before curl's retry window closes.
            subprocess.run([*options, "-o", staged, "--", url], check=True, timeout=370)
        except subprocess.TimeoutExpired as error:
            raise DownloadError("Transfer timed out: " + url) from error
        except subprocess.CalledProcessError as error:
            if error.returncode not in CURL_NETWORK_ERRORS:
                raise
            raise DownloadError(f"curl {error.returncode} downloading {url}") from error
        actual = staged.stat().st_size
        require(actual > 0 and (size is None or actual == size), "Download size mismatch: " + url)
        require(expected is None or digest(staged) == expected, "SHA256 mismatch: " + url)
        if verify:
            subprocess.run([*verify, staged], check=True)
        staged.replace(dest)


def checksum_list(path):
    result = {}
    for line in path.read_text().splitlines():
        parts = line.split(" ", 1)
        require(len(parts) == 2 and HEX.fullmatch(parts[0]) and parts[1][:1] in ("*", " "), "Malformed official checksums")
        name = parts[1][1:]
        require(name not in result, "Ambiguous checksum: " + name)
        result[name] = parts[0]
    return result


def info(apk, path):
    return json.loads(run([apk, "adbdump", "--format", "json", path]))["info"]


def filename(meta):
    require(PKG.fullmatch(meta["name"]) and PKG.fullmatch(meta["version"]), "Invalid APK name/version")
    return meta["name"] + "-" + meta["version"] + ".apk"


@dataclass
class Package:
    meta: dict
    path: Path
    kind: str
    source: str
    reason: str
    sha256: str = ""
    identity: str = ""


def official_catalog(root, apk, work, release, *, areas=None):
    recipe = (root / "package/system/openwrt-keyring/Makefile").read_text()
    require("PKG_SOURCE_URL=https://github.com/immortalwrt/keyring.git" in recipe, "Unexpected release keyring repository")
    commit = re.search(r"^PKG_SOURCE_VERSION:=([0-9a-f]{40})$", recipe, re.M)
    signer = re.search(r"\$\(PKG_BUILD_DIR\)/usign/([0-9a-f]{16})\s", recipe)
    series = release.rsplit(".", 1)[0]
    require(commit and signer and f"/apk/immortalwrt-{series}.pem " in recipe, "Unknown stable release signing keys")
    key_base = "https://raw.githubusercontent.com/immortalwrt/keyring/" + commit[1]
    keys = work / "keys"
    keys.mkdir()
    usign_key = work / signer[1]
    download(f"{key_base}/usign/{signer[1]}", usign_key)
    download(f"{key_base}/apk/immortalwrt-{series}.pem", keys / "immortalwrt.pem")
    catalog = {}
    for area, feeds in areas or (("packages/x86_64", FEEDS), ("targets/x86/64", ("packages",))):
        base = f"{OFFICIAL}/{release}/{area}"
        sums, sig = work / "sha256sums", work / "sha256sums.sig"
        download(base + "/sha256sums", sums)
        download(base + "/sha256sums.sig", sig,
                 verify=[root / "staging_dir/host/bin/usign", "-V", "-p", usign_key, "-m", sums, "-x"])
        checksums = checksum_list(sums)
        for feed in feeds:
            index = work / "packages.adb"
            index_name = feed + "/packages.adb"
            download(base + "/" + index_name, index, checksums[index_name], verify=[apk, "--keys-dir", keys, "verify"])
            entries = json.loads(run([apk, "adbdump", "--format", "json", index]))["packages"]
            for entry in entries:
                name = filename(entry)
                relative = feed + "/" + name
                require(HEX.fullmatch(entry["hashes"]) and relative in checksums, "Missing signed APK identity: " + relative)
                key = (area, feed, entry["name"])
                require(key not in catalog, "Ambiguous stable versions: " + str(key))
                catalog[key] = Package(entry, work / name, "official", base + "/" + quote(relative),
                                       "release-signed package index and archive SHA256", checksums[relative], entry["hashes"])
    return catalog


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
    bootstrap = (local["name"] == core_releases.github.MANAGER_MAIN and local["arch"] == "noarch"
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
    github = core_releases.github
    try:
        latest = github.get_json(PASSWALL_REPO, "releases/latest")
    except HTTPError as error:
        if error.code == 404:
            return None
        raise
    except github.NetworkError as error:
        raise DownloadError(str(error)) from error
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
    index = root / core_releases.github.MANAGER_INDEX
    require(index.is_file() and not index.is_symlink() and digest(index) == project["index_sha256"],
            "Missing or changed AdGuard Home Manager index snapshot")
    subprocess.run([apk, "--keys-dir", keys, "verify", index], check=True)
    entries = json.loads(run([apk, "adbdump", "--format", "json", index]))["packages"]
    names = core_releases.MANAGER
    require(len(entries) == len(names) and {row["name"] for row in entries} == set(project["assets"]) == names,
            "Missing or ambiguous AdGuard Home Manager APKs")
    require(core_releases.github.belongs("adguardhome", project["tag"]), "Unexpected manager release")
    for row in entries:
        name, version = row["name"], project["tag"][1:]
        asset = project["assets"][name]
        main = name == core_releases.github.MANAGER_MAIN
        require(row["arch"] == ("x86_64" if main else "noarch") and
                row["version"] == version + ("-r1" if main else "") and
                row["file-size"] == asset["size"] and HEX.fullmatch(row["hashes"]) and
                core_releases.github.manager_asset(name, version) == asset["name"],
                "AdGuard Home Manager feed differs from the release")
    return {row["name"]: row["hashes"] for row in entries}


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
    baseline = check(local | fixed)
    if not fixed:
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
    if not accepted and baseline.returncode != 0:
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
    manager = core_releases.MANAGER & local.keys()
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
    rows = []
    for name, package in sorted(final.items()):
        dest = local[name].path.with_name(filename(package.meta))
        identity = identities[name, package.meta["version"]]
        require(HEX.fullmatch(identity) and (not package.identity or package.identity == identity),
                "APK identity mismatch: " + name)
        require(dest == local[name].path or not dest.exists(), "Destination already exists: " + str(dest))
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
            previous = local[name].path
            destination = previous.with_name(filename(candidate.meta))
            previous.replace(old / previous.name)
            moved.append((previous, destination))
            candidate.path.replace(destination)
        report.replace(root / ".terry-apk-origins.json")
    except BaseException:
        for previous, destination in reversed(moved):
            destination.unlink(missing_ok=True)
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
            # Restore ordinary world entries when reusing a previously tagged image.
            pattern = rf"^{re.escape(name)}(?:[@=<>~].*)?$"
            entries = re.findall(pattern, content, flags=re.M)
            require(entries in ([name], [name + "@terrytyc"]), "Unexpected AdGuard Home Manager APK world entry")
            content = re.sub(pattern, name, content, flags=re.M)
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


def stable_release(config):
    versions = re.findall(r'^CONFIG_VERSION_NUMBER="([^"]*)"$', config, re.M)
    require(len(versions) == 1 and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", versions[0]),
            "Expected a stable release")
    return versions[0]


def stable_version(root):
    config = (root / ".config").read_text()
    require("CONFIG_TARGET_x86_64=y" in config.splitlines(), "Expected an x86_64 build")
    return stable_release(config)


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
    plan = json.loads((root / ".terry-package-inputs.json").read_bytes())["standalone"]
    with tempfile.TemporaryDirectory(dir=root, prefix=".terry-prebuilt-") as scratch:
        try:
            selected = preselect(root, apk, Path(scratch), plan)
        except DownloadError:
            # This is only a shortcut. Authentication and content failures must
            # still stop the build. Assembly will retry the signed repository.
            print("::warning::Standalone download unavailable. Building the affected tools from source.")
            selected = {}
        subprocess.run(["make", "-C", root, "-j" + run(["nproc"]).strip(),
                        *standalone_apks.make_flags(selected), target / "stamp/.package_compile", "V=s"], check=True)
        used = standalone_apks.install(root, target / "pkginfo", selected)
    message = f"独立工具预检 {len(plan)} 个，直接采用已校验的官方 APK {len(used)} 个。"
    if used:
        message += "、".join(used) + " 已跳过源码编译。"
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as f:
            print(message, file=f)


def prefer(root):
    root = root.resolve(strict=True)
    apk = root / "staging_dir/host/bin/apk"
    release = stable_version(root)
    receipt = json.loads((root / ".terry-third-party-releases.json").read_bytes())
    require(receipt["schema"] == 1 and set(receipt["sources"]) == set(THIRD.values()), "Missing designated third-party releases")
    requested, selected = world(root)
    require(not selected & core_releases.LEGACY, "Legacy AdGuard Home package selected")
    local = local_packages(root, apk, receipt["sources"])
    mark_cores(local, core_releases.selected(root))
    standalone_apks.restored(root, local, OFFICIAL + "/" + release, digest)
    with tempfile.TemporaryDirectory(dir=root, prefix=".terry-apks-") as scratch:
        work = Path(scratch)
        manager = {}
        if core_releases.MANAGER & selected:
            require(core_releases.MANAGER <= selected & local.keys(), "Missing AdGuard Home Manager packages")
            manager = manager_index(root, apk, work, receipt["sources"]["adguardhome"])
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
                asset = receipt["sources"][THIRD[name]]["assets"].get(name)
                if not asset:
                    pkg.reason = "designated release has no standalone compatible APK"
                    return None
                asset_dir = work / ("third-" + name)
                asset_dir.mkdir()
                dest = asset_dir / "upstream.apk"
                try:
                    subprocess.run([sys.executable, Path(__file__).with_name("third-party-releases.py"), "download",
                                    root, name, dest], check=True)
                except subprocess.CalledProcessError as error:
                    if error.returncode != 75:
                        raise
                    raise DownloadError("GitHub download failed: " + name) from error
                require(HEX.fullmatch(asset["sha256"]) and digest(dest) == asset["sha256"], "Third-party asset digest mismatch: " + name)
                if name in manager:
                    subprocess.run([apk, "--keys-dir", work / "manager-keys", "verify", dest], check=True)
                meta = info(apk, dest)
                require(meta["name"] == name, "Wrong release APK: " + name)
                dest = dest.rename(asset_dir / filename(meta))
                candidate = Package(meta, dest, "third-party", asset["url"], "designated release asset SHA256", asset["sha256"])
                if name in manager:
                    candidate.identity = manager[name]
                    candidate.reason = "signed AdGuard Home firmware index, APK signature and release SHA256"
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
        apply(root, apk, work, local, candidates, requested)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--write-passwall-feeds", dest="action", action="store_const", const=write_passwall_feeds,
                      help="Write stable PassWall and PassWall 2 update feeds into the firmware overlay")
    mode.add_argument("--pin-projects", dest="action", action="store_const", const=pin_projects,
                      help="Validate PassWall source tags, pin OAF and keep AdGuard Home Manager unpinned")
    mode.add_argument("--compile", dest="action", action="store_const", const=compile_packages,
                      help="Check standalone APKs and compile the remaining packages")
    parser.set_defaults(action=prefer)
    args = parser.parse_args(argv)
    try:
        args.action(args.source)
    except DownloadError as error:
        print(f"::error::{error}", file=sys.stderr)
        return 75
    return 0


if __name__ == "__main__":
    sys.exit(main())
