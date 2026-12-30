#!/usr/bin/env python3
"""Build and verify the uncompressed Intel early-load archive for the x86 EFI image."""

import argparse
import hashlib
from importlib import import_module
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile

github = import_module("third-party-releases")
REPO = "intel/Intel-Linux-Processor-Microcode-Data-Files"
TAG = r"microcode-[0-9]{8}(?:-rev[0-9]+)?"
MEMBER = "kernel/x86/microcode/GenuineIntel.bin"
BSDTAR = "tar.exe" if os.name == "nt" else "bsdtar"


def stable_release():
    release = github.get_json(REPO, "releases/latest")
    tag = release["tag_name"]
    if (release["draft"] or release["prerelease"] or not release["published_at"]
            or not re.fullmatch(TAG, tag)):
        raise ValueError("Expected a published Intel microcode release")
    return tag, github.release_tag_commit(REPO, tag, github.get_json)


def records(data):
    """Intel files can hold multiple platform records, including legacy 2 KiB updates."""
    offset = 0
    while offset < len(data):
        if len(data) - offset < 48:
            raise ValueError("Truncated Intel microcode header")
        header, rev, _, sig, checksum, loader, mask, payload, size = struct.unpack_from("<9I", data, offset)
        if not payload and not size:
            payload, size = 2000, 2048
        body = 48 + payload
        if (header != 1 or loader != 1 or not payload or payload % 4 or size % 1024 or size < body
                or offset + size > len(data)):
            raise ValueError("Invalid Intel microcode header or size")
        if sum(struct.unpack_from(f"<{body // 4}I", data, offset)) & 0xffffffff:
            raise ValueError("Intel microcode checksum mismatch")
        signatures = [(sig, mask)]
        if size > body:
            # Several CPU signatures may use the same update, with a separate checksum table.
            extra = data[offset + body:offset + size]
            count, = struct.unpack_from("<I", extra)
            if len(extra) != 20 + 12 * count or sum(struct.unpack(f"<{len(extra) // 4}I", extra)) & 0xffffffff:
                raise ValueError("Invalid Intel extended signature table")
            for cpu, flags, check in struct.iter_unpack("<3I", extra[20:]):
                if (cpu + flags + check - sig - mask - checksum) & 0xffffffff:
                    raise ValueError("Invalid Intel extended signature")
                signatures.append((cpu, flags))
        yield rev, signatures
        offset += size


def inventory(data):
    updates = list(records(data))
    if not updates:
        raise ValueError("Empty Intel microcode release")
    rows = sorted((cpu, flags, rev) for rev, signatures in updates for cpu, flags in signatures)
    lines = ["CPUID\tplatform_mask\trevision"]
    lines.extend(f"{cpu:#010x}\t{flags:#04x}\t{rev:#x}" for cpu, flags, rev in rows)
    return len(updates), len({cpu for cpu, _, _ in rows}), "\n".join(lines) + "\n"


def write_archive(src, archive, data):
    member = src / MEMBER
    member.parent.mkdir(parents=True)
    member.write_bytes(data)
    # A five-byte early_cpio marker aligns the first update to 16 bytes in newc.
    (src / "early_cpio").write_bytes(b"true\n")
    subprocess.run([BSDTAR, "--format=newc", "--uid", "0", "--gid", "0", "-cf", archive,
                    "-C", src, "early_cpio", "kernel"], check=True)
    raw = archive.read_bytes()
    offset = raw.find(data)
    if (not raw.startswith(b"070701") or offset < 0 or offset % 16
            or subprocess.check_output([BSDTAR, "-xOf", archive, MEMBER]) != data):
        raise ValueError("Invalid or misaligned early-load CPIO archive")


def prepare(output):
    tag, commit = stable_release()
    output.mkdir(parents=True, exist_ok=True)
    with tempfile.TemporaryDirectory() as tmp:
        src = Path(tmp)
        git = ["git", "-C", tmp]
        subprocess.run([*git, "init", "-q"], check=True)
        subprocess.run([*git, "fetch", "-q", "--depth=1", f"https://github.com/{REPO}.git",
                        "refs/tags/" + tag], check=True)
        if subprocess.check_output([*git, "rev-parse", "FETCH_HEAD^{commit}"], text=True).strip() != commit:
            raise ValueError("Intel release tag changed during download")
        subprocess.run([*git, "-c", "core.autocrlf=false", "checkout", "-q", commit, "--",
                        "intel-ucode", "license"], check=True)
        files = sorted(p for p in (src / "intel-ucode").iterdir()
                       if re.fullmatch(r"[0-9a-f]{2,}-[0-9a-f]{2,}-[0-9a-f]{2,}", p.name))
        # Preserve all production records byte for byte. The kernel selects the CPU and platform.
        data = b"".join(p.read_bytes() for p in files)
        count, cpus, listing = inventory(data)
        (output / "intel-ucode.tsv").write_text(listing, encoding="ascii")
        license_data = (src / "license").read_bytes()
        if not license_data.strip():
            raise ValueError("Missing Intel redistribution license")
        (output / "intel-ucode.license").write_bytes(license_data)
        write_archive(src, output / "intel-ucode.img", data)
        version = (f"intel-ucode https://github.com/{REPO} {tag} {commit} "
                   f"records={count} cpu_signatures={cpus} GenuineIntel.bin.sha256={hashlib.sha256(data).hexdigest()}")
        (output / "version.txt").write_text(version + "\n", encoding="ascii")
        print(version)


def verify(expected, boot):
    for name in ("intel-ucode.img", "intel-ucode.license"):
        if (boot / name).read_bytes() != (expected / name).read_bytes():
            raise ValueError(f"EFI partition contains a different {name}")
    config = (boot / "grub.cfg").read_text()
    entries = re.findall(r"^menuentry [^\n]+\{\n(.*?)^}", config, re.M | re.S)
    if len(entries) != 2 or not re.search(r'^set default="?0"?$', config, re.M):
        raise ValueError("Unexpected GRUB boot menu or default")
    normal, failsafe = ([line.strip() for line in entry.strip().splitlines()] for entry in entries)
    if (len(normal) != 2 or not normal[0].startswith("linux /boot/vmlinuz ")
            or {"noinitrd", "dis_ucode_ldr", "failsafe=true"}.intersection(normal[0].split())
            or normal[1] != "initrd /boot/intel-ucode.img"):
        raise ValueError("GRUB normal boot does not load the Intel archive")
    if (len(failsafe) != 1 or not failsafe[0].startswith("linux /boot/vmlinuz ")
            or not {"noinitrd", "failsafe=true"}.issubset(failsafe[0].split())):
        raise ValueError("GRUB failsafe boot must remain independent of the Intel archive")
    print("PASS Intel early microcode, license and GRUB recovery entry")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    commands = parser.add_subparsers(dest="command", required=True)
    commands.add_parser("prepare").add_argument("output", type=Path)
    check = commands.add_parser("verify")
    check.add_argument("expected", type=Path)
    check.add_argument("boot", type=Path)
    args = parser.parse_args()
    if args.command == "prepare":
        prepare(args.output)
    else:
        verify(args.expected, args.boot)
