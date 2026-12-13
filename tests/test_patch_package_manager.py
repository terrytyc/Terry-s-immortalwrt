"""Check the package-manager upgrade helper, ACL and batch preflight offline."""

import importlib.util
import json
from pathlib import Path
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
SPEC = importlib.util.spec_from_file_location("package_manager", SCRIPTS / "patch-package-manager.py")
manager = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manager)

HELPER = "\tinstall|update|upgrade|remove)\n\t;;\nlist-installed|list-available|update\n"
ACL = """{
    "luci-app-package-manager": {
        "read": {"file": {
\t\t\t\t"/usr/libexec/package-manager-call list-available": [ "exec" ],
            "unrelated": ["read"]
        }},
        "write": {"file": {"unrelated": ["write"]}}
    }
}
"""


class PackageManager(unittest.TestCase):
    def test_helper_is_idempotent_and_rejects_existing_implementation(self):
        patched = manager.patch_helper(HELPER)
        self.assertEqual(manager.patch_helper(patched), patched)
        self.assertEqual(patched.count(manager.PLAN), 1)
        for text in (HELPER + HELPER, "  list-upgradable )\n" + HELPER, patched + "list-upgradable)\n"):
            with self.assertRaises(ValueError):
                manager.patch_helper(text)

    def test_read_acl_is_unique_and_preserves_equivalent_formats(self):
        patched = manager.patch_acl(ACL)
        expected = json.loads(ACL)
        expected["luci-app-package-manager"]["read"]["file"]["/" + manager.HELPER + " list-upgradable"] = ["exec"]
        self.assertEqual(json.loads(patched), expected)
        for existing in (patched, json.dumps(expected), patched.replace('[ "exec" ]', '["exec"]')):
            self.assertEqual(manager.patch_acl(existing), existing)
        duplicate = patched.replace('"unrelated": ["read"]',
                                    '"/usr/libexec/package-manager-call list-upgradable": ["exec"]')
        for ambiguous in (duplicate, patched.replace('[ "exec" ]', '[ "write" ]')):
            with self.assertRaises(ValueError):
                manager.patch_acl(ambiguous)

    def test_unknown_view_leaves_helper_and_acl_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initial = {manager.HELPER: HELPER, manager.ACL: ACL, manager.VIEW: "unknown layout"}
            for rel, text in initial.items():
                path = root / rel
                path.parent.mkdir(parents=True)
                path.write_bytes(text.encode())
            with self.assertRaises(ValueError):
                manager.patch_root(root)
            for rel, text in initial.items():
                self.assertEqual((root / rel).read_bytes(), text.encode())


if __name__ == "__main__":
    unittest.main()
