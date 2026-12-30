"""Private, independent trust settings for local delivery. No GitHub I/O."""
import base64
from dataclasses import dataclass
from functools import cache
import json
import os
from pathlib import Path
import re
import stat


DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")
LABEL = re.compile(r"[a-z0-9](?:[a-z0-9-]{0,30}[a-z0-9])?")


@dataclass(frozen=True, repr=False)
class Settings:
    repository: str
    identity: str
    target: str
    suffix: str = ""


def _unique(items):
    fields = dict(items)
    if len(fields) != len(items):
        raise ValueError
    return fields


def _private_file(name):
    path = Path.home() / ".config" / "terry-immortalwrt" / name
    with os.fdopen(os.open(path, os.O_RDONLY | os.O_NOFOLLOW | os.O_NONBLOCK), "rb") as stream:
        info = os.fstat(stream.fileno())
        if not stat.S_ISREG(info.st_mode) or info.st_uid != os.getuid() or info.st_mode & 0o077:
            raise ValueError
        return stream.read(4097)


def _suffix():
    # Keep the original three-field bootstrap usable by older upload tools.
    if "TERRY_ROUTER_SUFFIX" in os.environ:
        raw = os.environ["TERRY_ROUTER_SUFFIX"]
    else:
        try:
            raw = _private_file("router-suffix").decode("ascii").removesuffix("\n")
        except FileNotFoundError:
            return ""
    suffix = raw.lower().removesuffix(".")
    if not raw.isascii() or not DOMAIN.fullmatch(suffix) or len(suffix) > 251:
        raise ValueError
    return suffix


def normalized_name(router):
    if not router or not router.isascii() or router.endswith(".."):
        raise ValueError("路由器名称无效。")
    return router.lower().removesuffix(".")


def router_host(router):
    """Expand a single device name before any transport or profile selection."""
    host = normalized_name(router)
    if ":" in host or "." in host:
        return host
    suffix = load().suffix
    if not suffix or not LABEL.fullmatch(host) or host == "common" or len(host) + 1 + len(suffix) > 253:
        raise ValueError("短名称无效或缺少私有域名后缀。")
    return host + "." + suffix


@cache
def load():
    # One snapshot per invocation. Do not infer a pin from the key being checked
    # or infer a default target from the requested destination.
    try:
        raw = (os.environ["TERRY_RESTORE_CONFIG"].encode("utf-8")
               if "TERRY_RESTORE_CONFIG" in os.environ else _private_file("delivery.json"))
        if not 0 < len(raw) <= 4096:
            raise ValueError
        cfg = Settings(**json.loads(raw.decode("utf-8"), object_pairs_hook=_unique), suffix=_suffix())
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
