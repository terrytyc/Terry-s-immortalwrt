"""Restore a synthetic profile inside a temporary tree with a mock UCI backend."""

import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import unittest


SCRIPT = Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/restore/usr/libexec/terry-restore-files"
TRIM = "20 4 * * 3 [ -x /usr/sbin/fstrim ] && /usr/sbin/fstrim -v / 2>&1 | /usr/bin/logger -t fstrim # terry-weekly-fstrim\n"
ICONS = Path("www/luci-static/resources/oaf/app_icons")
SCHEDULE = "etc/luci-app-adguardhome-core/schedule"
MANAGER = "usr/share/luci-app-adguardhome/core-manager.sh"

# The mock accepts the quoted forms from UCI show as input to UCI batch.
# It must never see a credential in argv. Only synthetic data is used.
MOCK = r"""
logger() { echo "$*" >> warnings; }
chown() {
    [ "$1" = 0:853 ] && [ -f "$2" ] || exit 83
    case "$2" in etc/AdGuardHome/AdGuardHome.yaml.*) echo "$1" > yaml-owner ;; *) exit 84 ;; esac
}
crontab() {
    [ "$1" = -c ] && [ "$2" = "$ROOT/etc/crontabs" ] || exit 77
    cp "$3" etc/crontabs/root
}
uci() (
    dir=etc/config
    case "$*" in *mock-*) exit 70 ;; esac
    while [ "$#" -gt 0 ]; do
        case "$1" in
            -q) shift ;;
            -c) dir=$2; shift 2 ;;
            -C|-t) shift 2 ;;
            *) break ;;
        esac
    done
    net="$dir/network"
    case "$1" in
        export) ! grep -q INVALID "$dir/$2" ;;
        show)
            case "$2" in
                network) printf 'network.@device[0]=device\n'; [ "$FAIL" != bridge ] || echo 'network.other=device' ;;
                network.wan.username|network.wan.password)
                    value=$(uci -q get "$2") || exit 1
                    printf "%s='" "$2"
                    printf '%s' "$value" | sed "s/'/'\\\\''/g"
                    printf "'\n"
                    ;;
                *) exit 78 ;;
            esac ;;
        batch)
            while IFS= read -r record; do
                case "$record" in
                    "set network.wan.username="*|"set network.wan.password="*) printf '%s\n' "${record#set }" >> "$net" ;;
                    *) exit 81 ;;
                esac
            done ;;
        get)
            case "$2" in
                network.wan.device) echo eth0 ;;
                network.wan.proto) [ "$FAIL" != wan ] && echo pppoe || echo static ;;
                network.lan.device|network.*.name) echo br-lan ;;
                network.*.type) echo bridge ;;
                network.*.bridge_empty) [ "$FAIL" != empty ] && echo 1 || echo 0 ;;
                network.*.ports)
                    awk '/^port=/{ print substr($0,6) }' "$net" | awk 'NR>1{printf " "} {printf "%s",$0} END{if(!NR)exit 1;print ""}' ;;
                network.wan.username|network.wan.password)
                    if [ "$dir" != etc/config ]; then
                        grep -q "^$2=" "$net" || exit 1
                        [ "$FAIL" != readback ] || exit 1
                    fi
                    # The integrated first-boot mock records committed set commands.
                    sed 's/^set //' etc/config/network | grep "^$2=" | cut -d= -f2- ;;
                aghmanager.config.enabled) grep -q disabled "$dir/aghmanager" && echo 0 || echo 1 ;;
                *) exit 79 ;;
            esac ;;
        delete) sed -i '/^port=/d' "$net" ;;
        add_list) echo "port=${2#*=}" >> "$net" ;;
        commit) [ "$dir" != etc/config ] && [ "$FAIL" != commit ] ;;
        *) exit 80 ;;
    esac
)
"""


def sandbox():
    script = SCRIPT.read_text().replace("\ncd /\n", '\ncd "$ROOT"\n')
    if "\ncd /\n" in script:
        raise AssertionError("unexpected absolute destination")
    return MOCK + re.sub(r'(?<![\w$])/(etc|tmp|sys)/', r'$ROOT/\1/', script)


class RestoreFiles(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.stage = self.root / "etc/terry-restore.pending"
        for folder in ("etc/config", "etc/rc.d", "etc/crontabs", "sys/class/net/eth0",
                       "tmp/.uci", "usr/share/luci-app-adguardhome", "bin"):
            (self.root / folder).mkdir(parents=True, exist_ok=True)
        self.busybox = shutil.which(os.environ.get("BUSYBOX", "busybox"))
        for cmd in ("awk", "cat", "chmod", "cmp", "cp", "cut", "find", "grep", "mkdir", "mktemp",
                    "mv", "readlink", "rm", "rmdir", "sed"):
            (self.root / "bin" / cmd).symlink_to(self.busybox)
        manager = self.root / MANAGER
        manager.write_text('echo "$1 $3" >> etc/crontabs/root\n')
        self.cron = self.root / "etc/crontabs/root"
        self.cron.write_text("existing\nold # terry-weekly-fstrim\n")
        self.link = self.root / "etc/rc.d/S99sing-box"
        self.link.symlink_to("../init.d/sing-box")
        self.network = self.root / "etc/config/network"
        self.original = "network.wan.username= mock-user \nnetwork.wan.password=mock-'literal$var\n"
        self.network.write_text(self.original)
        self.profile = "config interface wan\nport=eth1\nport=eth2\nport=eth3\nport=eth4.50\n"
        self.add("etc/config/network", self.profile)
        for name in ("passwall", "uhttpd", "dhcp", "firewall", "acme", "aghmanager"):
            self.add("etc/config/" + name, "config section disabled\n")
            (self.root / "etc/config" / name).write_text("factory\n")
        self.add("etc/config/arpbind", "\n")
        self.add("etc/crontabs/root", TRIM)
        self.add(SCHEDULE, "auto_update 04:10\n")
        self.add("etc/hosts", "synthetic\n")
        self.add("usr/bin/pushbot/api/ipv4.list", "example\n")
        self.add("etc/AdGuardHome/AdGuardHome.yaml", "config\n")
        self.add(ICONS / "1001.png", "first icon")
        self.add(ICONS / "default.png", "second icon")
        self.add("domain", "test.invalid")
        self.add("running", "worker")
        (self.root / "sys/class/net/eth2").mkdir()
        (self.root / "sys/class/net/eth2.7").mkdir()

    def add(self, relative, content):
        path = self.stage / relative
        path.parent.mkdir(parents=True, exist_ok=True)
        path.write_text(content)

    def execute(self, fail="", success=True):
        # All destinations are relative to the synthetic root. The program is
        # run with no host service tools on PATH, not even the real crontab.
        result = subprocess.run([self.busybox, "ash", "-s", str(self.stage)], cwd=self.root,
                                input=sandbox().encode(), capture_output=True, timeout=8,
                                env={"PATH": str(self.root / "bin"), "ROOT": str(self.root), "FAIL": fail})
        self.assertEqual(result.stdout + result.stderr, b"")
        self.assertEqual(result.returncode == 0, success, fail)
        self.assertFalse(list((self.root / "tmp").glob("terry-restore.*")))
        if not success:
            self.assertEqual(self.network.read_text(), self.original)
            self.assertEqual((self.root / "etc/config/dhcp").read_text(), "factory\n")
            self.assertTrue(self.link.is_symlink())

    def test_merged_network_deferred_services_and_scheduled_jobs(self):
        self.execute()
        merged = self.network.read_text()
        self.assertIn("port=eth2\nport=eth4.50\n", merged)
        for old in ("eth1", "eth3", "eth2.7"):
            self.assertNotIn(old, merged)
        self.assertIn("network.wan.username=' mock-user '", merged)
        self.assertIn(r"network.wan.password='mock-'\''literal$var'", merged)
        self.assertEqual((self.stage / "etc/config/network").read_text(), self.profile)
        self.assertEqual(self.network.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.cron.read_text(), "existing\nauto_update 04:10\n" + TRIM)
        self.assertFalse(self.link.is_symlink())
        for name in ("passwall", "uhttpd"):
            self.assertEqual((self.root / "etc/config" / name).read_text(), "factory\n")
            self.assertEqual((self.stage / "etc/config" / name).read_text(), "config section disabled\n")
        self.assertEqual((self.root / "etc/config/arpbind").read_text(), "\n")
        self.assertEqual((self.stage / "running").read_text(), "worker")
        self.assertEqual((self.root / ICONS / "default.png").stat().st_mode & 0o777, 0o644)
        self.assertEqual((self.root / ICONS / "1001.png").read_text(), "first icon")
        self.assertEqual((self.root / "usr/bin/pushbot/api/ipv4.list").stat().st_mode & 0o777, 0o644)
        self.assertEqual((self.root / "etc/AdGuardHome").stat().st_mode & 0o777, 0o700)
        self.assertEqual((self.root / "etc/AdGuardHome/AdGuardHome.yaml").stat().st_mode & 0o777, 0o640)
        self.assertEqual((self.root / "yaml-owner").read_text(), "0:853\n")

    def test_pushbot_lists_installed_as_executable_by_package_are_data(self):
        lists = ["usr/bin/pushbot/api/" + name for name in ("ipv4.list", "ip_blacklist")]
        for path in lists:
            self.add(path, "restored")
            installed = self.root / path
            installed.parent.mkdir(parents=True, exist_ok=True)
            installed.write_text("factory")
            installed.chmod(0o755)
        self.execute()
        for path in lists:
            self.assertEqual((self.root / path).read_text(), "restored")
            self.assertEqual((self.root / path).stat().st_mode & 0o777, 0o644)

    def test_comment_only_optional_packages_are_kept(self):
        names = ("arpbind", "msd_lite", "omcproxy")
        comments = " # disabled\n\n\t# config example\n"
        for name in names:
            self.add("etc/config/" + name, comments)
        self.execute()
        for name in names:
            self.assertEqual((self.root / "etc/config" / name).read_text(), comments)

    def test_existing_trim_and_unrelated_links_are_preserved(self):
        self.cron.write_text("0 1 * * 3 /usr/sbin/fstrim /\n")
        self.link.unlink()
        self.link.symlink_to("../init.d/other")
        self.execute()
        self.assertEqual(self.cron.read_text(), "0 1 * * 3 /usr/sbin/fstrim /\nauto_update 04:10\n")
        self.assertTrue(self.link.is_symlink())

    def test_missing_trim_and_icons_preserve_existing_files(self):
        (self.stage / "etc/crontabs/root").unlink()
        shutil.rmtree(self.stage / ICONS)
        (self.root / ICONS).mkdir(parents=True)
        default = self.root / ICONS / "default.png"
        default.write_bytes(b"factory")
        previous = self.cron.read_text()
        self.execute()
        self.assertEqual(default.read_bytes(), b"factory")
        self.assertEqual(self.cron.read_text(), previous + "auto_update 04:10\n")

    def test_absent_policy_keeps_manager_default(self):
        (self.stage / SCHEDULE).unlink()
        self.execute()
        self.assertEqual(self.cron.read_text(), "existing\n" + TRIM)
        self.assertFalse((self.root / "warnings").exists())

    def test_disabled_policy_uses_manager_and_does_not_copy_record(self):
        self.add(SCHEDULE, "auto_off 17:12\n")
        (self.root / MANAGER).write_text(
            '[ "$#" = 3 ] && [ "$1" = auto_off ] && [ -z "$2" ] && [ "$3" = 17:12 ] || exit 1\n'
            'echo yes > disabled\n')
        self.execute()
        self.assertTrue((self.root / "disabled").exists())
        self.assertFalse((self.root / SCHEDULE).exists())
        self.assertEqual(self.cron.read_text(), "existing\n" + TRIM)

    def test_manager_failure_warns_and_keeps_restoring(self):
        (self.root / MANAGER).write_text('echo fixture-detail >&2; exit 75\n')
        self.execute()
        self.assertEqual(self.cron.read_text(), "existing\n" + TRIM)
        self.assertFalse(self.link.is_symlink())
        warning = (self.root / "warnings").read_text()
        self.assertIn("AdGuard Home schedule", warning)
        self.assertNotIn("fixture-detail", warning)

    def test_unsafe_manager_or_disabled_marker_is_rejected(self):
        manager = self.root / MANAGER
        manager.unlink()
        manager.symlink_to(self.root / "etc/hosts")
        self.execute(success=False)
        manager.unlink()
        marker = (self.root / SCHEDULE).with_name("no-auto")
        marker.parent.mkdir()
        marker.symlink_to(self.network)
        self.execute(success=False)

    def test_remaining_profile_files_and_full_icon_set(self):
        for name in ("autoreboot", "ddns", "dropbear", "fwx", "irqbalance", "luci", "nlbwmon",
                     "pushbot", "system", "terry_performance", "ttyd", "upnpd", "vlmcsd", "watchcat"):
            self.add("etc/config/" + name, "config section\n")
        for name in ("msd_lite", "omcproxy"):
            self.add("etc/config/" + name, "\n")
        for path in ("etc/fwxd/feature.bin", "etc/passwall/rules/domains_excluded", "etc/sysupgrade.conf",
                     "usr/bin/pushbot/api/ip_blacklist"):
            self.add(path, "sample")
        for number in range(1002, 1556):
            self.add(ICONS / f"{number}.png", "icon")
        self.execute()
        self.assertEqual(len(list((self.root / ICONS).glob("*.png"))), 556)
        self.assertEqual((self.root / "etc/fwxd/feature.bin").read_text(), "sample")
        self.assertEqual((self.root / "etc/config/ddns").stat().st_mode & 0o777, 0o600)

    def test_invalid_files_stop_before_network_writes(self):
        for name, invalid in (("etc/config/passwall", "config INVALID"), ("etc/config/aghmanager", "config enabled"),
                              ("etc/config/arpbind", "# disabled\noption bad 'value'\n"),
                              ("etc/config/dhcp", "# comment only\n"),
                              ("etc/config/firewall", "\n"),
                              (SCHEDULE, "auto_update 25:00\n"), (SCHEDULE, "auto_off 10:00\nextra\n"),
                              ("etc/crontabs/root", TRIM + "another line\n"),
                              ("etc/crontabs/root", TRIM.replace("fstrim -v", "other -v"))):
            with self.subTest(name=name):
                original = (self.stage / name).read_text()
                self.add(name, invalid)
                self.execute(success=False)
                self.add(name, original)

    def test_no_links_or_unexpected_files(self):
        for name in ("etc/passwall/rules/etc/fwxd/example", "etc/fwxd/" + "x"*64):
            self.add(name, "x")
            self.execute(success=False)
            (self.stage / name).unlink()
        for path in (self.stage / "etc/shadow", self.stage / "usr/bin/pushbot/api/other",
                     self.stage / ICONS / "1.svg", self.stage / ICONS / "a1.png", self.stage / ICONS / "1234567890123.png"):
            path.touch()
            self.execute(success=False)
            path.unlink()
        for path in (self.root / "usr/bin", self.root / "www", self.stage / "etc/config/other"):
            path.symlink_to(self.root / "tmp")
            self.execute(success=False)
            path.unlink()
        name = self.root / "etc/config/passwall"
        name.unlink()
        name.symlink_to(self.network)
        self.execute(success=False)

    def test_uci_failures_are_fatal(self):
        for issue in ("bridge", "wan", "commit", "readback"):
            with self.subTest(issue=issue):
                self.execute(issue, success=False)
        (self.root / "tmp/.uci/network").write_text("pending")
        self.execute(success=False)

    def test_single_nic_requires_bridge_empty(self):
        self.add("etc/config/network", "config interface wan\nport=eth1\n")
        (self.root / "sys/class/net/eth2").rmdir()
        self.execute("empty", success=False)
        self.execute()
        self.assertNotIn("port=", self.network.read_text())
