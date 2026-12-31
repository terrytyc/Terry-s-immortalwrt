"""Deliver the verified image from one successful main build to the router."""
import argparse
from contextlib import ExitStack
from functools import cache
import hashlib
import http.client
import importlib.util
import os
from pathlib import Path
import re
import shlex
import signal
import stat
import subprocess
import sys
import tarfile
import tempfile
import zipfile
import zlib

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
from dispatch_firmware import gh_environment
import router_image
import router_profile
import profile_store
import router_ssh

spec = importlib.util.spec_from_file_location("release_payload", HERE.parents[3] / "scripts/release-payload.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
require = release.require
REPO = "terrytyc/Terry-s-immortalwrt"
BASE = r"terry-immortalwrt-[0-9]+\.[0-9]+\.[0-9]+-x86_64_ext4_efi-[0-9]{8}"


def github_client():
    # Match gh's precedence, including a signed-in CLI with no environment
    # token. Keep the response in memory and never forward CLI diagnostics.
    token = os.environ.get("GH_TOKEN") or os.environ.get("GITHUB_TOKEN")
    if not token:
        try:
            token = subprocess.check_output(
                ["gh", "auth", "token", "--hostname", "github.com"], env=gh_environment(),
                stdin=subprocess.DEVNULL, stderr=subprocess.DEVNULL, timeout=20
            ).decode("ascii").strip()
        except (OSError, subprocess.SubprocessError, UnicodeError):
            token = None
    require(token and not any(c.isspace() for c in token), "无法确认 GitHub 登录，请检查 github.com 的授权后重试上传。")
    return release.GitHub(REPO, token)


def run_artifacts(api, run):
    """Enumerate all attempts before deciding whether the firmware is unique."""
    seen, total, page = set(), None, 1
    while True:
        listing = api.api(f"/actions/runs/{run}/artifacts?per_page=100&page={page}")
        require(isinstance(listing, dict), "产物清单格式错误。")
        count, items = listing.get("total_count"), listing.get("artifacts")
        require(type(count) is int and count >= 0 and (total is None or count == total)
                and isinstance(items, list) and len(items) == min(100, count - len(seen)),
                "产物清单不完整或已变更。")
        total = count
        for item in items:
            require(isinstance(item, dict) and type(item.get("id")) is int and item["id"] > 0
                    and item["id"] not in seen and isinstance(item.get("name"), str)
                    and type(item.get("expired")) is bool, "产物清单含无效或重复记录。")
            seen.add(item["id"])
            yield item
        if len(seen) == total:
            return
        page += 1


def fetch_bundle(api, run, attempt, sha, archive):
    tag = f"terry-ci-firmware-{run}-{attempt}"
    src = release.source(api, tag, sha, previous_firmware=True)
    require(src, "本次正式打包未成功，停止上传。")
    published = api.optional(f"/releases/tags/{tag}")
    # A failed Release upload can leave a draft visible to the repository owner.
    # Never substitute an artifact after validation of a published Release fails.
    if published is not None and published.get("draft") is True and published.get("published_at") is None:
        published = None
    if published is not None:
        require(published.get("draft") is False and published.get("published_at"), "固件发布状态异常。")
        release.check_tag(api, src, True)
        meta, assets = release.sealed(api, published, src)
        for part in meta["parts"]:
            release.fetch(api, assets[part["name"]], part, archive)
        expected, size = meta["sha256"], meta["size"]
        require(meta["filename"].endswith(".zip"), "发布文件类型不符。")
        base = meta["filename"].removesuffix(".zip")
    else:
        # Actions retries share a run ID, but have attempt-specific artifact names.
        suffix = f"-attempt-{attempt}" if attempt != 1 else ""
        matches = [a for a in run_artifacts(api, run) if a["expired"] is False
                   and re.fullmatch(BASE + suffix, a["name"])]
        require(len(matches) == 1, "本次运行没有唯一可用的固件产物。")
        asset = matches[0]
        base = asset["name"].removesuffix(suffix)
        require(re.fullmatch("sha256:" + release.DIGEST, asset.get("digest") or ""), "未找到产物摘要。")
        expected, size = asset["digest"][7:], asset["size_in_bytes"]
        require(type(size) is int and size > 0, "备用产物大小无效。")
        release.fetch_bytes(api, f"/actions/artifacts/{asset['id']}/zip",
                            {"size": size, "sha256": expected}, archive)
    require(archive.tell() == size and re.fullmatch(BASE, base), "固件包名称或大小不符。")
    archive.seek(0)
    require(hashlib.file_digest(archive, "sha256").hexdigest() == expected, "固件 ZIP 校验失败。")
    return base + ".img.gz"


def unpack(archive, image):
    with zipfile.ZipFile(archive) as bundle:
        names = bundle.namelist()
        images = [name for name in names if name.endswith(".img.gz")]
        require(len(images) == 1 and re.fullmatch(BASE + r"\.img\.gz", images[0])
                and names.count("SHA256SUMS") == 1, "固件镜像或校验清单缺失、重名或路径错误。")
        name = images[0]
        for item in (name, "SHA256SUMS"):
            info = bundle.getinfo(item)
            require(stat.S_IFMT(info.external_attr >> 16) in (0, stat.S_IFREG), "固件包包含异常文件。")
        require(bundle.getinfo("SHA256SUMS").file_size <= 512, "校验清单过大。")
        checksum = hashlib.sha256()
        with bundle.open(name) as src:
            while block := src.read(release.BUFFER):
                checksum.update(block)
                require(image.write(block) == len(block), "本地镜像写入不完整。")
        digest = checksum.hexdigest()
        require(image.tell() > 0 and bundle.read("SHA256SUMS") == f"{digest}  {name}\n".encode(),
                "镜像 SHA-256 校验失败。")
        image.seek(0)
        require(image.read(2) == b"\x1f\x8b", "镜像格式不符。")
        image.seek(0)
        return name, digest


# The remote shell reads the image from stdin. A hard link publishes verified
# bytes without overwriting an existing file, even with simultaneous uploads.
RECEIVER = r"""
set -eu
umask 077
[ "$(id -u)" = 0 ] || exit 10
cd /root
target=$1
same() {
    [ -f "$1" ] && [ ! -L "$1" ] || return 1
    actual=$(sha256sum "$1") || exit 11
    [ "${actual%% *}" = "$2" ]
}
if [ -e "$target" ] || [ -L "$target" ]; then
    if ! same "$target" "$2"; then
        target="${1%.img.gz}-run-$4-$5.img.gz"
    fi
    if [ -e "$target" ] || [ -L "$target" ]; then
        same "$target" "$2" || exit 12
        echo "existing $target $2"
        exit 0
    fi
fi
space=$(df -Pk . | awk 'END {print $4}')
[ "$space" -ge "$((($3 + 1023) / 1024))" ] || exit 13
tmp=$(mktemp .terry-image.XXXXXX)
trap 'rm -f "$tmp"' EXIT
trap 'exit 14' HUP INT TERM
cat > "$tmp"
[ "$(wc -c < "$tmp")" -eq "$3" ] && same "$tmp" "$2" || exit 15
ln -T "$tmp" "$target" || exit 16
echo "uploaded $target $2"
"""


# Read both fields over one channel. Only the two newlines emitted by UCI
# are delimiters. Whitespace, quoting and UTF-8 in the actual values matter.
READ_WAN = """
[ "$(id -u)" = 0 ] && [ "$(uci -q get network.wan.proto)" = pppoe ] &&
uci -q get network.wan.username && uci -q get network.wan.password
"""


def read_wan(config):
    result = router_ssh.run(["ssh", "-nT", "-F", config, "terry-router", READ_WAN])
    if result.returncode == 255:
        router_ssh.check_status(result, "terry-router")
    require(result.returncode == 0, "无法读取路由器当前 WAN 的 PPPoE 配置，未上传。")
    lines = result.stdout.split(b"\n")
    require(len(lines) == 3 and not lines[-1] and all(1 <= len(v) <= 255 for v in lines[:2]),
            "路由器 PPPoE 配置为空或格式错误，未上传。")
    try:
        fields = dict(username=lines[0].decode(), password=lines[1].decode())
        router_image.provision.private_script(fields)
    except ValueError:
        raise release.ValidationError("路由器 PPPoE 配置字符无效，未上传。") from None
    require(fields != {"username": "username", "password": "password"},
            "路由器仍使用出厂拨号占位值，未上传。")
    return fields


def deliver(api, run, attempt, sha, router, *, as_published=False, restore_profile=None, pppoe_only=False):
    require(sum(map(bool, (as_published, restore_profile is not None, pppoe_only))) <= 1, "所选上传方式互斥。")
    label = None
    if not (as_published or pppoe_only):
        requested = profile_store.target(router, restore_profile)
        label = requested.label
    # SSH inherits the OS offset directly, so avoid buffered read-ahead.
    with ExitStack() as stack:
        original = stack.enter_context(tempfile.TemporaryFile(buffering=0))
        with tempfile.TemporaryFile() as archive:
            expected = fetch_bundle(api, run, attempt, sha, archive)
            name, digest = unpack(archive, original)
            require(name == expected, "镜像与本次运行的产物名不匹配。")

        # Delay SSH until the archive and all delivery paths have been checked.
        # Pin all commands to one SSH master.
        @cache
        def connection():
            if label:
                return restore_context()[0]
            return stack.enter_context(router_ssh.connection(router, router_arch="x86_64"))

        @cache
        def restore_context():
            # First called from read_fields after the image preflight.
            _, rev, records = stack.enter_context(profile_store.snapshot(label))
            directory = records["domain"][0]
            host = requested.bind(directory)
            config, identity, access = stack.enter_context(
                router_ssh.connection(host, router_arch="x86_64", with_identity=True, profile_revision=rev))
            files = router_profile.unseal(directory, records, identity, access=access)
            mac = profile_store.verify_target(config, host, files["domain"].decode().strip(),
                                              network=files[router_profile.NETWORK])
            print(f"已核对自动还原配置 {label} @ {rev[:12]}", flush=True)
            return config, files, mac, rev, access

        def restore_bytes():
            config, files, mac, _, access = restore_context()
            return profile_store.delivery(files, config, mac, access)

        if as_published:
            router_image.verify_original(original)
            image = original
        else:
            print(f"通用镜像 SHA-256 {digest}", flush=True)
            image = stack.enter_context(tempfile.TemporaryFile(buffering=0))
            options = {"read_restore": restore_bytes} if label else {}
            router_image.personalize(original, image, lambda: read_wan(connection()), **options)
            digest = hashlib.file_digest(image, "sha256").hexdigest()
            image.seek(0)
            suffix = f"-{label}-{restore_context()[3][:8]}-{digest[:10]}" if label else "-router"
            name = name.removesuffix(".img.gz") + suffix + ".img.gz"

        size = os.fstat(image.fileno()).st_size
        command = shlex.join(["sh", "-c", RECEIVER, "uploader", name, digest, str(size), str(run), str(attempt)])
        result = subprocess.run(["ssh", "-T", "-F", connection(), "terry-router", command],
                                stdin=image, capture_output=True, env=router_ssh.CLEAN_ENV, timeout=1800)
        errors = {10: "路由器不是 root。", 12: "目标文件冲突，保留已有文件。", 13: "路由器空间不足。",
                  15: "传输大小或 SHA-256 不符。", 16: "无法安全写入目标文件。"}
        if result.returncode in errors:
            raise SystemExit(errors[result.returncode])
        router_ssh.check_status(result, "terry-router")
        alternate = name.removesuffix(".img.gz") + f"-run-{run}-{attempt}.img.gz"
        for action in ("existing", "uploaded"):
            for target in (name, alternate):
                if result.stdout.strip() == f"{action} {target} {digest}".encode():
                    status = "已存在，校验一致" if action == "existing" else "上传并校验成功"
                    print(f"{status} /root/{target}  {size} bytes  SHA-256 {digest}")
                    return
        raise SystemExit("未收到有效校验结果，请核对远端文件。")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("run", type=int)
    parser.add_argument("attempt", type=int)
    parser.add_argument("sha")
    parser.add_argument("--router", required=True, help="设备短名、完整域名或临时 IP")
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--restore-profile", help="指定私库设备代号，向临时 IP 交付还原版时必填")
    mode.add_argument("--pppoe-only", action="store_true", help="只加入当前拨号配置，不进行自动还原")
    mode.add_argument("--as-published", action="store_true",
                        help="原样上传发布镜像，不读取或注入路由器拨号设置")
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        api = github_client()
        deliver(api, args.run, args.attempt, args.sha, args.router,
                as_published=args.as_published, restore_profile=args.restore_profile, pppoe_only=args.pppoe_only)
    except (release.ValidationError, release.APIError, router_image.ImageError, router_profile.ProfileError) as exc:
        sys.exit(str(exc))
    except (KeyError, ValueError, TypeError, OSError, zipfile.BadZipFile, http.client.HTTPException,
            subprocess.SubprocessError, zlib.error, tarfile.TarError, KeyboardInterrupt):
        sys.exit("下载、校验或传输未完成，请核对本次运行和路由器目标文件。")
