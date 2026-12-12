import sys
import tempfile
import unittest
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import luci_fixes as fixes


class LuCIRepairs(unittest.TestCase):
    def test_fix_only_the_bark_server_validator(self):
        original = fixes.GUARD + "\n\t" + fixes.BAD + "\n}\n"
        patched = original.replace(fixes.BAD, fixes.GOOD)
        self.assertEqual(fixes.fix_bark(original), patched)
        self.assertEqual(fixes.fix_bark(patched), patched)
        rewritten = "function validate_bark_url(url) { return parse_url(url); }\n"
        self.assertEqual(fixes.fix_bark(rewritten), rewritten)
        for bad in (fixes.BAD, original * 2):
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

    def test_native_detection_requires_modules_and_all_integrations(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            modules = root / "usr/lib/lua/luci/model/oaf"
            modules.mkdir(parents=True)
            controller = ("luci.model.oaf.rates .dashboard(resp_obj.data) .active(resp_obj.data, limit) "
                          ".names(resp_obj.data.users) .hourly(resp_obj.data) .history(resp_obj.data)")
            args = [controller, ".names({resp_obj.data}) .users(resp_obj.data.list)",
                    "flow.wan_bytes function renderWanTraffic( function fetchActiveUsers()",
                    "getAllUsersData(cur_page) 2000"]
            self.assertFalse(fixes.upstream_ready(root, *args))
            for name in ("rates.lua", "traffic.lua"):
                (modules / name).touch()
            self.assertTrue(fixes.upstream_ready(root, *args))
            for i in range(len(args)):
                changed = args.copy()
                changed[i] = "unverified"
                self.assertFalse(fixes.upstream_ready(root, *changed))


if __name__ == "__main__":
    unittest.main()
