#!/usr/bin/env python3
"""Compare verified firmware components without fetching a previous image."""
import argparse
from datetime import datetime
import hashlib
import http.client
import importlib.util
import json
import os
from pathlib import Path
import re
from urllib.parse import urlsplit

import ucode_uloop
from luci_fixes import DISPATCHER, PUSHBOT
from luci_patch_files import PatchSet


MICROCODE_TAG = importlib.import_module("intel-microcode").TAG
spec = importlib.util.spec_from_file_location("payload", Path(__file__).with_name("release-payload.py"))
payload = importlib.util.module_from_spec(spec)
spec.loader.exec_module(payload)

KINDS = {"source": "源码", "official": "官方 APK", "third-party": "项目 APK", "upstream-core": "项目核心"}
FILES = {
    "dispatcher": DISPATCHER, "bark": PUSHBOT,
    "oaf": "usr/lib/lua/luci/controller/oaf_dashboard.lua",
    "dashboard": "usr/lib/lua/luci/view/oaf/dashboard.htm",
}
FIXES = {"uloop": "ucode uloop.task", "dispatcher": "LuCI ubus", "bark": "PushBot Bark",
         "oaf": "OAF 控制器", "dashboard": "OAF 首页", "oui": "带宽监控厂商表异步加载",
         "aliases": "带宽监控静态别名", "upgrade": "APK 升级计划", "url": "APK URL 安装"}
STATES = {"native": "上游已支持", "patched": "项目修复", "applied": "项目修复",
          "mixed": "上游和项目共同处理", "unchanged": "无需修改", "skipped": "已跳过", "unknown": "未记录"}
FOCUS = {"kernel", "base-files", "ucode-mod-uloop", "luci-base", "luci-app-package-manager",
         "dnsmasq-full", "luci-app-nlbwmon", "luci-app-passwall", "xray-core", "sing-box",
         "luci-app-adguardhome-manager", "luci-app-oaf", "luci-app-pushbot", "pushbot-bark-crypto"}


def snapshot(root):
    files = PatchSet(root)
    return {key: hashlib.sha256(files.read_bytes(root / path)).hexdigest() for key, path in FILES.items()}


def fixes():
    result = dict.fromkeys(FIXES, "unknown")
    if os.getenv("RUNNER_TEMP") and os.getenv("SOURCE_DIR"):
        temp, source = Path(os.environ["RUNNER_TEMP"]), Path(os.environ["SOURCE_DIR"])
        result["uloop"] = "patched" if ucode_uloop.backported(source) else "native"
        receipt = temp / "terry-before-fixes.json"
        if receipt.exists():
            before = json.loads(receipt.read_bytes())
            root, = source.glob("build_dir/target-*/root-x86")
            for key, digest in snapshot(root).items():
                result[key] = "unchanged" if digest == before[key] else "patched"
        for package, features in (("nlbwmon", ("oui", "aliases")), ("package-manager", ("upgrade", "url"))):
            path = temp / f"terry-{package}-fixes.json"
            if path.exists():
                status = json.loads(path.read_bytes())
                for key in features:
                    if status.get(key) in STATES:
                        result[key] = status[key]
    return result


def checkpoints(env):
    flags = {"true": "命中", "false": "未命中兼容检查点，已重新构建"}

    def compiler(stage):
        reused = env.get(stage + "_REUSED")
        attempt = env.get(stage + "_SOURCE_ATTEMPT") or ""
        if reused == "true" and re.fullmatch(r"[1-9][0-9]*", attempt):
            return f"沿用本次运行第 {attempt} 次尝试的产物"
        return flags.get(reused, "未记录")

    llvm = {"reused": "命中", "built": "已重新构建", "skipped": "已复用 Rust，无需单独恢复 LLVM"}
    result = {
        "工具链和内核": compiler("BASE"),
        "LLVM": llvm.get(env.get("LLVM_STATUS"), "未记录"),
        "Rust": compiler("RUST"),
    }
    packages = "未记录"
    if env.get("PACKAGE_EXACT") == "true":
        packages = "完整命中，已通过恢复校验"
    elif env.get("PACKAGE_PARTIAL") == "true":
        packages = "部分命中，已重建有变更的独立包"
    elif "false" in (env.get("PACKAGE_EXACT"), env.get("PACKAGE_PARTIAL")):
        packages = "候选未通过恢复校验，已重新构建"
    elif "PACKAGE_EXACT" in env and "PACKAGE_PARTIAL" in env:
        packages = "未找到有效期内匹配的完整或部分检查点，已重新构建"
    run = env.get("PACKAGE_RUN", "")
    if "true" in (env.get("PACKAGE_EXACT"), env.get("PACKAGE_PARTIAL")) and re.fullmatch(r"[1-9][0-9]*", run):
        packages += f"（来源运行 {run}）"
    return {**result, "软件包": packages}


def provider(source):
    # Compare the feed/project, not the versioned filename. No URL credentials,
    # signed download parameters, local build paths or arbitrary text are exported.
    feed = re.match(r"ImmortalWrt source-versions\.txt: feeds/([\w-]+)/", source)
    if feed:
        return "feeds/" + feed[1]
    url = urlsplit(source)
    parts = url.path.strip("/").split("/")
    if url.hostname == "github.com" and len(parts) >= 2:
        return "/".join(parts[:2])
    if url.hostname == "downloads.immortalwrt.org" and len(parts) >= 2:
        return "ImmortalWrt/" + parts[-2]
    if url.hostname == "master.dl.sourceforge.net" and len(parts) >= 2:
        return "PassWall/" + parts[-2]
    return "-"


def packages(data):
    if data.get("schema") != 1:
        raise ValueError("Unexpected component schema")
    rows = data["packages"]
    if isinstance(rows, list):
        # The full apk-origins.json also contains hashes, reasons and URLs.
        entries = {r["name"]: [r["version"], r["kind"], provider(r["source"])] for r in rows}
    else:
        entries = rows
    if not isinstance(entries, dict) or not entries or len(entries) != len(rows):
        raise ValueError("Empty or duplicate package list")
    for name, (version, kind, origin) in entries.items():
        if (kind not in KINDS or not re.fullmatch(r"[a-zA-Z0-9_.+~-]{1,192}", name)
                or not re.fullmatch(r"[a-zA-Z0-9_.+~-]{1,192}", version)
                or not re.fullmatch(r"[a-zA-Z0-9_.+/-]{1,192}", origin)):
            raise ValueError("Invalid package identity")
    return entries


def payload_hashes(data, versions=None):
    """Ignore locally signed APKs: their container bytes can change on every build."""
    if isinstance(data["packages"], list):
        hashes = {row["name"]: row.get("sha256") for row in data["packages"]
                  if row["kind"] in ("official", "third-party")}
        if versions and versions.exists():
            for line in versions.read_text(encoding="utf-8").splitlines():
                if m := re.fullmatch(r"xray-core \S+ \S+ sha256=[a-f0-9]{64} binary\.sha256=([a-f0-9]{64})", line):
                    if any(p["name"] == "xray-core" and p["kind"] == "upstream-core" for p in data["packages"]):
                        hashes["xray-core"] = m[1]
                elif m := re.fullmatch(r"(geoip|geosite)\.dat \S+ [0-9]{12} sha256=([a-f0-9]{64})", line):
                    hashes[{"geoip": "GeoIP", "geosite": "GeoSite"}[m[1]]] = m[2]
    else:
        hashes = data.get("payload_sha256", {})
    if not isinstance(hashes, dict):
        return {}
    return {name: sha for name, sha in hashes.items() if isinstance(sha, str) and re.fullmatch(payload.DIGEST, sha)}


def sources(path):
    result = {}
    if path.exists():
        for line in path.read_text(encoding="utf-8").splitlines():
            if m := re.fullmatch(r"src-git(?:-full)? (base|packages|luci|routing|telephony) \S+\^([a-f0-9]{40})", line):
                result[m[1]] = m[2][:12]
            elif m := re.match(r"ImmortalWrt (v[0-9.]+) ", line):
                result["ImmortalWrt"] = m[1]
            elif m := re.match(rf"intel-ucode \S+ ({MICROCODE_TAG}) ", line):
                result["Intel microcode"] = m[1]
            elif m := re.fullmatch(r"(geoip|geosite)\.dat \S+ ([0-9]{12}) sha256=[a-f0-9]{64}", line):
                result[{"geoip": "GeoIP", "geosite": "GeoSite"}[m[1]]] = m[2]
    return result


# Only export durations for known steps. Job names and other API text may
# contain user inputs, and elapsed wall time is not the sum of concurrent jobs.
STAGES = {
    "Resolve the official stable sources and feeds": "解析源码",
    "Resolve published third-party releases": "解析源码",
    "Configure the firmware": "配置源码",
    "Verify the matching compiler and kernel": "检查编译器",
    "Verify the matching Rust checkpoint": "检查编译器",
    "Verify the matching LLVM checkpoint": "检查编译器",
    "Download sources and compile tools, cross-toolchain and kernel": "编译工具链及内核",
    "Compile the bundled LLVM": "编译 LLVM",
    "Compile and install the Rust toolchain": "编译 Rust",
    "Restore sources and compilers": "恢复源码和编译器",
    "Download matching compiled packages": "下载软件包检查点",
    "Download compiled packages from the release": "下载软件包检查点",
    "Restore the compiled packages": "恢复软件包",
    "Rebuild changed independent packages from a verified checkpoint": "恢复及增量编译软件包",
    "Compile the firmware packages from source": "编译软件包",
    "Pack the compiled packages before provisioning": "保存软件包检查点",
    "Save the compiled packages checkpoint": "保存软件包检查点",
    "Validate and collect the firmware": "组装及验收固件",
}


def stage_seconds(api):
    try:
        run, attempt = int(os.environ["GITHUB_RUN_ID"]), int(os.environ["GITHUB_RUN_ATTEMPT"])
        result = {}
        page = api.api(f"/actions/runs/{run}/attempts/{attempt}/jobs?per_page=100")
        for job in page["jobs"]:
            if job.get("run_id") != run or job.get("run_attempt") != attempt:
                continue
            for step in job.get("steps") or []:
                label = STAGES.get(step["name"])
                if not label or step.get("conclusion") != "success":
                    continue
                start, end = (datetime.fromisoformat(step[key]) for key in ("started_at", "completed_at"))
                elapsed = int((end - start).total_seconds())
                if elapsed >= 0:
                    result[label] = result.get(label, 0) + elapsed
        return result
    except (payload.APIError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
        # Missing timing metadata must not suppress a valid component comparison.
        return {}


def previous(api):
    # Check the same action, tag, actor, SHA and sealed assets as the restore
    # path. Only the small manifest is fetched, never a firmware ZIP.
    releases = [r for r in api.pages("/releases") if r.get("published_at") and not r.get("draft")
                and r.get("author", {}).get("login") == payload.BOT
                and re.fullmatch(r"terry-ci-firmware-[1-9]\d*-[1-9]\d*", r.get("tag_name", ""))]
    for item in sorted(releases, key=lambda r: r["published_at"], reverse=True):
        tag = item["tag_name"]
        try:
            src = payload.source(api, tag, item["target_commitish"], previous_firmware=True)
        except payload.APIError as exc:
            if exc.status == 404:  # A published ZIP can outlive its Actions run.
                continue
            raise
        if src is None:
            continue
        payload.check_release(item, src)
        payload.check_tag(api, src, True)
        data, _ = payload.sealed(api, item, src)
        return data["components"], f"与运行 {src['run']} 的第 {src['attempt']} 次尝试对比。"
    return None, "没有可对比的已发布固件，本次建立基线。"


def changes(current, prior, changed_hashes=()):
    lines = []
    for name in sorted(current.keys() | prior.keys()):
        old, new = prior.get(name), current.get(name)
        if not old:
            what = "新增"
        elif not new:
            what = "移除"
        elif old == new:
            if name not in changed_hashes:
                continue
            what = "同版内容"
        else:
            what = "、".join(k for k, diff in (("版本", old[0] != new[0]), ("来源", old[1:] != new[1:])) if diff)
        lines.append((name, what, old, new))
    return lines


def describe(row):
    if not row:
        return "—"
    version, kind, origin = row
    return f"{version} · {KINDS[kind]} ({origin})"


def render(current, prior, note):
    rows = current["packages"]
    counts = "，".join(f"{label} {sum(row[1] == key for row in rows.values())}" for key, label in KINDS.items())
    output = ["### 固件组件", "", f"共 {len(rows)} 个软件包，{counts}。{note}", ""]
    old_sources, old_fixes = ((prior or {}).get(name) for name in ("sources", "fixes"))
    hashes = payload_hashes(current)
    old_hashes = payload_hashes(prior) if prior else {}
    changed = {key for key in hashes.keys() & old_hashes.keys() if hashes[key] != old_hashes[key]}

    def checksum(key):
        return f"SHA-256 {old_hashes[key][:12]} → {hashes[key][:12]}"

    if current["sources"]:
        refs = []
        for key, version in current["sources"].items():
            old = old_sources.get(key) if isinstance(old_sources, dict) else None
            if isinstance(old, str) and old != version and re.fullmatch(r"[0-9a-f]{12}|v[0-9.]+|" + MICROCODE_TAG, old):
                version = f"{old} → {version}"
            elif old == version and key in changed:
                version += f"（同版内容，{checksum(key)}）"
            refs.append(f"{key} {version}")
        output.append(" · ".join(refs))
    output.extend(["", "#### 检查点", ""])
    for stage, state in current["checkpoints"].items():
        output.append(f"- {stage}　{state}")
    if current.get("stage_seconds"):
        output.extend(["", "#### 本次已完成的主要步骤耗时", ""])
        output.extend(f"- {stage}　{seconds} 秒" for stage, seconds in current["stage_seconds"].items())
    output.extend(["", "#### 修复状态", "", "| 功能 | 上次 | 本次 |", "| --- | --- | --- |"])
    for key, label in FIXES.items():
        old = old_fixes.get(key) if isinstance(old_fixes, dict) else None
        output.append(f"| {label} | {STATES.get(str(old), '—')} | {STATES[current['fixes'][key]]} |")
    if prior:
        delta = changes(rows, packages(prior), changed)
        output += ["", f"#### 软件包变更（{len(delta)}）", ""]
        if delta:
            output += ["| 包名 | 变更 | 上次 | 本次 |", "| --- | --- | --- | --- |"]
            for name, what, old, new in delta:
                if what == "同版内容":
                    what += "，" + checksum(name)
                output.append(f"| {name} | {what} | {describe(old)} | {describe(new)} |")
        else:
            output.append("软件包版本及来源均未变化。")
        if hashes:
            output.append("\n同版内容仅比较两次均有摘要的外部 APK、Xray 上游二进制和 Geo 数据。")
    else:
        output += ["", "#### 主要软件包", "", "| 包名 | 当前版本及来源 |", "| --- | --- |"]
        output += [f"| {name} | {describe(rows[name])} |" for name in sorted(rows.keys() & FOCUS)]
    return "\n".join(output) + "\n"


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("artifact", nargs="?", type=Path)
    options = parser.add_mutually_exclusive_group()
    options.add_argument("--snapshot", type=Path)
    options.add_argument("--github", action="store_true")
    options.add_argument("--previous", type=Path, help="Previous components.json or apk-origins.json")
    args = parser.parse_args()
    if args.snapshot:
        temp = Path(os.environ["RUNNER_TEMP"])
        (temp / "terry-before-fixes.json").write_bytes(payload.canonical(snapshot(args.snapshot)))
        return
    if not args.artifact:
        parser.error("Expected verified firmware artifact directory")
    root = args.artifact
    origins = json.loads((root / "apk-origins.json").read_bytes())
    rows = packages(origins)
    versions = root / "source-versions.txt"
    current = dict(schema=1, packages=rows, sources=sources(versions), payload_sha256=payload_hashes(origins, versions),
                   fixes=fixes(), checkpoints=checkpoints(os.environ))
    prior, note = None, "未提供上次记录，本次建立基线。"
    if args.github:
        try:
            api = payload.GitHub(os.environ["GITHUB_REPOSITORY"], os.environ["GH_TOKEN"])
            current["stage_seconds"] = stage_seconds(api)
            prior, note = previous(api)
            if prior is not None:
                packages(prior)
        except (payload.APIError, OSError, http.client.HTTPException, ValueError, KeyError, TypeError, AttributeError):
            # Historical reporting must never block a verified firmware delivery.
            prior, note = None, "无法读取或验证历史发布记录，仅展示本次清单。"
    elif args.previous:
        prior, note = json.loads(args.previous.read_bytes()), "与指定清单对比。"
    report = render(current, prior, note)
    (root / "components.json").write_bytes(payload.canonical(current))
    (root / "component-changes.md").write_text(report, encoding="utf-8")
    if summary := os.getenv("GITHUB_STEP_SUMMARY"):
        with open(summary, "a", encoding="utf-8") as out:
            out.write("\n" + report)


if __name__ == "__main__":
    main()
