"""Rebuild PassWall's four packaged rule lists from the installed Geo assets."""

import argparse
import ipaddress
from pathlib import Path
import re
import shutil
import subprocess
import tempfile


# Match GeoToRule in PassWall's rule_update.lua. Only gfwlist uses exclusions.
RULES = {
    "chnroute": ("geoip", "cn", "-ipv6=false"),
    "chnroute6": ("geoip", "cn", "-ipv4=false"),
    "gfwlist": ("geosite", "gfw", ""),
    "chnlist": ("geosite", "cn", ""),
}


def exclusions(source):
    # Read the actual packaged list without executing the updater or using UCI.
    # Ignore Lua comments and long strings, preserving quoted hostnames (xn--...).
    tokens = r"""("(?:\\.|[^"\\])*"|'(?:\\.|[^'\\])*')|(?:--)?\[(=*)\[.*?\]\2\]|--[^\r\n]*"""
    source = re.sub(tokens, lambda m: m[1] or (" " if m[0].startswith("--") else "?"), source, flags=re.S)
    parts = re.split(r"^[ \t]*local\s+excluded_domain\s*=\s*", source, flags=re.M)
    table = len(parts) == 2 and re.match(r"\{([^{}]*)\}[ \t]*(?:;|\r?$)", parts[1], re.M)
    if not table:
        raise ValueError("Cannot locate PassWall's excluded_domain table")
    names = set()
    if not table[1].strip():
        return names
    for item in re.split("[,;]", re.sub(r"[,;]\s*$", "", table[1])):
        match = re.fullmatch(r"""(["'])([a-zA-Z0-9.-]+)\1""", item.strip())
        if not match:
            raise ValueError("Unrecognized PassWall excluded_domain entry")
        names.add(match[2].lower())
    return names


def domain(line, excluded):
    line = line.replace("full:", "")
    if line.startswith(("#", "!", "\\", "[", "@")) or ":" in line:
        return
    if excluded:
        host = line.split("=", 1)[-1].removeprefix("/").split("/", 1)[0].strip(".").lower()
        while host:
            if host in excluded:
                return
            host = host.partition(".")[2]
    for token in re.findall(r"[a-zA-Z0-9.-]+", line):
        if token.rfind(".") > 0:
            value = token.lstrip(".")
            if value and not re.fullmatch(r"\d+\.\d+\.\d+\.\d+", value):
                return value
            return


def network(line, version):
    if line.startswith("0.") or re.fullmatch(r"::(?:/\d+)?", line):
        return
    try:
        if ipaddress.ip_network(line, strict=False).version == version:
            return line
    except ValueError:
        pass


def extract(root, kind, tag, flag):
    binary = root / "usr/bin/geoview"
    asset = root / "usr/share/v2ray" / (kind + ".dat")
    if not binary.is_file() or not asset.is_file() or asset.is_symlink():
        raise ValueError("Missing geoview or installed Geo data")
    args = [binary, "-input", asset, "-type", kind, "-list", tag, "-lowmem=true"]
    if flag:
        args.append(flag)
    # Use the installed x86_64 binary unprivileged, with no runner secrets.
    def run(command):
        return subprocess.check_output(command, env={"LC_ALL": "C"}, timeout=120).decode().splitlines()

    try:
        return run(args)
    except FileNotFoundError:
        # A dynamically linked OpenWrt build needs the target's musl loader.
        loader = root / "lib/ld-musl-x86_64.so.1"
        return run([loader, "--library-path", f"{root}/lib:{root}/usr/lib", *args])


def install(root, verified):
    root = root.resolve()
    rules = root / "usr/share/passwall/rules"
    if not rules.is_dir() or rules.resolve() != rules:
        raise ValueError("Missing or redirected PassWall rules directory")
    excluded = exclusions((rules.parent / "rule_update.lua").read_text(encoding="utf-8"))
    with tempfile.TemporaryDirectory(dir=rules) as pending:
        for name, (kind, tag, flag) in RULES.items():
            lines = extract(root, kind, tag, flag)
            if kind == "geoip":
                values = {network(line, 4 if name == "chnroute" else 6) for line in lines}
            else:
                values = {domain(line, excluded if tag == "gfw" else None) for line in lines}
            values.discard(None)
            if not values:
                raise ValueError(f"No usable PassWall rules for {name}")
            path = Path(pending) / name
            path.write_text("\n".join(sorted(values)) + "\n", encoding="ascii")
            path.chmod(0o644)
            print(f"PassWall {name}: {len(values)}")
        # Save independent reference bytes for the final ext4 readback. Replace
        # directory entries so a restored package's symlinks cannot redirect writes.
        shutil.copytree(pending, verified / "rules")
        for name in RULES:
            (Path(pending) / name).replace(rules / name)
        # Without these caches PassWall loads the freshly generated plaintext.
        for name in ("chnroute.nft", "chnroute6.nft"):
            (rules / name).unlink(missing_ok=True)


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("verified", type=Path)
    args = parser.parse_args()
    install(args.root, args.verified)
