"""Personalize a verified generic image in anonymous local files, without mounting it."""
from contextlib import ExitStack, contextmanager
import gzip
import hashlib
import importlib.util
import os
from pathlib import Path
import re
import struct
import subprocess
import tempfile
import zlib


def project_script(name):
    path = Path(__file__).resolve().parents[4] / "scripts" / (name + ".py")
    spec = importlib.util.spec_from_file_location(name, path)
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


gpt = project_script("normalize-image-gpt")
provision = project_script("provision-pppoe")
restore_slot = project_script("restore-slot")
SCRIPT = "/etc/uci-defaults/99-terry-pppoe-local"
# The last generic release before the UCI read checks used this 4096-byte
# blank script. Allow only its exact digest and inject the current script.
LEGACY_BLANK_SHA256 = "9c914430a5862daa63e2676fa16f7d7dabcd5d1f7aa052a2d210291ae1cc8141"
ZERO = bytes(gpt.CHUNK)


class ImageError(ValueError):
    """A safe diagnostic containing no script content or tool output."""


def require(condition, message):
    if not condition:
        raise ImageError(message)


def sparse_write(file, chunk):
    if chunk == ZERO[:len(chunk)]:
        file.seek(len(chunk), os.SEEK_CUR)
    else:
        file.write(chunk)


class Partitions:
    """Split the validated stream at GPT boundaries. Keep zero-filled space sparse."""
    def __init__(self, boot, root):
        self.boot = boot
        self.root = root
        self.backup = bytearray()
        self.offset = 0

    def write(self, block):
        for end, file in ((gpt.ROOT_START * gpt.SECTOR, self.boot), (gpt.PREFIX_BYTES, self.root)):
            if self.offset < end:
                chunk = block[:end - self.offset]
                sparse_write(file, chunk)
                self.offset += len(chunk)
                block = block[len(chunk):]
                if not block:
                    return
        self.backup.extend(block)

    def extract(self, source):
        source.seek(0)
        try:
            _, valid = gpt.inspect(source, self)
        except (ValueError, zlib.error):
            raise ImageError("通用镜像的 GPT 或压缩数据损坏。") from None
        require(valid, "未找到已经验收的完整备用 GPT。")
        for file in (self.boot, self.root):
            file.truncate(file.tell())
            file.flush()

    def blocks(self):
        for file in (self.boot, self.root):
            file.seek(0)
            while chunk := file.read(gpt.CHUNK):
                yield chunk

    def compress(self, target):
        expected = hashlib.sha256()
        with gzip.GzipFile(filename="", fileobj=target, mode="wb", compresslevel=6, mtime=0) as out:
            for chunk in self.blocks():
                expected.update(chunk)
                out.write(chunk)
            out.write(self.backup)
        target.seek(0)
        require(gpt.inspect(target) == (expected.digest(), True), "专用镜像重压缩校验失败。")
        target.seek(0)


def ext4(root, *args, commands=b"", descriptors=(), absent=None):
    # Only the anonymous scratch partition is writable. The data and the
    # SSH/GitHub environment must never enter the command line or diagnostics.
    fd = root.fileno()
    env = {"PATH": f"{Path.home()}/.local/bin:/usr/sbin:/usr/bin:/sbin:/bin", "LC_ALL": "C"}
    if "-w" in args:
        # Reuse the generic ext4 superblock's s_wtime for new inodes, the
        # startup link and filesystem updates. Zero means "now" to libext2fs.
        written, = struct.unpack("<I", os.pread(fd, 4, 1024 + 0x30))
        env["E2FSPROGS_FAKE_TIME"] = str(written or 1)
    try:
        result = subprocess.run([*args, f"/proc/self/fd/{fd}"], pass_fds=(fd, *descriptors),
                                timeout=180, env=env, input=commands, capture_output=True)
    except FileNotFoundError:
        raise ImageError("缺少 ext4 工具，请先运行 scripts/setup-cloud.sh。") from None
    require(result.returncode == 0, "ext4 文件系统检查失败。")
    # debugfs also returns zero for missing files and some failed writes.
    if absent is not None:
        require(not result.stdout and (absent + ": File not found by ext2_lookup").encode()
                in result.stderr.rstrip().splitlines(), "还原路径已存在或无法确认安全，停止交付。")
    if "-w" in args:
        require(all(line.startswith(b"debugfs ") for line in result.stderr.splitlines()),
                "无法在临时镜像中创建首启还原文件。")
    return result.stdout


@contextmanager
def checked_partitions(source):
    """Both delivery modes require one complete gzip stream and a clean ext4 root."""
    with tempfile.TemporaryFile() as boot, tempfile.TemporaryFile() as root:
        parts = Partitions(boot, root)
        parts.extract(source)
        sb = os.pread(root.fileno(), 1024, 1024)
        # The x86 ext4 images use extents. The magic alone also matches ext2/3.
        require(len(sb) == 1024 and sb[56:58] == b"\x53\xef" and sb[96] & 0x40, "根分区格式异常。")
        ext4(root, "e2fsck", "-fn")
        source.seek(0)
        yield parts


def verify_original(source):
    # Manual releases may already be provisioned. Verify, never rewrite them.
    with checked_partitions(source):
        pass


def script_blocks(root):
    info = ext4(root, "debugfs", "-R", "stat " + SCRIPT)
    size = provision.SCRIPT_SIZE
    require(re.search(rb"Type:\s+regular\s+Mode:\s+0600\b", info)
            and re.search(rb"User:\s+0\s+Group:\s+0\b", info)
            and re.search(rb"\bSize:\s+" + str(size).encode() + rb"\b", info)
            and re.search(rb"Links:\s+1\b", info), "首启脚本类型、权限或长度不符。")
    empty = ext4(root, "debugfs", "-R", "cat " + SCRIPT)
    require(len(empty) == size and (empty == provision.image_script({"username": "", "password": ""})
                                    or hashlib.sha256(empty).hexdigest() == LEGACY_BLANK_SHA256),
            "仅支持本项目未预置拨号信息的通用固件。")

    # ext4 s_log_block_size is at superblock offset 24. Use the actual map,
    # including non-contiguous blocks, and never write metadata or slack.
    limit = os.fstat(root.fileno()).st_size
    log_size, = struct.unpack("<I", os.pread(root.fileno(), 4, 1024 + 24))
    require(log_size <= 2, "不支持此 ext4 块大小。")
    length = 1024 << log_size
    offsets = []
    for i in range(size // length):
        address = ext4(root, "debugfs", "-R", f"bmap {SCRIPT} {i}").strip()
        require(address.isdigit(), "首启脚本数据块映射缺失。")
        pos = int(address) * length
        require(0 < pos <= limit - length and pos not in offsets
                and os.pread(root.fileno(), length, pos) == empty[i * length:(i + 1) * length],
                "首启脚本数据块校验失败。")
        offsets.append(pos)
    return length, offsets


RESTORE_PROGRAMS = {
    "/etc/uci-defaults/98-terry-restore": 0o600,
    "/etc/init.d/terry_restore": 0o755,
    "/usr/libexec/terry-restore-early": 0o755,
    "/usr/libexec/terry-restore-files": 0o755,
    "/usr/libexec/terry-restore-worker": 0o755,
}
START_LINK = "/etc/rc.d/S99terry_restore"
START_TARGET = "../init.d/terry_restore"


def restore_preflight(root):
    # Never overwrite another package, follow a symlink or mix with a backup.
    for path in ("/etc", "/etc/init.d", "/etc/rc.d", "/etc/uci-defaults", "/usr", "/usr/libexec"):
        info = ext4(root, "debugfs", "-R", "stat " + path)
        mode = re.search(rb"Type:\s+directory\s+Mode:\s+([0-7]+)\b", info)
        require(mode and not int(mode[1], 8) & 0o022, "还原目录缺失或权限不安全。")
    for path in (*RESTORE_PROGRAMS, restore_slot.PATH, START_LINK, "/etc/terry-restore.pending"):
        ext4(root, "debugfs", "-R", "stat " + path, absent=path)
    base = Path(__file__).resolve().parent.parent / "restore"
    programs = {}
    for path, mode in RESTORE_PROGRAMS.items():
        src = base / path[1:]
        require(src.is_file() and not src.is_symlink() and src.resolve() == src, "还原程序缺失。")
        programs[path] = (src.read_bytes(), mode)
    return programs


def install_restore(root, programs, archive):
    try:
        payload = restore_slot.encode(archive)
    except ValueError:
        raise ImageError("还原归档格式或长度不符。") from None
    # All command paths here are fixed. Neither the ZIP nor the private
    # repository can supply executable files or debugfs commands.
    entries = programs | {restore_slot.PATH: (payload, 0o600)}
    with ExitStack() as stack:
        commands, fds = [], []
        for path, (data, mode) in entries.items():
            file = stack.enter_context(os.fdopen(os.memfd_create("delivery"), "w+b"))
            file.write(data)
            file.seek(0)
            fds.append(file.fileno())
            commands.append(f"write /proc/self/fd/{file.fileno()} {path}")
            for field in ("uid 0", "gid 0", f"mode 0100{mode:o}"):
                commands.append(f"set_inode_field {path} {field}")
        commands.append(f"symlink {START_LINK} {START_TARGET}")
        ext4(root, "debugfs", "-w", "-f", "-", commands=("\n".join(commands) + "\n").encode(), descriptors=fds)
    for path, (data, mode) in entries.items():
        info = ext4(root, "debugfs", "-R", "stat " + path)
        require(re.search(rb"Type:\s+regular\s+Mode:\s+" + f"{mode:04o}".encode() + rb"\b", info)
                and re.search(rb"User:\s+0\s+Group:\s+0\b", info)
                and re.search(rb"Links:\s+1\b", info)
                and ext4(root, "debugfs", "-R", "cat " + path) == data, "首启还原文件读回校验失败。")
    link = ext4(root, "debugfs", "-R", "stat " + START_LINK)
    require(re.search(rb"Type:\s+symlink\b", link)
            and f'Fast link dest: "{START_TARGET}"'.encode() in link.splitlines(), "还原启动链接校验失败。")


@contextmanager
def provisioned(source, read_fields, *, read_restore=None):
    """Read the settings only after the entire generic image passes inspection."""
    with checked_partitions(source) as parts:
        root = parts.root
        length, offsets = script_blocks(root)
        if read_restore is not None:
            programs = restore_preflight(root)
        fields = read_fields()
        require(fields.get("username") and fields.get("password"), "路由器的 PPPoE 配置不完整。")
        payload = provision.image_script(fields)
        if read_restore is not None:
            install_restore(root, programs, read_restore())
        for i, offset in enumerate(offsets):
            chunk = payload[i * length:(i + 1) * length]
            require(os.pwrite(root.fileno(), chunk, offset) == length, "写入首启配置失败。")
        require(ext4(root, "debugfs", "-R", "cat " + SCRIPT) == payload, "首启配置读回校验失败。")
        ext4(root, "e2fsck", "-fn")
        yield parts


def personalize(source, target, read_fields, *, read_restore=None):
    require(target.tell() == 0 and not target.read(1), "专用镜像输出文件必须为空。")
    with provisioned(source, read_fields, read_restore=read_restore) as parts:
        parts.compress(target)


def test_disk(source, target, fields, *, synthetic_restore=None):
    """Create an exclusive scratch disk. Optional USTAR bytes come from a test fixture only."""
    read_restore = None if synthetic_restore is None else lambda: synthetic_restore
    with provisioned(source, lambda: fields, read_restore=read_restore) as parts, target.open("xb") as out:
        for chunk in parts.blocks():
            sparse_write(out, chunk)
        out.write(parts.backup)
