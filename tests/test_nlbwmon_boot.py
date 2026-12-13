"""Exercise the early nlbwmon workaround without touching host modules or services."""

import os
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


INIT = Path(__file__).resolve().parents[1] / "files/etc/init.d/terry_nlbwmon"
SERVICE = INIT.read_text(encoding="utf-8")
SHELL = [os.environ["BUSYBOX"], "ash"] if os.environ.get("BUSYBOX") else ["sh"]
PACKAGE = "P:kmod-nft-fullcone\nV:6.12.103.2023.05.17~07d93b62-r3\n"
RELEASE = "DISTRIB_ID=ImmortalWrt\nDISTRIB_RELEASE=25.12.2\nDISTRIB_TARGET=x86/64\n"

# Redirect all fixture paths and rename the commands even inside command -v.
# A missing mock must never resolve to a host module loader or system service.
ISOLATED = re.sub(r"/(etc|lib|proc|sys)/", r"./\1/", SERVICE)
ISOLATED = re.sub(r"\b(rmmod|modprobe|logger|pidof|uname|uci)\b", r"mock_\1", ISOLATED)
MOCKS = r"""
PATH=/nonexistent
export PATH
awk() { command -p awk "$@"; }
cat() { command -p cat "$@"; }
grep() { command -p grep "$@"; }
mock_uname() { [ "$*" = -r ] && echo "$kernel"; }
mock_uci() { [ "$*" = '-q get firewall.@defaults[0].fullcone' ] && echo "$fullcone"; }
mock_pidof() { [ "$*" = nlbwmon ] && [ "$running" = 1 ]; }
mock_logger() { echo "$*" >&2; }
mock_rmmod() { echo "remove $*"; return "$remove"; }
mock_modprobe() { echo "load $*"; return "$load"; }
kernel=6.12.103 fullcone=1 running=0 remove=0 load=0
"""


class NlbwmonBoot(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.write("etc/openwrt_release", RELEASE)
        self.write("etc/init.d/nlbwmon", "#!/bin/sh\nSTART=60\n")
        self.write("etc/rc.d/S60nlbwmon", "#!/bin/sh\nexit 99\n").chmod(0o755)
        self.write("lib/apk/db/installed", PACKAGE)
        self.write("lib/modules/6.12.103/nf_conntrack_netlink.ko", "")
        self.write("sys/module/nf_conntrack_netlink/refcnt", "0\n")
        self.write("proc/kallsyms", "00000000 T nf_conntrack_register_notifier\n")
        (self.root / "sys/module/nft_fullcone").mkdir()

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return path

    def exercise(self, setup="", status=0):
        script = MOCKS + ISOLATED + "\n" + setup + "\nboot\n"
        result = subprocess.run(SHELL, cwd=self.root, input=script.encode(), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, status, result.stderr.decode(errors="replace"))
        return result.stdout.decode().splitlines()

    def test_affected_boot_reloads_only_the_netlink_module_in_order(self):
        self.assertIn("\nSTART=59\n", SERVICE)
        self.assertNotRegex(SERVICE, r"(?m)^(?:start|start_service|reload)\(")
        self.assertEqual(self.exercise(), ["remove nf_conntrack_netlink", "load nf_conntrack_netlink"])

    def test_disabled_busy_running_or_missing_tools_skip_removal(self):
        for setting in ("fullcone=0", "running=1", "kernel=6.12.104",
                        "unset -f mock_modprobe", "unset -f mock_rmmod"):
            with self.subTest(setting=setting):
                self.assertEqual(self.exercise(setting), [])
        self.write("sys/module/nf_conntrack_netlink/refcnt", "1\n")
        self.assertEqual(self.exercise(), [])

    def test_fixed_unknown_or_already_patched_builds_skip_removal(self):
        for name, value in (
            ("etc/openwrt_release", RELEASE.replace("25.12.2", "25.12.3")),
            ("etc/openwrt_release", RELEASE.replace("ImmortalWrt", "OpenWrt")),
            ("etc/openwrt_release", RELEASE.replace("x86/64", "armsr/armv8")),
            ("lib/apk/db/installed", PACKAGE.replace("-r3", "-r4")),
            ("lib/apk/db/installed", PACKAGE + "\n" + PACKAGE),
            ("proc/kallsyms", "00000000 T nf_ct_expect_register_notifier\n"),
            ("etc/init.d/nlbwmon", "start_service() { modprobe nf_conntrack_netlink; }\n"),
        ):
            with self.subTest(name=name, value=value):
                path = self.root / name
                original = path.read_bytes()
                self.write(name, value)
                self.assertEqual(self.exercise(), [])
                path.write_bytes(original)

    def test_missing_prerequisite_leaves_modules_alone(self):
        for name in ("etc/rc.d/S60nlbwmon", "sys/module/nft_fullcone", "lib/apk/db/installed",
                     "lib/modules/6.12.103/nf_conntrack_netlink.ko", "proc/kallsyms",
                     "sys/module/nf_conntrack_netlink/refcnt"):
            with self.subTest(name=name):
                path = self.root / name
                hidden = path.rename(self.root / "hidden")
                self.assertEqual(self.exercise(), [])
                hidden.rename(path)

    def test_failed_removal_skips_load_and_failed_load_is_reported(self):
        self.assertEqual(self.exercise("remove=1"), ["remove nf_conntrack_netlink"])
        self.assertEqual(self.exercise("load=1", status=1),
                         ["remove nf_conntrack_netlink", "load nf_conntrack_netlink"])


if __name__ == "__main__":
    unittest.main()
