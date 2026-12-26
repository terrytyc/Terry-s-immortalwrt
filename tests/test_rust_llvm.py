from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "scripts"))
from rust_llvm import tune


RECIPE = """TARGET_CONFIGURE_ARGS = --target=x86_64
HOST_CONFIGURE_ARGS = \\
\t--build=x86_64 \\
\t--bootstrap-cache-path=cache \\
{options}\t$(TARGET_CONFIGURE_ARGS)

HostBuild = CAPTURED := $(HOST_CONFIGURE_ARGS)
$(eval $(call HostBuild))
show:
\t@echo $(CAPTURED)
"""
FLAGS = ["--set=llvm.targets=X86", "--set=llvm.link-jobs=1"]


class RustLLVM(unittest.TestCase):
    def setUp(self):
        temp = self.enterContext(tempfile.TemporaryDirectory())
        self.recipe = Path(temp) / "Makefile"

    def test_independent_of_download_policy(self):
        for policy in ("false", "true", None):
            with self.subTest(policy=policy):
                option = f"\t--set=llvm.download-ci-llvm={policy} \\\n" if policy else ""
                before = RECIPE.format(options=option)
                self.recipe.write_text(before)
                tune(self.recipe)
                tune(self.recipe)
                expected = before.replace(" \\\n\t$(TARGET_CONFIGURE_ARGS)",
                                          " " + " ".join(FLAGS) + " \\\n\t$(TARGET_CONFIGURE_ARGS)")
                self.assertEqual(self.recipe.read_text(), expected)

    @unittest.skipUnless(shutil.which("make"), "GNU make required")
    def test_host_build_receives_each_option_once(self):
        for existing in ("--set=llvm.targets=all", "--set=llvm.link-jobs=4", " ".join(FLAGS)):
            with self.subTest(existing=existing):
                self.recipe.write_text(RECIPE.format(options=f"\t{existing} \\\n"))
                tune(self.recipe)
                args = subprocess.check_output(["make", "-s", "show"], cwd=self.recipe.parent, text=True)
                self.assertCountEqual(args.split(), ["--build=x86_64", "--bootstrap-cache-path=cache",
                                                     "--target=x86_64", *FLAGS])

    def test_ambiguous_recipe_is_left_intact(self):
        source = RECIPE.format(options="")
        for text in ("", source * 2, source.replace("$(TARGET_CONFIGURE_ARGS)", "$(OTHER)"),
                     RECIPE.format(options="\t--set=llvm.targets=A --set=llvm.targets=B \\\n")):
            self.recipe.write_text(text)
            with self.assertRaises(ValueError):
                tune(self.recipe)
            self.assertEqual(self.recipe.read_text(), text)
