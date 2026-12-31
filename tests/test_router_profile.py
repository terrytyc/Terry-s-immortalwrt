"""No real profile, private GitHub repository or SSH connection is used."""
import base64
from contextlib import nullcontext
import hashlib
import io
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tarfile
import tempfile
import unittest
from unittest.mock import patch
import zipfile

from cryptography.hazmat.primitives import serialization
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/scripts"))
import delivery_config
import profile_store as store
import router_profile as p
import router_ssh

DOMAIN = "fixture.example.org"
ACCESS = p.RouterAccess(2222, "testadmin")
TEST_LAN = b"02:00:00:00:00:02\n"
TEST_ADMIN = b"$6$test$" + b"x"*86 + b"\n"


def fixture(key):
    files = dict.fromkeys(p.DATA, b"config fixture\n")
    files.update({
        p.NETWORK: b"config interface 'wan'\n option device 'eth0'\n option proto 'pppoe'\n"
                   b" option username 'old user'\n option password 'mock-old'\n"
                   b"config interface 'lan'\n option device 'br-lan'\n"
                   b" option proto 'static'\n option ipaddr '192.0.2.1'\n option netmask '255.255.255.0'\n"
                   b"config device\n option name 'br-lan'\n option type 'bridge'\n list ports 'eth1'\n",
        "etc/config/ddns": b"config service\n option enabled '1'\n option lookup_host 'fixture.example.org'\n",
        "etc/config/acme": b"config acme\n option account_email 'me@example.org'\nconfig cert 'router'\n option enabled '1'\n"
                           b" option validation_method 'dns'\n option dns 'dns_cf'\n"
                           b" list domains 'fixture.example.org'\n list credentials 'CF_Token=\"dummy\"'\n",
        "etc/config/aghmanager": b"config adguardhome 'config'\n option enabled '1'\n"
                                 b" option managed_dnsmasq_owner 'stale'\n"
                                 b" list jail_mount '/user'\n list jail_mount '/old'\n"
                                 b" list managed_jail_mount '/old'\n option managed_tls_fingerprint 'stale'\n"
                                 b"config luci 'luci'\n option redirect 'dnsmasq-upstream'\n",
        "etc/config/dhcp": b"config dnsmasq\n list server '/office.example.org/192.0.2.1'\n",
        "etc/config/passwall": b"config global\n option node 'main'\n option enabled '0'\n"
                               b"config nodes 'main'\n option type 'Xray'\n option protocol '_shunt'\n"
                               b"config shunt_rules 'example'\n option domain_list 'example.org\nconfig global\n#foo'\n",
        "etc/config/dropbear": b"config dropbear\n option Port '2222'\n",
        "etc/config/uhttpd": b"config uhttpd 'main'\n list listen_https '0.0.0.0:443'\n"
                             b" option cert '/etc/ssl/acme/fixture.example.org.fullchain.crt'\n"
                             b" option key '/etc/ssl/acme/fixture.example.org.key'\n"
                             b" list ucode_prefix '/cgi-bin/luci=/usr/share/ucode/luci/uhttpd.uc'\n"
                             b"config cert 'defaults'\n option key_type 'ec'\n",
        "etc/config/ttyd": b"config ttyd\n option command '/bin/login'\n option ssl '1'\n"
                           b" option ssl_cert '/etc/ssl/acme/fixture.example.org.fullchain.crt'\n"
                           b" option ssl_key '/etc/ssl/acme/fixture.example.org.key'\n",
        p.YAML: b"dns:\n  port: 5353\n"
                b"tls:\n  enabled: true\n  port_https: 0\n"
                b"  certificate_path: '/etc/ssl/acme/fixture.example.org.fullchain.crt'\n"
                b"  private_key_path: /etc/ssl/acme/fixture.example.org.key\n",
        "etc/crontabs/root": b"10 3 * * 3 [ -x /usr/sbin/fstrim ] && /usr/sbin/fstrim -v / 2>&1 | "
                             b"/usr/bin/logger -t fstrim # terry-weekly-fstrim\n",
        p.POLICY: b"auto_update 04:20\n",
        p.ICON_DIR + "default.png": b"\x89PNG\r\n\x1a\nfoo",
        "etc/passwall/rules/more": b"example.org\n",
        "etc/fwxd/list": b"\0binary",
        "router_restore_after_update.bat": b'set "SSH_PUBLIC_KEY=' + key.strip() + b' no-copy"\nexit 99\n',
    })
    return files


def imported(files, *, local_only=False):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as z:
        for path, data in files.items():
            z.writestr(DOMAIN + "/" + path, data)
    raw.seek(0)
    return p.import_zip(raw, DOMAIN, local_only=local_only)


class Profile(unittest.TestCase):
    def setUp(self):
        self.tmp = Path(self.enterContext(tempfile.TemporaryDirectory()))
        key = Ed25519PrivateKey.generate()
        identity = self.enterContext(os.fdopen(os.memfd_create("test-key"), "wb"))
        self.identity = f"/proc/{os.getpid()}/fd/{identity.fileno()}"
        identity.write(key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.OpenSSH,
                                         serialization.NoEncryption()))
        identity.flush()
        self.pub = key.public_key().public_bytes(serialization.Encoding.OpenSSH, serialization.PublicFormat.OpenSSH) + b"\n"
        fingerprint = hashlib.sha256(base64.b64decode(self.pub.split()[1])).digest()
        self.settings = delivery_config.Settings(
            "fixture/private-store", "SHA256:" + base64.b64encode(fingerprint).decode().rstrip("="),
            hashlib.sha256(DOMAIN.encode()).hexdigest())
        self.enterContext(patch.object(delivery_config, "load", return_value=self.settings))
        self.original = fixture(self.pub)
        self.files = imported(self.original)

    def test_import_uses_data_only(self):
        self.assertNotIn(b"mock-old", self.files[p.NETWORK])
        self.assertNotIn(b"username", self.files[p.NETWORK])
        self.assertNotIn("router_restore_after_update.bat", self.files)
        self.assertEqual(self.files["authorized_keys"], self.pub)
        manager = self.files["etc/config/aghmanager"]
        self.assertNotIn(b"stale", manager)
        self.assertNotIn(b"/old", manager)
        self.assertIn(b"/user", manager)
        self.assertIn(b"enabled '0'", manager)
        for path in ("etc/shadow", "etc/init.d/test", "etc/fwxd/../../profile", "etc/passwall/rules/../other"):
            with self.subTest(path=path), self.assertRaises(p.ProfileError):
                imported(self.original | {path: b"reject"})

    def test_optional_icons_and_fstrim_roundtrip(self):
        cron, icon = "etc/crontabs/root", p.ICON_DIR + "default.png"
        base = {name: data for name, data in self.original.items() if name not in (icon, cron)}
        for extra in ({}, {cron: self.original[cron]}, {p.ICON_DIR + "42.png": self.original[icon]}):
            with self.subTest(extra=tuple(extra)):
                files = imported(base | extra)
                records = p.items(files)
                self.assertEqual("icons.tar" in records, any(p.ICON.fullmatch(k) for k in extra))
                self.assertEqual(cron in records, cron in extra)
                self.assertEqual(p.expand(records, DOMAIN, access=ACCESS), files)
                with patch.object(store, "read_router", return_value=TEST_ADMIN):
                    data = store.delivery(files, "master", TEST_LAN, ACCESS)
                with tarfile.open(fileobj=io.BytesIO(data)) as bundle:
                    self.assertEqual(set(bundle.getnames()), set(files) | {"admin", "admin_name", "device"})
        records = p.items(imported(base))
        for bad in ({"icons.tar": p.archive({p.ICON_DIR + "42.png": b"not a PNG"})},
                    {"icons.tar": p.archive({"etc/config/typo": b"x"})},
                    {cron: self.original[cron] + b"* * * * * whoami\n"}, {cron: b""}):
            with self.assertRaises(p.ProfileError):
                p.expand(records | bad, DOMAIN, access=ACCESS)
        with self.assertRaises(p.ProfileError):
            p.expand({k: v for k, v in records.items() if k != p.NETWORK}, DOMAIN)

    def test_optional_adg_schedule_and_disabled_marker(self):
        base = self.original.copy()
        schedule = base.pop(p.POLICY)
        for extra, expected in (
                ({}, None), ({p.POLICY: schedule}, schedule),
                ({p.NO_AUTO: b""}, b"auto_off 04:00\n"),
                ({p.NO_AUTO: b"", p.POLICY: schedule}, b"auto_off 04:20\n"),
                ({p.POLICY: b"auto_on 12:34\r\n", p.NO_AUTO: b""}, b"auto_off 12:34\n"),
                ({p.POLICY: b"stale", p.NO_AUTO: b""}, b"auto_off 04:00\n")):
            with self.subTest(paths=tuple(extra)):
                files = imported(base | extra)
                self.assertNotIn(p.NO_AUTO, files)
                self.assertEqual(files.get(p.POLICY), expected)
                self.assertEqual(p.expand(p.items(files), DOMAIN, access=ACCESS), files)
                local = imported(base | extra, local_only=True)
                self.assertEqual(local.get(p.POLICY), expected if p.NO_AUTO in extra else None)
        for invalid in (b"auto_on 24:00\n", b"auto_off 23:60\n", b"auto_off 09:30\nextra\n"):
            with self.assertRaises(p.ProfileError):
                imported(base | {p.POLICY: invalid})

    def test_adg_policy_read_uses_effective_state_and_rejects_links(self):
        folder = self.tmp / "etc/luci-app-adguardhome-core"
        folder.mkdir(parents=True)
        marker, schedule = folder / "no-auto", folder / "schedule"

        def read(_, command):
            script = command.replace("/etc", str(self.tmp / "etc"))
            result = subprocess.run([os.environ.get("BUSYBOX", "busybox"), "ash", "-c", script],
                                    capture_output=True)
            p.check(result.returncode == 0)
            return result.stdout

        with patch.object(store, "read_router", side_effect=read):
            self.assertEqual(store.read_policy("fixture"), b"auto_on 04:00\n")
            marker.touch()
            self.assertEqual(store.read_policy("fixture"), b"auto_off 04:00\n")
            schedule.write_bytes(b"auto_update 16:42\n")
            self.assertEqual(store.read_policy("fixture"), b"auto_off 16:42\n")
            marker.unlink()
            self.assertEqual(store.read_policy("fixture"), schedule.read_bytes())
            marker.symlink_to(schedule)
            with self.assertRaises(p.ProfileError):
                store.read_policy("fixture")
            marker.unlink()
            schedule.unlink()
            schedule.symlink_to(marker)
            with self.assertRaises(p.ProfileError):
                store.read_policy("fixture")

    def test_reject_bad_templates_and_wrong_targets(self):
        for name, old, new in (("etc/config/acme", b"dummy", b"$(cmd)"),
                               ("etc/config/acme", b"me@example.org", b""),
                               ("etc/config/acme", b"config cert 'router'\n", b""),
                               ("etc/config/acme", b"option account_email 'me@example.org'\nconfig cert 'router'",
                                b"config cert 'router'\n option account_email 'me@example.org'"),
                               ("etc/config/ddns", b"fixture", b"wrong"),
                               ("etc/config/passwall", b"config global", b"config fixture"),
                               ("etc/config/dropbear", b"2222", b"65536"),
                               ("etc/config/ttyd", b"fixture", b"other"),
                               (p.NETWORK, b"eth0", b"eth1"),
                               ("etc/crontabs/root", b"logger", b"other")):
            with self.subTest(name=name), self.assertRaises(p.ProfileError):
                imported(self.original | {name: self.original[name].replace(old, new)})
        with self.subTest("profile selection"):
            self.assertEqual(p.select(DOMAIN.upper()+"."), "fixture")
            self.assertIsNone(p.select("another.example.org"))
            with self.assertRaises(p.ProfileError):
                p.select(DOMAIN, "another")
            with self.assertRaises(p.ProfileError):
                p.select("192.0.2.5")
            self.assertEqual(p.select("192.0.2.5", "fixture"), "fixture")
        with patch.object(store, "read_router", return_value=TEST_LAN) as read:
            with self.assertRaises(p.ProfileError):
                store.verify_target("master", "wrong.example.org", DOMAIN)
            read.assert_not_called()
            self.assertEqual(store.verify_target("master", "192.0.2.5", DOMAIN), TEST_LAN)
            self.assertIn("lookup_host", read.call_args.args[1])
            self.assertIn("acme.", read.call_args.args[1])
            read.return_value = b"00:00:00:00:00:00\n"
            with self.assertRaises(p.ProfileError):
                store.verify_target("master", DOMAIN, DOMAIN)

    def test_preflight_rejects_incompatible_lan_adg_and_passwall_before_delivery(self):
        adg, pw = "etc/config/aghmanager", "etc/config/passwall"
        for path, old, new in (
                (p.NETWORK, b"interface 'lan'", b"interface 'lan2'"),
                (p.NETWORK, b"device 'br-lan'", b"device 'eth1'"),
                (p.NETWORK, b"name 'br-lan'", b"name 'br-wan'"),
                (p.NETWORK, b"type 'bridge'", b"type 'macvlan'"),
                (p.NETWORK, b"list ports 'eth1'", b"config device\n option name 'br-lan'\n option type 'bridge'"),
                (adg, b"adguardhome 'config'", b"other 'config'"),
                (adg, b"luci 'luci'", b"luci 'wrong'"),
                (adg, b"dnsmasq-upstream", b"invalid"),
                (adg, b"option enabled '0'", b"option enabled '0'\n option config_file '/tmp/other'"),
                (adg, b"option enabled '0'", b"option enabled '0'\n option work_dir '/tmp'"),
                (pw, b"node 'main'", b"node 'missing'"),
                (pw, b"nodes 'main'", b"nodes 'other'"),
                (pw, b"nodes 'main'", b"nodes 'main'\nconfig nodes 'main'"),
                (pw, b"Xray", b"unsupported"),
                (pw, b"config global\n option", b"config global\nconfig global\n option"),
                (pw, b"#foo'", b"#foo")):
            with self.subTest(path=path, old=old, new=new):
                self.assertIn(old, self.files[path])
                with self.assertRaises(p.ProfileError):
                    p.validate(self.files | {path: self.files[path].replace(old, new)}, DOMAIN)
        for kind in (b"Sing-Box", b"SS-Rust"):
            p.validate(self.files | {pw: self.files[pw].replace(b"Xray", kind)}, DOMAIN)
        for blank in ("arpbind", "msd_lite", "omcproxy"):
            self.assertEqual(p.normalize("etc/config/" + blank, b""), b"")
        with self.assertRaises(p.ProfileError):
            p.normalize("etc/config/passwall", b"")
        untouched = b"config unrelated\n option enabled '1'\n"
        self.assertTrue(p.normalize(adg, self.original[adg] + untouched).endswith(untouched))

    def test_passwall_geo_directory_matches_preinstalled_assets(self):
        name = "etc/config/passwall"
        records = p.items(self.files)
        rules = b"config global_rules\n"
        for extra in (b"", rules, rules + b" option v2ray_location_asset '/usr/share/v2ray/'\n"):
            with self.subTest(extra=extra):
                pw = records[name] + extra
                self.assertEqual(p.expand(records | {name: pw}, DOMAIN, access=ACCESS)[name], pw)
        # helper_dnsmasq.lua strips the last path component if the slash is absent.
        # Fix only the delivery copy, leaving unrelated options and the source intact.
        original = records[name] + b" option note '/usr/share/v2ray'\n"
        legacy = original + rules + b" option v2ray_location_asset '/usr/share/v2ray'; option geo2rule '1'\n"
        source = records | {name: legacy}
        restored = p.expand(source, DOMAIN, access=ACCESS)[name]
        self.assertEqual(source[name], legacy)
        self.assertTrue(restored.startswith(original))
        opts = p.config_sections(restored)[-1][2]
        self.assertEqual(opts, {"v2ray_location_asset": "/usr/share/v2ray/", "geo2rule": "1"})
        self.assertEqual(p.expand(records | {name: restored}, DOMAIN, access=ACCESS)[name], restored)
        inactive = rules + b" option v2ray_location_asset '/tmp/data'\n" + rules + (
            b" option v2ray_location_asset '/usr/share/v2ray'\n")
        for active, expected in ((original + rules, original + rules), (legacy, restored)):
            expanded = p.expand(records | {name: active + inactive}, DOMAIN, access=ACCESS)[name]
            self.assertEqual(expanded, expected + inactive)
        double = legacy.replace(b"v2ray';", b"v2ray//';")
        self.assertEqual(p.expand(records | {name: double}, DOMAIN, access=ACCESS)[name], restored)
        for setting in (b"option v2ray_location_asset ''", b"option v2ray_location_asset '/tmp/data'",
                        b"option v2ray_location_asset '/usr/share/v2ray/../other'",
                        b"list v2ray_location_asset '/usr/share/v2ray/'"):
            with self.subTest(setting=setting), self.assertRaisesRegex(p.ProfileError, "PassWall Geo"):
                p.expand(records | {name: records[name] + rules + setting + b"\n" + rules}, DOMAIN, access=ACCESS)

    def test_sync_rejects_incompatible_passwall_geo_directory_before_write(self):
        name = "etc/config/passwall"
        data = self.files[name] + b"config global_rules\n option v2ray_location_asset '/tmp/data'\n"
        with patch.object(store, "snapshot", return_value=nullcontext((self.tmp, "rev", {"domain": (DOMAIN, b"mock")}))), \
                patch.object(store, "directories", return_value={"fixture": DOMAIN}), \
                patch.object(router_ssh, "connection", return_value=nullcontext(("master", self.identity, ACCESS))), \
                patch.object(p, "open_for_sync", return_value=self.files.copy()), \
                patch.object(store, "read_router", side_effect=[TEST_LAN, data]), \
                patch.object(store, "update") as update, self.assertRaisesRegex(p.ProfileError, "PassWall Geo"):
            store.sync(DOMAIN, "fixture", "common", name)
        update.assert_not_called()

    def test_network_preflight_checks_the_configuration_used_after_reboot(self):
        network = self.files[p.NETWORK]
        address = b" option ipaddr '192.0.2.1'\n option netmask '255.255.255.0'\n"
        self.assertIn(address, network)
        for replacement in (b" option ipaddr '198.51.100.7/24'\n",
                            b" list ipaddr '198.51.100.4/24'\n list ipaddr '203.0.113.8/25'\n",
                            b" option ipaddr '10.0.1.2'\n option netmask '255.255.0.0'\n"):
            p.validate(self.files | {p.NETWORK: network.replace(address, replacement)}, DOMAIN)
        for old, new in ((b"device 'eth0'", b"device 'eth0'\n option auto 0"),
                         (b"device 'eth0'", b"device 'eth0'\n option disabled on"),
                         (b"proto 'static'", b"proto 'none'"),
                         (b"proto 'static'", b"proto 'static'\n option auto off"),
                         (b"proto 'static'", b"proto 'static'\n option disabled 1"),
                         (address, b""), (address, b" option ipaddr 'invalid/24'\n"),
                         (address, b" list ipaddr '0.0.0.0/24'\n"),
                         (b"192.0.2.1", b"192.0.2.255"), (b"192.0.2.1", b"127.0.0.1"),
                         (b"192.0.2.1", b"192.0.2.1/16"), (b"255.255.255.0", b"255.0.255.0")):
            with self.subTest(new=new), self.assertRaises(p.ProfileError):
                p.validate(self.files | {p.NETWORK: network.replace(old, new)}, DOMAIN)

    def test_optional_configs_allow_comments_but_not_orphan_options(self):
        for name in p.EMPTY_CONFIGS:
            for data in (b"", b" \n\t", b"# obsolete\n\t # comment only\n"):
                self.assertEqual(p.normalize(name, data), data)
            with self.assertRaises(p.ProfileError):
                p.normalize(name, b"# disabled\n option enabled 0\n")
        with self.assertRaises(p.ProfileError):
            p.normalize("etc/config/firewall", b"# not a configuration\n")

    def test_active_tls_fields_and_luci_entry_must_match_exactly(self):
        web, tty = "etc/config/uhttpd", "etc/config/ttyd"
        for path in (web, tty, p.YAML):
            for old in (b".fullchain.crt", b".key"):
                with self.subTest(path=path, old=old), self.assertRaises(p.ProfileError):
                    p.validate(self.files | {path: self.files[path].replace(old, old + b".old")}, DOMAIN)
        for path, old, new in (
                (web, b"option cert", b"# option cert"),
                (web, b"uhttpd 'main'", b"uhttpd 'other'"),
                (web, b"list listen_https", b"option enabled 0\n list listen_https"),
                (web, b"listen_https", b"listen_http"),
                (web, b"list ucode_prefix", b"option ucode_prefix"),
                (web, b"list ucode_prefix", b"list ucode_prefix '/cgi-bin/luci=/old'\n list ucode_prefix"),
                (web, b"/cgi-bin/luci=", b"/cgi-bin/old="),
                (web, b"uhttpd.uc", b"uhttpd.uc.old"),
                (tty, b"option ssl '1'", b"option ssl '0'"),
                (tty, b"option ssl_key", b"# option ssl_key"),
                (tty, b"option ssl_key", b"config unused\n option ssl_key"),
                (p.YAML, b"tls:", b"other:"),
                (p.YAML, b"enabled: true", b"enabled: false"),
                (p.YAML, b"certificate_path:", b"# certificate_path:"),
                (p.YAML, b"enabled: true", b"enabled: false\n  enabled: true"),
                (p.YAML, b"  private_key_path:", b"other:\n  private_key_path:")):
            with self.subTest(path=path, new=new), self.assertRaises(p.ProfileError):
                p.validate(self.files | {path: self.files[path].replace(old, new)}, DOMAIN)
        for data in (b"tls: [private-example", self.files[p.YAML] + b"---\nprivate-example: true\n",
                     b"tls: &private-example\n  nested: *private-example\n"):
            with self.assertRaises(p.ProfileError) as exc:
                p.validate(self.files | {p.YAML: data}, DOMAIN)
            self.assertNotIn("private-example", str(exc.exception))

    def test_ttyd_tls_only_required_for_enabled_instances(self):
        key = "etc/config/ttyd"
        disabled = b"config ttyd\n option enable '0'\n option ssl '0'\n"
        for value in (disabled, disabled + self.files[key]):
            p.validate(self.files | {key: value}, DOMAIN)
        with self.assertRaisesRegex(p.ProfileError, "ttyd"):
            p.validate(self.files | {key: disabled + self.files[key].replace(b"ssl '1'", b"ssl '0'")}, DOMAIN)

    def test_adg_and_luci_https_bindings(self):
        web = "etc/config/uhttpd"

        def candidate(address, listener, port=443):
            http = f"http:\n  address: '{address}'\n" if address else ""
            yaml = http.encode() + self.files[p.YAML].replace(b"port_https: 0", f"port_https: {port}".encode())
            return self.files | {p.YAML: yaml, web: self.files[web].replace(b"0.0.0.0:443", listener.encode())}

        # Both fields omitted still enable an ADG wildcard HTTPS bind on 443.
        with self.assertRaisesRegex(p.ProfileError, "冲突"):
            p.validate(self.files | {p.YAML: self.files[p.YAML].replace(b"  port_https: 0\n", b"")}, DOMAIN)
        for address, listener in (
                (None, "0.0.0.0:443"),
                ("0.0.0.0:3000", "192.0.2.1:443"),
                ("0.0.0.0:3000", "[::1]:443"),
                ("[::]:3000", "127.0.0.1:443"),
                ("192.0.2.1:3000", "443"),
                ("192.0.2.1:3000", "0.0.0.0:443"),
                ("192.0.2.1:3000", "192.0.2.1:443"),
                ("[::ffff:192.0.2.1]:3000", "192.0.2.1:443"),
                ("[::]:3000", "[2001:db8::1]:443"),
                ("[2001:db8::1]:3000", "[::]:443"),
                ("[2001:db8::1]:3000", "[2001:0db8::1]:443"),
                ("[::1]:3000", "0.0.0.0:8443 [::1]:443"),
                ("[::1]:3000", "0.0.0.0:8443'\n list listen_https '[::1]:443")):
            with self.subTest(address=address, listener=listener), self.assertRaisesRegex(p.ProfileError, "冲突"):
                p.validate(candidate(address, listener), DOMAIN)

        for address, listener, port in (
                ("0.0.0.0:3000", "443", 0),
                ("0.0.0.0:3000", "443", 8443),
                ("192.0.2.1:3000", "192.0.2.2:443", 443),
                ("[2001:db8::1]:3000", "[2001:db8::2]:443", 443),
                ("[::1]:3000", "0.0.0.0:443", 443),
                ("127.0.0.1:3000", "[::]:443", 443)):
            with self.subTest(address=address, listener=listener, port=port):
                p.validate(candidate(address, listener, port), DOMAIN)
        with self.assertRaises(p.ProfileError) as error:
            p.validate(candidate("private-example:3000", "443"), DOMAIN)
        self.assertNotIn("private-example", str(error.exception))
        data = candidate("[::1]:3000", "8443")
        data[web] += b"config uhttpd 'other'\n option listen_https '[::1]:443'\n"
        with self.assertRaisesRegex(p.ProfileError, "冲突"):
            p.validate(data, DOMAIN)
        p.validate(data | {web: data[web] + b" option enabled 0\n"}, DOMAIN)

    def test_http_and_https_share_the_same_tcp_ports(self):
        web = "etc/config/uhttpd"
        for address, https, http in (("0.0.0.0:443", 0, "80"), ("[::]:3000", 8080, "127.0.0.1:8080"),
                                     ("127.0.0.1:3000", 0, "3000"), ("127.0.0.1:8080", 8080, "80")):
            yaml = f"http:\n  address: '{address}'\n".encode() + self.files[p.YAML].replace(
                b"port_https: 0", f"port_https: {https}".encode())
            listeners = self.files[web].replace(
                b"list listen_https", f"list listen_http '{http}'\n list listen_https".encode())
            with self.subTest(address=address, https=https, http=http), self.assertRaisesRegex(p.ProfileError, "冲突"):
                p.validate(self.files | {p.YAML: yaml, web: listeners}, DOMAIN)
        yaml = b"http:\n  address: '127.0.0.1:3000'\n" + self.files[p.YAML]
        listeners = self.files[web] + b"config uhttpd 'other'\n list listen_http '192.0.2.1:3000'\n"
        p.validate(self.files | {p.YAML: yaml, web: listeners}, DOMAIN)

    def test_only_supported_acme_key_types(self):
        path = "etc/config/acme"
        for kind in (b"ec256", b"ec384", b"rsa2048", b"rsa3072", b"rsa4096"):
            p.validate(self.files | {path: self.files[path] + b" option key_type " + kind + b"\n"}, DOMAIN)
        with self.assertRaises(p.ProfileError):
            p.validate(self.files | {path: self.files[path] + b" option key_type unknown\n"}, DOMAIN)

    def test_upstream_mode_rejects_only_incompatible_resolver_settings(self):
        dhcp, adg = "etc/config/dhcp", "etc/config/aghmanager"
        for line in (b"config dnsmasq", b"option port '0'", b"option port '5335'", b"option disabled '1'",
                     b"list server '192.0.2.1'", b"list server '/#/192.0.2.1'", b"list server '/*/192.0.2.1'",
                     b"list server '/.../192.0.2.1'", b"list server '/office/*./192.0.2.1'"):
            with self.subTest(line=line), self.assertRaises(p.ProfileError):
                p.validate(self.files | {dhcp: self.files[dhcp] + line + b"\n"}, DOMAIN)
        for mode in (b"none", b"redirect"):
            p.validate(self.files | {adg: self.files[adg].replace(b"dnsmasq-upstream", mode),
                                     dhcp: self.files[dhcp] + b"list server '192.0.2.1'\n"}, DOMAIN)

    def test_read_permanent_device_identity_or_kernel_confirmed_fallback(self):
        box = shutil.which(os.environ.get("BUSYBOX", "busybox"))
        (self.tmp / "cat").symlink_to(box)
        (self.tmp / "address").write_bytes(TEST_LAN)
        def fixture_query(config, command):
            script = r"""
id() { echo 0; }
uci() {
    case "$3" in
        network.wan.device) echo eth0 ;;
        network.wan.proto) echo pppoe ;;
        acme.*|ddns.*) echo fixture.example.org ;;
        *) return 1 ;;
    esac
}
ethtool() { [ "$*" = '-P eth0' ] && [ -s permanent ] && cat permanent; }
""" + command.replace("/sys/class/net/eth0/", "./")
            self.assertNotIn("/sys/", script)
            result = subprocess.run([box, "ash", "-c", script], cwd=self.tmp, env={"PATH": str(self.tmp)},
                                    capture_output=True, timeout=5)
            p.check(result.returncode == 0)
            return result.stdout
        self.enterContext(patch.object(store, "read_router", side_effect=fixture_query))
        for source in (None, "1", "2", "3"):
            if source is not None:
                (self.tmp / "addr_assign_type").write_text(source + "\n")
            with self.subTest(source=source), self.assertRaises(p.ProfileError):
                store.verify_target("master", DOMAIN, DOMAIN)
        other = b"02:00:00:00:99:99\n"
        (self.tmp / "permanent").write_bytes(b"Permanent address: " + other)
        self.assertEqual(store.verify_target("master", DOMAIN, DOMAIN), other)
        (self.tmp / "addr_assign_type").write_text("0\n")
        (self.tmp / "permanent").write_bytes(b"Permanent address: not set\n")
        self.assertEqual(store.verify_target("master", DOMAIN, DOMAIN), TEST_LAN)
        for bad in (b"00:00:00:00:00:00\n", b"01:00:00:00:00:00\n"):
            (self.tmp / "permanent").write_bytes(b"Permanent address: " + bad)
            with self.assertRaises(p.ProfileError):
                store.verify_target("master", DOMAIN, DOMAIN)

    def test_runtime_dns_takeover_and_oversized_records(self):
        for setting in (b"option luci_adguardhome_owner 'tmp'", b"option noresolv '1'", b"option noresolv 'enabled'",
                        b"list server '127.0.0.1#5335'", b"list addnmount '/tmp/etc/passwall'"):
            with self.subTest(setting=setting), self.assertRaises(p.ProfileError):
                p.normalize("etc/config/dhcp", b"config dnsmasq\n " + setting + b"\n")
        p.normalize("etc/config/dhcp", b"config dnsmasq\n list server '192.0.2.3'\n")
        with self.assertRaises(p.ProfileError):
            p.validate(self.files | {p.ICON_DIR + "1.png": b"\x89PNG\r\n\x1a\n" + bytes(262144)}, DOMAIN)
        with patch.object(p, "MAX", len(p.archive(self.files)) - 1), self.assertRaises(p.ProfileError):
            p.validate(self.files, DOMAIN)

    def test_private_access_format_is_strict_and_not_logged(self):
        for port, name in ((1, "_"), (65535, "a" * 31), (22, "user_1-b")):
            access = p.RouterAccess(port, name)
            self.assertEqual(p.RouterAccess.decode(access.encode()), access)
        self.assertNotIn(ACCESS.admin_name, repr(ACCESS))
        self.assertNotIn(str(ACCESS.ssh_port), repr(ACCESS))
        for port in (0, -1, 65536, "22", True, None):
            with self.assertRaises(p.ProfileError):
                p.RouterAccess(port, ACCESS.admin_name)
        for name in ("", "root", "0user", "-bad", "bad:name", "user\n", "a" * 32, "a\x00", "名", None):
            with self.assertRaises(p.ProfileError):
                p.RouterAccess(ACCESS.ssh_port, name)
        raw = ACCESS.encode()
        for bad in (raw[:-1], raw + b"extra\n", raw.replace(b"2222", b"02222"), raw.replace(b"2222", b"65536"),
                    raw.replace(b"testadmin", b"root"), raw.replace(b"router", b"vps"), raw + raw,
                    raw.replace(b"testadmin", b"a\x00"), raw.replace(b"testadmin", b"a\xff")):
            with self.assertRaises(p.ProfileError) as exc:
                p.RouterAccess.decode(bad)
            self.assertNotIn(ACCESS.admin_name, str(exc.exception))

    def test_dropbear_matches_selected_enabled_root_listener(self):
        name = "etc/config/dropbear"
        listener = self.files[name]
        other = b"config dropbear 'lan'\n option Port 22\n option Interface lan\n"
        for body in (other + listener, listener + other, listener + b" option PasswordAuth off\n",
                     listener + b" option Interface wan\n", listener + b" option Interface 'lan wan'\n",
                     listener + b" option DirectInterface wan\n option Interface lan\n"):
            p.validate(self.files | {name: body}, DOMAIN, access=ACCESS)
        for body in (other, other + b"config unrelated\n option Port 2222\n", other + listener + b" option enable 0\n",
                     other + listener + b" option RootLogin off\n", listener + b" option Port 2222\n",
                     listener + b" option Interface lan\n", listener + b" option DirectInterface lan\n",
                     listener + b" option Interface wan\n option DirectInterface 'lan wan'\n",
                     other.replace(b"Interface lan", b"Interface wan") + listener + b" option Interface lan\n",
                     listener.replace(b"option", b"list"), listener.replace(b"2222", b"0")):
            with self.assertRaises(p.ProfileError):
                p.validate(self.files | {name: body}, DOMAIN, access=ACCESS)
        with patch.object(store, "read_router") as read, self.assertRaises(p.ProfileError):
            store.delivery(self.files | {name: other}, "master", TEST_LAN, ACCESS)
        read.assert_not_called()

    def test_encrypted_access_records_are_bound_to_scope_and_private_revision(self):
        def armor(data):
            return p.age(data, recipient=self.pub, armor=True)

        raw = b"terry-v1/access/vps\n" + b"a"*64 + b"\n" + b"b"*64 + b"\n"
        record = armor(raw)
        router = armor(ACCESS.encode())
        verify = self.enterContext(patch.object(store, "verify_private"))
        run = self.enterContext(patch.object(store, "run"))
        main = "e" * 40
        for revision in (None, "c" * 40, "d" * 64):
            run.reset_mock()
            run.side_effect = ([main.encode() + b"\n"] if revision is None else []) + [record, router]
            self.assertEqual(store.connection_settings(self.identity, revision), ("a"*64, "b"*64, ACCESS))
            if revision is None:
                self.assertIn(f"repos/{self.settings.repository}/commits/main", run.call_args_list[0].args)
            for call in run.call_args_list:
                self.assertIn("GET", call.args)
            self.assertEqual([call.args[-1] for call in run.call_args_list[-2:]],
                             [f"repos/{self.settings.repository}/contents/access/{key}.age?ref={revision or main}"
                              for key in ("vps", "router")])
        self.assertEqual(verify.call_count, 3)
        for bad in ("bad/ref", "a" * 39, "a" * 41, "a" * 63, "a" * 65):
            with self.assertRaises(p.ProfileError):
                store.connection_settings(self.identity, bad)
            run.side_effect = [bad.encode()]
            with self.assertRaises(p.ProfileError):
                store.connection_settings(self.identity)
        for value in (b"", raw, record[:100], record + b"A"*4096, armor(raw[:-2]),
                      armor(raw.replace(b"access", b"common")), armor(raw + b"extra\n"), router):
            run.side_effect = [value]
            with self.assertRaises(p.ProfileError):
                store.connection_settings(self.identity, main)
        for value in (b"", ACCESS.encode(), record, router[:100], router + b"A"*4096,
                      armor(ACCESS.encode()[:-1]), p.ProfileError("missing")):
            run.side_effect = [record, value]
            with self.assertRaises(p.ProfileError):
                store.connection_settings(self.identity, main)
        for name in ("access/vps.age", "access/router.age", "admin_name"):
            with self.assertRaises(p.ProfileError):
                p.expand(p.items(self.files) | {name: record}, DOMAIN)

    def test_scope_and_privacy(self):
        for name in ("etc/config/ttyd", p.NETWORK, "etc/config/arpbind", "etc/config/acme", p.YAML,
                     "etc/config/dhcp", "etc/config/pushbot", "etc/hosts"):
            with self.assertRaises(p.ProfileError):
                store.relative("common", name)
        for name in ("etc/config/upnpd", "etc/config/dropbear", "authorized_keys", "etc/config/passwall",
                     "etc/config/fwx", "etc/passwall/rules/new", "etc/fwxd/new", "usr/bin/pushbot/api/ipv4.list"):
            self.assertEqual(store.relative("common", name), Path("common", name + ".age"))
        with patch.object(store, "run", return_value=json.dumps(
                {"full_name": self.settings.repository, "private": False, "visibility": "public", "default_branch": "main"})):
            with self.assertRaises(p.ProfileError):
                store.verify_private()
        with patch.object(store, "snapshot") as snapshot, self.assertRaises(p.ProfileError):
            store.sync(DOMAIN, "fixture", "device", "authorized_keys")
        snapshot.assert_not_called()

    def test_archive_admin_is_transient(self):
        with patch.object(store, "read_router", return_value=TEST_ADMIN) as read:
            payload = store.delivery(self.files, "master", TEST_LAN, ACCESS)
        self.assertNotIn("admin", self.files)
        self.assertNotIn("admin_name", self.files)
        self.assertNotIn(ACCESS.admin_name, read.call_args.args[1])
        self.assertNotIn(ACCESS.encode(), payload)
        self.assertNotIn(TEST_ADMIN.decode(), read.call_args.args[1])
        with tarfile.open(fileobj=io.BytesIO(payload)) as tar:
            self.assertTrue(all(m.isreg() and m.mode == 0o600 and m.uid == 0 for m in tar))
            self.assertEqual(tar.extractfile("admin").read(), TEST_ADMIN)
            self.assertEqual(tar.extractfile("admin_name").read(), ACCESS.admin_name.encode() + b"\n")
            self.assertEqual(tar.extractfile("device").read(), TEST_LAN)
        for invalid in (b"", b"!\n", TEST_ADMIN*2, b"$6$short$bad\n"):
            with patch.object(store, "read_router", return_value=invalid), self.assertRaises(p.ProfileError):
                store.delivery(self.files, "master", TEST_LAN, ACCESS)

    def test_sync_dropbear_rejects_removal_of_the_selected_management_port(self):
        with patch.object(store, "snapshot", return_value=nullcontext((self.tmp, "rev", {"domain": (DOMAIN, b"mock")}))), \
                patch.object(router_ssh, "connection", return_value=nullcontext(("master", self.identity, ACCESS))), \
                patch.object(p, "open_for_sync", return_value=self.files.copy()), \
                patch.object(store, "read_router", side_effect=[TEST_LAN, b"config dropbear\n option Port 22\n"]), \
                patch.object(store, "update") as update, self.assertRaises(p.ProfileError):
            store.sync(DOMAIN, "fixture", "common", "etc/config/dropbear")
        update.assert_not_called()

    def test_migration_is_explicit_and_never_changes_other_routers(self):
        with patch.object(store, "snapshot") as snapshot:
            for port in (None, 3333):
                with self.assertRaisesRegex(p.ProfileError, "公共层"):
                    store.sync(DOMAIN, "fixture", "device", store.DROPBEAR, migration_port=port)
            for name, port in (("etc/config/network", 3333), (store.DROPBEAR, 0), (store.DROPBEAR, True)):
                with self.assertRaises(p.ProfileError):
                    store.sync(DOMAIN, "fixture", "common", name, migration_port=port)
            snapshot.assert_not_called()
        with patch.object(store, "snapshot", return_value=nullcontext((self.tmp, "rev", {"domain": (DOMAIN, b"mock")}))), \
                patch.object(store, "run", return_value=b"fixture.example.org\0other.example.org\0"), \
                patch.object(router_ssh, "connection") as connect, self.assertRaises(p.ProfileError):
            store.sync(DOMAIN, "fixture", "common", store.DROPBEAR, migration_port=3333)
        connect.assert_not_called()

    def test_sync_current_port_can_replace_an_old_dropbear_template(self):
        next_access = p.RouterAccess(3333, ACCESS.admin_name)
        replacement = b"config dropbear\n option Port 3333\n"
        records = {}
        for k, data in p.items(self.files).items():
            scope = "common" if p.shared(k) else DOMAIN
            records[k] = (scope, p.seal(scope, k, data, self.pub))
        with self.assertRaises(p.ProfileError):
            p.unseal(DOMAIN, records, self.identity, access=next_access)
        with patch.object(store, "snapshot", return_value=nullcontext((self.tmp, "rev", records))), \
                patch.object(store, "directories", return_value={"fixture": DOMAIN}), \
                patch.object(router_ssh, "connection", return_value=nullcontext(("master", self.identity, next_access))), \
                patch.object(store, "read_router", side_effect=[TEST_LAN, replacement]), \
                patch.object(store, "update") as update, patch("sys.stdout", new_callable=io.StringIO):
            store.sync(DOMAIN, "fixture", "common", store.DROPBEAR)
            update.assert_called_once_with(self.tmp, "rev", "common", store.DROPBEAR, replacement, self.pub)

    def test_sync_cli_infers_profile_and_refuses_mismatch_before_snapshot(self):
        settings = delivery_config.Settings(self.settings.repository, self.settings.identity,
                                            self.settings.target, "example.org")
        args = ["profile_store.py", "sync", "--scope", "device", "--item", "etc/config/dhcp", "--router"]
        with patch.object(delivery_config, "load", return_value=settings), patch.object(store.os, "umask"), \
                patch.object(store, "snapshot", side_effect=p.ProfileError("reached snapshot")) as snapshot:
            for name in ("second", "SECOND.example.org."):
                with patch.object(sys, "argv", args + [name]), self.assertRaisesRegex(p.ProfileError, "reached"):
                    store.main()
                snapshot.assert_called_once_with("second")
                snapshot.reset_mock()
            for extra in (["192.0.2.5"], ["second", "--profile", "fixture"], ["a.b.example.org"]):
                with patch.object(sys, "argv", args + extra), self.assertRaises(p.ProfileError):
                    store.main()
                snapshot.assert_not_called()

    def test_optional_records_can_be_absent_during_common_sync(self):
        files = self.files.copy()
        files.pop(p.ICON_DIR + "default.png")
        files.pop(p.POLICY)
        trim = files.pop(p.FSTRIM)
        subprocess.run(["git", "init", "-q", "-b", "main"], cwd=self.tmp, check=True)
        store.initial(self.tmp, DOMAIN, files)
        subprocess.run(["git", "add", "common", "profiles"], cwd=self.tmp, check=True)
        subprocess.run(["git", "-c", "user.email=test@example.org", "-c", "user.name=Test",
                        "commit", "-qm", "seed"], cwd=self.tmp, check=True)
        common = store.read_tree(self.tmp)
        self.assertTrue({"icons.tar", p.FSTRIM, p.POLICY}.isdisjoint(common))
        records = store.read_tree(self.tmp, DOMAIN)
        self.assertEqual(p.unseal(DOMAIN, records, self.identity, access=ACCESS), files)
        with patch.object(store, "snapshot", return_value=nullcontext((self.tmp, "rev", records))), \
                patch.object(router_ssh, "connection", return_value=nullcontext(("master", self.identity, ACCESS))), \
                patch.object(store, "read_router", side_effect=[TEST_LAN, trim]), \
                patch.object(store, "update") as update, patch("sys.stdout", new_callable=io.StringIO):
            store.sync(DOMAIN, "fixture", "common", p.FSTRIM)
            update.assert_called_once_with(self.tmp, "rev", "common", p.FSTRIM, trim, self.pub)
        with patch.object(store, "snapshot", return_value=nullcontext((self.tmp, "rev", records))), \
                patch.object(router_ssh, "connection", return_value=nullcontext(("master", self.identity, ACCESS))), \
                patch.object(store, "read_router", side_effect=[TEST_LAN, b"off\nauto_update 05:15\n"]), \
                patch.object(store, "update") as update, patch("sys.stdout", new_callable=io.StringIO):
            store.sync(DOMAIN, "fixture", "device", p.POLICY)
            update.assert_called_once_with(self.tmp, "rev", DOMAIN, p.POLICY, b"auto_off 05:15\n", self.pub)

    def test_real_age_private_roundtrip_and_single_file_git_sync(self):
        # Real ephemeral Ed25519 identity, in-memory age decryption and local Git.
        repo = self.tmp / "private"
        repo.mkdir()
        def git(*args, directory=repo):
            return subprocess.check_output(["git", *args], cwd=directory, stderr=subprocess.DEVNULL)
        git("init", "-q", "-b", "main")
        store.initial(repo, DOMAIN, self.files)
        self.assertTrue(all(x.read_bytes().startswith(b"age-encryption.org/v1\n") for x in repo.rglob("*.age")))
        for f in repo.rglob("*.age"):
            self.assertNotIn(b"mock-old", f.read_bytes())
        git("add", "common", "profiles")
        git("-c", "user.email=test@example.org", "-c", "user.name=Test", "commit", "-qm", "seed")
        target = self.tmp / "remote.git"
        git("clone", "--bare", str(repo), str(target))
        with patch.object(store, "remote", return_value=str(target)), patch.object(store, "verify_private"), \
                patch.dict(os.environ, {"GIT_CONFIG_NOSYSTEM": "1"}), \
                patch.object(store, "gh_environment", return_value={
                    "PATH": os.environ["PATH"], "HOME": str(self.tmp), "GIT_AUTHOR_NAME": "Test",
                    "GIT_AUTHOR_EMAIL": "test@example.org", "GIT_COMMITTER_NAME": "Test",
                    "GIT_COMMITTER_EMAIL": "test@example.org"}):
            with store.snapshot("fixture") as (root, rev, records):
                self.assertEqual(p.unseal(DOMAIN, records, self.identity, access=ACCESS), self.files)
                with self.assertRaises(p.ProfileError):
                    p.unseal(DOMAIN, records, self.identity, access=p.RouterAccess(22, "other"))
                wrong = records | {"etc/config/passwall": records["etc/config/luci"]}
                with self.assertRaises(p.ProfileError):
                    p.unseal(DOMAIN, wrong, self.identity, access=ACCESS)
                bad = records | {"domain": (DOMAIN, records["domain"][1][:-1])}
                with self.assertRaises(p.ProfileError):
                    p.unseal(DOMAIN, bad, self.identity, access=ACCESS)
            name = "etc/passwall/rules/domains_excluded"
            value = b"new.example.org\n"
            with patch.object(router_ssh, "connection", return_value=nullcontext(("master", self.identity, ACCESS))), \
                    patch.object(store, "read_router", side_effect=[TEST_LAN, value]) as read, \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                store.sync(DOMAIN, "fixture", "common", name)
                self.assertNotIn(value.decode(), output.getvalue())
                self.assertEqual(read.call_count, 2)
            with store.snapshot("fixture") as (root, new, updated):
                self.assertNotEqual(rev, new)
                self.assertEqual([n for n in records if records[n] != updated[n]], [name])
                self.assertEqual(p.unseal(DOMAIN, updated, self.identity, access=ACCESS), self.files | {name: value})
            # An explicitly selected device file must stop inheriting even
            # when its live value equals the common file on the day of sync.
            with patch.object(router_ssh, "connection", return_value=nullcontext(("master", self.identity, ACCESS))), \
                    patch.object(store, "read_router", side_effect=[TEST_LAN, value] * 2), \
                    patch("sys.stdout", new_callable=io.StringIO):
                store.sync(DOMAIN, "fixture", "device", name)
                pinned = git("rev-parse", "HEAD", directory=target)
                self.assertNotEqual(pinned.strip().decode(), new)
                changed = git("diff", "--name-only", "HEAD^", "HEAD", directory=target).splitlines()
                self.assertEqual(changed, [f"profiles/{DOMAIN}/{name}.age".encode()])
                store.sync(DOMAIN, "fixture", "device", name)
                self.assertEqual(git("rev-parse", "HEAD", directory=target), pinned)
            with store.snapshot("fixture") as (root, new, updated):
                store.update(root, new, "common", name, b"changed common\n", self.pub)
            with store.snapshot("fixture") as (_, _, updated):
                self.assertEqual(updated[name][0], DOMAIN)
                self.assertEqual(p.unseal(DOMAIN, updated, self.identity, access=ACCESS)[name], value)
            replacement = b"config dropbear\n option Port 3333\n option Interface wan\n"
            with patch.object(router_ssh, "connection", return_value=nullcontext(("master", self.identity, ACCESS))) as conn, \
                    patch.object(store, "read_router", side_effect=[TEST_LAN, replacement]), \
                    patch("sys.stdout", new_callable=io.StringIO) as output:
                store.sync(DOMAIN, "fixture", "common", store.DROPBEAR, migration_port=3333)
                self.assertEqual(conn.call_args.kwargs["migration_port"], 3333)
                self.assertNotIn(ACCESS.admin_name, output.getvalue())
            changed = git("diff", "--name-only", "HEAD^", "HEAD", directory=target).splitlines()
            self.assertEqual(changed, [b"access/router.age", b"common/etc/config/dropbear.age"])
            locked = git("show", "HEAD:access/router.age", directory=target)
            migrated = p.RouterAccess.decode(p.age(locked, identity=self.identity))
            self.assertEqual(migrated, p.RouterAccess(3333, ACCESS.admin_name))
            with store.snapshot("fixture") as (_, _, updated):
                self.assertEqual(p.unseal(DOMAIN, updated, self.identity, access=migrated)[store.DROPBEAR], replacement)
