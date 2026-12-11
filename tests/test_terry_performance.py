"""Exercise the OpenWrt service without modifying host networking or UCI."""

import json
from pathlib import Path
import re
import subprocess
import tempfile
import unittest


ROOT = Path(__file__).resolve().parents[1]
OVERLAY = ROOT / "files"
HELPER = (OVERLAY / "usr/libexec/terry-net-performance").read_text(encoding="utf-8")
# Only load the helper's functions. Every kernel, network and UCI operation is simulated.
FUNCTIONS = re.sub(r"^[ \t]*\. /.*$", "", HELPER.split('\ncase "$1" in\n')[0], flags=re.M)
MOCKS = r"""
error_file=./last-error
current_cc=cubic current_q=fq_codel available="reno cubic bbr"
requested_cc=cubic requested_q=fq_codel requested_shape=off upload=110 download=0
device=pppoe-wan managed='' calls=0 writes=0
logger() { :; }
config_load() { [ "$1" = terry_performance ]; }
config_get() {
    case "$3" in
        TYPE) kind=settings ;; congestion) cc=$requested_cc ;; qdisc) queue=$requested_q ;;
        shaper) mode=$requested_shape ;; upload) up=$upload ;; download) down=$download ;;
        *) exit 90 ;;
    esac
}
wan_device() { echo "$device"; }
sysctl() {
    case "$1 $2" in
        "-n $cc_key") echo "$current_cc" ;;
        "-n $queue_key") echo "$current_q" ;;
        "-n net.ipv4.tcp_available_congestion_control") echo "$available" ;;
        "-qw $cc_key="*) current_cc=${2#*=}; writes=$((writes+1));;
        "-qw $queue_key="*) [ "$reject_q" != "${2#*=}" ] || return 1
            current_q=${2#*=}; writes=$((writes+1));;
        *) exit 91 ;;
    esac
}
shape_status() { [ -n "$managed" ] && echo "$managed"; }
shape_clear() { managed=''; }
shape_apply() {
    calls=$((calls+1))
    managed=''
    if [ "$2" = "$reject_shape" ]; then shape_error='conflict'; return 1; fi
    managed="$*"
}
tc() { echo "qdisc noqueue 0: root refcnt 2"; }
json_init() { :; }
json_add_string() { echo "$1=$2"; }
json_add_int() { echo "$1=$2"; }
json_dump() { :; }
"""


class Performance(unittest.TestCase):
    def exercise(self, script):
        with tempfile.TemporaryDirectory() as tmp:
            subprocess.run(["sh", "-e"], input=(FUNCTIONS + MOCKS + script).encode(), cwd=tmp, check=True)

    def test_defaults_only_report_live_state(self):
        self.exercise("""
apply_settings
[ "$writes/$calls" = 0/0 ]
report_status > result
grep -Fxq state=off result
grep -Fxq root=noqueue result
grep -Fxq congestion=cubic result
grep -Fxq qdisc=fq_codel result
""")

    def test_wan_reconnect_reset_and_one_direction_limits(self):
        self.exercise("""
requested_cc=bbr requested_q=fq requested_shape=cake device=''
apply_settings
[ "$current_cc/$current_q/$calls" = bbr/fq/0 ]
report_status | grep -Fxq state=pending
device=pppoe-wan
apply_settings
[ "$managed" = "pppoe-wan cake 110 0" ]
report_status | grep -Fxq state=active
device=''
apply_settings
[ -z "$managed" ]
device=wan2 upload=0 download=300
apply_settings
[ "$managed" = "wan2 cake 0 300" ]
requested_shape=off requested_cc=cubic requested_q=fq_codel
apply_settings
[ "$current_cc/$current_q/$managed" = cubic/fq_codel/ ]
""")

    def test_unsupported_or_invalid_settings_never_touch_networking(self):
        self.exercise("""
requested_cc=bbr available="reno cubic bbr2"
if apply_settings; then exit 1; fi
requested_cc=cubic requested_q=invalid
if apply_settings; then exit 1; fi
requested_q=fq requested_shape=cake
for upload in -2 100001 00 01 garbage 0 '10;echo' 1.2; do
    if apply_settings; then exit 1; fi
done
[ "$writes/$calls" = 0/0 ]
report_status | grep -Fxq state=error
""")

    def test_live_rollback_and_retry(self):
        self.exercise("""
requested_cc=bbr requested_q=fq requested_shape=cake
reject_q=fq
if apply_settings; then exit 1; fi
[ "$current_cc/$current_q/$calls" = cubic/fq_codel/0 ]
reject_q=''
managed="pppoe-wan htb 80 0" reject_shape=cake
if apply_settings; then exit 1; fi
[ "$current_cc/$current_q" = cubic/fq_codel ]
[ "$managed" = "pppoe-wan htb 80 0" ]
report_status > result
grep -Fxq error=conflict result
grep -Fxq shaper=htb result
reject_shape=''
apply_settings
[ "$managed" = "pppoe-wan cake 110 0" ] && [ ! -e "$error_file" ]
""")

    def test_menu_acl_and_rpc_are_scoped(self):
        menu = json.loads((OVERLAY / "usr/share/luci/menu.d/luci-app-terry-performance.json").read_bytes())
        item = menu["admin/network/terry-performance"]
        self.assertTrue((OVERLAY / "www/luci-static/resources/view" / (item["action"]["path"] + ".js")).is_file())
        acl = json.loads((OVERLAY / "usr/share/rpcd/acl.d/luci-app-terry-performance.json").read_bytes())
        access = acl[item["depends"]["acl"][0]]
        self.assertEqual(access["write"], {"uci": ["terry_performance"]})
        self.assertEqual(access["read"]["ubus"], {"luci.terry_performance": ["status"]})
        plugin = OVERLAY / "usr/libexec/rpcd/luci.terry_performance"
        self.assertEqual(json.loads(subprocess.check_output(["sh", plugin, "list"])), {"status": {}})
        self.assertNotEqual(subprocess.run(["sh", plugin, "call", "apply"]).returncode, 0)


if __name__ == "__main__":
    unittest.main()
