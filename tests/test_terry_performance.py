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
buffer_file=./buffers
printf '4096\t16384\t4194304\n' > tcp_wmem
printf '4096\t131072\t16777216\n' > tcp_rmem
echo 212992 > wmem_default
echo 212992 > rmem_default
echo 7340032 > wmem_max
echo 8388608 > rmem_max
request_default_send=auto request_default_receive=auto
request_max_send=auto request_max_receive=auto
current_cc=cubic current_q=fq_codel available="reno cubic bbr"
requested_cc=cubic requested_q=fq_codel requested_shape=off upload=110 download=0
device=pppoe-wan managed='' calls=0 writes=0
logger() { :; }
config_load() { [ "$1" = terry_performance ]; }
config_get() {
    case "$3" in
        TYPE) kind=settings ;; congestion) cc=$requested_cc ;; qdisc) queue=$requested_q ;;
        tcp_wmem) send=${request_send:-$4} ;; tcp_rmem) receive=${request_receive:-$4} ;;
        wmem_default) default_send=${request_default_send:-$4} ;;
        rmem_default) default_receive=${request_default_receive:-$4} ;;
        wmem_max) max_send=${request_max_send:-$4} ;;
        rmem_max) max_receive=${request_max_receive:-$4} ;;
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
        "-n net.ipv4.tcp_wmem"|"-n net.ipv4.tcp_rmem"|"-n net.core.wmem_default"|"-n net.core.rmem_default"|"-n net.core.wmem_max"|"-n net.core.rmem_max")
            [ "$reject_read" != "${2##*.}" ] || return 1
            cat "${2##*.}" ;;
        "-qw $cc_key="*) current_cc=${2#*=}; writes=$((writes+1));;
        "-qw $queue_key="*) [ "$reject_q" != "${2#*=}" ] || return 1
            current_q=${2#*=}; writes=$((writes+1));;
        "-qw net.ipv4.tcp_wmem="*|"-qw net.ipv4.tcp_rmem="*|"-qw net.core.wmem_default="*|"-qw net.core.rmem_default="*|"-qw net.core.wmem_max="*|"-qw net.core.rmem_max="*)
            key=${2%%=*}; key=${key##*.}
            [ "$key" != "$reject_buffer" ] || return 1
            printf '%s\n' "${2#*=}" > "$key"
            writes=$((writes+1));;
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

    def test_firmware_and_missing_tcp_limits_default_to_32_mib_both_ways(self):
        config = (OVERLAY / "etc/config/terry_performance").read_text(encoding="utf-8")
        self.assertEqual(dict(re.findall(r"option (tcp_[wr]mem) '([^']+)'", config)),
                         {"tcp_wmem": "32", "tcp_rmem": "32"})
        self.exercise("""
echo '4096 131072 8388608' > tcp_rmem
apply_settings
apply_settings
[ "$writes/$calls" = 2/0 ]
report_status > result
grep -Fxq state=off result
grep -Fxq root=noqueue result
grep -Fxq congestion=cubic result
grep -Fxq qdisc=fq_codel result
grep -Fxq tcp_wmem=33554432 result
grep -Fxq tcp_rmem=33554432 result
[ "$(read_buffer tcp_wmem)" = '4096 16384 33554432' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 33554432' ]
request_send=auto request_receive=auto
apply_settings
[ "$(read_buffer tcp_wmem)" = '4096 16384 4194304' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 8388608' ]
[ ! -e "$buffer_file" ]
""")

    def test_socket_defaults_and_migration_of_live_two_field_state(self):
        config = (OVERLAY / "etc/config/terry_performance").read_text(encoding="utf-8")
        self.assertEqual(dict(re.findall(r"option ([wr]mem_default) '([^']+)'", config)),
                         {"wmem_default": "max", "rmem_default": "max"})
        self.exercise("""
unset request_default_send request_default_receive
request_send=6 request_receive=16
echo '4096 16384 6291456' > tcp_wmem
echo '4194304:6291456 8388608:16777216' > "$buffer_file"
apply_settings
apply_settings
[ "$writes" = 2 ]
[ "$(cat "$buffer_file")" = '4194304:6291456 8388608:16777216 212992:7340032 212992:8388608 - -' ]
report_status > result
grep -Fxq state=off result
grep -Fxq wmem_default=7340032 result
grep -Fxq rmem_default=8388608 result
request_send=auto request_receive=auto
apply_settings
[ "$(read_buffer tcp_wmem)" = '4096 16384 4194304' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 8388608' ]
[ "$(cat "$buffer_file")" = '- - 212992:7340032 212992:8388608 - -' ]
request_default_send=auto
apply_settings
[ "$(cat wmem_default)" = 212992 ]
[ "$(cat "$buffer_file")" = '- - - 212992:8388608 - -' ]
request_default_receive=auto
apply_settings
[ "$(cat rmem_default)" = 212992 ]
[ ! -e "$buffer_file" ]
""")

    def test_missing_core_limits_default_to_32_mib_and_migrate_four_field_state(self):
        config = (OVERLAY / "etc/config/terry_performance").read_text(encoding="utf-8")
        self.assertEqual(dict(re.findall(r"option ([wr]mem_max) '([^']+)'", config)),
                         {"wmem_max": "32", "rmem_max": "32"})
        self.exercise("""
unset request_max_send request_max_receive request_default_send request_default_receive
echo '4096 16384 6291456' > tcp_wmem
echo 7340032 > wmem_default
echo 8388608 > rmem_default
echo '4194304:6291456 8388608:16777216 180224:7340032 212992:8388608' > "$buffer_file"
apply_settings
apply_settings
[ "$writes" = 6 ]
[ "$(cat "$buffer_file")" = '4194304:33554432 8388608:33554432 180224:33554432 212992:33554432 7340032:33554432 8388608:33554432' ]
report_status > result
grep -Fxq state=off result
for key in tcp_wmem tcp_rmem wmem_max rmem_max wmem_default rmem_default; do
    grep -Fxq "$key=33554432" result
done
request_max_send=auto request_max_receive=auto
apply_settings
[ "$(cat wmem_max)/$(cat rmem_max)" = 7340032/8388608 ]
[ "$(cat wmem_default)/$(cat rmem_default)" = 7340032/8388608 ]
request_send=auto request_receive=auto request_default_send=auto request_default_receive=auto
apply_settings
[ "$(read_buffer tcp_wmem)" = '4096 16384 4194304' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 8388608' ]
[ "$(cat wmem_default)/$(cat rmem_default)" = 180224/212992 ]
[ ! -e "$buffer_file" ]
""")

    def test_max_uses_planned_limits_and_auto_preserves_external_overrides(self):
        self.exercise("""
request_send=auto request_receive=auto
request_default_send=max request_default_receive=max
request_max_send=24 request_max_receive=48
apply_settings
[ "$(cat wmem_max)/$(cat rmem_max)" = 25165824/50331648 ]
[ "$(cat wmem_default)/$(cat rmem_default)" = 25165824/50331648 ]
request_max_send=2 request_max_receive=64
apply_settings
[ "$(cat wmem_default)/$(cat rmem_default)" = 2097152/67108864 ]
echo 3500000 > wmem_max
echo 7100000 > rmem_max
before=$writes
report_status > result
grep -Fxq state=error result
grep -Fxq wmem_max=3500000 result
grep -Fxq rmem_max=7100000 result
[ "$writes" = "$before" ]
request_max_send=auto
apply_settings
[ "$(cat wmem_max)/$(cat rmem_max)" = 3500000/67108864 ]
[ "$(cat wmem_default)/$(cat rmem_default)" = 3500000/67108864 ]
request_max_receive=auto
apply_settings
[ "$(cat rmem_max)/$(cat rmem_default)" = 7100000/7100000 ]
request_default_send=auto request_default_receive=auto
apply_settings
[ "$(cat wmem_default)/$(cat rmem_default)" = 212992/212992 ]
[ ! -e "$buffer_file" ]
""")

    def test_socket_max_tracks_live_byte_limits_and_restores_original_values(self):
        self.exercise("""
request_send=auto request_receive=auto
echo 180224 > wmem_default
request_default_send=max request_default_receive=2048
apply_settings
[ "$(cat wmem_default)/$(cat rmem_default)" = 7340032/2097152 ]
echo 3500000 > wmem_max
before=$writes
report_status > result
grep -Fxq state=error result
[ "$writes" = "$before" ]
apply_settings
[ "$(cat wmem_default)/$(cat rmem_default)" = 3500000/2097152 ]
request_default_send=1024 request_default_receive=max
apply_settings
[ "$(cat wmem_default)/$(cat rmem_default)" = 1048576/8388608 ]
echo 7100000 > rmem_max
report_status > result
grep -Fxq state=error result
request_default_send=max
apply_settings
report_status > result
grep -Fxq state=off result
grep -Fxq wmem_default=3500000 result
grep -Fxq rmem_default=7100000 result
request_default_send=auto request_default_receive=auto
apply_settings
[ "$(cat wmem_default)/$(cat rmem_default)" = 180224/212992 ]
[ ! -e "$buffer_file" ]
""")

    def test_unreadable_socket_max_fails_before_any_writes(self):
        self.exercise("""
requested_cc=bbr requested_q=fq requested_shape=cake
request_default_send=max request_default_receive=max
for reject_read in wmem_max rmem_max; do
    if apply_settings; then exit 1; fi
    [ "$writes/$calls" = 0/0 ]
    [ ! -e "$buffer_file" ]
done
""")

    def test_socket_choices_are_kib_and_each_direction_restores_independently(self):
        self.exercise("""
request_send=auto request_receive=auto
echo 163840 > wmem_default
# Include legacy values retained for existing UCI configurations.
for mib in 1 2 4 6 8 12 16 24 32 48 64 128; do
    request_max_send=$mib request_max_receive=$mib
    size=$((mib * 1024))
    request_default_send=$size request_default_receive=$size
    apply_settings
    [ "$(cat wmem_default)" = "$((size * 1024))" ]
    [ "$(cat rmem_default)" = "$((size * 1024))" ]
    [ "$(cat wmem_max)" = "$((mib * 1048576))" ]
    [ "$(cat rmem_max)" = "$((mib * 1048576))" ]
    before=$writes
    apply_settings
    report_status > result
    [ "$writes" = "$before" ]
    grep -Fxq wmem_default=$((size * 1024)) result
    grep -Fxq rmem_default=$((size * 1024)) result
    grep -Fxq wmem_max=$((mib * 1048576)) result
    grep -Fxq rmem_max=$((mib * 1048576)) result
    grep -Fxq state=off result
done
request_default_send=auto request_max_send=auto
apply_settings
[ "$(cat wmem_default)" = 163840 ]
[ "$(cat rmem_default)" = 134217728 ]
[ "$(cat wmem_max)/$(cat rmem_max)" = 7340032/134217728 ]
request_default_receive=auto request_max_receive=auto
apply_settings
[ "$(cat rmem_default)" = 212992 ]
[ "$(cat rmem_max)" = 8388608 ]
[ ! -e "$buffer_file" ]
[ "$(read_buffer tcp_wmem)" = '4096 16384 4194304' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 16777216' ]
""")

    def test_socket_status_is_read_only_and_auto_respects_external_changes(self):
        self.exercise("""
request_send=auto request_receive=auto
request_default_send=1024 request_default_receive=2048
apply_settings
saved=$(cat "$buffer_file")
echo 350000 > wmem_default
echo 700000 > rmem_default
report_status > result
grep -Fxq state=error result
grep -Fxq wmem_default=350000 result
grep -Fxq rmem_default=700000 result
[ "$(cat "$buffer_file")" = "$saved" ]
[ "$(cat wmem_default)" = 350000 ]
[ "$(cat rmem_default)" = 700000 ]
request_default_send=auto
apply_settings
[ "$(cat wmem_default)" = 350000 ]
[ "$(cat rmem_default)" = 2097152 ]
request_default_receive=auto
apply_settings
[ "$(cat rmem_default)" = 700000 ]
[ ! -e "$buffer_file" ]
report_status > result
grep -Fxq state=off result
""")

    def test_socket_validation_rejects_bad_values_before_any_write(self):
        self.exercise("""
requested_cc=bbr requested_q=fq requested_shape=cake
request_max_send=128 request_max_receive=128
for invalid in 0 1 2 0256 256 512 768 3072 10240 131071 131073 2.0 2048KiB '1024 2048' '2048;echo'; do
    request_default_send=$invalid request_default_receive=auto
    if apply_settings; then exit 1; fi
    request_default_send=auto request_default_receive=$invalid
    if apply_settings; then exit 1; fi
done
request_default_send=1024 request_default_receive=2048 reject_read=rmem_default
if apply_settings; then exit 1; fi
[ "$writes/$calls" = 0/0 ]
[ ! -e "$buffer_file" ]
""")

    def test_fixed_socket_defaults_must_fit_each_effective_limit_before_writes(self):
        self.exercise("""
requested_cc=bbr requested_q=fq requested_shape=cake
request_max_send=4 request_max_receive=16
request_default_send=6144 request_default_receive=max
if apply_settings; then exit 1; fi
request_max_send=24 request_max_receive=1
request_default_send=max request_default_receive=2048
if apply_settings; then exit 1; fi
request_max_send=auto request_max_receive=auto
request_default_send=8192 request_default_receive=1024
if apply_settings; then exit 1; fi
request_default_send=1024 request_default_receive=12288
if apply_settings; then exit 1; fi
[ "$writes/$calls" = 0/0 ]
[ ! -e "$buffer_file" ]
request_max_receive=12
apply_settings
[ "$(cat wmem_default)/$(cat rmem_default)" = 1048576/12582912 ]
[ "$(cat wmem_max)/$(cat rmem_max)" = 7340032/12582912 ]
saved=$(cat "$buffer_file")
before=$writes
request_max_receive=auto
if apply_settings; then exit 1; fi
[ "$writes" = "$before" ]
[ "$(cat "$buffer_file")" = "$saved" ]
""")

    def test_controlled_core_limits_report_mismatch_independently_of_socket_defaults(self):
        self.exercise("""
request_send=auto request_receive=auto
request_max_send=16 request_max_receive=12
apply_settings
saved=$(cat "$buffer_file")
for limit in wmem_max rmem_max; do
    echo 8000000 > "$limit"
    before=$writes
    report_status > result
    grep -Fxq state=error result
    grep -Fxq "$limit=8000000" result
    [ "$writes" = "$before" ]
    apply_settings
    report_status > result
    grep -Fxq state=off result
done
[ "$(cat "$buffer_file")" != "$saved" ]
request_max_send=auto request_max_receive=auto
apply_settings
[ "$(cat wmem_max)/$(cat rmem_max)" = 8000000/8000000 ]
[ ! -e "$buffer_file" ]
""")

    def test_failed_socket_write_and_late_failure_restore_all_buffers_and_state(self):
        self.exercise("""
request_default_receive=2048
apply_settings
saved=$(cat "$buffer_file")
requested_cc=bbr requested_q=fq requested_shape=cake
request_send=48 request_receive=64 request_default_send=max request_default_receive=4096
request_max_send=24 request_max_receive=16
for failure in wmem_max rmem_max wmem_default rmem_default shaper; do
    reject_buffer='' reject_shape=''
    case "$failure" in shaper) reject_shape=cake ;; *) reject_buffer=$failure ;; esac
    if apply_settings; then exit 1; fi
    [ "$current_cc/$current_q/$managed" = cubic/fq_codel/ ]
    [ "$(read_buffer tcp_wmem)" = '4096 16384 33554432' ]
    [ "$(read_buffer tcp_rmem)" = '4096 131072 33554432' ]
    [ "$(cat wmem_default)" = 212992 ]
    [ "$(cat rmem_default)" = 2097152 ]
    [ "$(cat wmem_max)/$(cat rmem_max)" = 7340032/8388608 ]
    [ "$(cat "$buffer_file")" = "$saved" ]
    report_status > result
    grep -Fxq state=error result
done
reject_shape=''
apply_settings
[ "$(read_buffer tcp_wmem)" = '4096 16384 50331648' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 67108864' ]
[ "$(cat wmem_default)" = 25165824 ]
[ "$(cat rmem_default)" = 4194304 ]
[ "$(cat wmem_max)/$(cat rmem_max)" = 25165824/16777216 ]
[ "$managed" = 'pppoe-wan cake 110 0' ]
[ ! -e "$error_file" ]
""")

    def test_buffers_preserve_minimum_initial_and_restore_each_direction(self):
        self.exercise("""
requested_cc=bbr requested_q=fq requested_shape=cake
check_pair() {
    request_send=$1 request_receive=$2
    apply_settings
    [ "$(read_buffer tcp_wmem)" = "4096 16384 $((request_send * 1048576))" ]
    [ "$(read_buffer tcp_rmem)" = "4096 131072 $((request_receive * 1048576))" ]
    [ "$managed" = 'pppoe-wan cake 110 0' ]
    before=$writes
    apply_settings
    [ "$writes" = "$before" ]
    report_status > result
    grep -Fxq state=active result
    grep -Fxq tcp_wmem=$((request_send * 1048576)) result
    grep -Fxq tcp_rmem=$((request_receive * 1048576)) result
}
for send_size in 4 6 16 32; do
    for receive_size in 32 16 6 4; do
        check_pair "$send_size" "$receive_size"
    done
done
check_pair 8 64
check_pair 12 48
check_pair 24 12
check_pair 48 8
check_pair 64 24
check_pair 1 2
check_pair 2 1
check_pair 128 32
check_pair 64 128
check_pair 32 4
request_send=auto device=''
apply_settings
[ "$(read_buffer tcp_wmem)" = '4096 16384 4194304' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 4194304' ]
request_receive=auto
apply_settings
[ "$(read_buffer tcp_rmem)" = '4096 131072 16777216' ]
[ ! -e "$buffer_file" ]
""")

    def test_explicit_auto_tracks_external_changes(self):
        self.exercise("""
request_send=auto request_receive=auto
echo '8192 32768 7777777' > tcp_wmem
echo '4096 131072 8388608' > tcp_rmem
apply_settings
[ "$writes" = 0 ]
[ ! -e "$buffer_file" ]
request_send=32
apply_settings
echo '8192 65536 8888888' > tcp_wmem
report_status | grep -Fxq state=error
apply_settings
request_send=auto
apply_settings
[ "$(read_buffer tcp_wmem)" = '8192 65536 8888888' ]
request_send=6
apply_settings
echo '4096 32768 9999999' > tcp_wmem
request_send=auto
apply_settings
[ "$(read_buffer tcp_wmem)" = '4096 32768 9999999' ]
""")

    def test_buffer_validation_and_rollback(self):
        self.exercise("""
requested_cc=bbr requested_q=fq requested_shape=cake
for invalid in 0 3 04 7 10 20 40 63 65 127 129 256 max 6.0 32m '4;echo' '4 6'; do
    request_send=$invalid request_receive=auto
    if apply_settings; then exit 1; fi
    request_send=auto request_receive=$invalid
    if apply_settings; then exit 1; fi
    request_receive=auto request_max_send=$invalid
    if apply_settings; then exit 1; fi
    request_max_send=auto request_max_receive=$invalid
    if apply_settings; then exit 1; fi
    request_max_receive=auto
done
request_send=6 request_receive=4
echo '4096 8388608 16777216' > tcp_rmem
if apply_settings; then exit 1; fi
[ "$writes/$calls" = 0/0 ]
echo '4096 131072 16777216' > tcp_rmem
reject_buffer=tcp_rmem
if apply_settings; then exit 1; fi
[ "$current_cc/$current_q/$calls" = cubic/fq_codel/0 ]
[ "$(read_buffer tcp_wmem)" = '4096 16384 4194304' ]
[ ! -e "$buffer_file" ]
reject_buffer='' reject_shape=cake
if apply_settings; then exit 1; fi
[ "$(read_buffer tcp_wmem)" = '4096 16384 4194304' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 16777216' ]
reject_shape=''
apply_settings
request_send=32 request_receive=32 reject_buffer=tcp_rmem
if apply_settings; then exit 1; fi
[ "$(read_buffer tcp_wmem)" = '4096 16384 6291456' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 4194304' ]
reject_buffer='' request_send=auto request_receive=auto
apply_settings
[ "$(read_buffer tcp_wmem)" = '4096 16384 4194304' ]
[ "$(read_buffer tcp_rmem)" = '4096 131072 16777216' ]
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
