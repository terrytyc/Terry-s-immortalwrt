#!/usr/bin/env python3
"""Complete a blank backup GPT in Terry's x86-64 ext4 UEFI image before delivery."""

import argparse
import gzip
import hashlib
import os
from pathlib import Path
import shutil
import stat
import struct
import tempfile
from uuid import UUID
import zlib


SECTOR = 512
BOOT_START = 512
ROOT_START = BOOT_START + 500 * 2048
TABLE_START = ROOT_START + 8192 * 2048
BACKUP_LBA = TABLE_START + 32
PREFIX_BYTES = TABLE_START * SECTOR
PRIMARY_BYTES = 34 * SECTOR
LINUX = UUID("0fc63daf-8483-4772-8e79-3d69d8477de4").bytes_le
BIOS = UUID("21686148-6449-6e6f-744e-656564454649").bytes_le
HEADER = struct.Struct("<8sIIIIQQQQ16sQIII")
CHUNK = 1024 * 1024
ZERO = bytes(CHUNK)


def require(ok, reason):
    if not ok:
        raise ValueError(reason)


def backup_gpt(primary):
    """Validate ptgen's exact three partitions and derive only the backup sectors."""
    require(len(primary) == PRIMARY_BYTES, "Truncated primary GPT")
    mbr, header, entries = primary[:512], primary[512:1024], primary[1024:]
    require(mbr[510:] == b"\x55\xaa" and mbr[446] == 0 and mbr[450] == 0xee
            and struct.unpack_from("<II", mbr, 454) == (1, BACKUP_LBA) and not any(mbr[462:510]),
            "Unexpected protective MBR")
    signature, revision, size, crc, reserved, current, other, first, last, guid, table, count, width, entries_crc = (
        HEADER.unpack_from(header))
    require((signature, revision, size, reserved, current, other, first, last, table, count, width) ==
            (b"EFI PART", 0x10000, HEADER.size, 0, 1, BACKUP_LBA, 34, TABLE_START - 1, 2, 128, 128)
            and not any(header[HEADER.size:]), "Unexpected GPT header or image geometry")
    require(zlib.crc32(header[:16] + bytes(4) + header[20:HEADER.size]) == crc, "Bad primary GPT header CRC")
    require(zlib.crc32(entries) == entries_crc, "Bad GPT partition array CRC")
    require(any(guid) and guid[-1] == 0 and mbr[440:444] == guid[:4], "Unexpected ptgen disk identifier")
    expected = bytearray(32 * SECTOR)
    for number, kind, start, end, attr in ((1, LINUX, BOOT_START, ROOT_START - 1, 4),
                                           (2, LINUX, ROOT_START, TABLE_START - 1, 0),
                                           (128, BIOS, 34, BOOT_START - 1, 0)):
        struct.pack_into("<16s16sQQQ", expected, (number - 1) * 128, kind,
                         guid[:15] + bytes([number]), start, end, attr)
    require(entries == expected, "Unexpected x86 boot, root or BIOS partitions")
    backup = bytearray(header)
    struct.pack_into("<I", backup, 16, 0)
    struct.pack_into("<QQ", backup, 24, BACKUP_LBA, 1)
    struct.pack_into("<Q", backup, 72, TABLE_START)
    struct.pack_into("<I", backup, 16, zlib.crc32(backup[:HEADER.size]))
    return entries + backup


def decompress(stream):
    # gzip.open accepts concatenated members and zero padding. Neither is safe to discard.
    decoder = zlib.decompressobj(16 + zlib.MAX_WBITS)
    while not decoder.eof:
        data = decoder.unconsumed_tail or stream.read(CHUNK)
        require(data, "Truncated gzip stream")
        yield decoder.decompress(data, CHUNK)
    require(not decoder.unused_data and not stream.read(1), "Trailing data or metadata after gzip stream")


def sparse_write(file, chunk):
    if chunk == ZERO[:len(chunk)]:
        file.seek(len(chunk), os.SEEK_CUR)
    else:
        file.write(chunk)


def inspect(stream, write=None):
    """Check the complete stream, optionally writing a normalized uncompressed payload."""
    primary, tail = bytearray(), bytearray()
    prefix_hash = hashlib.sha256()
    remaining = PREFIX_BYTES
    for block in decompress(stream):
        if len(primary) < PRIMARY_BYTES:
            primary.extend(block[:PRIMARY_BYTES - len(primary)])
            if len(primary) == PRIMARY_BYTES:
                backup = backup_gpt(primary)
        data = block[:remaining]
        remaining -= len(data)
        prefix_hash.update(data)
        if write:
            write(data)
        tail.extend(block[len(data):])
        require(len(tail) <= 63 * SECTOR, "Unexpected data beyond the image")
    require(not remaining and len(tail) >= 33 * SECTOR and len(tail) % SECTOR == 0,
            "Truncated or unaligned image")
    require(not any(tail) or (tail[:len(backup)] == backup and not any(tail[len(backup):])),
            "Nonblank or corrupt backup GPT or padding")
    if write:
        write(backup)
    return prefix_hash.digest(), tail == backup


def normalize(path: Path, disk: Path | None = None) -> bool:
    """Use the sparse acceptance disk for both GPT verification and any recompression."""
    original = path.lstat()
    require(stat.S_ISREG(original.st_mode), "Expected a regular image file")
    temporary = None
    try:
        with (disk.open("x+b") if disk is not None else tempfile.TemporaryFile()) as raw:
            with path.open("rb") as source:
                fingerprint, valid = inspect(source, lambda chunk: sparse_write(raw, chunk))
            if valid:
                return False
            raw.seek(0)
            with tempfile.NamedTemporaryFile(dir=path.parent, prefix=".gpt-", delete=False) as tmp:
                temporary = Path(tmp.name)
                with gzip.GzipFile(filename="", fileobj=tmp, mode="wb", compresslevel=6, mtime=0) as out:
                    shutil.copyfileobj(raw, out, CHUNK)
                tmp.flush()
                os.chmod(temporary, stat.S_IMODE(original.st_mode))
                os.fsync(tmp.fileno())
        with temporary.open("rb") as check:
            require(inspect(check) == (fingerprint, True), "Recompressed image failed verification")
        now = path.lstat()
        require(os.path.samestat(original, now) and original.st_size == now.st_size
                and original.st_mtime_ns == now.st_mtime_ns, "Image changed during GPT repair")
        os.replace(temporary, path)
        temporary = None
        if os.name == "posix":
            directory = os.open(path.parent, os.O_RDONLY | os.O_DIRECTORY)
            try:
                os.fsync(directory)
            finally:
                os.close(directory)
        return True
    finally:
        if temporary is not None:
            temporary.unlink(missing_ok=True)


if __name__ == "__main__":
    os.umask(0o077)
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("image", type=Path)
    parser.add_argument("--extract", type=Path,
                        help="Write a new sparse disk and print boot offset, root offset and root length in bytes")
    args = parser.parse_args()
    try:
        changed = normalize(args.image, args.extract)
    except (OSError, ValueError, zlib.error) as error:
        parser.error(str(error))
    if args.extract:
        print(BOOT_START * SECTOR, ROOT_START * SECTOR, (TABLE_START - ROOT_START) * SECTOR)
    else:
        print("Completed and verified image GPT." if changed else "Image GPT already verified.")
