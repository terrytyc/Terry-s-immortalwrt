"""Offline DHCP synchronization against synthetic AdGuard Home v4.0.6 records."""
from contextlib import nullcontext
import io
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/scripts"))
import profile_store as store
import router_profile as profile
from restore_dns import clean_dhcp


UUID = b"a3116247-9b23-483e-abd6-0b2ea95429fb"
SECTION = b"config luci 'luci'\n"
MANAGER = (SECTION + b"\toption managed_dnsmasq_upstream '5335'\n"
           b"\toption managed_dnsmasq_owner '" + UUID + b"'\n"
           b"\toption managed_dnsmasq_noresolv_present '0'\n")
VALUE = b"\toption managed_dnsmasq_noresolv_value '0'\n"
PRIOR = MANAGER.replace(b"present '0'", b"present '1'") + VALUE

SERVER = b"\tlist server '127.0.0.1#5335'\n"
OWNER = b"\toption luci_adguardhome_owner '" + UUID + b"'\n"
NORESOLV = b"\toption noresolv '1'\n"
BEFORE = (b"# keep formatting\nconfig dnsmasq\n\toption domain 'lan'\n"
          b"\tlist server '/example.org/internal/192.0.2.2#53'\n")
AFTER = (b"\tlist server '//192.0.2.3'\n\nconfig dhcp 'lan'\n\toption start '100'\n"
         b"config host\n\toption name 'desktop'\n\toption ip '192.0.2.33'\n")
LIVE = BEFORE + SERVER + NORESOLV + OWNER + AFTER


class RestoreDNS(unittest.TestCase):
    def reject(self, data=LIVE, manager=MANAGER):
        with self.assertRaises(profile.ProfileError) as caught:
            clean_dhcp(data, manager)
        for item in (UUID, b"5335", b"desktop"):
            self.assertNotIn(item, str(caught.exception).encode())

    def test_no_takeover_does_not_edit_custom_servers(self):
        plain = BEFORE + b"\tlist server '192.0.2.1#5353'\n" + AFTER
        for manager in (b"", SECTION):
            self.assertEqual(clean_dhcp(plain, manager), plain)
            self.reject(manager=manager)

    def test_anonymous_dnsmasq_without_previous_option(self):
        result = clean_dhcp(LIVE, MANAGER)
        self.assertEqual(result, BEFORE + AFTER)
        self.assertEqual(profile.normalize("etc/config/dhcp", result), result)
        self.assertEqual(clean_dhcp(result, b""), result)

    def test_named_dnsmasq_preserves_previous_boolean_and_unrelated_lines(self):
        start = BEFORE.replace(b"dnsmasq", b"dnsmasq 'resolver'")
        end = AFTER + b"\toption noresolv '0'\n"
        current = b'  option "noresolv" "1"   # keep 1\n'
        data = start + OWNER + current + SERVER + end
        for value in (b"0", b"off", b"false", b"no", b"1", b"yes", b"true", b"on"):
            with self.subTest(value=value):
                manager = PRIOR.replace(b"value '0'", b"value '" + value + b"'")
                result = clean_dhcp(data, manager)
                self.assertEqual(result, start + current.replace(b'"1"', b'"' + value + b'"') + end)

    def test_never_guess_an_incomplete_or_conflicting_recovery_record(self):
        self.reject(manager=MANAGER + VALUE)
        for row in PRIOR.splitlines(keepends=True):
            self.reject(manager=PRIOR.replace(row, b""))
            self.reject(manager=PRIOR + row)
        for old, new in ((b"config luci", b"config adguardhome"), (b"'luci'", b"'other'"),
                         (b"option", b"list"), (b"present '1'", b"present '2'"),
                         (b"value '0'", b"value 'unspecified'"), (UUID, b"legacy"),
                         (b"5335", b"0"), (b"5335", b"65536"), (b"5335", b"127.0.0.1#5335")):
            self.reject(data=LIVE.replace(old, new), manager=PRIOR.replace(old, new))
        self.reject(manager=MANAGER + b"\toption managed_dnsmasq_other 'x'\n")

    def test_require_one_consistent_managed_dnsmasq(self):
        for row in (OWNER, SERVER, NORESOLV):
            self.reject(LIVE.replace(row, b""))
            self.reject(LIVE.replace(row, row * 2))
            self.reject(LIVE.replace(row, b"") + row)
        for original, edit in ((UUID, UUID.upper()), (b"5335", b"5354"), (b"127.0.0.1", b"192.0.2.1"),
                               (NORESOLV, b"\toption noresolv '0'\n"),
                               (SERVER, SERVER.replace(b"list", b"option")),
                               (OWNER, OWNER.replace(b"option", b"list"))):
            self.reject(LIVE.replace(original, edit))
        self.reject(LIVE + b"config dnsmasq 'extra'\n")
        self.reject(LIVE + OWNER)
        self.reject(BEFORE + AFTER)

    def test_no_additional_default_upstream_during_takeover(self):
        for selector in (b"", b"/#/", b"/*/", b"/*./", b"/./", b"/example.org/#/"):
            self.reject(LIVE.replace(SERVER, SERVER + b"\tlist server '" + selector + b"192.0.2.6'\n"))

    def test_other_runtime_data_is_still_rejected_by_normalize(self):
        mount = b"\tlist addnmount '/tmp/etc/passwall/acl/default'\n"
        result = clean_dhcp(LIVE.replace(SERVER, SERVER + mount), MANAGER)
        self.assertIn(mount, result)
        with self.assertRaises(profile.ProfileError):
            profile.normalize("etc/config/dhcp", result)

    def test_truncated_or_malformed_input_stops_before_cleaning(self):
        self.reject(LIVE.ljust(512 * 1024 + 1))
        for malformed in (b"\xff", b"\0", b"option broken '"):
            self.reject(LIVE + malformed)
            self.reject(manager=MANAGER + malformed)


# Real 'uci show' uses a section header and fully qualified option names.
OTHER = (b"aghmanager.luci=luci\naghmanager.luci.redirect='dnsmasq-upstream'\n"
         b"aghmanager.luci.managed_dnsmasq_owner_backup='not-for-export'\n"
         b"aghmanager.luci.managed_tls_fingerprint='not-for-export'\n")
SHOW = (OTHER + b"aghmanager.luci.managed_dnsmasq_upstream='5335'\n"
        b"aghmanager.luci.managed_dnsmasq_owner='" + UUID + b"'\n"
        b"aghmanager.luci.managed_dnsmasq_noresolv_present='1'\n"
        b"aghmanager.luci.managed_dnsmasq_noresolv_value='0'\n")
CLEAN = BEFORE + b"\toption noresolv '0'\n" + AFTER
MOCK = r"""
id() { [ "$*" = "-u" ] && echo "$FAKE_UID"; }
uci() {
    [ "$#" = 5 ] && [ "$1" = -q ] && [ "$2" = -C ] && [ -z "$3" ] &&
        [ "$4" = show ] && [ "$5" = aghmanager.luci ] || return 31
    if [ -n "$CHANGE" ]; then echo changed >> "$CHANGE"; fi
    cat uci-show
}
"""


class DHCPRead(unittest.TestCase):
    def setUp(self):
        self.root = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.box = shutil.which(os.environ.get("BUSYBOX", "busybox"))
        for path in ("etc/config", "tmp/.uci", "bin"):
            (self.root / path).mkdir(parents=True)
        for applet in ("cat", "sha256sum", "head", "sed"):
            (self.root / "bin" / applet).symlink_to(self.box)
        self.dhcp = self.root / "etc/config/dhcp"
        self.manager = self.root / "etc/config/aghmanager"
        self.show = self.root / "uci-show"
        self.dhcp.write_bytes(LIVE)
        self.manager.write_bytes(PRIOR + b" option managed_tls_fingerprint 'not-for-export'\n")
        self.show.write_bytes(SHOW)
        self.change = ""
        self.uid = "0"
        self.ssh = self.enterContext(patch.object(store.router_ssh, "run", side_effect=self.run_query))

    def run_query(self, args):
        # Execute only the read-only query, inside the fixture, without SSH.
        self.assertEqual(args[:-1], ["ssh", "-nT", "-F", "master", "terry-router"])
        command = args[-1].replace("/etc", "./etc").replace("/tmp/.uci", "./tmp/.uci")
        self.assertNotRegex(command, r"(?<![\w.])/(?:etc|tmp|usr|bin|sbin)\b")
        result = subprocess.run([self.box, "ash", "-s"], cwd=self.root, input=(MOCK + command).encode(),
                                capture_output=True, timeout=5, env={
                                    "PATH": str(self.root / "bin"), "FAKE_UID": self.uid, "CHANGE": self.change,
                                })
        self.assertNotIn(b"not-for-export", result.stdout + result.stderr)
        self.wire = result.stdout
        return result

    def test_read_live_dhcp_in_one_query_with_only_ownership_fields(self):
        self.assertEqual(store.read_dhcp("master"), CLEAN)
        self.ssh.assert_called_once()
        self.assertEqual(self.wire.split(b"\0"), [LIVE, PRIOR.replace(b"\toption", b"option")])
        self.assertEqual(self.dhcp.read_bytes(), LIVE)
        self.show.write_bytes(OTHER)
        self.dhcp.write_bytes(CLEAN)
        self.assertEqual(store.read_dhcp("master"), CLEAN)
        self.assertEqual(self.wire, CLEAN + b"\0" + SECTION)

    def test_uncommitted_or_changed_files_are_rejected(self):
        for name in ("dhcp", "aghmanager"):
            delta = self.root / "tmp/.uci" / name
            self.change = ""
            delta.write_bytes(b"pending\n")
            with self.assertRaises(profile.ProfileError):
                store.read_dhcp("master")
            delta.unlink()
            for folder in ("etc/config", "tmp/.uci"):
                self.change = f"{folder}/{name}"
                with self.subTest(path=self.change), self.assertRaises(profile.ProfileError):
                    store.read_dhcp("master")
            delta.unlink()

    def test_non_root_symlink_and_failed_uci_are_rejected(self):
        self.uid = "1000"
        with self.assertRaises(profile.ProfileError):
            store.read_dhcp("master")
        self.uid = "0"
        self.show.unlink()
        with self.assertRaises(profile.ProfileError):
            store.read_dhcp("master")
        self.show.write_bytes(SHOW.replace(b"luci=luci", b"luci=other"))
        with self.assertRaises(profile.ProfileError):
            store.read_dhcp("master")
        self.show.write_bytes(SHOW)
        self.manager.rename(self.root / "linked-manager")
        self.manager.symlink_to(self.root / "linked-manager")
        with self.assertRaises(profile.ProfileError):
            store.read_dhcp("master")

    def test_reject_malformed_wire_data(self):
        for packet in (LIVE, LIVE + b"\0", LIVE + b"\0" + PRIOR + b"\0", LIVE + b"\0" + PRIOR + b" " * 1024,
                       LIVE + b"\0" + PRIOR.replace(SECTION, b""), LIVE + b"\0" + PRIOR.replace(UUID, UUID.upper())):
            with patch.object(store, "read_router", return_value=packet), self.assertRaises(profile.ProfileError):
                store.read_dhcp("master")

    def test_sync_only_updates_the_requested_device_file(self):
        item, domain = "etc/config/dhcp", "fixture.example.org"
        self.enterContext(patch.object(store.delivery_config, "load")).return_value.suffix = "example.org"
        files = {"domain": (domain + "\n").encode(), "authorized_keys": b"fixture",
                 "etc/config/aghmanager": b"unchanged", item: b"old"}
        expected = files | {item: CLEAN}
        self.enterContext(patch.object(store, "snapshot", return_value=nullcontext((self.root, "rev", {"domain": (domain, b"mock")}))))
        access = profile.RouterAccess(2222, "testadmin")
        self.enterContext(patch.object(store.router_ssh, "connection", return_value=nullcontext(("master", "id", access))))
        self.enterContext(patch.object(store, "verify_target"))
        self.enterContext(patch.object(profile, "open_for_sync", return_value=files))
        validate = self.enterContext(patch.object(profile, "validate"))
        update = self.enterContext(patch.object(store, "update", return_value="next"))
        output = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))

        store.sync(domain, "fixture", "device", item)
        validate.assert_called_once_with(expected, domain, access=access)
        update.assert_called_once_with(self.root, "rev", domain, item, CLEAN, b"fixture")
        self.assertEqual(files, expected)
        update.reset_mock()
        store.sync(domain, "fixture", "device", item)
        self.dhcp.write_bytes(LIVE.replace(UUID, UUID.upper()))
        with self.assertRaises(profile.ProfileError):
            store.sync(domain, "fixture", "device", item)
        self.dhcp.write_bytes(LIVE.replace(SERVER, SERVER + b"\tlist addnmount '/tmp/etc/passwall'\n"))
        with self.assertRaises(profile.ProfileError):
            store.sync(domain, "fixture", "device", item)
        update.assert_not_called()
        self.assertEqual(files, expected)
        for text in (UUID.decode(), "not-for-export", "desktop"):
            self.assertNotIn(text, output.getvalue())
