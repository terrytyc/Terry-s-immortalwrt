"""Build the offline APK repair plan from the exact LuCI files being shipped."""

import difflib
import hashlib
import json
from pathlib import Path
import re
import subprocess

from luci_patch_files import PatchSet


PUSHBOT = "usr/share/ucode/luci/controller/pushbot.uc"
RULES = "usr/share/terry-oaf/luci-fixes.json"
HOOK = "lib/apk/commit_hooks.d/95-terry-luci"
HELPER = "usr/libexec/terry-luci-fixes"
WAN_AXIS = "usr/share/terry-oaf/wan-axis.lua"
DISPATCHER = "usr/share/ucode/luci/dispatcher.uc"
UBUS_FIX = "usr/share/terry-luci/dispatcher.lua"
WEB_FILES = ("display.js", "package-manager.js", "package-manager-call", "luci-app-package-manager.json")
BAD = r"let parsed = type(server) == 'string' && match(server, /^(https?):\/\/([^\/@%\s?#]+)(\/[^?#]*)?$/);"
GOOD = BAD.replace(r"\s", "[:space:]")
GUARD = "function validate_bark_settings(data, previous, secrets) {"
HISTORY_INIT = ("var historyTraffic = echarts.init($('#history-traffic-chart')[0], null, "
                "{ renderer: FWX_ECHART_RENDERER });")
HISTORY_CANVAS = HISTORY_INIT.replace("FWX_ECHART_RENDERER", "'canvas'")

POLL_INIT = """    initAppStatsCustomSwitch();
    initTrafficStatsCustomSwitch();
    bindTopStatNav();

    document.addEventListener('visibilitychange', syncDashboardPolling);
    syncDashboardPolling();"""
RESIZE_ALL = """            if (chart) {
                chart.resize();
            }"""
RESIZE_CHANGED = """            if (!chart || chart.isDisposed()) return;
            var box = chart.getDom();
            if (box.clientWidth && box.clientHeight &&
                (chart.getWidth() !== box.clientWidth || chart.getHeight() !== box.clientHeight)) {
                chart.resize();
            }"""

# The two OAF releases share controllers. Only these HTML templates differ.
# Full input AND output hashes keep a compatible upgrade's unrelated edits.
# v7.0.2 (LuCI r2) and master 282ea05 (LuCI r3).
VIEWS = {
    "dashboard.htm": {
        "53c6e595f6b020c50a91d7b769c55ea53ef20056eae3364a1a2742650f1fad4f":
            "95b859ff6403f961f56df901dbf6afb90a5ae4b4e603f13351b027dd3d2615b2",
        # The r2 source template omits the four ?v=7.0 resource query strings.
        "305bc6a2f9f9de6a4d1ff8c2439253dfc94c4ec3e9ac9b92e5ff24f375ea9af1":
            "0d5d645fe10c730587cc47a59bce7d08781d2b0e31f262487a9dc4ef9d0e4118",
        "e533704bbd0cef7597c5bab9c4d76822e33b44ddcbbca7fdaec7709da9d5f557":
            "f45c435013dce22f76056429d12ab2717fdd5a0e2bda8ccf3a29644c7258566b",
    },
    "user_status.htm": {
        "42b1754eb97ff4ae6d8252a83ff8b5783560f0024b2888bf9ba8366559a191d0":
            "a938f0247928f21ce214224ffc42faf7b8bc0e24ed6d5013c235254b4e8f195e",
        "268bbe2bb9d21d93b3d69580b6113b9b31c15108c67ddc311b15d72e9898bf43":
            "9503441f21d805c236fb6f1c0f6522b95295894f9e2e6fedf5b2b9980ca17e25",
    },
}


def digest(text):
    return hashlib.sha256(text.encode("utf-8")).hexdigest()


def fit_wan_axis(text):
    script = Path(__file__).resolve().parents[1] / "files" / WAN_AXIS
    return subprocess.run(["lua5.1", str(script), "--filter"], input=text.encode("utf-8"),
                          stdout=subprocess.PIPE, check=True).stdout.decode("utf-8")


def edits(before, after):
    # Five lines of context disambiguate the otherwise identical chart series.
    src, dst = before.splitlines(True), after.splitlines(True)
    matcher = difflib.SequenceMatcher(None, src, dst, autojunk=False)
    result = []
    for group in matcher.get_grouped_opcodes(5):
        old = "".join(src[group[0][1]:group[-1][2]])
        new = "".join(dst[group[0][3]:group[-1][4]])
        if not old or before.count(old) != 1:
            raise ValueError("Ambiguous LuCI patch context")
        result.append([old, new])
        before = before.replace(old, new)
    if before != after:
        raise ValueError("Incomplete LuCI repair plan")
    return result


def plan(name, before, after):
    hashes = {**VIEWS.get(name, {}), digest(before): digest(after)}
    # Upstream r3 replaced this tooltip with a jQuery text node. Keep the r2
    # escape as a separate, optional step in either direction.
    optional, exact = [], []
    if name == "dashboard.htm":
        a = "return displayName + '<br/>' +"
        b = "return escapeHtml(displayName) + '<br/>' +"
        optional = [[a, b]]
        before = before.replace(a, b)
        # The next chart was removed in r3. Match just this unique initializer
        # so the repair works in either direction without changing other charts.
        if before.count(HISTORY_INIT) == 1 and after.count(HISTORY_CANVAS) == 1:
            exact.append([HISTORY_INIT, HISTORY_CANVAS])
            before = before.replace(HISTORY_INIT, HISTORY_CANVAS)
        if before.count(RESIZE_ALL) == 1 and after.count(RESIZE_CHANGED) == 1:
            exact.append([RESIZE_ALL, RESIZE_CHANGED])
            before = before.replace(RESIZE_ALL, RESIZE_CHANGED)
        # The chart immediately following the poll loop differs between r2 and r3.
        if after.count(POLL_INIT) == 1 and POLL_INIT not in before:
            start = before.index("    fetchDashboardCommon();\n    fetchDashboardData();")
            end = before.index("    }, 1500);", start) + len("    }, 1500);")
            if before.count(before[start:end]) != 1:
                raise ValueError("Ambiguous OAF poll loop")
            exact.append([before[start:end], POLL_INIT])
            before = before[:start] + POLL_INIT + before[end:]
    return {"hashes": hashes, "optional": optional, "edits": exact + edits(before, after)}


def undo_edits(spec, previous):
    """Recover the package input when extending an already patched image."""
    stock = previous
    for old, new in reversed(spec["optional"] + spec["edits"]):
        if new not in stock and [old, new] in spec["optional"]:
            continue
        if not new or stock.count(new) != 1:
            raise ValueError("Ambiguous legacy LuCI repair plan")
        stock = stock.replace(new, old)
    return stock


def renew_dashboard_plan(spec, previous, updated):
    """Rebuild a reused legacy plan only if we can prove the exact APK input and output."""
    stock = undo_edits(spec, previous)
    if VIEWS["dashboard.htm"].get(digest(stock)) != digest(updated):
        raise ValueError("Unverified OAF dashboard upgrade")
    return plan("dashboard.htm", stock, updated)


def read_rules(files, root):
    try:
        return json.loads(files.read_text(root / RULES))
    except FileNotFoundError:
        return {}


def write_rules(files, root, specs):
    files.write(root / RULES, json.dumps(specs, sort_keys=True, ensure_ascii=False, separators=(",", ":")) + "\n")


def add_web_repairs(files, root, outputs):
    """Extend the installed hook atomically with this package's file changes."""
    specs = read_rules(files, root)
    if not specs:  # Also support standalone LuCI patching without --install-hook.
        return
    for path, text in outputs.items():
        if path.name not in WEB_FILES:
            raise ValueError(f"Unexpected LuCI repair destination: {path}")
        original = files.read_bytes(path).decode("utf-8")
        prior = specs.get(path.name)
        if prior and digest(original) in prior["hashes"].values():
            if original == text:
                continue
            # A reused tree can already contain the upgrade-list patch. The
            # post-commit hook still needs to recognise the unmodified APK.
            stock = undo_edits(prior, original)
            if prior["hashes"].get(digest(stock)) != digest(original):
                raise ValueError(f"Unverified original LuCI file: {path.name}")
            original = stock
        specs[path.name] = plan(path.name, original, text)
    write_rules(files, root, specs)


def fix_bark(text):
    if BAD not in text:
        return text
    body, end, _ = text.partition(GUARD)[2].partition("\n}")
    if (text.count(BAD) != 1 or text.count(GUARD) != 1 or not end
            or not any(line.strip() == BAD for line in body.splitlines())):
        raise ValueError("Unexpected PushBot Bark validator")
    return text.replace(BAD, GOOD)


def upstream_ready(root, dashboard, clients, view, users, *, files=None):
    """Recognise a native implementation by its code, never by package version."""
    modules = root / "usr/lib/lua/luci/model/oaf"
    files = files or PatchSet(root)
    try:
        if not all(files.read_bytes(modules / name) for name in ("rates.lua", "traffic.lua")):
            return False
    except FileNotFoundError:
        return False
    return (all(s in dashboard for s in ("luci.model.oaf.rates", "luci.model.oaf.traffic", ".dashboard(resp_obj.data)",
                    ".active(resp_obj.data, limit)", ".names(resp_obj.data.users)",
                    ".hourly(resp_obj.data)", ".history(resp_obj.data)"))
            and all(s in clients for s in ("luci.model.oaf.rates", ".names({resp_obj.data})", ".users(resp_obj.data.list)"))
            and all(s in view for s in ('id="line-wan"', "flow.wan_bytes", "function renderWanTraffic(", "function fetchActiveUsers()"))
            and bool(re.search(r"getAllUsersData\(cur_page\);\s*},\s*2000\s*\);", users)))


def prepare(files, root, originals, patched, *, reuse=False):
    # Always inspect the installed luci-base, even with a reused package checkpoint.
    project_files = Path(__file__).resolve().parents[1] / "files"
    source = files.read_bytes(root / DISPATCHER)
    fixed = subprocess.run(["lua5.1", str(project_files / UBUS_FIX), "--filter"], input=source,
                           stdout=subprocess.PIPE, check=True).stdout
    if fixed != source:
        files.write(root / DISPATCHER, fixed)
    prior = read_rules(files, root)
    if reuse:
        # Patched HTML cannot recreate the original APK's edit contexts. Keep
        # a matching plan on an idempotent run, never invent an identity patch.
        specs = {}
        for path, text in patched.items():
            spec = prior.get(path.name)
            if not spec:
                continue
            known = spec["hashes"].values()
            if digest(text) in known:
                specs[path.name] = spec
            elif path.name == "dashboard.htm":
                # A reused tree can predate the axis fix. Preserve the original
                # APK edits and only accept the independently fitted successor.
                previous = files.read_text(path)
                if digest(text) == spec.get("axis_output"):
                    specs[path.name] = spec
                elif digest(previous) in known and fit_wan_axis(previous) == text:
                    specs[path.name] = dict(spec, axis_output=digest(text))
                elif "function syncDashboardPolling()" in text and (
                        digest(previous) in known or digest(previous) == spec.get("axis_output")):
                    # This can also be a revision of the existing poller.
                    # Verify both the recovered input and the new full output.
                    specs[path.name] = renew_dashboard_plan(spec, previous, text)
        if len(specs) != len(patched):
            raise ValueError("Already patched OAF requires its original repair plan or a clean package install")
    else:
        specs = {p.name: plan(p.name, text, patched[p]) for p, text in originals.items()}
    bot = root / PUSHBOT
    old = files.read_text(bot)
    fixed = fix_bark(old)
    if fixed != old:
        files.write(bot, fixed)
    specs["pushbot.uc"] = {"guard": GUARD, "bad": BAD, "good": GOOD}
    specs.update({name: prior[name] for name in WEB_FILES if name in prior})
    write_rules(files, root, specs)
    # Install after package/install, including builds that reused package archives.
    for name, mode in ((HELPER, 0o644), (WAN_AXIS, 0o644), (UBUS_FIX, 0o644),
                       ("usr/share/terry-luci/package-manager.lua", 0o644),
                       ("usr/share/terry-luci/apk-url.sh", 0o644),
                       ("usr/share/terry-oaf/bark-check.uc", 0o644), (HOOK, 0o755)):
        files.write(root / name, (project_files / name).read_bytes(), mode)
