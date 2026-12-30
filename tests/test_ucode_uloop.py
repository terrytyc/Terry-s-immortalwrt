from pathlib import Path
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
import ucode_uloop as fix


SOURCE = """static uc_value_t *
uc_uloop_task(uc_vm_t *vm, size_t nargs)
{
	uc_value_t *res, *cbs, *p;
	cbs = ucv_array_new(NULL);
	ucv_array_set(cbs, 0, ucv_get(output_cb));
	ucv_array_set(cbs, 1, ucv_get(input_cb));
	ucv_resource_value_set(task->cb.obj, 1, ucv_get(cbs));

	ok_return(task->cb.obj);
}
"""


class TaskRepair(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.root = Path(temp.name)
        self.source = self.root / "uloop.c"
        self.marker = self.root / "staging_dir/target-x86_64_musl/pkginfo" / fix.MARKER

    def test_target_prepare_hook_is_installed_once(self):
        recipe = self.root / "Makefile"
        recipe.write_text("$(eval $(call BuildPackage,libucode))\n$(eval $(call HostBuild))\n")
        fix.install(self.root)
        fix.install(self.root)
        self.assertEqual(recipe.read_text().count("Hooks/Prepare/Post += Terry/UloopTask"), 1)
        self.assertLess(recipe.read_text().index("Hooks/Prepare/Post"), recipe.read_text().index("BuildPackage"))
        self.assertEqual((self.root / "ucode_uloop.py").read_bytes(), Path(fix.__file__).read_bytes())
        recipe.write_text("unknown\n")
        with self.assertRaises(ValueError):
            fix.install(self.root)

    def test_transfer_array_once_keep_both_callback_references(self):
        self.source.write_text(SOURCE)
        upstream = SOURCE.replace("ucv_get(cbs)", "cbs")
        for _ in range(2):
            fix.repair(self.source, self.marker)
            self.assertTrue(fix.backported(self.root))
            self.assertEqual(self.source.read_text().replace(f" /* backport {fix.COMMIT} */", ""), upstream)
        for text in (upstream, upstream.replace("\n}", "\n\nfail:\n\terr_return(err);\n}")):
            self.source.write_text(text)
            fix.repair(self.source, self.marker)
            self.assertFalse(fix.backported(self.root))
            self.assertEqual(self.source.read_text(), text)

    def test_unrecognised_ownership_or_receipt_stops_packaging(self):
        for text in (SOURCE * 2, SOURCE.replace("input_cb", "other"),
                     SOURCE.replace("ok_return", "ucv_put(cbs);\n\tok_return")):
            self.source.write_text(text)
            with self.assertRaises(ValueError):
                fix.repair(self.source, self.marker)
            self.assertEqual(self.source.read_text(), text)
        self.assertFalse(self.marker.exists())
        with self.assertRaises(ValueError):
            fix.backported(self.root)
        self.marker.parent.mkdir(parents=True)
        self.marker.write_text("unknown")
        with self.assertRaises(ValueError):
            fix.backported(self.root)


if __name__ == "__main__":
    unittest.main()
