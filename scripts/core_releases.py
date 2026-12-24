"""Seed the managed AdGuard Home executable and repackage verified Xray for x86_64."""

import argparse
import base64
import hashlib
from http.client import IncompleteRead
from importlib import import_module
import io
import json
import os
from pathlib import Path
import re
import shutil
import stat
import subprocess
import tarfile
import tempfile
from urllib.error import HTTPError
import zipfile

github = import_module("third-party-releases")
RECEIPT = ".terry-core-releases.json"
PROJECTS = {
    "adguardhome": ("AdguardTeam/AdGuardHome", "AdGuardHome_linux_amd64.tar.gz", "checksums.txt", "AdGuardHome"),
    "xray-core": ("XTLS/Xray-core", "Xray-linux-64.zip", "Xray-linux-64.zip.dgst", "xray"),
}
# https://github.com/AdguardTeam/AdGuardHome/wiki/Verify-Releases
AGH_KEY = "28645AC9776EC4C00BCE2AFC0FE641E7235E2EC6"
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
LIMIT = 96 * 1024**2
MARKER = "# Terry upstream core "
MANAGER = set(github.packages("adguardhome"))
LEGACY = {"adguardhome", "luci-app-adguardhome", "luci-i18n-adguardhome-zh-cn"}
ACTIVE = "etc/luci-app-adguardhome-core/active"
MANAGED_BIN = "usr/libexec/agh-manager/AdGuardHome"
require = github.require


def sha(data):
    return hashlib.sha256(data).hexdigest()


def candidate(name, release):
    _, archive, checksums, _ = PROJECTS[name]
    tag = release["tag_name"]
    if (release.get("draft") is not False or release.get("prerelease") is not False
            or not release.get("published_at") or not github.match("v" + VERSION, tag)):
        return {"fallback": "no stable release"}
    info = {"tag": tag}
    for filename, prefix in ((archive, ""), (checksums, "checksums_")):
        assets = [a for a in release["assets"] if a["name"] == filename and a["state"] == "uploaded"]
        if len(assets) != 1 or not github.match("sha256:" + github.DIGEST, assets[0].get("digest")):
            return {"fallback": "missing or ambiguous release asset or SHA256"}
        item = assets[0]
        info[prefix + "url"] = item["browser_download_url"]
        info[prefix + "sha256"] = item["digest"][7:]
        info[prefix + "size"] = item["size"]
    validate(name, info)
    return info


def validate(name, info):
    repo, archive, checksums, _ = PROJECTS[name]
    require(github.match("v" + VERSION, info["tag"]), "Invalid release tag")
    for filename, prefix in ((archive, ""), (checksums, "checksums_")):
        size = info[prefix + "size"]
        require(info[prefix + "url"] == github.public_url(repo, info["tag"], filename)
                and github.positive(size) and size <= (1024**2 if prefix else LIMIT)
                and github.match(github.DIGEST, info[prefix + "sha256"]), f"Invalid {name} release receipt")


def resolve(root):
    entries = {}
    for name, (repo, *_) in PROJECTS.items():
        try:
            entries[name] = candidate(name, github.get_json(repo, "releases/latest"))
        except HTTPError as error:
            if error.code != 404:
                raise
            entries[name] = {"fallback": "no published release"}
    require("fallback" not in entries["adguardhome"], "Missing stable AdGuard Home release assets")
    write(root, entries, "resolved")


def write(root, entries, stage):
    receipt = {"schema": 1, "stage": stage, "cores": entries}
    (root / RECEIPT).write_text(json.dumps(receipt, sort_keys=True, indent=2) + "\n")


def read(root, stage):
    receipt = json.loads((root / RECEIPT).read_bytes())
    require(receipt["schema"] == 1 and receipt["stage"] == stage and receipt["cores"].keys() == PROJECTS.keys(),
            "Incomplete upstream core receipt")
    for name, info in receipt["cores"].items():
        if "fallback" in info:
            require(name == "xray-core" and set(info) == {"fallback"} and info["fallback"], "Invalid core fallback")
        else:
            validate(name, info)
    return receipt["cores"]


@github.retry_github
def fetch(info, prefix=""):
    size = info[prefix + "size"]
    with github.request(info[prefix + "url"]) as response:
        data = response.read(size + 1)
        if len(data) < size and response.headers.get("Content-Length") == str(size):
            raise IncompleteRead(b"", size - len(data))
    require(len(data) == size and sha(data) == info[prefix + "sha256"], "Core asset size or SHA256 mismatch")
    return data


def signed_adguard(archive, tmp):
    with tarfile.open(fileobj=io.BytesIO(archive), mode="r:gz") as tar:
        for filename, limit in [("AdGuardHome", LIMIT), ("AdGuardHome.sig", 65536)]:
            matches = [m for m in tar if m.name.removeprefix("./") == "AdGuardHome/" + filename]
            require(len(matches) == 1 and matches[0].isfile() and 0 < matches[0].size <= limit,
                    "Missing or invalid AdGuard Home binary or signature")
            (tmp / filename).write_bytes(tar.extractfile(matches[0]).read())
    armored = Path(__file__).with_name("adguardhome-release.asc").read_text()
    key = armored.split("\n\n", 1)[1].split("\n=", 1)[0].replace("\n", "")
    (tmp / "adguard.gpg").write_bytes(base64.b64decode(key, validate=True))
    status = subprocess.check_output(["gpgv", "--keyring", tmp / "adguard.gpg", "--status-fd", "1",
                                      "AdGuardHome.sig", "AdGuardHome"], cwd=tmp, text=True)
    require(f"[GNUPG:] VALIDSIG {AGH_KEY} " in status, "Unexpected AdGuard signing key")


def extract(name, info, tmp):
    _, archive, _, binary = PROJECTS[name]
    sums = fetch(info, "checksums_").decode()
    pattern = (r"^([0-9a-f]{64}) +(?:\./)?" + re.escape(archive) + "$" if name == "adguardhome"
               else r"^SHA(?:2-)?256=\s*([0-9a-f]{64})$")
    require(re.findall(pattern, sums.replace("\r", ""), re.M) == [info["sha256"]],
            f"Upstream checksum mismatch for {archive}")
    data = fetch(info)
    path = tmp / binary
    if name == "adguardhome":
        signed_adguard(data, tmp)
    else:
        with zipfile.ZipFile(io.BytesIO(data)) as z:
            files = [m for m in z.infolist() if m.filename == binary]
            require(len(files) == 1 and 0 < files[0].file_size <= LIMIT
                    and stat.S_IFMT(files[0].external_attr >> 16) in (0, stat.S_IFREG), "Invalid Xray executable")
            path.write_bytes(z.read(files[0]))
    path.chmod(0o755)
    return path


def probe(name, path, version):
    # Validate the same entry points used by the init scripts. Never use live configs or start listeners.
    env = {"LC_ALL": "C", "PATH": "/usr/bin:/bin", "HOME": str(path.parent)}

    def run(*args):
        return subprocess.check_output(args, cwd=path.parent, env=env, stderr=subprocess.STDOUT, text=True, timeout=20)

    elf = run("readelf", "-h", "-l", path)
    require("ELF64" in elf and "X86-64" in elf and "INTERP" not in elf and "DYNAMIC" not in elf,
            f"{name} requires a static Linux x86_64 executable")
    if name == "adguardhome":
        require(run(path, "--version").strip() == "AdGuard Home, version v" + version, "AdGuard version mismatch")
        (path.parent / "test.yaml").write_text("{}\n")
        run(path, "--config", "test.yaml", "--work-dir", ".", "--check-config", "--no-check-update")
    else:
        require(run(path, "version").startswith("Xray " + version + " "), "Xray version mismatch")
        (path.parent / "test.json").write_text('{"outbounds":[{"protocol":"freedom","settings":{}}]}\n')
        run(path, "run", "-test", "-format", "json", "-config", "test.json")


def recipe(root, name):
    return root / "feeds/packages/net" / name / "Makefile"


def repackage(name, data, tag):
    """Leave the distribution's package definitions, service files and config ownership intact."""
    require(name == "xray-core", "Only Xray has an APK recipe")
    binary = PROJECTS[name][3]
    match = re.search(r"^PKG_NAME:=" + name + r"\nPKG_VERSION:=(" + VERSION + r")\nPKG_RELEASE:=([0-9]+)$", data, re.M)
    if not match or data.count("include ../../lang/golang/golang-package.mk") != 1:
        return None
    version = tag[1:]
    if tuple(map(int, version.split("."))) < tuple(map(int, match[1].split("."))):
        return None
    revision = match[2] if version == match[1] else "1"
    # Retain the Xray package metadata but remove Go dependencies and downloads.
    header, body = data.split("include ../../lang/golang/golang-package.mk")
    if ("include $(INCLUDE_DIR)/package.mk" not in header or "define " in header
            or not re.search(r"^PKG_BUILD_DEPENDS:=golang[0-9.]*/host$", header, re.M)
            or body.count("$(GO_ARCH_DEPENDS)") != 1 or body.count(f"$(eval $(call BuildPackage,{name}))") != 1):
        return None
    metadata = re.findall(r"^PKG_(?:MAINTAINER|LICENSE|CPE_ID):=.*$", header, re.M)
    if not any(line.startswith("PKG_LICENSE:=") for line in metadata):
        return None
    body = body.replace("$(GO_ARCH_DEPENDS)", "@TARGET_x86_64")
    install = ("\t$(call GoPackage/Package/Install/Bin,$(PKG_INSTALL_DIR))\n\t$(INSTALL_DIR) $(1)/usr/bin/\n"
               "\t$(INSTALL_BIN) $(PKG_INSTALL_DIR)/usr/bin/main $(1)/usr/bin/xray")
    if body.count(f"define Package/{name}/install\n" + install + "\n") != 1:
        return None
    body = body.replace(install, "\t$(INSTALL_DIR) $(1)/usr/bin\n"
                        f"\t$(INSTALL_BIN) $(CURDIR)/terry-core.bin $(1)/usr/bin/{binary}")
    if re.search(r"GoPackage|GoBinPackage|GO_|FRONTEND_|define (?:Download|Build)/", body):
        return None
    result = (f"{MARKER}@SHA256@\ninclude $(TOPDIR)/rules.mk\n\nPKG_NAME:={name}\n"
              f"PKG_VERSION:={version}\nPKG_RELEASE:={revision}\n" + "\n".join(metadata) +
              "\n\ninclude $(INCLUDE_DIR)/package.mk\n\nRSTRIP:=:\n"
              "define Build/Prepare\n\techo '@SHA256@  terry-core.bin' | sha256sum -c -\nendef\n"
              "Build/Configure:=\nBuild/Compile:=\nBuild/Install:=\n" + body)
    return result, version + "-r" + revision


def active_record(info):
    require(github.match(github.DIGEST, info["binary_sha256"]), "Invalid AdGuard Home overlay digest")
    return f"{info['binary_sha256']} {info['tag'][1:]}\n".encode("ascii")


def seed_manager(files, binary, info):
    # The image builder normalizes files/ ownership to root at assembly.
    # Keep both files outside APK ownership and outside sysupgrade keep lists.
    active = files / ACTIVE
    dest = files / MANAGED_BIN
    active.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
    active.parent.chmod(0o700)
    dest.parent.mkdir(parents=True, exist_ok=True)
    dest.parent.chmod(0o755)
    with tempfile.TemporaryDirectory(dir=files) as private:
        tmp = Path(private) / "new"
        shutil.copyfile(binary, tmp)
        tmp.chmod(0o755)
        tmp.replace(dest)
        tmp.write_bytes(active_record(info))
        tmp.chmod(0o600)
        tmp.replace(active)


def prepare(root):
    if not (root / RECEIPT).exists():
        resolve(root)
    entries = read(root, "resolved")
    for name, info in entries.items():
        if "fallback" in info:
            continue
        if name == "xray-core":
            path = recipe(root, name)
            plan = repackage(name, path.read_text(), info["tag"])
            if (path.parent / "patches").exists() or not plan:
                entries[name] = {"fallback": "newer stable recipe, local patches or unfamiliar package layout"}
                continue
        with tempfile.TemporaryDirectory() as temp:
            binary = extract(name, info, Path(temp))
            probe(name, binary, info["tag"][1:])
            digest = sha(binary.read_bytes())
            if name == "adguardhome":
                info.update(binary_sha256=digest, version=info["tag"][1:])
                seed_manager(root / "files", binary, info)
                continue
            updated, version = plan
            shutil.copyfile(binary, path.parent / "terry-core.bin")
            path.write_text(updated.replace("@SHA256@", digest))
            info.update(binary_sha256=digest, version=version)
    with (root / ".terry-source-versions").open("a") as versions:
        for name, info in entries.items():
            label = name.removesuffix("-core") + "-core"
            if "fallback" in info:
                print(f"::warning::{name} keeps ImmortalWrt stable package ({info['fallback']})")
                print(label, "ImmortalWrt", info["fallback"], file=versions)
            else:
                print(label, info["url"], info["tag"], "sha256=" + info["sha256"],
                      "binary.sha256=" + info["binary_sha256"], file=versions)
    write(root, entries, "prepared")


def selected(root):
    """Upstream cores tracked in the APK inventory. AdGuard Home is an overlay."""
    config = (root / ".config").read_text().splitlines()
    require(not any(f"CONFIG_PACKAGE_{name}=y" in config for name in LEGACY), "Legacy AdGuard Home package")
    if "CONFIG_PACKAGE_xray-core=y" not in config:
        return {}
    info = read(root, "prepared")["xray-core"]
    data = recipe(root, "xray-core").read_text()
    if "fallback" in info:
        require(MARKER not in data, "Unreported upstream core")
        return {}
    require(github.match(github.DIGEST, info["binary_sha256"])
            and data.startswith(MARKER + info["binary_sha256"] + "\n")
            and github.match(re.escape(info["tag"][1:]) + "-r[0-9]+", info["version"]),
            "Core receipt mismatch for xray-core")
    return {"xray-core": info}


def verify(root, image):
    records = selected(root)
    config = (root / ".config").read_text().splitlines()
    require(all(f"CONFIG_PACKAGE_{name}=y" in config for name in MANAGER), "Missing AdGuard Home Manager")
    records["adguardhome"] = read(root, "prepared")["adguardhome"]
    for name, info in records.items():
        path = image / (MANAGED_BIN if name == "adguardhome" else "usr/bin/xray")
        require(path.is_file() and not path.is_symlink() and os.access(path, os.X_OK)
                and sha(path.read_bytes()) == info["binary_sha256"], f"Delivered {name} executable mismatch")
        if name == "adguardhome":
            active = image / ACTIVE
            require(active.is_file() and not active.is_symlink() and active.read_bytes() == active_record(info),
                    "Invalid AdGuard Home active receipt")
            for file, mode in ((path, 0o755), (active, 0o600)):
                st = file.stat()
                require(stat.S_IMODE(st.st_mode) == mode and st.st_nlink == 1, "Invalid AdGuard Home file mode")
        print(f"Verified {name} {info['version']} ({info['url']})")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("action", choices=("resolve", "prepare", "verify"))
    parser.add_argument("source", type=Path)
    parser.add_argument("image", type=Path, nargs="?")
    args = parser.parse_args()
    if args.action == "verify":
        if not args.image:
            parser.error("verify requires an image root")
        verify(args.source, args.image)
    else:
        (prepare if args.action == "prepare" else resolve)(args.source)
