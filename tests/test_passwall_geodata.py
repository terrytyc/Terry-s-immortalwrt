"""Exercise the two independent Geo releases without network or a firmware build."""

import hashlib
import importlib.util
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import passwall_geodata as geo
    import passwall_rules as rules


class PassWallGeo(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.base = Path(temp.name)
        self.out = self.base / "passwall-geo"
        self.releases, self.files = {}, {}
        for repo, tag, name in (("Loyalsoldier/geoip", "202612240016", "geoip.dat"),
                                ("Loyalsoldier/v2ray-rules-dat", "202612252203", "geosite.dat")):
            raw = b"\x00" + name.encode()
            sums = hashlib.sha256(raw).hexdigest().encode() + b"  " + name.encode() + b"\n"
            assets = []
            for file, content in ((name, raw), (name + ".sha256sum", sums)):
                url = f"https://github.com/{repo}/releases/download/{tag}/{file}"
                self.files[url] = content
                assets.append(dict(name=file, size=len(content), browser_download_url=url,
                                   state="uploaded", digest="sha256:" + hashlib.sha256(content).hexdigest()))
            self.releases[repo] = dict(assets=assets, draft=False, prerelease=False,
                                       tag_name=tag, published_at="2026-12-25")
        self.site = self.releases["Loyalsoldier/v2ray-rules-dat"]
        self.get_json = geo.github.get_json
        self.query = self.enterContext(patch.object(geo.github, "get_json", side_effect=self.release))
        self.enterContext(patch.object(geo.github, "request", side_effect=self.download))

    def download(self, url):
        response = io.BytesIO(self.files[url])
        response.headers = {"Content-Length": str(len(self.files[url]))}
        return response

    def release(self, repo, path):
        self.assertEqual(path, "releases/latest")
        return self.releases[repo]

    def test_both_sources_and_version_receipts(self):
        geo.prepare(self.out)
        self.assertEqual(self.query.call_count, 2)
        versions = (self.out / "version.txt").read_text().splitlines()
        self.assertEqual(len(versions), 2)
        for release in self.releases.values():
            item = release["assets"][0]
            name, url = item["name"], item["browser_download_url"]
            self.assertEqual((self.out / name).read_bytes(), self.files[url])
            self.assertIn(f"{name} {url} {release['tag_name']} sha256={item['digest'][7:]}", versions)

    def test_unreadable_release_response_is_retryable_and_leaves_no_geo_files(self):
        self.query.side_effect = self.get_json
        with (patch.object(geo.github.time, "sleep"), patch("builtins.print"),
              patch.object(geo.github, "request", side_effect=lambda *args, **kwargs: io.BytesIO(b"null")) as request):
            self.assertEqual(geo.main([str(self.out)]), 75)
            self.assertEqual(request.call_count, 3)
            self.assertEqual(list(self.base.iterdir()), [])

    def test_only_exhausted_download_errors_are_retryable(self):
        with patch.object(geo.github.time, "sleep"), patch("builtins.print"):
            with patch.object(geo.github, "request", side_effect=TimeoutError) as download:
                self.assertEqual(geo.main([str(self.out)]), 75)
                self.assertEqual(download.call_count, 3)
            data = self.site["assets"][0]
            with patch.dict(self.files, {data["browser_download_url"]: b"x" * data["size"]}):
                with self.assertRaisesRegex(ValueError, "SHA256"):
                    geo.main([str(self.out)])
            self.assertEqual(list(self.base.iterdir()), [])
            self.assertEqual(geo.main([str(self.out)]), 0)

    def test_reject_unpublished_misplaced_or_ambiguous_assets(self):
        items = self.site["assets"]
        for changes in (dict(draft=True), dict(prerelease=True), dict(published_at=None), dict(tag_name="latest"),
                        dict(assets=items[:1]), dict(assets=items + items[:1])):
            with self.subTest(changes=changes), patch.dict(self.site, changes), self.assertRaises(ValueError):
                geo.prepare(self.out)
        for changes in (dict(digest=None), dict(browser_download_url="https://example.org/geosite.dat"),
                        dict(size=0), dict(size=10**9), dict(state="open")):
            with self.subTest(changes=changes), patch.dict(items[0], changes), self.assertRaises(ValueError):
                geo.prepare(self.out)
        self.assertFalse(self.out.exists())

    def test_reject_damaged_data_and_wrong_publisher_checksum_without_partial_pair(self):
        data, sums = self.site["assets"]
        url = data["browser_download_url"]
        for bad in (self.files[url][:-1], b"x" * data["size"]):
            with patch.dict(self.files, {url: bad}), self.assertRaisesRegex(ValueError, "SHA256"):
                geo.prepare(self.out)
        bad = self.files[sums["browser_download_url"]].replace(b"geosite.dat", b"invalid.dat")
        with patch.dict(self.files, {sums["browser_download_url"]: bad}), \
                patch.dict(sums, digest="sha256:" + hashlib.sha256(bad).hexdigest()), \
                self.assertRaisesRegex(ValueError, "Publisher checksum"):
            geo.prepare(self.out)
        self.assertEqual(list(self.base.iterdir()), [])

    def installed_passwall(self, image):
        store = image / "usr/share/passwall/rules"
        store.mkdir(parents=True)
        (store.parent / "rule_update.lua").write_text(
            'local excluded_domain = {"example.org", "other.cn"}\n')
        for name in (*rules.RULES, "chnroute.nft", "chnroute6.nft"):
            (store / name).write_bytes(b"stale")
        custom = image / "etc/passwall/rules"
        custom.mkdir(parents=True)
        (custom / "chnlist").write_bytes(b"personal")
        binary = image / "usr/bin/geoview"
        binary.parent.mkdir(parents=True)
        binary.write_text(r"""#!/bin/sh
set -eu
image_root=${0%/usr/bin/geoview}
[ "$1 $3 $5 $7" = "-input -type -list -lowmem=true" ]
[ "$2" = "$image_root/usr/share/v2ray/$4.dat" ]
[ "$(wc -c < "$2")" -gt 1 ]
case "$4/$6/${8-}" in
    geoip/cn/-ipv6=false) printf '%s\n' 192.0.2.0/24 0.0.0.0/0 192.0.2.0/24 2001:db8::/32 ;;
    geoip/cn/-ipv4=false) printf '%s\n' 2001:db8::/32 ::/0 :: 192.0.2.0/24 ;;
    geosite/gfw/) printf '%s\n' full:z.net test.EXAMPLE.org example.org other.cn notexample.org \
        192.0.2.1 '#skip.org' '@ad.net' '[skip.net]' 'regexp:^foo.net' z.net ;;
    geosite/cn/) printf '%s\n' full:example.org a.cn a.cn 1.1.1.1 plain ;;
    *) exit 1 ;;
esac
""")
        binary.chmod(0o755)
        return store

    def test_excluded_table_allows_format_changes_but_not_lua_expressions(self):
        source = """
        --[=[ local excluded_domain = {"ignored.org"} ]=]
        local s = [[
        local excluded_domain = {"also-ignored.org"}
        ]]
          local excluded_domain -- e.g. two hosts
            = { -- braces } and separators , in comments
            "xn--test.example"; --[[ {"ignore.me"} ]]
              'other.cn', -- trailing separator
            }
        """
        self.assertEqual(rules.exclusions(source), {"xn--test.example", "other.cn"})
        for invalid in (source + source, '--[[\nlocal excluded_domain = {"ignored.org"}\n]]',
                        'local excluded_domain = {"a.b", build_list()}',
                        'local excluded_domain = {"a.b" .. ".cn"}'):
            with self.subTest(invalid=invalid), self.assertRaises(ValueError):
                rules.exclusions(invalid)

    def test_explicit_empty_exclusion_table_keeps_all_gfw_domains(self):
        for body in ("", "  ", "-- nothing\n", "--[=[ 'ignored.example' ]=]"):
            with self.subTest(body=body):
                self.assertEqual(rules.exclusions(f"local excluded_domain = {{{body}}}"), set())
        for bad in ("{,}", "{;}", "{} or compute()", "{}\nlocal excluded_domain = {}",
                    "{}\nlocal excluded_domain = generate()"):
            with self.subTest(bad=bad), self.assertRaises(ValueError):
                rules.exclusions("local excluded_domain = " + bad)
        image = self.base / "root"
        store = self.installed_passwall(image)
        (store.parent / "rule_update.lua").write_text("local excluded_domain = { -- empty\n}\n")
        geo.prepare(image / "usr/share/v2ray")
        self.out.mkdir()
        rules.install(image, self.out)
        self.assertEqual((store / "gfwlist").read_text().splitlines(),
                         ["example.org", "notexample.org", "other.cn", "test.EXAMPLE.org", "z.net"])

    def test_rule_failures_do_not_publish_partial_lists(self):
        geo.prepare(self.out)
        image = self.base / "root"
        store = self.installed_passwall(image)
        self.enterContext(patch("builtins.print"))
        for last in ([], ["#nothing.example", "127.0.0.1"], subprocess.CalledProcessError(1, "geoview")):
            with self.subTest(last=last), patch.object(rules, "extract", side_effect=[
                    ["192.0.2.0/24"], ["2001:db8::/32"], ["example.invalid"], last]), \
                    self.assertRaises((ValueError, subprocess.CalledProcessError)):
                rules.install(image, self.out)
            self.assertFalse((self.out / "rules").exists())
            self.assertTrue(all(p.read_bytes() == b"stale" for p in store.iterdir()))
        for content in ("", "local excluded_domain = {variable}", 'local excluded_domain = {"example.org",fn()}'):
            with self.subTest(source=content), self.assertRaises(ValueError):
                rules.exclusions(content)
        real = store.rename(store.parent / "elsewhere")
        store.symlink_to(real, target_is_directory=True)
        with self.assertRaisesRegex(ValueError, "redirected"):
            rules.install(image, self.out)

    def test_musl_target_uses_its_own_loader_when_unavailable_on_runner(self):
        root = self.base / "root"
        self.installed_passwall(root)
        geo.prepare(root / "usr/share/v2ray")
        with patch.object(subprocess, "check_output", side_effect=[FileNotFoundError(), b"example.org\n"]) as run:
            self.assertEqual(rules.extract(root, *rules.RULES["chnlist"]), ["example.org"])
        self.assertEqual(run.call_args.args[0][:4],
                         [root / "lib/ld-musl-x86_64.so.1", "--library-path",
                          f"{root}/lib:{root}/usr/lib", root / "usr/bin/geoview"])
        self.assertEqual(run.call_args.kwargs["env"], {"LC_ALL": "C"})

    def test_assembly_refreshes_data_and_rules_and_checks_delivered_bytes(self):
        action = (ROOT / ".github/actions/assemble-firmware/action.yml").read_text()
        steps = ["scripts/passwall_geodata.py", " package/install ", "geo_dir=",
                 "scripts/passwall_rules.py", " target/install ",
                 "scripts/verify-firmware.sh", "scripts/collect-firmware.sh"]
        offsets = [action.index(s) for s in steps]
        self.assertEqual(offsets, sorted(offsets))
        geo.prepare(self.out)
        image = self.base / "build_dir/target-test/root-x86"
        store = self.installed_passwall(image)
        dest = image / "usr/share/v2ray"
        dest.mkdir(parents=True)
        (dest / "geoip.dat").write_bytes(b"stale")
        env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=str(self.base), SOURCE_DIR=str(self.base),
                   image=str(image), geodata=str(self.out), loop="test")
        install = action[action.index("roots=("):action.index("python3 scripts/component-report.py --snapshot")]
        subprocess.run(["bash", "-euc", install], env=env, check=True, cwd=ROOT)
        expected = {"chnroute": "192.0.2.0/24\n", "chnroute6": "2001:db8::/32\n",
                    "gfwlist": "notexample.org\nz.net\n", "chnlist": "a.cn\nexample.org\n"}
        for name, content in expected.items():
            self.assertEqual((store / name).read_text(), content)
            self.assertEqual((store / name).stat().st_mode & 0o777, 0o644)
        self.assertFalse(list(store.glob("*.nft")))
        self.assertEqual((image / "etc/passwall/rules/chnlist").read_bytes(), b"personal")
        for name in ("geoip.dat", "geosite.dat"):
            self.assertEqual((dest / name).read_bytes(), (self.out / name).read_bytes())
            self.assertEqual((dest / name).stat().st_mode & 0o777, 0o644)
        verify = (ROOT / "scripts/verify-firmware.sh").read_text()
        # Like debugfs, the stub exits successfully even for a missing file.
        probe = 'sudo() { cat "$image${3#cat }" || :; }\n' + verify[verify.index("for name in geoip.dat"):]
        probe = probe.split('sudo debugfs -R "cat /usr/share/terry-passwall/', 1)[0]

        def accepted():
            result = subprocess.run(["bash", "-euo", "pipefail", "-c", probe], env=env, capture_output=True)
            return result.returncode == 0

        self.assertTrue(accepted())
        for name, content in expected.items():
            with self.subTest(rule=name):
                path = store / name
                path.write_bytes(b"stale")
                self.assertFalse(accepted())
                path.unlink()
                self.assertFalse(accepted())
                path.write_text(content)
        self.assertTrue(accepted())
        (dest / "geoip.dat").write_bytes(b"stale")
        self.assertFalse(accepted())
        (dest / "geoip.dat").write_bytes((self.out / "geoip.dat").read_bytes())
        (dest / "geosite.dat").unlink()
        self.assertFalse(accepted())

    def test_guest_checks_real_path_and_requires_xray_to_parse_both_rules(self):
        geo.prepare(self.out)
        guest = (ROOT / "scripts/check-guest-defaults.sh").read_text()
        function = guest[guest.index("passwall_geodata() {"):guest.index("pushbot_bark_crypto() {")]
        # Mock the LuCI modules, leaving the guest's real Lua checks in place.
        lua = self.base / "luci/passwall"
        lua.mkdir(parents=True)
        (lua / "api.lua").write_text(r'''
return {jsonc={parse=function(x) return x end, stringify=function(c)
    local tags = c.routing.rules[1].domain
    if tags[1] == "geosite:netflix" then
        assert(tags[2] == "geosite:disney")
        return "samples\n"
    end
    assert(#tags == 2 and tags[1] == "geosite:cn" and tags[2] == "geosite:geolocation-!cn")
    assert(c.routing.rules[2].ip[2] == "geoip:private")
    return c.fakedns and "on" or "off"
end}}
''')
        (lua / "util_xray.lua").write_text(r'''
local api = require "luci.passwall.api"
return {gen_config=function(v)
    assert(api.uci_get_c(v.node).protocol == "vless" and v.no_run == "1")
    assert(v.remote_dns_doh == "https://dns.example.invalid/dns-query,192.0.2.2")
    local err = os.getenv("fault")
    local fake = v.remote_dns_fake == "1" and err ~= "fake"
    local tags = {"other", "dns"}
    local overlap = {
        ["early-direct"]={inboundTag=tags, outboundTag="direct"},
        unrelated={inboundTag={"other"}, outboundTag="direct"},
        udp={inboundTag=tags, network="udp", outboundTag="direct"},
        port={inboundTag=tags, port=53, outboundTag="direct"},
        global={network="tcp", outboundTag="direct"},
        unknown={inboundTag=tags, domain={"example.invalid"}, outboundTag="proxy"},
        range={inboundTag=tags, port="400-450", outboundTag="proxy"},
        list={inboundTag=tags, port="80,443", outboundTag="direct"},
        ["direct-range"]={inboundTag=tags, port="400-450", outboundTag="direct"},
        ["array-network"]={inboundTag=tags, port="443-450", network={"tcp","udp"}, outboundTag="direct"},
        ["dynamic-port"]={inboundTag=tags, port="env:PORT", outboundTag="direct"},
        mixed={inboundTag=tags, port="80, 440-443,8080", outboundTag="direct"},
        exclude={inboundTag=tags, port="80,401-442,444-450", outboundTag="direct"},
        udp443={inboundTag=tags, port="443-450", network="udp", outboundTag="direct"},
        uncertain={inboundTag=tags, ip={"geoip:cn"}, outboundTag="direct"},
        balancer={inboundTag=tags, balancerTag="pool"},
        tcp443={inboundTag=tags, port="443", network="tcp,udp", outboundTag="direct"}
    }
    local rules = {{inboundTag={"dns"},outboundTag=err == "route" and "direct" or "proxy"}}
    local outbounds = {{protocol="vless", tag="proxy"}, {protocol="freedom", tag="direct"}}
    if overlap[err] then table.insert(rules, 1, overlap[err]) end
    if err == "later-direct" then table.insert(rules, overlap["early-direct"]) end
    if err == "only-direct" then rules = {overlap.uncertain, overlap["early-direct"]} end
    if err == "proxy-first" then rules = {overlap.range, overlap["early-direct"]} end
    if err == "maybe-proxy" then rules = {overlap.unknown, overlap["early-direct"]} end
    if err == "default-proxy" then rules = {} end
    if err == "no-rules" then rules = nil end
    if err == "default-with-direct" then rules = {overlap.uncertain} end
    if err == "default-with-proxy" then rules = {overlap.unknown} end
    if err == "default-direct" or err == "default-both-direct" or err == "default-mixed" then
        outbounds[1], outbounds[2] = outbounds[2], outbounds[1]
        rules = {}
        if err == "default-both-direct" then rules = {overlap.uncertain} end
        if err == "default-mixed" then rules = {overlap.unknown} end
    end
    return {outbounds=outbounds,
        dns={tag="dns", servers={{address=err ~= "doh" and "https://dns.example.invalid/dns-query" or "localhost"},
            fake and {address="fakedns"} or nil}},
        fakedns=fake and {{poolSize=256}} or nil,
        routing={rules=rules}}
end}
''')
        script = r'''
uci() {
    [ "$*" = "-q get passwall.@global_rules[0].v2ray_location_asset" ] && echo "$configured"
}
timeout() {
    case "$2" in
        lua) shift 2; lua5.1 "$@" ;;
        /usr/bin/xray)
            if [ "$*" = "15 /usr/bin/xray run -test -format json -c $cache/samples.json" ]; then
                cat "$cache/samples.json"
                [ "$fault" != samples ]
                return
            fi
            [ "$*" = "60 /usr/bin/xray run -test -format json -c $cache/check.json" ] || return 1
            for name in geoip.dat geosite.dat; do
                [ -L "$XRAY_LOCATION_ASSET/$name" ] && cmp "$configured/$name" "$XRAY_LOCATION_ASSET/$name" || return 1
            done
            cat "$cache/check.json"
            return "$status" ;;
        *) return 1 ;;
    esac
}
''' + function.replace("/usr/share/v2ray", '"$assets"').replace("/tmp/terry-geo.", '"$testdir"/terry-geo.') + "\npasswall_geodata 3>&1\n"
        self.assertIn("check passwall-geodata passwall_geodata 3>&1", guest)

        def check(ports, configured=None, status=0, fault="", slash="/"):
            env = dict(PATH=os.environ["PATH"], ports=str(ports), assets=str(self.out),
                       configured=str(configured or self.out) + slash, status=str(status), fault=fault,
                       testdir=str(self.base), LUA_PATH=str(self.base / "?.lua"))
            result = subprocess.run([os.environ.get("BUSYBOX", "busybox"), "ash", "-c", script],
                                    env=env, capture_output=True)
            self.assertFalse(list(self.base.glob("terry-geo.*")))
            return result

        result = check(2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [b"off", b"on", b"samples"])
        for fault in ("later-direct", "unrelated", "udp", "port", "unknown", "range", "exclude", "udp443",
                      "proxy-first", "default-proxy", "default-with-proxy", "no-rules"):
            with self.subTest(fault=fault):
                result = check(2, fault=fault)
                self.assertEqual(result.returncode, 0, result.stderr)
                self.assertNotIn(b"TERRY_WARN", result.stdout)
        for fault in ("uncertain", "maybe-proxy", "default-with-direct", "default-mixed",
                      "dynamic-port", "balancer", "samples"):
            with self.subTest(fault=fault):
                result = check(2, fault=fault)
                self.assertEqual(result.returncode, 0, result.stderr)
                marker = b"passwall-geosite-samples" if fault == "samples" else b"passwall-doh"
                self.assertEqual(result.stdout.splitlines().count(b"TERRY_WARN " + marker), 1)
                self.assertNotEqual(check(2, status=1, fault=fault).returncode, 0)
        for fault in ("doh", "route", "fake", "early-direct", "global", "only-direct", "tcp443", "list",
                      "mixed", "direct-range", "array-network", "default-direct", "default-both-direct"):
            with self.subTest(fault=fault):
                self.assertNotEqual(check(2, fault=fault).returncode, 0)
        self.assertNotEqual(check(2, status=1).returncode, 0)
        self.assertNotEqual(check(2, configured=self.base).returncode, 0)
        self.assertNotEqual(check(2, slash="").returncode, 0)
        self.assertEqual(check(1, status=1).returncode, 0)
        (self.out / "geoip.dat").write_bytes(b"")
        self.assertNotEqual(check(4).returncode, 0)

    def test_guest_only_relays_known_warning_codes(self):
        spec = importlib.util.spec_from_file_location("first_boot", ROOT / "scripts/verify-first-boot.py")
        guest = importlib.util.module_from_spec(spec)
        with patch.object(sys, "path", sys.path.copy()):
            spec.loader.exec_module(guest)
        vm = Mock(before="private-fixture\nTERRY_WARN passwall-doh\r\nTERRY_WARN passwall-geosite-samples\r\n"
                         "TERRY_WARN private-fixture\r\nTERRY_WARN passwall-doh private-fixture\r\n")
        vm.expect_exact.return_value = vm.expect.return_value = 0
        vm.match.group.return_value = "0"
        pexpect = Mock(EOF=EOFError, TIMEOUT=TimeoutError)
        pexpect.spawn.return_value = vm
        with patch.dict(sys.modules, pexpect=pexpect), patch("sys.stdout", new_callable=io.StringIO) as output:
            guest.guest_console([], "25.12.2", 2, None, "full")
        self.assertEqual(output.getvalue().count("::warning::"), 2)
        self.assertNotIn("private-fixture", output.getvalue())
