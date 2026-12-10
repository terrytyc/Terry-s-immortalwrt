"""Private package-stage delta over a restored, compatible x86_64 base tree."""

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
HEADER = ".terry-package-checkpoint.json"
STAMPS = {".package_compile", ".package_cleanup"}
LOCAL_KEYS = {"private-key.pem", "public-key.pem", "key-build", "key-build.pub", "key-build.ucert"}


def require(ok, message):
    if not ok:
        raise ValueError(message)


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

    def check_complete(self, names):
        required = ["base-files.version", "libc.version", "kernel.version", "stamp/.package_compile",
                    "image/grub2/boot.img", "image/grub2/gpt-core.img", "image/grub2/bootx64.efi"]
        require(all(self.target + "/" + f in names for f in required), "Missing package stamp, ABI metadata or EFI boot files.")
        require("public-key.pem" in names and (not self.signed or "private-key.pem" in names), "Missing APK signing material.")
        require(any(n.startswith(self.target + "/pkginfo/") and n.endswith(".install") for n in names), "Missing APK installation selectors.")
        for package in ("base-files", "libc", "kernel", "kmod-oaf"):
            require(any(PurePosixPath(n).name.startswith(package + "-") and n.endswith(".apk") for n in names),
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


def save(tree, archive, baseline):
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
    header = json.dumps(dict(key=before["key"], source=before["source"], inputs=before["inputs"],
                             origin=origin(False), files=len(added), size=total, deleted=deleted)).encode()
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
        os.replace(tmp, archive)
        print(f"Saved private package checkpoint ({length // MIB} MiB compressed).")
    finally:
        Path(tmp).unlink(missing_ok=True)


def restore(tree, archive):
    require(0 < archive.stat().st_size <= MAX_ARCHIVE, "Invalid package archive size.")
    with tempfile.TemporaryDirectory(dir=tree.root.parent) as tmp, archive.open("rb") as compressed:
        stage = Path(tmp)
        with subprocess.Popen(["zstd", "-qd", "-c"], stdin=compressed, stdout=subprocess.PIPE) as proc:
            with proc.stdout, tarfile.open(fileobj=proc.stdout, mode="r|") as tar:
                member = tar.next()
                require(member and member.name == HEADER and member.isreg() and member.size < 4 * MIB, "Missing package identity.")
                header = json.load(tar.extractfile(member))
                require(header["key"] == os.environ["PACKAGES_KEY"] and header["source"] == str(tree.root)
                        and header["origin"] == origin(True) and header["inputs"] == tree.identity(), "Incompatible package origin, source or kernel ABI.")
                require(0 < header["files"] <= 100000 and 0 < header["size"] <= MAX_RAW, "Invalid package payload size.")
                require(shutil.disk_usage(stage).free >= header["size"] + 512 * MIB, "Insufficient space to restore package payload.")
                deleted = set(header["deleted"])
                require(all(tree.allowed(n) and tree.delta_path(n) for n in deleted), "Invalid deletion in package checkpoint.")
                names, links, total = set(), {}, 0
                while (member := tar.next()) is not None:
                    name = member.name
                    require(tree.allowed(name) and name not in names and (member.isreg() or member.issym()), "Unexpected package archive member.")
                    names.add(name)
                    total += member.size
                    require(total <= header["size"] and len(names) <= header["files"], "Invalid package payload.")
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
                require(len(names) == header["files"] and total == header["size"] and not names.intersection(deleted),
                        "Incomplete package payload.")
                tree.check_complete(names)
                # Consume the zstd frame checksum, including bytes past tar's end-of-archive.
                while proc.stdout.read(1024 * 1024):
                    pass
            require(proc.wait() == 0, "Corrupt compressed checkpoint.")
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
        print(f"Restored {len(names)} private package files from run {header['origin'][1]}.")


def main():
    require(os.environ.get("GITHUB_REPOSITORY_VISIBILITY") == "private", "Package checkpoints require a private repository.")
    require(re.fullmatch(r"[0-9a-f]{64}", os.environ.get("PACKAGES_KEY", "")), "Invalid package key.")
    tree = Tree()
    action, *args = sys.argv[1:]
    baseline = Path(os.environ["RUNNER_TEMP"]) / ".terry-package-baseline.json"
    if action == "baseline" and not args:
        baseline.write_text(json.dumps(dict(source=str(tree.root), key=os.environ["PACKAGES_KEY"],
                                            inputs=tree.identity(), state=tree.delta())))
    elif action == "save" and len(args) == 1:
        save(tree, Path(args[0]).resolve(), baseline)
    elif action == "restore" and len(args) == 1:
        restore(tree, Path(args[0]).resolve())
    else:
        raise ValueError("Expected baseline, save ARCHIVE or restore ARCHIVE.")


if __name__ == "__main__":
    try:
        main()
    except (ValueError, OSError, tarfile.TarError, KeyError) as exc:
        sys.exit(f"Package checkpoint unavailable: {exc}")
