"""Exercise the chosen OAF release's LuCI templates before compiling anything."""
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile

from luci_patch_files import PatchSet


PROJECT = Path(__file__).resolve().parents[1]
REQUIRED = ("controller/oaf_dashboard.lua", "controller/oaf_user.lua",
            "view/oaf/dashboard.htm", "view/oaf/user_status.htm")
NATIVE = ("model/oaf/rates.lua", "model/oaf/traffic.lua")


def check(source):
    # configure-firmware.sh already checked out the selected, verified tag.
    # Neither patch the tree being fingerprinted nor download another archive.
    files = PatchSet(source)
    package = source / "package/terry/luci-app-oaf/luasrc"
    with tempfile.TemporaryDirectory(prefix="oaf-preflight-") as tmp:
        for name in (*REQUIRED, *NATIVE):
            try:
                data = files.read_bytes(package / name)
            except FileNotFoundError:
                if name in NATIVE:
                    continue
                raise
            dest = Path(tmp) / "usr/lib/lua/luci" / name
            dest.parent.mkdir(parents=True, exist_ok=True)
            dest.write_bytes(data)
        subprocess.run([sys.executable, "-B", PROJECT / "scripts/patch-oaf.py", tmp], check=True)
        subprocess.run(["node", PROJECT / "tests/test_oaf_rates.js", tmp], check=True)


def report(message, prefix=""):
    print(prefix + message)
    if path := os.environ.get("GITHUB_STEP_SUMMARY"):
        with Path(path).open("a", encoding="utf-8") as output:
            print(message, file=output)


def main(source):
    release = json.loads((source / ".terry-third-party-releases.json").read_bytes())["sources"]["oaf"]
    apk = "luci-app-oaf" in release["assets"]
    try:
        check(source)
    except (FileNotFoundError, subprocess.CalledProcessError):
        if not apk:
            report("OAF 发布版源码模板预检未通过，未找到独立 LuCI APK，已在编译前停止。", "::error::")
            raise
        # The standalone asset may not be identical to the source recipe.
        # Do not reject a usable APK. The final installed files must still pass.
        report("OAF 发布版源码模板预检未通过。该版本另有独立 APK，组装时必须通过实际安装文件验收。", "::warning::")
    else:
        report("OAF 发布版源码模板预检通过。组装时将再次检查实际安装的文件。")


if __name__ == "__main__":
    main(Path(sys.argv[1]).resolve(strict=True))
