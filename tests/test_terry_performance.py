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

    def test_online_without_l3_keeps_cake_and_retries_only_when_applying(self):
        lookup = FUNCTIONS[FUNCTIONS.index("wan_device() {"):FUNCTIONS.index("valid_rate() {")]
        self.exercise(lookup.replace("/sys/class/net", "net") + """
mkdir -p net/pppoe-wan
sleep() { [ "$1" = 1 ] && echo retry >> retries; }
ubus() {
    [ "$*" = "-t 2 call network.interface.wan status" ] || return 1
    echo query >> queries
    [ "$fault" != ubus ] || return 1
    echo snapshot
}
jsonfilter() {
    [ "$1 $2 $3" = "-s snapshot -e" ] || return 1
    case "$4" in
        '@.up') [ "$fault" != unknown ] || return 1
            if [ "$fault" = down ]; then echo false; else echo true; fi ;;
        '@.l3_device') case "$fault" in
            missing) return 1 ;;
            invalid) echo br-lan ;;
            gone) echo pppoe-old ;;
            retry) [ -e retries ] && echo pppoe-wan ;;
            *) echo pppoe-wan ;;
        esac ;;
    esac
}
requested_shape=cake
apply_settings
before=$writes/$calls
upload=120 requested_cc=bbr
for fault in missing invalid ubus gone unknown; do
    rm -f retries queries
    if apply_settings; then exit 1; fi
    [ "$managed" = 'pppoe-wan cake 110 0' ]
    [ "$before" = "$writes/$calls" ] && [ -s "$error_file" ]
    [ "$(wc -l < queries)" = 2 ]
    rm -f "$error_file" queries
    report_status > result
    grep -Fxq state=error result
    [ "$(wc -l < retries)" = 1 ]
    [ "$(wc -l < queries)" = 1 ]
done
rm -f retries
fault=retry
apply_settings
[ "$managed" = 'pppoe-wan cake 120 0' ]
[ "$current_cc" = bbr ]
fault=down
apply_settings
[ -z "$managed" ]
report_status > result
grep -Fxq state=pending result
""")

    def test_failed_shape_install_preserves_only_acquired_queues_for_retry(self):
        shape = (OVERLAY / "usr/libexec/terry-net-shape").read_text()
        self.exercise(shape + """
_shape_state=shape
_shape_index() { if [ "$1" = test ]; then echo "$wan_index"; else echo 10; fi; }
_shape_ifb() { [ "$ifidx" = 10 ] && [ -e ifb ]; }
modprobe() { :; }
mktemp() { [ ! -e blocked ] && command mktemp "$@"; }
mv() {
    if [ "$fault" = rename ] && [ "$2" = shape.next ]; then return 1; fi
    command mv "$@"
}
ip() {
    case "$*" in
        -V|'link set dev ifb-terry-net alias terry-net-shape:7 up') ;;
        'link add name ifb-terry-net type ifb') touch ifb ;;
        'link del dev ifb-terry-net type ifb') [ "$fault" != ifb ] && [ "$fault" != occupied ] && rm ifb ;;
        *) exit 90 ;;
    esac
}
tc() {
    case "$*" in
        -V) ;;
        'qdisc show dev test')
            [ "$fault" != read ] || [ ! -e uplink ] || return 1
            if [ -f uplink ]; then
                echo "qdisc $kind 7ea1: root bandwidth 110Mbit"
                if [ -e child ]; then echo "qdisc cake 7ea3: parent 7ea1:1"; fi
            else
                echo "qdisc noqueue 0: root refcnt 2"
            fi
            if [ -e ingress ]; then echo 'qdisc ingress ffff: parent ffff:fff1'; fi ;;
        'qdisc add dev test root handle 7ea1: cake '*)
            touch uplink
            if [ "$fault" = occupied ]; then touch blocked; return 1; fi
            if [ "$fault" = uplink ]; then touch blocked; fi ;;
        'qdisc del dev test root handle 7ea1:') [ "$fault" != uplink ] && rm uplink ;;
        'qdisc add dev ifb-terry-net root handle 7ea2: cake '*) [ "$fault" != ifb ] ;;
        'qdisc show dev ifb-terry-net') echo "qdisc noqueue 0: root refcnt 2" ;;
        'qdisc add dev test ingress')
            touch ingress
            if [ "$fault" = ingress ]; then touch blocked; fi ;;
        'filter add dev test '*)
            [ "$fault" = persist ] || return 1
            echo 'filter parent ffff: protocol all pref 32736 matchall chain 0 handle 0x7ea2' >filters
            echo ' action order 1: mirred (Egress Redirect to device ifb-terry-net)' >>filters
            touch blocked ;;
        'filter show dev test parent ffff:')
            [ "$fault" != filter ] || return 1
            [ ! -e filters ] || cat filters ;;
        'filter del dev test parent ffff: protocol all pref 32736 handle 0x7ea2 matchall') rm filters ;;
        'qdisc del dev test ingress') [ "$fault" != ingress ] && rm ingress ;;
        *) exit 91 ;;
    esac
}
for change in none redial external child; do
    wan_index=7 kind=cake fault=read
    if shape_apply test cake 110 0; then exit 1; fi
    grep -q ' uplink$' shape
    [ -f uplink ]
    if shape_clear; then exit 1; fi
    fault=
    case "$change" in
        redial) wan_index=8 ;;
        external) kind=tbf ;;
        child)
            touch child
            if shape_clear; then exit 1; fi
            [ -e shape ] && [ -e uplink ]
            rm child ;;
    esac
    shape_clear
    [ ! -e shape ]
    case "$change" in
        redial|external) [ -f uplink ]; rm uplink ;;
        *) [ ! -e uplink ] ;;
    esac
done

# Do not create the IFB if even the initial record cannot be written.
_shape_state=missing/shape
if shape_apply test cake 110 20 2>/dev/null; then exit 1; fi
[ ! -e ifb ]
_shape_state=shape

# State writes start failing immediately after a successful kernel change,
# and the first attempt to remove that queue fails too.
for fault in uplink ingress; do
    if shape_apply test cake 110 20; then exit 1; fi
    grep -q " $fault$" shape
    [ -f "$fault" ] && [ -f ifb ]
    rm blocked
    fault=
    shape_clear
    [ ! -e shape ] && [ ! -e ifb ] && [ ! -e uplink ] && [ ! -e ingress ]
done

# A failed final rename leaves the prepared receipt for the next clear.
# For upload-only limits, this is the only evidence of the live qdisc.
for limit in 0 20; do
    fault=rename device=test requested_shape=off
    if shape_apply test cake 110 "$limit"; then exit 1; fi
    if shape_clear; then exit 1; fi
    fault=
    report_status >result
    grep -Fxq state=error result
    grep -Eq '^error=.*整形.*未完成' result
    grep -q ' uplink$' shape.next
    [ -e uplink ]
    if [ "$limit" = 0 ]; then [ ! -e shape ]; else [ -e ifb ]; fi
    shape_clear
    [ ! -e uplink ] && [ ! -e ifb ] && [ ! -e shape ] && [ ! -e shape.next ]
done

# A competing qdisc appears before add. Even with writes and IFB cleanup
# blocked, recovery must not assume ownership of the other service's queue.
fault=occupied
if shape_apply test cake 110 20; then exit 1; fi
grep -q ' ifb-only$' shape
[ ! -e shape.next ]
fault=
rm blocked
shape_clear
[ -e uplink ] && [ ! -e ifb ] && [ ! -e shape ]
rm uplink

# A failed IFB setup never acquired the uplink or ingress queues.
wan_index=7 kind=cake fault=ifb
if shape_apply test cake 110 20; then exit 1; fi
[ -f ifb ]
grep -q ' ifb-only$' shape
touch uplink ingress
fault=
shape_clear
[ ! -e shape ] && [ ! -e ifb ] && [ -f uplink ] && [ -f ingress ]
rm uplink ingress

# Failure between adding ingress and installing the redirect.
fault=filter
if shape_apply test cake 110 20; then exit 1; fi
grep -q ' ingress$' shape
[ -e uplink ] && [ -e ingress ] && [ -e ifb ]
fault=
shape_clear
[ ! -e shape ] && [ ! -e uplink ] && [ ! -e ingress ] && [ ! -e ifb ]

# The redirect exists, but both its receipt and immediate rollback failed.
fault=persist
if shape_apply test cake 110 20; then exit 1; fi
grep -q ' ingress$' shape
[ -s filters ] && [ -e uplink ] && [ -e ifb ]
if shape_clear; then exit 1; fi
rm blocked
shape_clear
[ ! -e shape ] && [ ! -e uplink ] && [ ! -e ingress ] && [ ! -e ifb ] && [ ! -e filters ]
shape_apply test cake 110 0
[ "$(shape_status)" = 'test cake 110 0' ]
shape_clear
[ ! -e shape ] && [ ! -e uplink ]
""")

    def test_new_ifb_retries_index_and_recovers_only_a_confirmed_device(self):
        shape = (OVERLAY / "usr/libexec/terry-net-shape").read_text().replace("/sys/class/net/", "./links/")
        self.exercise(shape + """
_shape_state=shape
mkdir -p links/test
echo 7 >links/test/ifindex
modprobe() { :; }
cat() {
    if [ "$1" = "./links/ifb-terry-net/ifindex" ] && [ -e once ]; then
        rm once
        return 1
    fi
    command cat "$@"
}
ip() {
    case "$*" in
        -V) ;;
        'link add name ifb-terry-net type ifb')
            mkdir links/ifb-terry-net
            if [ -e once ]; then echo 10 >links/ifb-terry-net/ifindex; fi ;;
        'link set dev ifb-terry-net alias terry-net-shape:7 up')
            echo terry-net-shape:7 >links/ifb-terry-net/ifalias ;;
        'link del dev ifb-terry-net type ifb') rm -r links/ifb-terry-net ;;
        *) exit 90 ;;
    esac
}
tc() {
    case "$*" in
        -V) ;;
        'qdisc show dev test'|'qdisc show dev ifb-terry-net') echo 'qdisc noqueue 0: root refcnt 2' ;;
        'qdisc add dev ifb-terry-net root handle 7ea2: cake '*) touch reached; return 1 ;;
        *) exit 91 ;;
    esac
}
touch once
if shape_apply test cake 0 20; then exit 1; fi
[ -e reached ] && [ ! -e links/ifb-terry-net ] && [ ! -e shape ]
rm reached
if shape_apply test cake 0 20; then exit 1; fi
grep -q ' ifb-new$' shape
if shape_clear; then exit 1; fi
[ ! -e reached ] && [ -e shape ] && [ -d links/ifb-terry-net ]
echo 10 >links/ifb-terry-net/ifindex
echo foreign >links/ifb-terry-net/ifalias
if shape_clear; then exit 1; fi
[ -d links/ifb-terry-net ] && [ -e shape ]
echo terry-net-shape:7 >links/ifb-terry-net/ifalias
shape_clear
[ ! -e shape ] && [ ! -e links/ifb-terry-net ]
""")

    def test_shape_cleanup_distinguishes_unreadable_interfaces_from_removed_ones(self):
        shape = (OVERLAY / "usr/libexec/terry-net-shape").read_text().replace("/sys/class/net/", "./links/")
        self.exercise(shape + """
_shape_state=shape
tc() {
    case "$*" in
        'qdisc show dev test') echo 'qdisc cake 7ea1: root bandwidth 110Mbit' ;;
        'qdisc del dev test root handle 7ea1:') rm uplink ;;
        'qdisc show dev ifb-terry-net') echo 'qdisc cake 7ea2: root bandwidth 20Mbit' ;;
        *) exit 90 ;;
    esac
}
ip() { [ "$*" = 'link del dev ifb-terry-net type ifb' ] && rm ifb; }
mkdir -p links/test links/ifb-terry-net
touch uplink ifb
echo 'test cake 110 20 7 10 uplink' >shape
if shape_clear; then exit 1; fi
[ -e shape ] && [ -e uplink ] && [ -e ifb ]
echo invalid >links/test/ifindex
if shape_clear; then exit 1; fi
[ -e shape ] && [ -e uplink ]
echo 7 >links/test/ifindex
if shape_clear; then exit 1; fi
grep -q ' ifb-only$' shape
[ ! -e uplink ] && [ -e ifb ]
touch uplink
echo 10 >links/ifb-terry-net/ifindex
if shape_clear; then exit 1; fi
[ -e shape ] && [ -e ifb ]
echo terry-net-shape:7 >links/ifb-terry-net/ifalias
shape_clear
[ ! -e shape ] && [ ! -e ifb ] && [ -e uplink ]

# A disappeared WAN has no queue to remove. Ignore a replaced IFB.
rm links/test/ifindex
rmdir links/test
touch ifb
echo 11 >links/ifb-terry-net/ifindex
echo 'test cake 110 20 7 10 uplink' >shape
shape_clear
[ ! -e shape ] && [ -e uplink ] && [ -e ifb ]
""")

    def test_shape_cleanup_resumes_own_ingress_without_deleting_foreign_queues(self):
        shape = (OVERLAY / "usr/libexec/terry-net-shape").read_text()
        self.exercise(shape + """
_shape_state=shape
_shape_index() { echo "$wan_index"; }
_shape_ifb() { [ "$ifidx" = 10 ] && [ -e ifb ]; }
ip() { [ "$*" = 'link del dev ifb-terry-net type ifb' ] && rm ifb; }
tc() {
    case "$*" in
        'qdisc show dev test') [ ! -f ingress ] || echo 'qdisc ingress ffff: parent ffff:fff1' ;;
        'qdisc show dev ifb-terry-net') echo 'qdisc cake 7ea2: root bandwidth 20Mbit' ;;
        'filter show dev test parent ffff:') cat filters ;;
        'filter del dev test parent ffff: protocol all pref 32736 handle 0x7ea2 matchall')
            [ -s filters ] && : >filters ;;
        'qdisc del dev test ingress')
            [ "$reject" != ingress ] && rm ingress ;;
        *) exit 90 ;;
    esac
}
setup() {
    wan_index=7 reject=ingress
    touch ifb ingress
    echo 'test cake 0 20 7 10 -/20Mbit' >shape
    echo 'filter parent ffff: protocol all pref 32736 matchall chain 0 handle 0x7ea2' >filters
    echo ' action order 1: mirred (Egress Redirect to device ifb-terry-net)' >>filters
}
for change in none filter redial; do
    setup
    if shape_clear; then exit 1; fi
    [ -e ifb ] && [ -e ingress ] && [ ! -s filters ]
    grep -q ' detaching$' shape
    reject=
    case "$change" in
        filter) echo 'filter pref 123' >filters ;;
        redial) wan_index=9 ;;
    esac
    shape_clear
    [ ! -e shape ] && [ ! -e ifb ]
    if [ "$change" = none ]; then [ ! -e ingress ]; else [ -e ingress ]; fi
done
for action in 'Egress Mirror' 'Ingress Redirect' 'additional'; do
    setup
    reject=
    _shape_redirect "$(cat filters)"
    if [ "$action" = additional ]; then
        echo ' action order 2: gact action drop' >>filters
    else
        sed -i "s/Egress Redirect/$action/" filters
    fi
    if _shape_redirect "$(cat filters)"; then exit 1; fi
    if shape_clear; then exit 1; fi
    [ -e shape ] && [ -e ingress ] && [ -s filters ] && [ -e ifb ]
done
setup
reject=
: >filters
shape_clear
[ -e ingress ]
setup
reject=
sed -i 's/32736/32735/' filters
if shape_clear; then exit 1; fi
[ -e ingress ] && [ -s filters ] && [ -e ifb ]
setup
reject=
sed -i 's/ifb-terry-net/ifb-other/' filters
if shape_clear; then exit 1; fi
[ -e ingress ] && [ -s filters ] && [ -e ifb ]
# A different rule pointing to our IFB cannot prove ownership of the handle.
echo 'filter parent ffff: protocol all pref 32737 matchall handle 0x7ea3' >>filters
echo ' action order 1: mirred (Egress Redirect to device ifb-terry-net)' >>filters
echo 'test cake 0 20 7 10 ingress' >shape
if shape_clear; then exit 1; fi
[ -e shape ] && [ -e ingress ] && [ -s filters ] && [ -e ifb ]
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

    def test_external_tcp_and_queue_changes_warn_without_overwriting_or_hiding_shaping(self):
        self.exercise("""
requested_cc=bbr requested_q=fq requested_shape=cake
apply_settings
before="$writes/$calls"
report_status | grep -Fxq warning=
current_cc=cubic
report_status > result
grep -Eq '^warning=.*TCP.*bbr' result
! grep -Eq '^warning=.*全局默认队列' result
current_q=fq_codel
report_status > result
grep -Eq '^warning=.*TCP.*bbr.*全局默认队列.*fq' result
grep -Fxq state=active result
grep -Fxq error= result
grep -Fxq congestion=cubic result
grep -Fxq qdisc=fq_codel result
[ "$current_cc/$current_q" = cubic/fq_codel ]
current_cc=bbr
report_status > result
grep -Eq '^warning=全局默认队列.*fq' result
current_q=fq
report_status | grep -Fxq warning=
[ "$writes/$calls" = "$before" ]
""")

    def test_disabled_shaping_detects_pending_clear_without_modifying_queue(self):
        self.exercise("""
requested_shape=cake
apply_settings
before="$writes/$calls"
requested_shape=off
report_status > result
grep -Fxq state=active result
grep -Fxq shaper=cake result
grep -Fxq error= result
grep -Eq '^warning=.*整形.*关闭' result
current_cc=reno
report_status > result
grep -Eq '^warning=.*TCP.*整形.*关闭' result
[ "$writes/$calls" = "$before" ] && [ "$managed" = "pppoe-wan cake 110 0" ]
apply_settings
report_status > result
grep -Fxq state=off result
grep -Fxq warning= result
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
