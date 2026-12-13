"""Check the image builder's shared LuCI file handling on an isolated tree."""

import os
from pathlib import Path
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from luci_patch_files import PatchSet


class PatchFiles(unittest.TestCase):
    def setUp(self):
        parent = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.root = parent / "root-x86"
        self.root.mkdir()
        self.view = self.root / "view"
        self.view.write_bytes(b"initial\r\n")
        self.helper = self.root / "lib" / "helper"
        self.updates = PatchSet(self.root)

    def test_new_files_permissions_and_idempotence(self):
        self.assertEqual(self.updates.read_text(self.view), "initial\n")
        self.updates.write(self.view, "updated\n")
        self.updates.write(self.helper, b"helper", 0o755)
        self.updates.commit()
        self.assertEqual(self.helper.read_bytes(), b"helper")
        self.assertEqual(self.view.read_bytes(), b"updated\n")
        if os.name != "nt":
            self.assertEqual(self.helper.stat().st_mode & 0o7777, 0o755)
            self.assertEqual(self.view.stat().st_mode & 0o7777, 0o644)
        rerun = PatchSet(self.root)
        rerun.write(self.view, "updated\n")
        rerun.write(self.helper, b"helper", 0o755)
        with patch("os.replace") as replace:
            rerun.commit()
            replace.assert_not_called()

    def test_missing_inputs_conflicting_edits_and_path_escape(self):
        with self.assertRaises(FileNotFoundError):
            self.updates.read_bytes(self.helper)
        for bad in (self.root.parent / "outside", self.root / ".." / "outside", self.root):
            with self.subTest(path=bad), self.assertRaises(ValueError):
                self.updates.write(bad, "bad")
        self.updates.write(self.view, "update")
        with self.assertRaises(ValueError):
            self.updates.write(self.view, "duplicate")
        self.helper.parent.mkdir()
        self.helper.write_bytes(b"someone else")
        with self.assertRaises(RuntimeError):
            self.updates.commit()
        self.assertEqual(self.view.read_bytes(), b"initial\r\n")
        self.assertEqual(self.helper.read_bytes(), b"someone else")

    def test_links_inside_and_outside_image(self):
        self.helper.parent.mkdir()
        try:
            self.helper.symlink_to(self.view)
        except OSError as exc:
            self.skipTest(f"Symlink creation unavailable: {exc}")
        with self.assertRaises(ValueError):
            self.updates.read_bytes(self.helper)
        outside = self.root / "external"
        outside.symlink_to(self.root.parent, target_is_directory=True)
        with self.assertRaises(ValueError):
            self.updates.write(outside / "escape", "bad")
        alias = self.root / "internal"
        alias.symlink_to(self.helper.parent, target_is_directory=True)
        self.updates.write(alias / "file", "inside")
        self.updates.commit()
        self.assertEqual((self.helper.parent / "file").read_bytes(), b"inside")

    def test_hard_linked_input_does_not_mutate_cached_tree(self):
        cache = self.root.parent / "cache"
        os.link(self.view, cache)
        self.updates.write(self.view, "new")
        self.updates.commit()
        self.assertEqual(self.view.read_bytes(), b"new")
        self.assertEqual(cache.read_bytes(), b"initial\r\n")

    def test_late_failure_rolls_back_and_preserves_concurrent_edits(self):
        last = self.root / "last"
        replace = os.replace

        def fail_last(src, dest):
            if dest == last:
                if concurrent:
                    self.helper.write_bytes(b"other")
                raise OSError("simulated disk error")
            replace(src, dest)

        for concurrent in (False, True):
            with self.subTest(concurrent=concurrent):
                updates = PatchSet(self.root)
                updates.write(self.view, "new view")
                updates.write(self.helper, "new helper", 0o755)
                updates.write(last, "last")
                with patch("os.replace", fail_last), self.assertRaises(RuntimeError if concurrent else OSError):
                    updates.commit()
                self.assertEqual(self.view.read_bytes(), b"initial\r\n")
                self.assertFalse(last.exists())
                if concurrent:
                    self.assertEqual(self.helper.read_bytes(), b"other")
                else:
                    self.assertFalse(self.helper.exists())
                self.assertEqual({p.name for p in self.root.iterdir()}, {"view", "lib"})


if __name__ == "__main__":
    unittest.main()
