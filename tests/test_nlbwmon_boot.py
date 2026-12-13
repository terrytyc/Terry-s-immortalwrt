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
MODULE = "lib/modules/6.12.103/nf_conntrack_netlink.ko"
RELOAD = ["remove nf_conntrack_netlink", "load nf_conntrack_netlink"]
FALLBACK = [*RELOAD, f"fallback ./{MODULE}"]

# Redirect all fixture paths and rename the commands even inside command -v.
# A missing mock must never resolve to a host module loader or system service.
ISOLATED = re.sub(r"/(etc|lib|proc|sys)/", r"./\1/", SERVICE)
ISOLATED = re.sub(r"\b(rmmod|modprobe|insmod|logger|pidof|uname|uci)\b", r"mock_\1", ISOLATED)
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
mock_rmmod() {
    echo "remove $*"
    [ "$remove" = 0 ] || return 1
    command -p mv ./sys/module/nf_conntrack_netlink ./unloaded || exit 91
}
mock_load() {
    case "$1" in
        fail) return 1 ;;
        noop) return 0 ;;
    esac
    command -p mv ./unloaded ./sys/module/nf_conntrack_netlink || exit 92
    [ "$1" != race ]
}
mock_modprobe() { echo "load $*"; mock_load "$load"; }
mock_insmod() { echo "fallback $*"; mock_load "$fallback"; }
kernel=6.12.103 fullcone=1 running=0 remove=0 load=ok fallback=ok
"""


class NlbwmonBoot(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.write("etc/openwrt_release", RELEASE)
        self.write("etc/init.d/nlbwmon", "#!/bin/sh\nSTART=60\n")
        self.write("etc/rc.d/S60nlbwmon", "#!/bin/sh\nexit 99\n").chmod(0o755)
        self.write("lib/apk/db/installed", PACKAGE)
        self.write(MODULE, "fixture")
        self.write("sys/module/nf_conntrack_netlink/refcnt", "0\n")
        self.write("proc/kallsyms", "00000000 T nf_conntrack_register_notifier\n")
        (self.root / "sys/module/nft_fullcone").mkdir()

    def write(self, name, content):
        path = self.root / name
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content, encoding="utf-8", newline="\n")
        return path

    def exercise(self, setup="", status=0):
        self.assertNotRegex(ISOLATED, r"\b(?:rmmod|modprobe|insmod)\b")
        script = MOCKS + ISOLATED + "\n" + setup + "\nboot\n"
        result = subprocess.run(SHELL, cwd=self.root, input=script.encode(), capture_output=True, timeout=10)
        self.assertEqual(result.returncode, status, result.stderr.decode(errors="replace"))
        return result.stdout.decode().splitlines()

    def test_affected_boot_reloads_only_the_netlink_module_in_order(self):
        self.assertIn("\nSTART=59\n", SERVICE)
        self.assertNotRegex(SERVICE, r"(?m)^(?:start|start_service|reload)\(")
        self.assertEqual(self.exercise(), RELOAD)

    def test_disabled_busy_running_or_missing_tools_skip_removal(self):
        for setting in ("fullcone=0", "running=1", "kernel=6.12.104",
                        "unset -f mock_modprobe", "unset -f mock_insmod", "unset -f mock_rmmod"):
            with self.subTest(setting=setting):
                self.assertEqual(self.exercise(setting), [])
        self.write("sys/module/nf_conntrack_netlink/refcnt", "1\n")
        self.assertEqual(self.exercise(), [])

    def test_explicit_module_policy_is_respected(self):
        for policy in ("blacklist nf_conntrack_netlink", "  options nf-conntrack-netlink foo=1"):
            self.write("etc/modules.conf", policy + "\n")
            self.assertEqual(self.exercise(), [])
        self.write("etc/modules.conf", "# blacklist nf_conntrack_netlink\noptions nf_conntrack foo=1\n")
        self.assertEqual(self.exercise(), RELOAD)

    def test_fixed_unknown_or_already_patched_builds_skip_removal(self):
        for name, value in (
            ("etc/openwrt_release", RELEASE.replace("25.12.2", "25.12.3")),
            ("etc/openwrt_release", RELEASE.replace("ImmortalWrt", "OpenWrt")),
            ("etc/openwrt_release", RELEASE.replace("x86/64", "armsr/armv8")),
            ("lib/apk/db/installed", PACKAGE.replace("-r3", "-r4")),
            ("lib/apk/db/installed", PACKAGE + "\n" + PACKAGE),
            (MODULE, ""),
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
                     MODULE, "proc/kallsyms",
                     "sys/module/nf_conntrack_netlink/refcnt"):
            with self.subTest(name=name):
                path = self.root / name
                hidden = path.rename(self.root / "hidden")
                self.assertEqual(self.exercise(), [])
                hidden.rename(path)

    def test_failed_removal_or_concurrent_reload_does_not_trigger_fallback(self):
        self.assertEqual(self.exercise("remove=1"), ["remove nf_conntrack_netlink"])
        self.assertEqual(self.exercise("load=race"), RELOAD)

    def test_missing_module_after_modprobe_uses_only_the_verified_path(self):
        for mode in ("fail", "noop"):
            self.assertEqual(self.exercise("load=" + mode), FALLBACK)
            self.assertTrue((self.root / "sys/module/nf_conntrack_netlink").is_dir())

    def test_both_loaders_failed(self):
        self.assertEqual(self.exercise("load=fail fallback=fail", status=1), FALLBACK)

    def test_no_module_despite_loader_success_is_a_failure(self):
        self.assertEqual(self.exercise("load=noop fallback=noop", status=1), FALLBACK)


if __name__ == "__main__":
    unittest.main()
