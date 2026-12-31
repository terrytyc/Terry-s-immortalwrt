"""Exercise the real ash worker only against a private, inert filesystem."""
import datetime
import os
from pathlib import Path
import re
import shutil
import subprocess
import tempfile
import time
import unittest

from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec
from cryptography.x509.oid import NameOID

WORKER = Path(__file__).resolve().parents[1] / '.agents/skills/terry-immortalwrt/restore/usr/libexec/terry-restore-worker'
DOMAIN = 'gw.example.test'
MOCK = r'''#!/bin/sh
set -eu
name=${0##*/}
read -r up idle < "$ROOT/proc/uptime"
now=${up%%.*}
advance() {
    printf '%s.75 0.00\n' "$((now + $1))" > "$ROOT/clock"
    mv "$ROOT/clock" "$ROOT/proc/uptime"
}
if [ "$name" = sleep ] && [ "$1" = 1 ]; then
    # Writer polling should not charge fake time based on host scheduling.
    if [ -f "$ROOT/blocked" ]; then advance 90; fi
    exit 0
fi
if [ "$name" = timeout ]; then
    [ "$1 $2" = '-s KILL' ] && [ "$3" -gt 0 ] || exit 61
    limit=$3
    export limit
    shift 3
    case "$1" in
        /bin/sh) [ "$2" = "$ROOT/usr/share/luci-app-adguardhome/core-manager.sh" ] ;;
        "$ROOT"/etc/init.d/*) [ "$2" != start ] && [ "$2" != renew ] || exit 61 ;;
        pidof|drill|ubus|jsonfilter|openssl) ;;
        *) exit 61 ;;
    esac
    exec "$@"
fi
echo "$name $*" >> "$ROOT/events"
case "$name" in
    sleep) advance "$1" ;;
    pidof) echo 31 ;;
    ubus)
        if [ "$FAULT" = wan ]; then advance "$limit"; exit 137; fi
        echo true ;;
    jsonfilter) cat ;;
    drill)
        [ "$1 $3" = '@127.0.0.1 A' ]
        [ "$2" = api.cloudflare.com. ] && [ "$FAULT" != api_blocked ] || exit 1
        if [ "$FAULT" = nxdomain ]; then echo ';; ->>HEADER<<- opcode: QUERY, rcode: NXDOMAIN, id: 1'; fi
        echo ';; ANSWER SECTION:'
        case "$FAULT" in
            unrelated_a) echo 'other.example. 300 IN A 192.0.2.3'; exit 0 ;;
            loop)
                echo "$2 1800 IN CNAME alias.example."
                echo "alias.example. 1800 IN CNAME $2"
                echo 'other.example. 300 IN A 192.0.2.3'
                exit 0 ;;
            no_target)
                echo "$2 1800 IN CNAME alias.example."
                echo ';; ADDITIONAL SECTION:'
                echo 'alias.example. 300 IN A 192.0.2.3'
                exit 0 ;;
            fake_cname)
                echo 'taRGet.Example. 60 IN A 198.18.0.8'
                echo 'alias.example. 60 IN CNAME target.example.'
                echo "$2 1800 IN CNAME Alias.example."
                exit 0 ;;
        esac
        if [ "$FAULT" = dns ]; then echo ';; ADDITIONAL SECTION:'; fi
        if [ "$FAULT" = delayed_dns ] && [ ! -e "$ROOT/first-lookup" ]; then
            touch "$ROOT/first-lookup"
            exit 1
        fi
        echo "$2 1800 IN A 192.0.2.2" ;;
    terry-restore-files)
        [ ! -e "$ROOT/etc/configuration-written" ]
        touch "$ROOT/etc/configuration-written"
        [ "$FAULT" != files ] ;;
    acme)
        case "$1" in
            running)
                if [ "$FAULT" = unknown ]; then advance "$limit"; exit 137; fi
                [ -f "$ROOT/request" ] || exit 1
                case "$FAULT" in
                    busy) exit 0 ;;
                    slow) [ "$now" -lt 1330 ] ;;
                    slow_status)
                        if [ "$now" -lt 125 ]; then advance "$limit"; exit 137; fi
                        exit 1 ;;
                    *) exit 1 ;;
                esac ;;
            renew)
                if [ "$FAULT" = slow_renew ]; then advance 2400; exit 0; fi
                if [ "$FAULT" = retry ] && [ ! -f "$ROOT/request" ]; then touch "$ROOT/request"; exit 1; fi
                if [ ! -f "$ROOT/request" ]; then
                    case "$FAULT" in
                        incomplete|partial_cert|linked_request)
                            touch "$ROOT/request"
                            dir="$ROOT/etc/acme/gw.example.test_ecc"
                            mkdir -p "$dir"
                            touch "$dir/gw.example.test.csr" "$dir/gw.example.test.conf"
                            case "$FAULT" in
                                incomplete) touch "$dir/gw.example.test.key" ;;
                                partial_cert) touch "$dir/gw.example.test.cer" ;;
                                linked_request) ln -s missing "$dir/gw.example.test.key" ;;
                            esac
                            exit 0 ;;
                    esac
                fi
                touch "$ROOT/request"
                if [ "$FAULT" = late_retry ]; then advance 2300; exit 1; fi
                [ "$FAULT" != timeout ] || exit 0
                [ "$FAULT" != failed ] || exit 1
                for file in "$ROOT"/issue/*; do
                    ln -s "$file" "$ROOT/etc/ssl/acme/${file##*/}"
                done ;;
        esac ;;
    AdGuardHome)
        case "$1" in
            enable) if [ "$FAULT" = slow_adg ]; then advance 30; fi
                [ "$FAULT" != adg_enable ] ;;
            start)
                if [ "$FAULT" = slow_adg ]; then advance 30; fi
                case "$FAULT" in adg|both_fail) exit 1 ;; esac ;;
        esac ;;
    passwall)
        if [ "$1" = start ]; then
            case "$FAULT" in
                slow_pw) advance 7200 ;;
                blocked)
                    touch "$ROOT/blocked"
                    # Simulate a writer that outlives the worker deadline.
                    i=0
                    until [ ! -d "$ROOT/etc/terry-restore.pending" ]; do
                        i=$((i + 1)); [ "$i" -lt 200 ] || exit 1
                        /bin/sleep 0.01
                    done
                    touch "$ROOT/finished" ;;
            esac
        fi
        if [ "$1" = start ]; then
            case "$FAULT" in pw|both_fail) exit 1 ;; esac
        fi
        [ "$1" != enable ] || [ "$FAULT" != pw_enable ] ;;
    uci) [ "$FAULT" != uci ] || exit 1
        if [ "$FAULT" = delayed ]; then
            case "$*" in
                '-q set passwall.@global[0].enabled=1') touch "$ROOT/enable-request" ;;
                '-q commit passwall')
                    [ -f "$ROOT/enable-request" ] || exit 1
                    printf "config global\n\toption enabled '1'\n" > "$ROOT/etc/config/passwall" ;;
            esac
        fi
        [ "$FAULT:$*" != "adg_uci:-q commit aghmanager" ] ;;
    reboot) [ "$FAULT" != reboot ] ;;
    sync|logger) : ;;
    *) exit 61 ;;
esac
'''


class Worker(unittest.TestCase):
    def setUp(self):
        sandbox = tempfile.TemporaryDirectory()
        self.addCleanup(sandbox.cleanup)
        self.root = r = Path(sandbox.name)
        self.pending = r / 'etc/terry-restore.pending'
        for folder in ('bin', 'sbin', 'usr/share/luci-app-adguardhome', 'usr/libexec',
                       'etc/ssl/acme', 'etc/ssl/certs', 'etc/config', 'etc/init.d', 'etc/rc.d',
                       'etc/terry-restore.pending/etc/config', 'tmp/.uci',
                       'var/lock', 'var/state', 'proc', 'issue'):
            (r / folder).mkdir(parents=True)
        self.busybox = shutil.which(os.getenv('BUSYBOX', 'busybox'))
        # Rebase every absolute system path, including the actual reboot binary.
        # Never fall back to the host's command search path.
        script = re.sub(r'(?<![\w/])/(etc|usr|var|tmp|proc|sbin)/', str(r) + r'/\1/', WORKER.read_text())
        self.assertIn(f'\n{r}/sbin/reboot ', script)
        # Ubuntu BusyBox ash can run its own applets (notably sleep) before
        # looking in PATH. Force the isolated substitutes on both ash builds.
        wrappers = ''.join(f'{name}() {{ "$ROOT/bin/{name}" "$@"; }}\n'
                           for name in ('sleep', 'timeout', 'sync', 'logger', 'pidof'))
        (r / 'worker').write_text(wrappers + script)
        (r / 'bin/awk').symlink_to(self.busybox)
        for tool in ('openssl', 'tr', 'grep', 'mktemp', 'cat', 'rm', 'mv', 'mkdir', 'touch', 'ln', 'readlink'):
            (r / 'bin' / tool).symlink_to(shutil.which(tool))
        for name in ('bin/ubus', 'bin/pidof', 'bin/drill', 'bin/logger', 'bin/timeout', 'bin/uci', 'bin/jsonfilter',
                     'bin/sleep', 'etc/init.d/acme', 'etc/init.d/AdGuardHome', 'etc/init.d/passwall',
                     'usr/libexec/terry-restore-files', 'sbin/reboot', 'bin/sync'):
            (r / name).write_text(MOCK)
            (r / name).chmod(0o755)
        (r / 'events').touch()
        (r / 'usr/share/luci-app-adguardhome/core-manager.sh').write_text('[ "$1" = trusted ]\n')
        (r / 'var/lock/passwall_ready.lock').touch()
        (r / 'var/state/dnsmasqsec').write_text('ready')
        (r / 'proc/uptime').write_text('100.75 0.00\n')
        (self.pending / 'ready').touch()
        self.link = r / 'etc/rc.d/S99terry_restore'
        self.link.symlink_to('../init.d/terry_restore')
        (self.pending / 'domain').write_text(DOMAIN + '\n')
        for package in ('uhttpd', 'passwall'):
            (r / 'etc/config' / package).write_text('factory')
            (self.pending / 'etc/config' / package).write_text('profile')

    def elapsed(self):
        return int((self.root / 'proc/uptime').read_text().split('.')[0]) - 100

    def certificates(self, fault):
        # Fresh local CA and leaf. Exercise OpenSSL verification without issuing
        # requests or using existing certificates, private keys or network data.
        now = datetime.datetime.now(datetime.timezone.utc)
        keygen = lambda: ec.generate_private_key(ec.SECP256R1())
        ca, leaf = keygen(), keygen()
        host = 'wrong.example.test' if fault == 'domain' else DOMAIN
        name = lambda s: x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, s)])
        template = x509.CertificateBuilder().issuer_name(name('Test')).not_valid_before(now - datetime.timedelta(days=3))
        root = (template.subject_name(name('Test')).public_key(ca.public_key()).serial_number(1)
                .not_valid_after(now + datetime.timedelta(days=5))
                .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
                .sign(ca, hashes.SHA256()))
        cert = (template.subject_name(name(host)).public_key(leaf.public_key()).serial_number(2)
                .not_valid_after(now + datetime.timedelta(days=-1 if fault == 'expired' else 1))
                .add_extension(x509.SubjectAlternativeName([x509.DNSName(host)]), critical=False)
                .sign(keygen() if fault == 'untrusted' else ca, hashes.SHA256()))
        pem = serialization.Encoding.PEM
        (self.root / 'etc/ssl/certs/ca-certificates.crt').write_bytes(root.public_bytes(pem))
        (self.root / 'issue' / (DOMAIN + '.fullchain.crt')).write_bytes(cert.public_bytes(pem))
        if fault == 'key':
            leaf = keygen()
        (self.root / 'issue' / (DOMAIN + '.key')).write_bytes(leaf.private_bytes(
            pem, serialization.PrivateFormat.PKCS8, serialization.NoEncryption()))

    def execute(self, fault='', rc=0):
        result = subprocess.run([self.busybox, 'ash', self.root / 'worker'], timeout=10, capture_output=True,
                                env={'ROOT': str(self.root), 'PATH': str(self.root / 'bin'), 'FAULT': fault})
        events = (self.root / 'events').read_text()
        self.assertEqual(result.returncode, rc, events[-750:])
        self.assertEqual(result.stdout + result.stderr, b'')
        return events

    def test_success_once(self):
        self.certificates('')
        events = self.execute('retry')
        self.assertEqual(events.count('acme renew'), 2)
        self.assertIn('sleep 120\n', events)
        ordered = ['terry-restore-files', 'logger -t terry-restore network', 'drill @127.0.0.1 api.cloudflare.com.',
                   'acme renew', 'AdGuardHome enable', 'AdGuardHome start',
                   'passwall enable', 'passwall start', '\nsync ', '\nreboot ']
        offsets = [events.index(token) for token in ordered]
        self.assertEqual(offsets, sorted(offsets))
        self.assertEqual(events.count('\nreboot '), 1)
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.link.is_symlink())
        for package in ('uhttpd', 'passwall'):
            file = self.root / 'etc/config' / package
            self.assertEqual(file.read_text(), 'profile')
            self.assertEqual(file.stat().st_mode & 0o777, 0o600)
        self.assertEqual(self.execute(), events)

    def test_local_install_precedes_wait_for_dns(self):
        self.certificates('')
        before, after = self.execute('delayed_dns').split('terry-restore-files')
        self.assertNotIn('ubus call network', before)
        self.assertNotIn('drill ', before)
        self.assertEqual(after[:after.index('acme renew')].count('api.cloudflare.com.'), 2)
        self.assertEqual(after.count('\nreboot '), 1)

    def test_dns_propagation_can_exceed_twenty_minutes(self):
        self.certificates('')
        events = self.execute('slow')
        self.assertEqual(events.count('acme renew'), 1)
        self.assertEqual(self.elapsed(), 1230)
        self.assertIn('\nreboot ', events)

    def test_failed_challenge_may_reuse_only_this_runs_request_files(self):
        self.certificates('')
        events = self.execute('incomplete')
        self.assertEqual(events.count('acme renew'), 2)
        self.assertIn('sleep 120\n', events)
        self.assertIn('\nreboot ', events)

    def test_preexisting_acme_state_stops_before_request(self):
        (self.root / 'etc/acme' / (DOMAIN + '_ecc')).mkdir(parents=True)
        self.assertNotIn('acme renew', self.execute(rc=1))

    def test_probe_timeout_never_counts_as_issuer_exit(self):
        self.certificates('')
        events = self.execute('slow_status')
        self.assertEqual(events.count('acme renew'), 1)
        self.assertEqual(self.elapsed(), 25)
        self.assertIn('\nreboot ', events)

    def test_dns_follows_mixed_case_out_of_order_aliases_to_fakedns(self):
        self.certificates('')
        events = self.execute('fake_cname')
        self.assertEqual(events.count('\nreboot '), 1)

    def test_service_health_is_checked_only_after_reboot(self):
        self.certificates('')
        events = self.execute().split('AdGuardHome start')[1]
        self.assertIn('passwall start', events)
        self.assertIn('\nreboot ', events)
        for probe in ('drill ', 'install_check', 'isrunning', 'ss ', 'pidof ', 'sleep 5', 'Warning:'):
            self.assertNotIn(probe, events)

    def check_adg_warning(self, fault):
        self.certificates('')
        if fault == 'adg_trust':
            (self.root / 'usr/share/luci-app-adguardhome/core-manager.sh').write_text('exit 1\n')
        if fault == 'adg_defaults':
            (self.root / 'etc/uci-defaults').mkdir()
            (self.root / 'etc/uci-defaults/40_luci-AdGuardHome').touch()
        if fault == 'adg_edited':
            (self.root / 'tmp/.uci/aghmanager').write_text('pending')
        events = self.execute(fault)
        self.assertIn('Warning: AdGuard Home startup failed', events)
        self.assertEqual(events.count('acme renew'), 1)
        self.assertEqual(events.count('passwall start'), 1)
        self.assertEqual(events.count('\nreboot '), 1)
        self.assertFalse(self.pending.exists())
        self.assertFalse(self.link.is_symlink())
        self.assertEqual(self.execute(), events)
        if fault in ('adg_enable', 'adg_uci', 'adg_trust', 'adg_defaults', 'adg_edited'):
            self.assertNotIn('AdGuardHome start', events)
        if fault == 'slow_adg':
            self.assertEqual(self.elapsed(), 5 + 60)

    def test_hung_start_allows_cleanup_without_killing_or_restarting_writer(self):
        self.certificates('')
        events = self.execute('blocked')
        self.assertIn('Warning: PassWall', events)
        self.assertEqual(events.count('passwall start'), 1)
        self.assertEqual(events.count('\nreboot '), 1)
        for _ in range(200):
            if (self.root / 'finished').exists():
                break
            time.sleep(0.01)
        self.assertTrue((self.root / 'finished').exists())
        self.assertEqual(self.execute(), events)

    def test_failed_reboot_leaves_only_failure_phase_and_never_replays(self):
        self.certificates('')
        events = self.execute('reboot', rc=1)
        self.assertEqual(events.count('\nreboot '), 1)
        self.assertNotIn('terry-restore complete', events)
        self.assertEqual(list(self.pending.iterdir()), [self.pending / 'failed'])
        self.assertEqual((self.pending / 'failed').read_text(), 'reboot\n')
        self.assertFalse(self.link.is_symlink())
        self.assertEqual(self.execute(), events)

    def test_preexisting_cert_never_adopted(self):
        self.certificates('')
        for f in (self.root / 'issue').iterdir():
            (self.root / 'etc/ssl/acme' / f.name).symlink_to(f)
        events = self.execute(rc=1)
        self.assertNotIn('acme renew', events)
        self.assertNotIn('AdGuardHome start', events)
        self.assertNotIn('\nreboot ', events)

    def test_generic(self):
        (self.pending / 'ready').unlink()
        self.assertEqual(self.execute(), '')

    def check_outcome(self, fault, step):
        self.certificates(fault)
        if fault == 'defaults':
            (self.root / 'etc/.terry-network-pending').touch()
        if fault == 'delayed':
            (self.root / 'var/lock/passwall_ready.lock').unlink()
            (self.pending / 'etc/config/passwall').write_text("config global\n\toption enabled '0'\n")
        if fault == 'edited':
            (self.root / 'tmp/.uci/passwall').write_text('pending')
        if fault == 'ntp':
            (self.root / 'var/state/dnsmasqsec').unlink()
        warning = step == 'passwall' and fault != 'edited'
        events = self.execute(fault, rc=0 if warning else 1)
        if warning:
            self.assertIn('Warning: PassWall', events)
            profile = (self.root / 'etc/config/passwall').read_text()
            if fault == 'delayed':
                self.assertIn("option enabled '1'", profile)
                self.assertIn('\npasswall enable\n', events)
            else:
                self.assertEqual(profile, 'profile')
            self.assertFalse(self.link.is_symlink())
            self.assertFalse(self.pending.exists())
            self.assertEqual(events.count('\nreboot '), 1)
            self.assertLess(events.index('Warning: PassWall'), events.index('terry-restore cleanup'))
        else:
            self.assertEqual((self.pending / 'failed').read_text().strip(), step)
            self.assertTrue(self.link.is_symlink())
            self.assertNotIn('\nreboot ', events)
        if step == 'boot':
            self.assertNotIn('terry-restore-files', events)
        if step == 'network':
            self.assertIn('terry-restore-files', events)
        if fault == 'api_blocked':
            self.assertNotIn('downloads.immortalwrt.org.', events)
            self.assertNotIn('www.cloudflare.com.', events)
        if step in ('boot', 'configuration', 'network'):
            self.assertNotIn('acme renew', events)
        if step in ('boot', 'configuration', 'network', 'acme'):
            self.assertEqual((self.root / 'etc/config/uhttpd').read_text(), 'factory')
            self.assertNotIn('AdGuardHome start', events)
        if step != 'passwall':
            self.assertNotIn('passwall start', events)
        if fault == 'edited':
            self.assertNotIn('passwall start', events)
            self.assertEqual((self.root / 'etc/config/passwall').read_text(), 'factory')
        # Include time spent in probes and clip the last sleep/timeout.
        times = {'delayed': 5 + 90, 'wan': 300, 'busy': 2400, 'late_retry': 2400,
                 'unknown': 5, 'slow_renew': 2400}
        if fault in times:
            self.assertEqual(self.elapsed(), times[fault])
        if fault == 'both_fail':
            self.assertIn('Warning: AdGuard Home startup failed', events)
            self.assertIn('passwall start', events)
        if fault in ('delayed', 'pw_enable'):
            self.assertNotIn('passwall start', events)
            self.assertIn('AdGuardHome start', events)
        if fault == 'unknown':
            self.assertNotIn('acme renew', events)
        if fault == 'late_retry':
            self.assertIn('sleep 100\n', events)
        if fault in ('busy', 'late_retry', 'partial_cert', 'linked_request', 'slow_renew'):
            self.assertEqual(events.count('acme renew'), 1)
        if fault in ('timeout', 'failed'):
            self.assertEqual(events.count('acme renew'), 3)
        self.assertEqual(self.execute(), events)


for failure in ('adg', 'adg_enable', 'adg_uci', 'adg_trust', 'adg_defaults', 'adg_edited',
                'slow_adg'):
    setattr(Worker, 'test_' + failure, lambda self, f=failure: self.check_adg_warning(f))

for failure, stage in {'defaults': 'boot', 'files': 'configuration', 'wan': 'network',
                       'api_blocked': 'network',
                       'dns': 'network', 'ntp': 'network', 'timeout': 'acme', 'busy': 'acme',
                       'failed': 'acme', 'domain': 'acme', 'partial_cert': 'acme', 'linked_request': 'acme',
                       'expired': 'acme', 'untrusted': 'acme', 'key': 'acme', 'uci': 'passwall',
                       'pw': 'passwall', 'both_fail': 'passwall',
                       'delayed': 'passwall', 'edited': 'passwall', 'pw_enable': 'passwall',
                       'unknown': 'acme', 'late_retry': 'acme',
                       'slow_renew': 'acme', 'slow_pw': 'passwall',
                       'unrelated_a': 'network', 'loop': 'network', 'no_target': 'network', 'nxdomain': 'network'}.items():
    setattr(Worker, 'test_' + failure, lambda self, f=failure, s=stage: self.check_outcome(f, s))
