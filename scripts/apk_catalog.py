"""Official APK catalogs and verified transfers shared by compilation and assembly."""

from dataclasses import dataclass
import hashlib
import json
from pathlib import Path
import re
import subprocess
import tempfile
from urllib.parse import quote


OFFICIAL = "https://downloads.immortalwrt.org/releases"
FEEDS = ("base", "luci", "packages", "routing", "telephony")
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


def stable_release(config):
    versions = re.findall(r'^CONFIG_VERSION_NUMBER="([^"]*)"$', config, re.M)
    require(len(versions) == 1 and re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", versions[0]),
            "Expected a stable release")
    return versions[0]


def stable_version(root):
    config = (root / ".config").read_text()
    require("CONFIG_TARGET_x86_64=y" in config.splitlines(), "Expected an x86_64 build")
    return stable_release(config)
