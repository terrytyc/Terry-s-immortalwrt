"""Deliver the verified image from one successful main build to the router."""
import argparse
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
import tempfile
import zipfile

HERE = Path(__file__).resolve().parent
sys.path.insert(0, str(HERE))
import router_ssh

spec = importlib.util.spec_from_file_location("release_payload", HERE.parents[3] / "scripts/release-payload.py")
release = importlib.util.module_from_spec(spec)
spec.loader.exec_module(release)
require = release.require
REPO = "terrytyc/Terry-s-immortalwrt"
BASE = r"terry-immortalwrt-[0-9]+\.[0-9]+\.[0-9]+-x86_64_ext4_efi-[0-9]{8}"


def fetch_bundle(api, run, attempt, sha, archive):
    tag = f"terry-ci-firmware-{run}-{attempt}"
    src = release.source(api, tag, sha, previous_firmware=True)
    require(src, "本次正式打包未成功，停止上传。")
    published = api.optional(f"/releases/tags/{tag}")
    if published is not None:
        require(not published["draft"] and published["published_at"], "固件尚未发布。")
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
        listing = api.api(f"/actions/runs/{run}/artifacts?per_page=100")
        require(len(listing["artifacts"]) == listing["total_count"], "产物清单不完整。")
        matches = [a for a in listing["artifacts"] if not a["expired"]
                   and re.fullmatch(BASE + suffix, a["name"])]
        require(len(matches) == 1, "本次运行没有唯一可用的固件产物。")
        asset = matches[0]
        base = asset["name"].removesuffix(suffix)
        require(re.fullmatch("sha256:" + release.DIGEST, asset.get("digest") or ""), "未找到产物摘要。")
        expected, size = asset["digest"][7:], asset["size_in_bytes"]
        with api.open("GET", f"/actions/artifacts/{int(asset['id'])}/zip", binary=True) as response:
            while block := response.read(release.BUFFER):
                require(archive.tell() + len(block) <= size, "下载超出产物大小。")
                archive.write(block)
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
                image.write(block)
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


def deliver(api, run, attempt, sha, router):
    # ssh inherits the OS offset directly, so avoid buffered read-ahead.
    with tempfile.TemporaryFile() as archive, tempfile.TemporaryFile(buffering=0) as image:
        expected = fetch_bundle(api, run, attempt, sha, archive)
        name, digest = unpack(archive, image)
        require(name == expected, "镜像与本次运行的产物名不匹配。")
        size = os.fstat(image.fileno()).st_size
        command = shlex.join(["sh", "-c", RECEIVER, "uploader", name, digest, str(size), str(run), str(attempt)])
        with router_ssh.connection(router) as config:
            result = subprocess.run(["ssh", "-T", "-F", config, "terry-router", command],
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
    parser.add_argument("--router", required=True)
    args = parser.parse_args()
    signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        api = release.GitHub(REPO, os.environ["GH_TOKEN"])
        deliver(api, args.run, args.attempt, args.sha, args.router)
    except (release.ValidationError, release.APIError) as exc:
        sys.exit(str(exc))
    except (KeyError, ValueError, TypeError, OSError, zipfile.BadZipFile, http.client.HTTPException,
            subprocess.SubprocessError, KeyboardInterrupt):
        sys.exit("下载、校验或传输未完成，请核对本次运行和路由器目标文件。")
