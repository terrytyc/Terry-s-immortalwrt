import importlib.util
import json
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import luci_fixes as fixes
from luci_patch_files import PatchSet


spec = importlib.util.spec_from_file_location("patch_oaf", Path(fixes.__file__).with_name("patch-oaf.py"))
oaf = importlib.util.module_from_spec(spec)
spec.loader.exec_module(oaf)

WAN = """<div id="line-wan"></div>
<script>
    lineWan.setOption({
        grid: {containLabel : false, top: 24, left : "8%", right: "2%"},
        xAxis: {}, yAxis: {}, series: []
    });
</script>"""
FITTED = WAN.replace("Label : false", "Label : true").replace('left : "8%"', 'left : 8')
STOCK = ("import { connect } from 'ubus';\n\nlet ubus = connect();\nlet uci = cursor();\n"
         "dispatch = function(_http, path) {\n\thttp = _http;\n\n\tlet version = determine_version();\n};\n")
FIXED = STOCK.replace("let ubus = connect();", "let ubus;").replace(
    "http = _http;", "http = _http;\n\tubus ??= connect();")


class LuCIRepairs(unittest.TestCase):
    def test_dispatcher_tolerates_license_and_indentation_but_rejects_ambiguous_code(self):
        script = Path(fixes.__file__).resolve().parents[1] / "files" / fixes.UBUS_FIX
        header = "/* Copyright\n * upstream\n */\n"
        for original, fixed in ((STOCK, FIXED), (header + STOCK.expandtabs(4), header + FIXED.expandtabs(4)),
                                (header + STOCK.replace("\nlet ", "\n  let "),
                                 header + FIXED.replace("\nlet ", "\n  let "))):
            result = subprocess.check_output(["lua5.1", script, "--filter"], input=original.encode())
            self.assertEqual(result, fixed.encode())
            self.assertEqual(subprocess.check_output(["lua5.1", script, "--filter"], input=result), result)
        for unknown in ("/*\n" + STOCK + "*/\n", STOCK.replace("import", "// import"),
                        STOCK.replace("dispatch =", "/*\ndispatch =") + "*/\n",
                        STOCK + "\n  let ubus;\n", STOCK + "\n  ubus ??= connect();\n",
                        STOCK.replace("http = _http;", "other_call();")):
            with self.subTest(unknown=unknown):
                result = subprocess.run(["lua5.1", script, "--filter"], input=unknown.encode(), capture_output=True)
                self.assertNotEqual(result.returncode, 0)
                self.assertEqual(result.stdout, b"")

    def test_apk_hook_passes_only_live_commit_phases_and_never_blocks_apk(self):
        script = (Path(__file__).resolve().parents[1] / "files" / fixes.HOOK).read_text()
        with tempfile.TemporaryDirectory() as tmp:
            root = Path(tmp)
            (root / "helper").touch()
            (root / "lua").write_text('#!/bin/sh\necho "$@" >>calls\nexit 1\n')
            (root / "logger").write_text('#!/bin/sh\nexit 1\n')
            for tool in ("lua", "logger"):
                (root / tool).chmod(0o755)
            (root / "hook").write_text(script.replace("/usr/bin/lua", "./lua")
                                       .replace("/" + fixes.HELPER, "./helper"))
            (root / "hook").chmod(0o755)
            proc = subprocess.Popen(["/bin/sh", "-ec", """
                IPKG_INSTROOT=/tmp/root ./hook pre-commit
                IPKG_INSTROOT=/tmp/root ./hook post-commit
                ./hook unknown
                ./hook pre-commit
                ./hook post-commit
                exit 0
            """], cwd=root, env={"PATH": ".:/usr/bin:/bin"})
            self.assertEqual(proc.wait(), 0)
            self.assertEqual((root / "calls").read_text().splitlines(),
                             [f"./helper {phase}-commit {proc.pid}" for phase in ("pre", "post")])

    def test_fix_only_the_bark_server_validator(self):
        original = fixes.GUARD + "\n\t" + fixes.BAD + "\n}\n"
        patched = original.replace(fixes.BAD, fixes.GOOD)
        self.assertEqual(fixes.fix_bark(original), patched)
        self.assertEqual(fixes.fix_bark(patched), patched)
        rewritten = "function validate_bark_url(url) { return parse_url(url); }\n"
        self.assertEqual(fixes.fix_bark(rewritten), rewritten)
        for bad in (fixes.BAD, original * 2, original.replace(fixes.BAD, "// " + fixes.BAD),
                    fixes.GUARD + "\n}\n" + fixes.BAD + "\n"):
            with self.assertRaises(ValueError):
                fixes.fix_bark(bad)

    def test_plan_replays_and_has_exact_digest(self):
        old = "A\n" * 6 + "old\n" + "B\n" * 12 + "legacy\n" + "Z\n"
        new = old.replace("old", "new").replace("legacy", "current")
        plan = fixes.plan("test", old, new)
        self.assertEqual(plan["hashes"], {fixes.digest(old): fixes.digest(new)})
        for before, after in plan["edits"]:
            self.assertEqual(old.count(before), 1)
            old = old.replace(before, after)
        self.assertEqual(old, new)

    def test_history_renderer_repair_across_dashboard_layouts(self):
        chart = "    " + fixes.HISTORY_INIT + "\n"
        common = "\n" * 8 + "        historyTraffic.setOption({\n            series: []\n        });\n"
        variants = [chart + extra + common for extra in ("    var barUserTraffic = init();\n", "")]
        for stock in variants:
            spec = fixes.plan("dashboard.htm", stock, oaf.patch_history_renderer(stock))
            for other in variants:
                result = other
                for old, new in spec["edits"]:
                    self.assertEqual(result.count(old), 1)
                    result = result.replace(old, new)
                self.assertEqual(result, oaf.patch_history_renderer(other))
                self.assertIn("renderer: 'canvas'", result)
                self.assertIn("animation: false", result)

    def test_dashboard_upgrade_requires_a_verified_original_and_output(self):
        stock, legacy, updated = "stock page", "legacy page", "updated page"
        spec = fixes.plan("dashboard.htm", stock, legacy)
        with patch.dict(fixes.VIEWS, {"dashboard.htm": {fixes.digest(stock): fixes.digest(updated)}}):
            self.assertEqual(fixes.renew_dashboard_plan(spec, legacy, updated),
                             fixes.plan("dashboard.htm", stock, updated))
            for page, output in [(legacy * 2, updated), (legacy + " extra", updated), (legacy, "unknown")]:
                with self.assertRaises(ValueError):
                    fixes.renew_dashboard_plan(spec, page, output)

    def test_reused_dashboard_poller_renews_original_apk_plan_once(self):
        legacy = """    function pollDashboardReports(initial) {
        fetchDashboardData();
        fetchAllAppTypeStats();
        if (!initial && !wanFlow && currentTrafficStatsType === 'today')
            fetchHistoryTrafficData(currentTrafficStatsType);
    }
    function syncDashboardPolling() {}
""" + FITTED
        updated = oaf.tune_dashboard(legacy)
        self.assertIn("fetchHistoryTrafficData('days30')", updated)
        self.assertEqual(oaf.tune_dashboard(updated), updated)
        self.assertEqual(oaf.tune_dashboard("function syncDashboardPolling() {}"),
                         "function syncDashboardPolling() {}")
        stock = 'unmodified APK\n' + WAN
        known = {fixes.digest(stock): fixes.digest(updated)}
        with tempfile.TemporaryDirectory() as directory, patch.dict(fixes.VIEWS, {"dashboard.htm": known}):
            root = Path(directory)
            view = root / oaf.VIEWS / "dashboard.htm"
            files = PatchSet(root)
            for path, text in ((view, legacy), (root / fixes.DISPATCHER, STOCK),
                               (root / fixes.PUSHBOT, "unrelated")):
                files.write(path, text)
            files.commit()
            files = PatchSet(root)
            fixes.prepare(files, root, {view: stock}, {view: legacy})
            files.commit()
            with self.assertRaisesRegex(ValueError, "Unverified OAF"):
                fixes.prepare(PatchSet(root), root, {}, {view: updated + "extra"}, reuse=True)
            for _ in range(2):
                files = PatchSet(root)
                fixes.prepare(files, root, {}, {view: updated}, reuse=True)
                files.write(view, updated)
                files.commit()
                spec = json.loads((root / fixes.RULES).read_text())[view.name]
                self.assertEqual(spec, fixes.plan(view.name, stock, updated))
                self.assertEqual(fixes.undo_edits(spec, updated), stock)

    def test_appending_web_plans_preserves_original_contexts_across_assemblies(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            original = "installed\r\ntext\r\n"
            patched = "patched\ntext\n"
            files = PatchSet(root)
            files.write(root / fixes.PUSHBOT, fixes.GUARD + "\n\t" + fixes.GOOD + "\n}\n")
            files.write(root / fixes.DISPATCHER, STOCK)
            for name in fixes.WEB_FILES:
                files.write(root / name, original)
            files.commit()
            prior = None
            for _ in range(2):
                # Assemble OAF/PushBot, nlbwmon, and the package manager in that order.
                files = PatchSet(root)
                fixes.prepare(files, root, {}, {})
                files.commit()
                self.assertEqual((root / fixes.DISPATCHER).read_text(), FIXED)
                for script in (fixes.UBUS_FIX, "usr/share/terry-luci/package-manager.lua",
                               "usr/share/terry-luci/apk-url.sh"):
                    self.assertEqual((root / script).read_bytes(),
                                     (Path(fixes.__file__).resolve().parents[1] / "files" / script).read_bytes())
                for names in (("display.js",), fixes.WEB_FILES[1:]):
                    files = PatchSet(root)
                    outputs = {root / name: patched for name in names}
                    for path, text in outputs.items():
                        files.write(path, text)
                    fixes.add_web_repairs(files, root, outputs)
                    files.commit()
                rules = json.loads((root / fixes.RULES).read_bytes())
                self.assertEqual(set(rules), {"pushbot.uc", *fixes.WEB_FILES})
                for name in fixes.WEB_FILES:
                    entry = rules[name]
                    self.assertEqual(entry["hashes"], {fixes.digest(original): fixes.digest(patched)})
                    replay = original
                    for before, after in entry["edits"]:
                        replay = replay.replace(before, after)
                    self.assertEqual(replay, patched)
                if prior is not None:
                    self.assertEqual(rules, prior)
                prior = rules

    def test_native_detection_requires_modules_and_all_integrations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            modules = root / "usr/lib/lua/luci/model/oaf"
            modules.mkdir(parents=True)
            controller = ("luci.model.oaf.rates luci.model.oaf.traffic .dashboard(resp_obj.data) .active(resp_obj.data, limit) "
                          ".names(resp_obj.data.users) .hourly(resp_obj.data) .history(resp_obj.data)")
            args = [controller, "luci.model.oaf.rates .names({resp_obj.data}) .users(resp_obj.data.list)",
                    'id="line-wan" flow.wan_bytes function renderWanTraffic( function fetchActiveUsers()',
                    "getAllUsersData(cur_page);\n}, 2000);"]
            self.assertFalse(fixes.upstream_ready(root, *args))
            for name in ("rates.lua", "traffic.lua"):
                (modules / name).write_text("return {}")
            self.assertTrue(fixes.upstream_ready(root, *args))
            view = root / oaf.VIEWS / "dashboard.htm"
            files = PatchSet(root)
            files.write(root / oaf.CONTROLLERS / "oaf_dashboard.lua", args[0])
            files.write(root / oaf.CONTROLLERS / "oaf_user.lua", args[1])
            files.write(view, args[2] + WAN)
            files.write(root / oaf.VIEWS / "user_status.htm", args[3])
            files.write(root / fixes.PUSHBOT, fixes.GOOD)
            files.write(root / fixes.DISPATCHER, FIXED)
            files.commit()
            for _ in range(2):
                oaf.patch(root, install_hook=True)
                self.assertEqual(view.read_text(), args[2] + FITTED)
                self.assertTrue((root / fixes.WAN_AXIS).is_file())
            for i in range(len(args)):
                changed = args.copy()
                changed[i] = "unverified"
                self.assertFalse(fixes.upstream_ready(root, *changed))
            args[3] = "getAllUsersData(cur_page);\n}, 3000); /* unrelated 2000 */"
            self.assertFalse(fixes.upstream_ready(root, *args))

    def test_repeated_assembly_refreshes_hook_and_bark_without_losing_plan(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            patched = {
                root / oaf.VIEWS / "dashboard.htm": 'function fetchActiveUsers() id="traffic-source"' + WAN,
                root / oaf.VIEWS / "user_status.htm": "toFixed(2) + ' KB/s'",
                root / oaf.CONTROLLERS / "oaf_dashboard.lua": oaf.MARK * 3 + oaf.TRAFFIC * 2,
                root / oaf.CONTROLLERS / "oaf_user.lua": oaf.MARK * 2,
            }
            bot = root / fixes.PUSHBOT
            original = fixes.GUARD + "\n\t" + fixes.BAD + "\n}\n"
            at = PatchSet(root)
            for path, text in {**patched, bot: original, root / fixes.DISPATCHER: STOCK}.items():
                at.write(path, text)
            at.commit()
            with self.assertRaisesRegex(ValueError, "original repair plan"):
                oaf.patch(root, install_hook=True)
            self.assertIn(fixes.BAD, bot.read_text())

            files = PatchSet(root)
            fixes.prepare(files, root, {p: "stock" for p in patched}, patched)
            files.commit()
            plan = (root / fixes.RULES).read_bytes()
            self.assertEqual(len(json.loads(plan)), 5)
            (root / fixes.HELPER).unlink()
            bot.write_text(original)
            oaf.patch(root, install_hook=True)
            view = root / oaf.VIEWS / "dashboard.htm"
            self.assertEqual(view.read_text(), patched[view].replace(WAN, FITTED))
            expected = json.loads(plan)
            expected[view.name]["axis_output"] = fixes.digest(view.read_text())
            self.assertEqual(json.loads((root / fixes.RULES).read_bytes()), expected)
            oaf.patch(root, install_hook=True)
            self.assertEqual(json.loads((root / fixes.RULES).read_bytes()), expected)
            self.assertIn(fixes.GOOD, bot.read_text())
            self.assertTrue((root / fixes.HELPER).is_file())

    def test_invalid_destination_cannot_leave_partially_updated_hook(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            bot = root / fixes.PUSHBOT
            bot.parent.mkdir(parents=True)
            bot.write_text(fixes.GUARD + "\n\t" + fixes.BAD + "\n}\n")
            (root / fixes.DISPATCHER).write_text(STOCK)
            (root / fixes.HOOK).mkdir(parents=True)
            with self.assertRaises(ValueError):
                fixes.prepare(PatchSet(root), root, {}, {})
            self.assertIn(fixes.BAD, bot.read_text())
            self.assertEqual((root / fixes.DISPATCHER).read_text(), STOCK)
            self.assertFalse((root / fixes.HELPER).exists())
            self.assertFalse((root / fixes.RULES).exists())


if __name__ == "__main__":
    unittest.main()
