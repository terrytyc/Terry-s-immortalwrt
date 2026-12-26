"""Exercise the two independent Geo releases without network or a firmware build."""

import hashlib
import io
import json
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
        script = r'''
uci() {
    [ "$*" = "-q get passwall.@global_rules[0].v2ray_location_asset" ] && echo "$configured"
}
timeout() {
    [ "$XRAY_LOCATION_ASSET" = "$configured" ] || return 1
    [ "$*" = "60 /usr/bin/xray run -test -format json -c stdin:" ] || return 1
    cat
    return "$status"
}
''' + function.replace("/usr/share/v2ray", '"$assets"') + "\npasswall_geodata\n"

        def check(ports, configured=None, status=0):
            env = dict(PATH=os.environ["PATH"], ports=str(ports), assets=str(self.out),
                       configured=str(configured or self.out) + "/", status=str(status))
            return subprocess.run([os.environ.get("BUSYBOX", "busybox"), "ash", "-c", script],
                                  env=env, capture_output=True)

        result = check(2)
        self.assertEqual(result.returncode, 0, result.stderr)
        rules = json.loads(result.stdout)["routing"]["rules"]
        self.assertEqual(rules[0]["ip"], ["geoip:cn"])
        self.assertEqual(rules[1]["domain"], ["geosite:cn"])
        self.assertNotEqual(check(2, status=1).returncode, 0)
        self.assertNotEqual(check(2, configured=self.base).returncode, 0)
        self.assertEqual(check(1, status=1).returncode, 0)
        (self.out / "geoip.dat").write_bytes(b"")
        self.assertNotEqual(check(4).returncode, 0)
