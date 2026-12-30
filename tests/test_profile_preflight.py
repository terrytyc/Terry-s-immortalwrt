"""Offline checks of full candidate templates before private sync or delivery."""
from contextlib import nullcontext
import unittest
from unittest.mock import patch

import test_router_profile as fixture


p, store, DOMAIN = fixture.p, fixture.store, fixture.DOMAIN
WEB, DDNS = "etc/config/uhttpd", "etc/config/ddns"


class ProfilePreflight(unittest.TestCase):
    def setUp(self):
        sample = fixture.Profile()
        self.addCleanup(sample.doCleanups)
        sample.setUp()
        self.files = sample.files

    def validate(self, path, data):
        p.validate(self.files | {path: data}, DOMAIN, access=fixture.ACCESS)

    def test_all_packages_reject_incomplete_statements_and_hide_contents(self):
        for name in p.CONFIGS:
            path = "etc/config/" + name
            with self.subTest(name=name), self.assertRaises(p.ProfileError) as error:
                self.validate(path, self.files[path] + b" option note 'private-example\n")
            self.assertNotIn("private-example", str(error.exception))
        for data in (b"option orphan '1'\nconfig zone\n", b"config zone\n option missing\n",
                     b"config zone 'wan' extra\n", b"config zone\n option bad.name 'value'\n",
                     b"config zone\n unknown key value\n", b"config zone\n list net a b\n",
                     b"config rule 'main'\nconfig zone 'main'\n",
                     b"config zone\n option title \xff\n", b"config zone\n list net trailing\\"):
            with self.subTest(data=data), self.assertRaises(p.ProfileError):
                p.normalize("etc/config/firewall", data)

    def test_multiline_quotes_comments_and_record_boundaries(self):
        data = (b"# comment with ' unmatched\nconfig rule 'option' # comment; ignored\n"
                b" option remarks 'it'\\''s a rule'\n option blank ''\n"
                b" list domains 'example.org\n#still text; ;\nconfig zone'\n"
                b' list domains "second; # still quoted" # ignored "\n'
                b"config rule; option name \\\n 'other'")
        self.assertEqual(p.normalize("etc/config/firewall", data), data)
        self.assertEqual(b"".join(raw.encode() for raw, _ in p.uci_lines(data)), data)
        self.assertEqual(p.config_sections(data), [
            ("rule", "option", {"remarks": "it's a rule", "blank": "",
                                "domains": ["example.org\n#still text; ;\nconfig zone",
                                            "second; # still quoted"]}),
            ("rule", None, {"name": "other"})])
        path = "etc/config/passwall"
        self.validate(path, self.files[path] + data)
        with self.assertRaises(p.ProfileError):
            self.validate(path, self.files[path] + b"option missing\nconfig\n")

    def test_ddns_matches_only_the_first_service_section(self):
        option = (" option lookup_host '" + DOMAIN + "'\n").encode()
        self.validate(DDNS, b"config ddns 'global'\nconfig service 'main'\n option enabled 1\n"
                      + option + b"config extra\n option lookup_host 'other.invalid'\n")
        for prefix in (b"config service\nconfig other\n", b"config global 'main'\n",
                       b"config service\nconfig service\n", b"config service\n option enabled 0\n",
                       b"config service\n option disabled 1\n"):
            with self.subTest(prefix=prefix), self.assertRaises(p.ProfileError):
                self.validate(DDNS, prefix + option)

    def test_each_web_listener_has_a_valid_port(self):
        for endpoint in (b"443", b"0.0.0.0:1", b"192.0.2.1:65535", b"[::]:443", b"[2001:db8::1]:8443"):
            self.validate(WEB, self.files[WEB].replace(b"0.0.0.0:443", endpoint))
        for endpoint in (b"", b"0", b"65536", b"0.0.0.0:70000", b"0.0.0.0:-1", b"[::]:0",
                         b"[::]443", b"::1:443", b":443", b"192.0.2.999:443", b"443/tcp"):
            # One valid bind must not hide a bad second bind.
            with self.subTest(endpoint=endpoint), self.assertRaises(p.ProfileError):
                self.validate(WEB, self.files[WEB].replace(
                    b"list listen_https", b"list listen_https '" + endpoint + b"'\n list listen_https"))

    def test_adg_optional_server_name_and_https_port(self):
        for server in ("''", DOMAIN, DOMAIN.upper() + "."):
            self.validate(p.YAML, self.files[p.YAML] + f"  server_name: {server}\n  port_https: 0\n".encode())
        for field in (b"server_name: other.example.org", b"server_name: false", b"server_name: [bad]",
                      b"port_https: -1", b"port_https: 65536", b"port_https: true"):
            with self.subTest(field=field), self.assertRaises(p.ProfileError):
                self.validate(p.YAML, self.files[p.YAML] + b"  " + field + b"\n")

    def test_lan_rebuild_never_steals_a_physical_port(self):
        for other in (b"config interface 'guest'\n option device 'eth2'\n",
                      b"config interface 'guest'\n option ifname 'eth2.10 eth12'\n",
                      b"config device\n option type 'bridge'\n option name 'br-guest'\n list ports 'eth2'\n",
                      b"config bridge-vlan\n option device 'br-guest'\n list ports 'eth1:u*'\n"):
            with self.subTest(other=other), self.assertRaisesRegex(p.ProfileError, "br-lan"):
                self.validate(p.NETWORK, self.files[p.NETWORK] + other)
        self.validate(p.NETWORK, self.files[p.NETWORK] +
                      b"config device\n option name 'eth1'\n option mtu 1500\n"
                      b"config interface 'guest'\n option device 'eth2.50'\n"
                      b"config bridge-vlan\n option device 'br-lan'\n list ports 'eth1:t'\n"
                      b"config device\n option type 'bridge'\n option name 'br-guest'\n list ports 'eth2.50'\n")

    def test_sync_never_writes_invalid_candidate(self):
        self.enterContext(patch.object(store, "snapshot", return_value=nullcontext(("repo", "rev", {}))))
        self.enterContext(patch.object(store.router_ssh, "connection",
                                       return_value=nullcontext(("master", "id", fixture.ACCESS))))
        self.enterContext(patch.object(store, "verify_target"))
        read = self.enterContext(patch.object(store, "read_router"))
        write = self.enterContext(patch.object(store, "update"))
        self.enterContext(patch.object(p, "unseal", side_effect=lambda *a, **kw: self.files.copy()))
        for path, data in (("etc/config/firewall", b"config zone\n option name 'incomplete\n"),
                           (DDNS, self.files[DDNS].replace(b"config service", b"config service\nconfig other")),
                           (WEB, self.files[WEB].replace(b":443", b":70000")),
                           (p.YAML, self.files[p.YAML] + b"  server_name: other.example.org\n"),
                           (p.NETWORK, self.files[p.NETWORK] + b"config interface 'dmz'\n option device eth2\n")):
            read.return_value = data
            with self.subTest(path=path), self.assertRaises(p.ProfileError):
                store.sync(DOMAIN, "fixture", "device", path)
            write.assert_not_called()
