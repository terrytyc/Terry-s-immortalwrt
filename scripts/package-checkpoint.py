"""Package-stage delta over a restored, compatible x86_64 base tree."""

from contextlib import contextmanager
import hashlib
import io
import json
import os
from pathlib import Path, PurePosixPath
import re
import shutil
import stat
import subprocess
import sys
import tarfile
import tempfile


MIB = 1024**2
MAX_RAW = 2048 * MIB
MAX_ARCHIVE = 768 * MIB
ARCHIVE_CONTEXT = b"terry-ci-packages-v1"
NONCE_SIZE = 12
TAG_SIZE = 16
HEADER = ".terry-package-checkpoint.json"
STAMPS = {".package_compile", ".package_cleanup"}
LOCAL_KEYS = {"private-key.pem", "public-key.pem", "key-build", "key-build.pub", "key-build.ucert"}
HEX_KEY = re.compile(r"[0-9a-f]{64}")
XRAY = "package/feeds/packages/xray-core"
LEAF = re.compile(r"package/(?:feeds/luci|terry)/(luci-app-[a-z0-9][a-z0-9_.-]*)")


def require(ok, message):
    if not ok:
        raise ValueError(message)


class RejectedArchive(ValueError):
    """A bad candidate detected before the first write to the compiler tree."""


def check_archive(ok, message):
    if not ok:
        raise RejectedArchive(message)


def checkpoint_cipher():
    # The archive contains OpenWrt signing keys. Never pass the wrapping key to build tools.
    key = os.environ.pop("PACKAGE_CHECKPOINT_KEY", "")
    if not key and os.environ["GITHUB_REPOSITORY_VISIBILITY"] == "private":
        return None
    require(re.fullmatch(r"[0-9a-fA-F]{64}", key), "Missing or invalid package checkpoint secret.")
    from cryptography.hazmat.primitives.ciphers.aead import AESGCM
    return AESGCM(bytes.fromhex(key))


@contextmanager
def open_archive(archive):
    cipher = checkpoint_cipher()
    length = archive.stat().st_size
    with archive.open("rb") as stream:
        if cipher is None:
            check_archive(0 < length <= MAX_ARCHIVE, "Invalid package archive size.")
            yield stream
            return
        from cryptography.exceptions import InvalidTag
        check_archive(0 < length - NONCE_SIZE - TAG_SIZE <= MAX_ARCHIVE, "Invalid sealed package archive size.")
        nonce = stream.read(NONCE_SIZE)
        with tempfile.TemporaryFile(dir=archive.parent) as decrypted:
            try:
                decrypted.write(cipher.decrypt(nonce, stream.read(), ARCHIVE_CONTEXT))
            except InvalidTag:
                raise RejectedArchive("Package checkpoint authentication failed.") from None
            decrypted.seek(0)
            yield decrypted


def one(paths):
    paths = list(paths)
    require(len(paths) == 1, "Expected one configured x86_64 target and kernel.")
    return paths[0]


def walk(directory):
    if directory.is_dir() and not directory.is_symlink():
        for item in directory.iterdir():
            if item.is_dir() and not item.is_symlink():
                yield from walk(item)
            elif item.is_file() or item.is_symlink():
                yield item


class Tree:
    def __init__(self):
        self.root = Path(os.environ["SOURCE_DIR"]).resolve(strict=True)
        self.target = one(self.root.glob("staging_dir/target-*")).relative_to(self.root).as_posix()
        self.kernel = one(self.root.glob("build_dir/target-*/linux-x86_64/linux-[0-9]*")).relative_to(self.root).as_posix()
        self.staged_trees = [self.target + "/" + p for p in ("pkginfo", "image", "root-x86/boot", "root-x86/lib/modules")]
        self.apk_trees = ["bin/packages", "bin/targets/x86/64/packages"]
        for name in ("files/etc/uci-defaults/99-terry-pppoe-local",
                     self.target + "/root-x86/etc/uci-defaults/99-terry-pppoe-local"):
            require(not os.path.lexists(self.root / name), "Tree already contains PPPoE provisioning.")
        cfg = (self.root / ".config").read_text()
        require("CONFIG_USE_APK=y" in cfg.splitlines() and "CONFIG_USE_MKLIBS=y" not in cfg.splitlines(),
                "Package checkpoint requires APK and the standard x86 image installation rules.")
        self.signed = "CONFIG_SIGNED_PACKAGES=y" in cfg.splitlines()

    def identity(self):
        files = [".config", ".terry-source-versions", self.kernel + "/.config",
                 self.kernel + "/.vermagic", self.kernel + "/Module.symvers"]
        return {p: hashlib.sha256((self.root / p).read_bytes()).hexdigest() for p in files}

    def complete(self):
        paths = set()
        for directory in self.apk_trees:
            paths.update(p for p in walk(self.root / directory) if p.suffix == ".apk")
        for directory in self.staged_trees:
            paths.update(walk(self.root / directory))
        paths.update((self.root / self.target).glob("*.version"))
        paths.update(self.root / self.target / "stamp" / name for name in STAMPS)
        # Only OpenWrt's own signing material. Its public key is baked into base-files.apk.
        keys = {"public-key.pem"}
        if self.signed:
            keys.add("private-key.pem")
        if (self.root / "key-build.ucert").is_file():
            keys.update({"key-build", "key-build.pub", "key-build.ucert"})
        paths.update(self.root / name for name in keys)
        return {p.relative_to(self.root).as_posix() for p in paths if p.is_file() or p.is_symlink()}

    def delta(self):
        # The restored base already has the Linux and host build trees. Store only
        # files actually changed by package compilation, never Rust's target-host SDK.
        dirs = ["staging_dir/host", "staging_dir/hostpkg/bin", "staging_dir/hostpkg/sbin",
                "staging_dir/hostpkg/lib", "staging_dir/hostpkg/lib64", self.kernel]
        paths = (p for d in dirs for p in walk(self.root / d))
        result = {}
        for p in paths:
            rel = p.relative_to(self.root).as_posix()
            if self.delta_path(rel):
                st = p.lstat()
                result[rel] = [st.st_mode, st.st_size, st.st_mtime_ns, st.st_ctime_ns]
        return result

    def delta_path(self, name):
        if name.startswith("staging_dir/host/") or name.startswith(self.kernel + "/"):
            return True
        if name.startswith(("staging_dir/hostpkg/bin/", "staging_dir/hostpkg/sbin/")):
            return True
        # Host tools used for assembly can link to package-built shared libraries.
        # Language SDKs, static objects and Go build intermediates are not image inputs.
        return (name.startswith(("staging_dir/hostpkg/lib/", "staging_dir/hostpkg/lib64/"))
                and re.fullmatch(r".+\.so(?:\.[\w.-]+)?", PurePosixPath(name).name) is not None)

    def allowed(self, name):
        p = PurePosixPath(name)
        if not name or "\\" in name or p.is_absolute() or p.as_posix() != name or ".." in p.parts:
            return False
        if (p.name in {"id_rsa", "id_ed25519", "99-terry-pppoe-local"} or ".ssh" in p.parts
                or (p.name.endswith((".pem", ".key")) and name not in LOCAL_KEYS)):
            return False
        return (name in LOCAL_KEYS or self.delta_path(name)
                or any(name.startswith(d + "/") for d in self.staged_trees)
                or (p.suffix == ".apk" and any(name.startswith(d + "/") for d in self.apk_trees))
                or (str(p.parent) == self.target and p.suffix == ".version")
                or (str(p.parent) == self.target + "/stamp" and p.name in STAMPS))

    def check_complete(self, names, *, check=require):
        required = ["base-files.version", "libc.version", "kernel.version", "stamp/.package_compile",
                    "image/grub2/boot.img", "image/grub2/gpt-core.img", "image/grub2/bootx64.efi"]
        check(all(self.target + "/" + f in names for f in required), "Missing package stamp, ABI metadata or EFI boot files.")
        check("public-key.pem" in names and (not self.signed or "private-key.pem" in names), "Missing APK signing material.")
        check(any(n.startswith(self.target + "/pkginfo/") and n.endswith(".install") for n in names), "Missing APK installation selectors.")
        for package in ("base-files", "libc", "kernel", "kmod-oaf"):
            check(any(PurePosixPath(n).name.startswith(package + "-") and n.endswith(".apk") for n in names),
                  "Missing source-built APK: " + package)


def origin(prior):
    names = ("PRIOR_SHA", "PRIOR_RUN_ID", "PRIOR_ATTEMPT") if prior else ("GITHUB_SHA", "GITHUB_RUN_ID", "GITHUB_RUN_ATTEMPT")
    values = [os.environ[n] for n in names]
    require(re.fullmatch(r"[0-9a-f]{40}", values[0]) and all(re.fullmatch(r"[1-9][0-9]*", v) for v in values[1:]),
            "Invalid producer identification.")
    return values


def safe_link(tree, name, link):
    # Package-built host wrappers can link to restored source tools or runner binaries.
    require("\\" not in link and "\0" not in link, "Invalid checkpoint link.")
    target = (tree.root / name).parent / link
    resolved = target.resolve()
    if not resolved.is_relative_to(tree.root):
        require(name.startswith(("staging_dir/host/", "staging_dir/hostpkg/"))
                and resolved.is_relative_to(Path("/usr").resolve()), "External checkpoint link: " + name)


def source_receipt(tree):
    path = tree.root / ".terry-package-inputs.json"
    if not path.exists():
        return None
    receipt = json.loads(path.read_bytes())
    require(receipt["schema"] == 1 and HEX_KEY.fullmatch(receipt["partial_key"]), "Invalid package input receipt.")
    require(os.environ.get("PARTIAL_KEY", receipt["partial_key"]) == receipt["partial_key"], "Wrong partial key.")
    selected = set((tree.root / ".config").read_text().splitlines())
    seen = set()
    for target, leaf in receipt["leaves"].items():
        require(HEX_KEY.fullmatch(leaf["assets"]), "Invalid package asset digest.")
        names = leaf["packages"]
        if target == XRAY:
            require(names == ["xray-core"] and "CONFIG_PACKAGE_xray-core=y" in selected and
                    re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+-r[0-9]+", leaf["version"]),
                    "Invalid Xray package selection or version.")
            continue
        match = LEAF.fullmatch(target)
        require(match, "Invalid LuCI build target.")
        app = match[1]
        if "version" in leaf:
            require(target.startswith("package/terry/") and
                    re.fullmatch(r"[0-9]+(?:\.[0-9]+)+-r[0-9]+", leaf["version"]),
                    "Invalid explicit LuCI package version.")
        require(isinstance(names, list) and app in names and len(set(names)) == len(names)
                and not seen.intersection(names), "Ambiguous LuCI output ownership.")
        for name in names:
            require((name == app or re.fullmatch("luci-i18n-" + re.escape(app.removeprefix("luci-app-")) + r"-[a-z0-9-]+", name))
                    and any("CONFIG_PACKAGE_" + name + "=" + value in selected for value in ("y", "m")),
                    "Unknown or unselected LuCI output.")
        if "git_versions" in leaf:
            versions = leaf["git_versions"]
            require(target.startswith("package/feeds/luci/") and "version" not in leaf
                    and isinstance(versions, dict) and versions.keys() == set(names) and all(re.fullmatch(
                        r"(?:0|[0-9]{2}\.[0-9]{3}\.[0-9]{5}~[0-9a-f]{7,40})", v) for v in versions.values()),
                    "Invalid generated LuCI package versions.")
        seen.update(names)
    return receipt


def file_digest(path):
    require(not path.is_symlink() and path.is_file(), "Expected a regular package or signing file.")
    with path.open("rb") as f:
        return hashlib.file_digest(f, "sha256").hexdigest()


def effective_config(root):
    lines = sorted(line for line in (root / ".config").read_text().splitlines()
                   if line.startswith(("CONFIG_", "# CONFIG_KERNEL_")))
    return hashlib.sha256("\n".join(lines).encode()).hexdigest()


def apk_paths(tree):
    return sorted(p.relative_to(tree.root).as_posix() for d in tree.apk_trees
                  for p in walk(tree.root / d) if p.suffix == ".apk")


def apk_inventory(tree):
    apk = tree.root / "staging_dir/host/bin/apk"
    result = {}
    for name in apk_paths(tree):
        path = tree.root / name
        pkg = json.loads(subprocess.check_output([apk, "adbdump", "--format", "json", name], cwd=tree.root))["info"]
        require(path.name == pkg["name"] + "-" + pkg["version"] + ".apk", "APK filename disagrees with metadata.")
        result[name] = {k: pkg[k] for k in ("name", "version", "arch", "origin")}
        result[name].update(size=path.stat().st_size, sha256=file_digest(path))
    return result


def signed_manifest(header):
    return json.dumps({k: v for k, v in header.items() if k != "signature"},
                      sort_keys=True, separators=(",", ":")).encode()


def verify_manifest(header, stage):
    # OpenWrt signs its repository index; individual mkpkg outputs can be unsigned.
    # Verify the producer's signature over every APK digest, its origin and its build inputs.
    public = stage / "public-key.pem"
    require(file_digest(public) == header["signing_key"], "Package signing key changed.")
    with tempfile.NamedTemporaryFile(dir=stage.parent, delete=False) as f:
        signature = Path(f.name)
    try:
        signature.write_bytes(bytes.fromhex(header["signature"]))
        subprocess.run(["openssl", "dgst", "-sha256", "-verify", public, "-signature", signature],
                       input=signed_manifest(header), check=True, stdout=subprocess.DEVNULL)
    finally:
        signature.unlink(missing_ok=True)


def produced_by(tree, target, packages, inventory, *, check=require):
    recipe = (tree.root / target).resolve(strict=True).relative_to(tree.root).as_posix()
    source = "feeds/base/" + recipe.removeprefix("package/") if recipe.startswith("package/") else recipe
    # The 25.12 buildroot also emits feeds/luci/feeds/luci/... for feed recipes.
    origins = {source}
    if recipe.startswith("feeds/luci/"):
        origins.add("feeds/luci/" + recipe)
    if target == XRAY:
        check(recipe == "feeds/packages/net/xray-core", "Unexpected Xray source directory.")
        origins.add("feeds/packages/" + recipe)
    arch = "x86_64" if target == XRAY else "noarch"
    owned = {p: a for p, a in inventory.items() if a["origin"] in origins}
    check({a["name"] for a in owned.values()} == set(packages) and len(owned) == len(packages)
          and all(a["arch"] == arch for a in owned.values()), "Independent recipe produced unexpected APKs.")
    check(all(a["origin"] in origins for a in inventory.values() if a["name"] in packages),
          "Another source provides a selected package output.")
    return owned


def exact_inputs(receipt):
    # Older producers used this same partition of all selected inputs for
    # both keys. Reconstruct their exact receipt, never a partial match.
    if "exact_inputs" not in receipt:
        return receipt
    prior = receipt["exact_inputs"]
    require(set(prior) == {"partial_key", "leaves"} and HEX_KEY.fullmatch(prior["partial_key"])
            and isinstance(prior["leaves"], dict), "Invalid exact package inputs.")
    return {k: v for k, v in receipt.items() if k != "exact_inputs"} | prior


def changed_leaves(old, fresh):
    check_archive(fresh and old["schema"] == fresh["schema"] and old["partial_key"] == fresh["partial_key"]
                  and old["leaves"].keys() == fresh["leaves"].keys(), "Incompatible package inputs or leaf set.")
    changed = {}
    for target, leaf in fresh["leaves"].items():
        previous = old["leaves"][target]
        check_archive(previous["packages"] == leaf["packages"], "Independent package selection changed.")
        check_archive(("version" in previous) == ("version" in leaf), "Package version policy changed.")
        check_archive(("git_versions" in previous) == ("git_versions" in leaf), "LuCI revision policy changed.")
        if previous != leaf:
            changed[target] = leaf["packages"]
    check_archive(changed, "No changed package inputs account for this partial candidate.")
    return changed


def rebuild_leaves(tree, changed, inventory, leaves):
    retained = inventory.copy()
    pkginfo = tree.root / tree.target / "pkginfo"
    configured = set((tree.root / ".config").read_text().splitlines())
    protected = {p: file_digest(p) for p in walk(pkginfo)}
    changed_meta = set()
    signing_files = {tree.root / name: file_digest(tree.root / name) for name in LOCAL_KEYS if (tree.root / name).exists()}
    expected_versions = {}
    for target, packages in changed.items():
        owned = produced_by(tree, target, packages, inventory)
        for name, record in owned.items():
            expected_versions[record["name"]] = record["version"]
            del retained[name]
            (tree.root / name).unlink()
        app = PurePosixPath(target).name
        if "version" in leaves[target]:
            # Only the main APK uses PKG_VERSION/PKG_RELEASE. Translation
            # versions remain tied to the unchanged LuCI build rules.
            expected_versions[app] = leaves[target]["version"]
        expected_versions.update(leaves[target].get("git_versions", {}))
        metadata = [app + ".default.install", app + ".default.install.flags"]
        metadata.extend(name + suffix for name in packages for suffix in (".provides", ".version"))
        for name in metadata:
            p = pkginfo / name
            changed_meta.add(p)
            protected.pop(p, None)
            p.unlink(missing_ok=True)
        # Clean the package's stale build stamps before compiling its current source.
        for goal in ("clean", "compile"):
            subprocess.run(["make", "-j" + str(os.cpu_count() or 1), "NO_DEPS=1", target + "/" + goal, "V=s"],
                           cwd=tree.root, check=True)
        installed = (pkginfo / (app + ".default.install")).read_text().split()
        require(set(installed) == {p for p in packages if "CONFIG_PACKAGE_" + p + "=y" in configured},
                "Rebuilt package install list differs from current firmware selection.")
    current = apk_inventory(tree)
    replacements = set()
    for target, packages in changed.items():
        recreated = produced_by(tree, target, packages, current)
        require(all(a["size"] > 0 and a["version"] == expected_versions[a["name"]] for a in recreated.values()),
                "Empty APK or unexpected package version.")
        replacements.update(recreated)
    require({n: a for n, a in current.items() if n not in replacements} == retained,
            "A package outside the proven leaf set changed.")
    require(set(walk(pkginfo)) - changed_meta == protected.keys() and all(file_digest(p) == h for p, h in protected.items()),
            "Unrelated package metadata changed.")
    require(all(file_digest(p) == h for p, h in signing_files.items()), "Repository signing material changed.")
    apps = "、".join(sorted(name for names in changed.values() for name in names))
    message = f"从本次源码重编 {len(replacements)} 个 APK（{apps}），其余 {len(retained)} 个 APK 的 SHA-256 与签名清单一致。"
    print(message)
    if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(summary).open("a", encoding="utf-8") as f:
            print(message, file=f)


def save(tree, archive, baseline, *, refresh=False):
    cipher = checkpoint_cipher()
    before = json.loads(baseline.read_text())
    require(before["source"] == str(tree.root) and before["key"] == os.environ["PACKAGES_KEY"], "Stale package baseline.")
    after = tree.delta()
    complete = tree.complete()
    tree.check_complete(complete)
    added = complete | {p for p, sig in after.items() if before["state"].get(p) != sig}
    deleted = sorted(before["state"].keys() - after.keys())
    for p in added.union(deleted):
        require(tree.allowed(p), "Unexpected file or key in the package checkpoint: " + p)
    sizes = {p: (0 if (tree.root / p).is_symlink() else (tree.root / p).stat().st_size) for p in added}
    total = sum(sizes.values())
    largest = ", ".join(f"{p} ({sizes[p] // MIB} MiB)" for p in sorted(sizes, key=sizes.get, reverse=True)[:3])
    print(f"Package checkpoint: {len(added)} files, {total // MIB} MiB before compression. Largest: {largest}", flush=True)
    require(total <= MAX_RAW, "Package checkpoint exceeds the 2048 MiB raw limit.")
    # The compressed stream is capped, leaving space for assembly on a standard runner.
    require(shutil.disk_usage(archive.parent).free >= min(total + 16 * MIB, MAX_ARCHIVE) + 512 * MIB,
            "Insufficient free space for the compressed package checkpoint.")
    header = dict(key=before["key"], source=before["source"], inputs=before["inputs"],
                  origin=origin(False), files=len(added), size=total, deleted=deleted)
    try:
        receipt = source_receipt(tree)
    except (OSError, ValueError, TypeError, KeyError, AttributeError) as exc:
        if refresh:
            raise
        receipt = None
        print(f"::warning::Partial package inputs unavailable ({exc}); saving an exact checkpoint.")
    if refresh:
        # Never replace a usable signed parent with a partial build whose
        # inputs or signing inventory cannot be verified.
        require(tree.signed and receipt and receipt["leaves"], "Missing signed package inputs for checkpoint refresh.")
        exact = exact_inputs(receipt)
        material = json.dumps([exact["partial_key"], exact["leaves"]], sort_keys=True, separators=(",", ":"))
        require(hashlib.sha256(material.encode()).hexdigest() == before["key"],
                "Rebuilt package inputs disagree with the current full package key.")
        require(before.get("receipt_sha256") == file_digest(tree.root / ".terry-package-inputs.json"),
                "Package input receipt changed during partial rebuild.")
        for name in (".config", ".terry-source-versions"):
            require(file_digest(tree.root / name) == before["inputs"][name],
                    "Build inputs changed during partial package reuse.")
    if receipt:
        header["package_inputs"] = receipt
        header["effective_config"] = effective_config(tree.root)
        if receipt["leaves"] and tree.signed:
            try:
                signed = dict(header, apks=apk_inventory(tree), signing_key=file_digest(tree.root / "public-key.pem"))
                signed["signature"] = subprocess.check_output(
                    ["openssl", "dgst", "-sha256", "-sign", tree.root / "private-key.pem"], input=signed_manifest(signed)).hex()
                verify_manifest(signed, tree.root)
                require(len(json.dumps(signed).encode()) < 4 * MIB, "Large signed inventory.")
            except (OSError, ValueError, KeyError, TypeError, subprocess.CalledProcessError) as exc:
                if refresh:
                    raise
                print(f"::warning::Partial package reuse unavailable ({exc}); saving an exact checkpoint.")
            else:
                header = signed
    header = json.dumps(header).encode()
    require(len(header) < 4 * MIB, "Package inventory exceeds the archive header size limit.")
    fd, tmp = tempfile.mkstemp(dir=archive.parent)
    try:
        with os.fdopen(fd, "wb") as out, subprocess.Popen(["zstd", "-q", "-T2", "-3", "-c"], stdin=subprocess.PIPE, stdout=out) as proc:
            with proc.stdin, tarfile.open(fileobj=proc.stdin, mode="w|") as tar:
                info = tarfile.TarInfo(HEADER)
                info.size = len(header)
                tar.addfile(info, io.BytesIO(header))
                for name in sorted(added):
                    p = tree.root / name
                    info = tar.gettarinfo(str(p), arcname=name)
                    if info.issym():
                        safe_link(tree, name, info.linkname)
                        tar.addfile(info)
                    else:
                        require(p.is_file(), "Unexpected non-file checkpoint member.")
                        info.type, info.size, info.linkname = tarfile.REGTYPE, sizes[name], ""
                        with p.open("rb") as f:
                            tar.addfile(info, f)
                    require(out.tell() <= MAX_ARCHIVE, "Compressed package checkpoint exceeds 768 MiB.")
            require(proc.wait() == 0, "Package compression failed.")
        length = Path(tmp).stat().st_size
        require(length <= MAX_ARCHIVE, "Compressed package checkpoint exceeds 768 MiB.")
        if cipher is not None:
            nonce = os.urandom(NONCE_SIZE)
            sealed = cipher.encrypt(nonce, Path(tmp).read_bytes(), ARCHIVE_CONTEXT)
            with Path(tmp).open("wb") as out:
                out.write(nonce)
                out.write(sealed)
        os.replace(tmp, archive)
        print(f"Saved package checkpoint ({length // MIB} MiB compressed).")
    finally:
        Path(tmp).unlink(missing_ok=True)


def restore(tree, archive, partial=False):
    with tempfile.TemporaryDirectory(dir=tree.root.parent) as tmp, open_archive(archive) as compressed:
        stage = Path(tmp)
        with subprocess.Popen(["zstd", "-qd", "-c"], stdin=compressed, stdout=subprocess.PIPE) as proc:
            with proc.stdout, tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                member = tar.next()
                check_archive(member and member.name == HEADER and member.isreg() and member.size < 4 * MIB,
                              "Missing package identity.")
                try:
                    header = json.load(tar.extractfile(member))
                except ValueError as exc:
                    raise RejectedArchive("Unreadable package identity.") from exc
                expected = os.environ["PRIOR_PACKAGES_KEY" if partial else "PACKAGES_KEY"]
                require(HEX_KEY.fullmatch(expected), "Invalid requested checkpoint key.")
                check_archive(header["key"] == expected and header["source"] == str(tree.root)
                              and header["origin"] == origin(True), "Incompatible package key, origin or source directory.")
                fresh = source_receipt(tree) if partial or "package_inputs" in header else None
                previous, identity = header["inputs"].copy(), tree.identity()
                changed = {}
                if partial:
                    check_archive(expected != os.environ["PACKAGES_KEY"] and "apks" in header,
                                  "Partial restore requires a different full key and an APK inventory.")
                    changed = changed_leaves(header["package_inputs"], fresh)
                if "package_inputs" in header:
                    check_archive(fresh and (partial or fresh == header["package_inputs"] or
                                             exact_inputs(fresh) == header["package_inputs"]),
                                  "Package input receipt changed.")
                    check_archive(header["effective_config"] == effective_config(tree.root),
                                  "Incompatible effective package configuration.")
                    # The stage keys cover effective Kconfig and source inputs, excluding menu comments and unrelated feed tips.
                    for field in (".config", ".terry-source-versions"):
                        del previous[field], identity[field]
                check_archive(previous == identity, "Incompatible package configuration or kernel ABI.")
                check_archive(0 < header["files"] <= 100000 and 0 < header["size"] <= MAX_RAW, "Invalid package payload size.")
                require(shutil.disk_usage(stage).free >= header["size"] + 512 * MIB, "Insufficient space to restore package payload.")
                deleted = set(header["deleted"])
                check_archive(all(tree.allowed(n) and tree.delta_path(n) for n in deleted), "Invalid deletion in package checkpoint.")
                names, links, total = set(), {}, 0
                while (member := tar.next()) is not None:
                    name = member.name
                    check_archive(tree.allowed(name) and name not in names and (member.isreg() or member.issym()),
                                  "Unexpected package archive member.")
                    names.add(name)
                    total += member.size
                    check_archive(total <= header["size"] and len(names) <= header["files"], "Invalid package payload.")
                    if member.issym():
                        safe_link(tree, name, member.linkname)
                        links[name] = member.linkname
                        continue
                    p = stage / name
                    p.parent.mkdir(parents=True, exist_ok=True)
                    with tar.extractfile(member) as src, p.open("xb") as dest:
                        shutil.copyfileobj(src, dest)
                    p.chmod(member.mode & 0o777)
                    os.utime(p, (member.mtime, member.mtime))
                check_archive(len(names) == header["files"] and total == header["size"] and not names.intersection(deleted),
                              "Incomplete package payload.")
                tree.check_complete(names, check=check_archive)
                # Consume the zstd frame checksum, including bytes past tar's end-of-archive.
                while proc.stdout.read(1024 * 1024):
                    pass
            require(proc.wait() >= 0, "Checkpoint decompression was interrupted.")
            check_archive(proc.returncode == 0, "Corrupt compressed checkpoint.")
        if "apks" in header:
            inventory = header["apks"]
            try:
                verify_manifest(header, stage)
            except (ValueError, subprocess.CalledProcessError) as exc:
                if isinstance(exc, subprocess.CalledProcessError) and exc.returncode != 1:
                    raise
                raise RejectedArchive("Package checkpoint signature verification failed.") from exc
            check_archive({p for p in names if p.endswith(".apk") and any(p.startswith(d + "/") for d in tree.apk_trees)}
                          == inventory.keys(), "Incomplete APK inventory.")
            for name, record in inventory.items():
                p = stage / name
                check_archive(name not in links and p.stat().st_size == record["size"] and file_digest(p) == record["sha256"],
                              "Package archive size or hash mismatch.")
        for target, packages in changed.items():
            owned = produced_by(tree, target, packages, inventory, check=check_archive)
            prior = header["package_inputs"]["leaves"][target]
            if "git_versions" in prior:
                check_archive(all(a["version"] == prior["git_versions"].get(a["name"]) for a in owned.values()),
                              "Prior LuCI package version does not match the signed inputs.")
            if "version" in prior:
                app = PurePosixPath(target).name
                check_archive(all(a["version"] == prior["version"] for a in owned.values() if a["name"] == app),
                              "Prior package version does not match the signed inputs.")
        # All input, provenance and checksums are validated before touching the base tree.
        deleted.update(tree.complete() - names)
        for name in deleted | names:
            dest = tree.root / name
            require(dest.parent.resolve() == dest.parent and not any(str(p) in links for p in PurePosixPath(name).parents),
                    "Package destination traverses a symlink.")
        for name in deleted:
            (tree.root / name).unlink(missing_ok=True)
        for name in names:
            dest = tree.root / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            if name in links:
                dest.unlink(missing_ok=True)
                dest.symlink_to(links[name])
            else:
                os.replace(stage / name, dest)
        print(f"Restored {len(names)} package files from run {header['origin'][1]}.")
    if partial:
        rebuild_leaves(tree, changed, inventory, fresh["leaves"])
    return sum(name.endswith(".apk") and any(name.startswith(d + "/") for d in tree.apk_trees) for name in names)


def try_restore(tree, archive, *, partial):
    # Only an archive rejection before the merge permits a source build.
    # I/O, missing tools/secrets, merge and make errors must stop the job.
    try:
        count = restore(tree, archive, partial=partial)
    except (RejectedArchive, tarfile.ReadError) as exc:
        reason = str(exc) if isinstance(exc, RejectedArchive) else "Corrupt package archive."
        message = f"编译树未改动，软件包检查点不可用，回退到源码编译。{reason}"
        print("::warning::" + message)
        if summary := os.environ.get("GITHUB_STEP_SUMMARY"):
            with Path(summary).open("a", encoding="utf-8") as f:
                print(message, file=f)
        return False
    if not partial and (summary := os.environ.get("GITHUB_STEP_SUMMARY")):
        with Path(summary).open("a", encoding="utf-8") as out:
            print(f"已完整恢复 {count} 个编译阶段 APK，独立重编 0 个。", file=out)
    return True


def main():
    require(os.environ.get("GITHUB_REPOSITORY_VISIBILITY") in {"public", "private"}, "Unknown repository visibility.")
    require(re.fullmatch(r"[0-9a-f]{64}", os.environ.get("PACKAGES_KEY", "")), "Invalid package key.")
    tree = Tree()
    action, *args = sys.argv[1:]
    baseline = Path(os.environ["RUNNER_TEMP"]) / ".terry-package-baseline.json"
    if action == "baseline" and not args:
        receipt = tree.root / ".terry-package-inputs.json"
        baseline.write_text(json.dumps(dict(source=str(tree.root), key=os.environ["PACKAGES_KEY"],
                                            receipt_sha256=file_digest(receipt) if receipt.exists() else None,
                                            inputs=tree.identity(), state=tree.delta())))
    elif action in {"save", "save-refreshed"} and len(args) == 1:
        save(tree, Path(args[0]).resolve(), baseline, refresh=action == "save-refreshed")
    elif action in {"try-restore", "try-restore-partial"} and len(args) == 1:
        restored = try_restore(tree, Path(args[0]).resolve(), partial=action == "try-restore-partial")
        with Path(os.environ["GITHUB_OUTPUT"]).open("a", encoding="utf-8") as output:
            print("restored=" + str(restored).lower(), file=output)
    elif action in {"restore", "restore-partial"} and len(args) == 1:
        restore(tree, Path(args[0]).resolve(), partial=action == "restore-partial")
    else:
        raise ValueError("Expected baseline, save[-refreshed] ARCHIVE or [try-]restore[-partial] ARCHIVE.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, tarfile.TarError, KeyError, subprocess.CalledProcessError) as exc:
        sys.exit(f"Package checkpoint unavailable: {exc}")
