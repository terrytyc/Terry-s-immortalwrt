"""Exercise the two independent Geo releases without network or a firmware build."""

import hashlib
import io
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

ROOT = Path(__file__).resolve().parents[1]
with patch.object(sys, "path", [str(ROOT / "scripts"), *sys.path]):
    import passwall_geodata as geo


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

    def test_assembly_refreshes_both_files_and_readback_rejects_stale_or_missing_data(self):
        action = (ROOT / ".github/actions/assemble-firmware/action.yml").read_text()
        steps = ["scripts/passwall_geodata.py", " package/install ", "geo_dir=", " target/install ",
                 "scripts/verify-firmware.sh", "scripts/collect-firmware.sh"]
        offsets = [action.index(s) for s in steps]
        self.assertEqual(offsets, sorted(offsets))
        geo.prepare(self.out)
        image = self.base / "build_dir/target-test/root-x86"
        dest = image / "usr/share/v2ray"
        dest.mkdir(parents=True)
        (dest / "geoip.dat").write_bytes(b"stale")
        env = dict(PATH=os.environ["PATH"], RUNNER_TEMP=str(self.base), SOURCE_DIR=str(self.base),
                   image=str(image), geodata=str(self.out), loop="test")
        install = action[action.index("roots=("):action.index("python3 scripts/component-report.py --snapshot")]
        subprocess.run(["bash", "-euc", install], env=env, check=True)
        for name in ("geoip.dat", "geosite.dat"):
            self.assertEqual((dest / name).read_bytes(), (self.out / name).read_bytes())
            self.assertEqual((dest / name).stat().st_mode & 0o777, 0o644)
        verify = (ROOT / "scripts/verify-firmware.sh").read_text()
        # Like debugfs, the stub exits successfully even for a missing file.
        probe = 'sudo() { cat "$image${3#cat }" || :; }\n' + verify[verify.index("for name in geoip.dat"):]
        probe = probe.split("\ndone\n", 1)[0] + "\ndone\n"

        def accepted():
            result = subprocess.run(["bash", "-euo", "pipefail", "-c", probe], env=env, capture_output=True)
            return result.returncode == 0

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
    assert(c.routing.rules[1].domain[3] == "geosite:netflix")
    assert(c.routing.rules[1].domain[4] == "geosite:disney")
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
        tcp443={inboundTag=tags, port="443", network="tcp,udp", outboundTag="direct"}
    }
    local rules = {{inboundTag={"dns"},outboundTag=err == "route" and "direct" or "proxy"}}
    if overlap[err] then table.insert(rules, 1, overlap[err]) end
    if err == "later-direct" then table.insert(rules, overlap["early-direct"]) end
    return {outbounds={{protocol="vless", tag="proxy"}},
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
            [ "$*" = "60 /usr/bin/xray run -test -format json -c $cache/check.json" ] || return 1
            for name in geoip.dat geosite.dat; do
                [ -L "$XRAY_LOCATION_ASSET/$name" ] && cmp "$configured/$name" "$XRAY_LOCATION_ASSET/$name" || return 1
            done
            cat "$cache/check.json"
            return "$status" ;;
        *) return 1 ;;
    esac
}
''' + function.replace("/usr/share/v2ray", '"$assets"').replace("/tmp/terry-geo.", '"$testdir"/terry-geo.') + "\npasswall_geodata\n"

        def check(ports, configured=None, status=0, fault=""):
            env = dict(PATH=os.environ["PATH"], ports=str(ports), assets=str(self.out),
                       configured=str(configured or self.out) + "/", status=str(status), fault=fault,
                       testdir=str(self.base), LUA_PATH=str(self.base / "?.lua"))
            result = subprocess.run([os.environ.get("BUSYBOX", "busybox"), "ash", "-c", script],
                                    env=env, capture_output=True)
            self.assertFalse(list(self.base.glob("terry-geo.*")))
            return result

        result = check(2)
        self.assertEqual(result.returncode, 0, result.stderr)
        self.assertEqual(result.stdout.splitlines(), [b"off", b"on"])
        for fault in ("later-direct", "unrelated", "udp", "port"):
            with self.subTest(fault=fault):
                self.assertEqual(check(2, fault=fault).returncode, 0)
        for fault in ("doh", "route", "fake", "early-direct", "global", "unknown", "tcp443"):
            with self.subTest(fault=fault):
                self.assertNotEqual(check(2, fault=fault).returncode, 0)
        self.assertNotEqual(check(2, status=1).returncode, 0)
        self.assertNotEqual(check(2, configured=self.base).returncode, 0)
        self.assertEqual(check(1, status=1).returncode, 0)
        (self.out / "geoip.dat").write_bytes(b"")
        self.assertNotEqual(check(4).returncode, 0)
