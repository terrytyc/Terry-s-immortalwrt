"""Bound and checksum the payload added only to the disposable delivery copy."""
import hashlib


PATH = "/etc/terry-restore.bin"
SIZE = 4 * 1024 * 1024
HEADER_SIZE = 4096


def encode(archive):
    # Member validation belongs to the profile builder, before it creates the tar.
    if (not isinstance(archive, bytes) or not 1536 <= len(archive) <= SIZE - HEADER_SIZE
            or len(archive) % 512 or archive[257:263] != b"ustar\0" or not archive.endswith(bytes(1024))):
        raise ValueError("还原归档格式或长度不符。")
    header = f"TERRY1 {len(archive)} {hashlib.sha256(archive).hexdigest()}\n".encode("ascii")
    return header.ljust(HEADER_SIZE, b"#") + archive
