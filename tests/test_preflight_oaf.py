from contextlib import redirect_stdout
import importlib.util
from io import StringIO
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch


project = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(project / "scripts"))
spec = importlib.util.spec_from_file_location("preflight", project / "scripts/preflight-oaf.py")
preflight = importlib.util.module_from_spec(spec)
spec.loader.exec_module(preflight)


class Preflight(unittest.TestCase):
    def setUp(self):
        scratch = tempfile.TemporaryDirectory()
        self.addCleanup(scratch.cleanup)
        self.root = Path(scratch.name)
        self.source = self.root / "package/terry/luci-app-oaf/luasrc"
        self.receipt = self.root / ".terry-third-party-releases.json"

    def test_templates_and_optional_modules_are_isolated(self):
        def run(args, check):
            self.assertTrue(check)
            dest = Path(args[-1]) / "usr/lib/lua/luci"
            self.assertFalse(dest.is_relative_to(self.root))
            files = {p.relative_to(dest).as_posix() for p in dest.rglob("*") if p.is_file()}
            self.assertEqual(files, set(names))
            if Path(args[-2]).name == "patch-oaf.py":
                (dest / "view/oaf/dashboard.htm").write_text("patched")
            else:
                self.assertEqual(Path(args[-2]).name, "test_oaf_rates.js")
                self.assertEqual((dest / "view/oaf/dashboard.htm").read_text(), "patched")

        for names in (preflight.REQUIRED, preflight.REQUIRED + preflight.NATIVE):
            for name in (*names, "unrelated.htm"):
                original = self.source / name
                original.parent.mkdir(parents=True, exist_ok=True)
                original.write_text("stock")
            with patch.object(preflight.subprocess, "run", side_effect=run) as runner:
                preflight.check(self.root)
                self.assertEqual(runner.call_count, 2)
                self.assertFalse(Path(runner.call_args.args[0][-1]).exists())
            self.assertEqual((self.source / "view/oaf/dashboard.htm").read_text(), "stock")

    def test_incompatible_template_stops_source_build_unless_an_apk_is_available(self):
        summary = self.root / "summary"
        failure = subprocess.CalledProcessError(1, ["node"])
        with patch.dict(os.environ, GITHUB_STEP_SUMMARY=str(summary)), patch.object(preflight, "check", side_effect=failure):
            self.receipt.write_text(json.dumps({"sources": {"oaf": {"assets": {"appfilter": {}}}}}))
            with redirect_stdout(StringIO()) as failed, self.assertRaises(subprocess.CalledProcessError):
                preflight.main(self.root)
            self.assertIn("::error::", failed.getvalue())
            self.assertIn("编译前停止", summary.read_text(encoding="utf-8"))
            self.receipt.write_text(json.dumps({"sources": {"oaf": {"assets": {"luci-app-oaf": {}}}}}))
            with redirect_stdout(StringIO()) as output:
                preflight.main(self.root)
            self.assertIn("::warning::", output.getvalue())
            self.assertIn("独立 APK", summary.read_text(encoding="utf-8"))

    def test_workflow_runs_before_snapshot_and_compilation(self):
        workflow = (project / ".github/workflows/toolchain.yml").read_text(encoding="utf-8")
        steps = ["scripts/configure-firmware.sh", "lua5.1", "scripts/preflight-oaf.py",
                 "scripts/stage-state.sh pack source", "scripts/build-base-stage.sh"]
        offsets = [workflow.index(step) for step in steps]
        self.assertEqual(offsets, sorted(offsets))


if __name__ == "__main__":
    unittest.main()
