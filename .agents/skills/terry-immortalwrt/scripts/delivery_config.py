"""Private, independent trust settings for local delivery. No GitHub I/O."""
import base64
from dataclasses import dataclass
from functools import cache
import json
import os
from pathlib import Path
import re
import stat


@dataclass(frozen=True, repr=False)
class Settings:
    repository: str
    identity: str
    target: str


def _unique(items):
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError
    return fields


def _read():
    if "TERRY_RESTORE_CONFIG" in os.environ:
        return os.environ["TERRY_RESTORE_CONFIG"].encode("utf-8")
    path = Path.home() / ".config" / "terry-immortalwrt" / "delivery.json"
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError
        return stream.read(4097)


@cache
def load():
    # One snapshot per invocation. Do not infer a pin from the key being checked
    # or infer a default target from the requested destination.
    try:
        raw = _read()
        if not 0 < len(raw) <= 4096:
            raise ValueError
        cfg = Settings(**json.loads(raw.decode("utf-8"), object_pairs_hook=_unique))
        if not re.fullmatch(r"[a-zA-Z0-9][a-zA-Z0-9-]{0,38}/[a-zA-Z0-9_][a-zA-Z0-9_.-]{0,99}", cfg.repository):
            raise ValueError
        if cfg.repository.lower().endswith(".git") or not re.fullmatch(r"[0-9a-f]{64}", cfg.target):
            raise ValueError
        if not re.fullmatch(r"SHA256:[A-Za-z0-9+/]{43}", cfg.identity):
            raise ValueError
        fingerprint = cfg.identity[7:]
        if base64.b64encode(base64.b64decode(fingerprint + "=")).decode() != fingerprint + "=":
            raise ValueError
        return cfg
    except (ValueError, TypeError, OSError, RecursionError):
        raise ValueError("私有交付设置缺失、格式错误或权限不符，已停止。") from None
