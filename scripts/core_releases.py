"""Repackage verified Xray for x86_64 and keep AdGuard Home core installation with its manager."""

import argparse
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
import tempfile
from urllib.error import HTTPError
import zipfile

github = import_module("third-party-releases")
RECEIPT = ".terry-core-releases.json"
PROJECTS = {
    "xray-core": ("XTLS/Xray-core", "Xray-linux-64.zip", "Xray-linux-64.zip.dgst", "xray"),
}
VERSION = r"[0-9]+\.[0-9]+\.[0-9]+"
LIMIT = 96 * 1024**2
MARKER = "# Terry upstream core "
MANAGER = set(github.packages("adguardhome"))
MANAGER_TARGET = "package/terry/luci-app-adguardhome"
LEGACY = {"adguardhome", "luci-app-adguardhome", "luci-i18n-adguardhome-zh-cn"}
ACTIVE = "etc/luci-app-adguardhome-core/active"
MANAGED_BIN = "usr/libexec/agh-manager/AdGuardHome"
ADGUARD_FILES = {MANAGED_BIN, ACTIVE, "usr/bin/AdGuardHome"}
require = github.require


def manager_dependencies(root, config, *, tag=None):
    """Only bypass the independent, noarch recipe with literal LuCI dependencies."""
    path = root / MANAGER_TARGET
    if (not all(f"CONFIG_PACKAGE_{name}=y" in config.splitlines() for name in MANAGER)
            or path.is_symlink() or (path / "src").exists()):
        return None
    recipe = (path / "Makefile").read_text()
    if tag is not None:
        require(re.findall(r"^PKG_VERSION:=(.+)$", recipe, re.M) == [tag[1:]],
                "AdGuard Home Manager recipe and release versions differ")
    deps = re.findall(r"^[ \t]*LUCI_DEPENDS\s*[:?+]?=.*$", recipe, re.M)
    if (len(deps) != 1 or not re.fullmatch(r"LUCI_DEPENDS:=\+[\w.-]+(?: +\+[\w.-]+)*", deps[0])
            or "PKG_NAME:=" + github.MANAGER_MAIN not in recipe.splitlines()
            or "LUCI_PKGARCH:=all" not in recipe.splitlines()
            or "Package/$(PKG_NAME)/DEPENDS += $(comma) !luci-app-adguardhome" not in recipe
            or re.search(r"Build/InstallDev|HostBuild|PKG_BUILD_DEPENDS|ABI_VERSION|VARIANT", recipe)):
        return None
    runtime = {item[1:] for item in deps[0].split(":=")[1].split()}
    return {github.MANAGER_MAIN: sorted(runtime | {"libc", "!luci-app-adguardhome"}),
            github.MANAGER_ZH: ["libc", github.MANAGER_MAIN]}


def check_published(root, published, *, tag=None):
    deps = manager_dependencies(root, (root / ".config").read_text(), tag=tag)
    require(deps and published == {MANAGER_TARGET: deps}, "Unexpected published APK plan")
    return deps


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
    require(len(data) == size and sha(data) == info[prefix + "sha256"], "Release asset size or SHA256 mismatch")
    return data


def extract(name, info, tmp):
    _, archive, _, binary = PROJECTS[name]
    sums = fetch(info, "checksums_").decode()
    pattern = r"^SHA(?:2-)?256=\s*([0-9a-f]{64})$"
    require(re.findall(pattern, sums.replace("\r", ""), re.M) == [info["sha256"]],
            f"Upstream checksum mismatch for {archive}")
    data = fetch(info)
    path = tmp / binary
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


def reject_adguard_core(tree):
    # An older source snapshot may contain a binary outside APK ownership.
    for file in ADGUARD_FILES:
        require(not os.path.lexists(tree / file), f"Unexpected preinstalled AdGuard Home file: /{file}")


def prepare(root):
    reject_adguard_core(root / "files")
    entries = read(root, "resolved")
    for name, info in entries.items():
        if "fallback" in info:
            continue
        path = recipe(root, name)
        plan = repackage(name, path.read_text(), info["tag"])
        if (path.parent / "patches").exists() or not plan:
            entries[name] = {"fallback": "newer stable recipe, local patches or unfamiliar package layout"}
            continue
        with tempfile.TemporaryDirectory() as temp:
            binary = extract(name, info, Path(temp))
            probe(name, binary, info["tag"][1:])
            digest = sha(binary.read_bytes())
            updated, version = plan
            shutil.copyfile(binary, path.parent / "terry-core.bin")
            path.write_text(updated.replace("@SHA256@", digest))
            info.update(binary_sha256=digest, version=version)
    with (root / ".terry-source-versions").open("a") as versions:
        for name, info in entries.items():
            if "fallback" in info:
                print(f"::warning::{name} keeps ImmortalWrt stable package ({info['fallback']})")
                print(name, "ImmortalWrt", info["fallback"], file=versions)
            else:
                print(name, info["url"], info["tag"], "sha256=" + info["sha256"],
                      "binary.sha256=" + info["binary_sha256"], file=versions)
    write(root, entries, "prepared")


def selected(root):
    """Upstream cores tracked in the APK inventory, including checkpoint builds."""
    reject_adguard_core(root / "files")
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
    reject_adguard_core(image)
    for name, info in records.items():
        path = image / "usr/bin/xray"
        require(path.is_file() and not path.is_symlink() and os.access(path, os.X_OK)
                and sha(path.read_bytes()) == info["binary_sha256"], f"Delivered {name} executable mismatch")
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
