import importlib.util
import json
import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
sys.path.insert(0, str(SCRIPTS.parent / "tests"))
from test_release_payload import Repo, SHA, TAG

spec = importlib.util.spec_from_file_location("component_report", SCRIPTS / "component-report.py")
report = importlib.util.module_from_spec(spec)
spec.loader.exec_module(report)


def row(name="kernel", version="6.12.103", kind="source", source="ImmortalWrt source-versions.txt: feeds/base/kernel/linux"):
    return dict(name=name, version=version, kind=kind, source=source, reason="sensitive", sha256="0"*64)


class Reports(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.enterContext(patch.dict(os.environ, clear=True,
            GITHUB_RUN_ID="17", GITHUB_RUN_ATTEMPT="2", GITHUB_SHA=SHA,
            GITHUB_REPOSITORY="example/qa", GH_TOKEN="never-export", RUNNER_TEMP=str(self.tmp),
            GITHUB_STEP_SUMMARY=str(self.tmp / "summary")))
        self.origins = self.tmp / "apk-origins.json"
        self.origins.write_text(json.dumps(dict(schema=1, packages=[row(), row(
            "luci-app-adguardhome-manager", "4.0.0", "third-party",
            "https://secret:password@github.com/terrytyc/luci-app-adguardhome/releases/download/v4.0.0/file?secret=true")])))
        self.notes = self.tmp / "component-changes.md"
        self.baseline = self.tmp / "components.json"

    def cli(self, *args):
        with patch("sys.argv", ["report", *[str(a) for a in args]]):
            report.main()

    def test_baseline_and_update(self):
        (self.tmp / "source-versions.txt").write_text("ImmortalWrt v25.12.2 git ref\n"
            "src-git-full base https://example.org^" + "1"*40 + "\n"
            "adguardhome-core https://github.com/AdguardTeam/AdGuardHome/releases/download/v1.0.3/bin v1.0.3 sha256=test\n"
            "intel-ucode https://example.org microcode-20261110 other\npassword=sensitive\n")
        self.cli(self.tmp)
        baseline = json.loads(self.baseline.read_bytes())
        self.assertEqual(baseline["sources"], {"ImmortalWrt": "v25.12.2", "base": "1"*12,
                                               "Intel microcode": "microcode-20261110"})
        self.assertEqual(baseline["packages"]["luci-app-adguardhome-manager"],
                         ["4.0.0", "third-party", "terrytyc/luci-app-adguardhome"])
        for path in (self.notes, self.baseline, self.tmp / "summary"):
            self.assertNotRegex(path.read_text(encoding="utf-8"), "secret|sensitive|password|never-export")
        self.cli(self.tmp, "--previous", self.baseline)
        self.assertIn("均未变化", self.notes.read_text(encoding="utf-8"))
        old = self.tmp / "old.json"
        baseline["sources"]["ImmortalWrt"] = "v25.12.1"
        baseline["sources"]["base"] = "sensitive"
        baseline["fixes"].update({"dispatcher": "patched", "url": "sensitive"})
        old.write_text(json.dumps(baseline))
        self.cli(self.tmp, "--previous", old)
        text = self.notes.read_text(encoding="utf-8")
        self.assertIn("v25.12.1 → v25.12.2", text)
        self.assertIn("| LuCI ubus | 项目修复 | 未记录 |", text)
        self.assertNotIn("sensitive", text)
        old.write_text(json.dumps(dict(schema=1, packages=[
            row("adguardhome"), row("kernel", "6.12.102", "official", "https://downloads.immortalwrt.org/x/base/kernel.apk")])))
        self.cli(self.tmp, "--previous", old)
        text = self.notes.read_text(encoding="utf-8")
        self.assertIn("| luci-app-adguardhome-manager | 新增", text)
        self.assertIn("| adguardhome | 移除", text)
        self.assertIn("| kernel | 版本、来源", text)
        self.assertIn("ImmortalWrt/base", text)

    def test_provider_and_validation(self):
        for version in ("v1", "v2"):
            self.assertEqual(report.provider(f"https://github.com/org/name/releases/download/{version}/file.apk"), "org/name")
        self.assertEqual(report.provider("https://master.dl.sourceforge.net/path/passwall_packages/a-1.apk"),
                         "PassWall/passwall_packages")
        for bad in ([], [row(), row()], [row("test|blocked")], [row(version="test\n# injected")],
                    [row(kind="other")], [row(source="https://github.com/a/<script>")]):
            with self.assertRaises(ValueError):
                report.packages(dict(schema=1, packages=bad))

    def test_geo_versions_in_component_changes(self):
        (self.tmp / "source-versions.txt").write_text(
            "geoip.dat https://example.org/geoip.dat 202612240016 sha256=" + "a"*64 + "\n"
            "geosite.dat https://example.org/geosite.dat 202612252203 sha256=" + "b"*64 + "\n")
        self.cli(self.tmp)
        baseline = json.loads(self.baseline.read_bytes())
        self.assertEqual(baseline["sources"], {"GeoIP": "202612240016", "GeoSite": "202612252203"})
        baseline["sources"]["GeoSite"] = "202612242203"
        self.baseline.write_text(json.dumps(baseline))
        self.cli(self.tmp, "--previous", self.baseline)
        self.assertIn("GeoSite 202612242203 → 202612252203", self.notes.read_text())

    def test_checkpoints_and_independent_fixes(self):
        for exact, partial, expected in (("true", "", "完整命中"), ("", "true", "部分命中"),
                                         ("false", "", "未通过"), ("", "false", "未通过"), ("", "", "未找到")):
            states = report.checkpoints(dict(BASE_REUSED="false", RUST_REUSED="true",
                                              PACKAGE_EXACT=exact, PACKAGE_PARTIAL=partial))
            self.assertIn(expected, states["软件包"])
            self.assertIn("未命中", states["工具链和内核"])
            self.assertEqual(states["Rust"], "命中")
        os.environ["SOURCE_DIR"] = str(self.tmp)
        root = self.tmp / "build_dir/target-example/root-x86"
        for path in report.FILES.values():
            (root / path).parent.mkdir(parents=True, exist_ok=True)
            (root / path).write_text("old")
        self.cli("--snapshot", root)
        (root / report.FILES["bark"]).write_text("new")
        marker = self.tmp / "staging_dir/target-example/pkginfo" / report.ucode_uloop.MARKER
        marker.parent.mkdir(parents=True)
        marker.write_text(report.ucode_uloop.COMMIT)
        (self.tmp / "terry-package-manager-fixes.json").write_text('{"upgrade":"native","url":"patched"}')
        (self.tmp / "terry-nlbwmon-fixes.json").write_text('{"oui":"native","aliases":"patched"}')
        states = report.fixes()
        self.assertEqual(states["uloop"], "patched")
        self.assertEqual(states["bark"], "patched")
        self.assertEqual(states["dispatcher"], "unchanged")
        self.assertEqual(states["upgrade"], "native")
        self.assertEqual(states["url"], "patched")
        self.assertEqual(states["oui"], "native")
        self.assertEqual(states["aliases"], "patched")

    def test_latest_successful_firmware_reads_verified_manifest_only(self):
        self.cli(self.tmp)
        api = Repo()
        api.workflow.update(path=".github/workflows/build-router.yml", status="completed", conclusion="success")
        report.payload.upload(api, TAG, self.origins, "image.zip", self.baseline)
        del api.blobs[api.objects["image.zip"]["id"]]
        baseline, note = report.previous(api)
        self.assertEqual(baseline, json.loads(self.baseline.read_bytes()))
        self.assertIn("17", note)
        for change in (dict(conclusion="failure"), dict(path="other.yml"), dict(status="in_progress")):
            with patch.dict(api.workflow, change):
                self.assertIsNone(report.previous(api)[0])
        api.blobs[api.objects["manifest.json"]["id"]] = b"corrupt"
        with self.assertRaises(report.payload.ValidationError):
            report.previous(api)
        with patch.object(report.payload, "GitHub", return_value=api):
            self.cli(self.tmp, "--github")
            self.assertIn("无法读取或验证", self.notes.read_text(encoding="utf-8"))

    def test_legacy_release_is_a_graceful_first_baseline(self):
        api = Repo()
        api.workflow.update(path=".github/workflows/build-router.yml", status="completed", conclusion="success")
        report.payload.upload(api, TAG, self.origins, "image.zip")
        with patch.object(report.payload, "GitHub", return_value=api):
            self.cli(self.tmp, "--github")
        self.assertIn("尚未记录", self.notes.read_text(encoding="utf-8"))


if __name__ == "__main__":
    unittest.main()
