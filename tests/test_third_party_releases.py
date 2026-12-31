import copy
from contextlib import redirect_stderr, redirect_stdout
import hashlib
from http.client import IncompleteRead
import importlib.util
import io
import json
import zlib
import ssl
import tempfile
import unittest
from pathlib import Path
from unittest.mock import Mock, patch
from urllib.error import HTTPError, URLError
from urllib.request import Request


spec = importlib.util.spec_from_file_location(
    "third_party_releases", Path(__file__).resolve().parents[1] / "scripts/third-party-releases.py")
releases = importlib.util.module_from_spec(spec)
spec.loader.exec_module(releases)
SHA = "e" * 40
DATA = b"ADBd" + b"fixture"


def manager_recipe(version):
    return f"""include $(TOPDIR)/rules.mk
PKG_NAME:=luci-app-adguardhome-manager
PKG_VERSION:={version}
PKG_RELEASE:=
PKG_PO_VERSION:=$(PKG_VERSION)
LUCI_PKGARCH:=all
LUCI_DEPENDS:=+luci-base +curl
define Package/$(PKG_NAME)/preinst
   grep -Fxq -e 4.0.1 -e {version} /usr/share/luci-app-adguardhome/version &&
endef
Package/$(PKG_NAME)/DEPENDS += $(comma) !luci-app-adguardhome
include $(TOPDIR)/feeds/luci/luci.mk
"""


def release(key, tag, *names):
    repo = releases.PROJECTS[key][0]
    return {"id": 1, "draft": False, "prerelease": False, "published_at": "2026-12-01T00:00:00Z",
            "tag_name": tag, "assets": [
                {"id": i + 1, "state": "uploaded", "name": name, "size": len(DATA),
                 "digest": "sha256:" + hashlib.sha256(DATA).hexdigest(),
                 "browser_download_url": releases.public_url(repo, tag, name)} for i, name in enumerate(names)]}


def receipt():
    sources = {}
    key, tag = "adguardhome", "v4.0.2"
    names = [releases.manager_asset(p, "4.0.2") for p in releases.packages(key)]
    names.append("luci-app-adguardhome-manager-4.0.2.apk")
    sources[key] = dict(releases.release_source(key, release(key, tag, *names)), commit=SHA, index_sha256="e" * 64)
    for key, tag in {"oaf": "v7.0.2", "pushbot": "luci-app-pushbot-v6.01-r26"}.items():
        name = f"luci-app-{key}-1-r1.apk"
        sources[key] = dict(releases.release_source(key, release(key, tag, name)), commit=SHA)
    key = "pushbot-bark-crypto"
    helper = release(key, f"{key}-v1.0-r1", f"{key}-1.0-r1_x86_64.apk")
    sources[key] = dict(releases.release_source(key, helper), commit=SHA)
    return {"schema": 1, "sources": sources}


class ThirdPartyReleases(unittest.TestCase):
    def test_manager_requires_both_matching_assets_and_rejects_the_legacy_plugin(self):
        self.assertFalse(releases.belongs("adguardhome", "v3.9.0"))
        self.assertTrue(releases.belongs("adguardhome", "v4.0.0"))
        data = releases.validate(receipt())
        assets = data["sources"]["adguardhome"]["assets"]
        self.assertEqual(set(assets), {"luci-app-adguardhome-manager", "luci-i18n-adguardhome-manager-zh-cn"})
        self.assertEqual(assets[releases.MANAGER_MAIN]["name"],
                         "luci-app-adguardhome-manager-4.0.2-r1-x86_64-full.apk")
        bad = receipt()
        bad["sources"]["adguardhome"]["assets"][releases.MANAGER_MAIN]["name"] = releases.MANAGER_MAIN + "-4.0.2.apk"
        with self.assertRaisesRegex(ValueError, "Manager"):
            releases.validate(bad)
        del assets["luci-i18n-adguardhome-manager-zh-cn"]
        with self.assertRaisesRegex(ValueError, "Manager"):
            releases.validate(data)

    def test_resolution_snapshots_the_matching_manager_index_without_api_credentials(self):
        sources = receipt()["sources"]
        current = b"ADBd" + zlib.compress(b"ADB.indx...4.0.2-r1", wbits=-15)
        with tempfile.TemporaryDirectory() as directory, patch.object(releases.time, "sleep"), \
             patch.object(releases, "resolve_project", side_effect=lambda key: sources[key].copy()), \
             patch.object(releases, "request", side_effect=[
                 io.BytesIO(b"ADB.indx...4.0.1-r1"), io.BytesIO(current)]) as fetch:
            root = Path(directory)
            with patch("builtins.print"):
                self.assertEqual(releases.main(["resolve", directory]), 0)
            self.assertEqual(fetch.call_count, 2)
            fetch.assert_called_with(releases.MANAGER_URL)
            snapshot = root / releases.MANAGER_INDEX
            self.assertEqual(snapshot.read_bytes(), current)
            manifest = (root / releases.RECEIPT).read_bytes()
            project = json.loads(manifest)["sources"]["adguardhome"]
            self.assertEqual(project["index_sha256"], hashlib.sha256(current).hexdigest())
            # A stale mirror must fail before a long build and not publish
            # an old index alongside a new release receipt.
            for data in (b"ADB.indx...4.0.1-r1", current[:7], b"invalid", b""):
                fetch.side_effect = lambda url: io.BytesIO(data)
                with redirect_stderr(io.StringIO()):
                    self.assertEqual(releases.main(["resolve", directory]), 75 if not data else 1)
                self.assertEqual(snapshot.read_bytes(), current)
                self.assertEqual((root / releases.RECEIPT).read_bytes(), manifest)

    def test_configuration_consumes_only_a_complete_validated_lock(self):
        with (tempfile.TemporaryDirectory() as directory, patch.object(releases, "request") as fetch,
              redirect_stdout(io.StringIO()) as output, redirect_stderr(io.StringIO())):
            lock = Path(directory, releases.RECEIPT)
            args = ["sources", directory]
            self.assertEqual(releases.main(args), 1)
            data = receipt()
            lock.write_text(json.dumps(data))
            self.assertEqual(releases.main(args), 0)
            self.assertEqual(output.getvalue().splitlines(), [
                "\t".join((key, item["repo"], "refs/tags/" + item["tag"], item["commit"]))
                for key, item in data["sources"].items()])
            data["sources"]["pushbot"]["repo"] = "other/project"
            lock.write_text(json.dumps(data))
            with self.assertRaisesRegex(ValueError, "Invalid pushbot"):
                releases.read_sources(lock.parent)
            fetch.assert_not_called()

    def test_api_retries_unreadable_json_only_and_reports_temporary_failure(self):
        with patch.object(releases.time, "sleep"), redirect_stderr(io.StringIO()), \
                tempfile.TemporaryDirectory() as directory:
            for bad in (b"", b"null", b"{", b"\xff", b'<html>outage</html>'):
                with self.subTest(bad=bad), patch.object(releases, "request",
                        side_effect=lambda *args, **kwargs: io.BytesIO(bad)) as fetch:
                    self.assertEqual(releases.main(["resolve", directory]), 75)
                    self.assertEqual(fetch.call_count, 3)
            with patch.object(releases, "request", side_effect=[
                    io.BytesIO(b"null"), io.BytesIO(b'{"id":1}')]) as fetch:
                self.assertEqual(releases.get_json("test", "releases/latest"), {"id": 1})
                self.assertEqual(fetch.call_count, 2)
            with patch.object(releases, "request", return_value=io.BytesIO(b"{}")) as fetch:
                self.assertEqual(releases.get_json("test", "releases/latest"), {})
                fetch.assert_called_once()

    def test_bark_crypto_selects_only_the_standalone_x86_64_apk(self):
        key = "pushbot-bark-crypto"
        tag = f"{key}-v1.0-r1"
        native = f"{key}-1.0-r1_x86_64.apk"
        other = (f"{key}-1.0-r1_aarch64_generic.apk", f"{key}-1.0-r1_x86_64.ipk", f"{key}-1.0-r1.apk")
        source = releases.release_source(key, release(key, tag, *other, native))
        self.assertEqual(set(source["assets"]), {key})
        self.assertEqual(source["assets"][key]["name"], native)
        for names in (other, (native, native)):
            fallback = releases.release_source(key, release(key, tag, *names))
            self.assertEqual(fallback["assets"], {})
            self.assertEqual(fallback["tag"], tag)
        data = releases.validate(receipt())
        record = data["sources"][key]
        record["assets"][key].update(name=other[0], url=releases.public_url(record["repo"], tag, other[0]))
        with self.assertRaises(ValueError):
            releases.validate(data)

    def test_resolves_annotated_stable_tag_never_head_or_ipk(self):
        tag = "luci-app-pushbot-v6.01-r26"
        wrong = release("pushbot", "luci-app-misc", "luci-app-pushbot-6.01-r26.apk")
        actual = release("pushbot", tag, "luci-app-pushbot_6.01-r26_all.ipk")
        refs = {"releases/latest": wrong,
                "releases?per_page=100&page=1": [dict(actual, prerelease=True), dict(actual, draft=True), wrong, actual],
                "git/ref/tags/" + tag: {"object": {"type": "tag", "sha": "a" * 40}},
                "git/tags/" + "a" * 40: {"object": {"type": "commit", "sha": SHA}}}
        source = releases.resolve_project("pushbot", lambda repo, path: refs[path])
        self.assertEqual((source["tag"], source["commit"], source["assets"]), (tag, SHA, {}))
        self.assertIsNone(releases.release_source("pushbot", dict(wrong, tag_name="../foo")))
        self.assertIsNone(releases.release_source("pushbot", dict(actual, prerelease=True)))

    def test_release_candidates_require_project_stable_metadata_and_one_verified_apk(self):
        names = ("luci-app-oaf-7.0-r2.apk", "luci-i18n-oaf-zh-cn.apk", "kmod-oaf-6.12.1-r1.apk",
                 "openwrt25.12.6-oaf_v7.0.2-x86_64-kernel_6.12.112.tar.gz")
        active = release("oaf", "v7.0.2", *names)
        self.assertEqual(set(releases.release_source("oaf", active)["assets"]), {"luci-app-oaf", "luci-i18n-oaf-zh-cn"})
        self.assertIsNone(releases.release_source("oaf", dict(active, draft=True)))
        self.assertIsNone(releases.release_source("oaf", dict(active, published_at=None)))
        self.assertIsNone(releases.release_source("oaf", dict(active, tag_name="v7.0.2-rc1")))
        active["assets"][0]["digest"] = None
        self.assertEqual(set(releases.release_source("oaf", active)["assets"]), {"luci-i18n-oaf-zh-cn"})
        active["assets"].append(dict(active["assets"][1], id=100))
        self.assertEqual(releases.release_source("oaf", active)["assets"], {})

    def test_read_rejects_wrong_repo_cross_package_or_unsafe_data(self):
        original = receipt()
        for change in ({"url": "https://evil.example/asset"}, {"name": "luci-app-oaf-1.apk"}, {"size": True},
                       {"id": -5}, {"sha256": "0" * 63}, {"name": "../luci-app-pushbot-1-r1.apk"}):
            with self.subTest(change=change):
                data = copy.deepcopy(original)
                data["sources"]["pushbot"]["assets"]["luci-app-pushbot"].update(change)
                with self.assertRaises(ValueError):
                    releases.validate(data)
        for change in ({"tag": "luci-app-misc"}, {"repo": "untrusted/luci-app-pushbot"}):
            with self.subTest(change=change):
                data = copy.deepcopy(original)
                data["sources"]["pushbot"].update(change, assets={})
                with self.assertRaises(ValueError):
                    releases.validate(data)
        original["sources"]["extra"] = original["sources"]["pushbot"]
        with self.assertRaises(ValueError):
            releases.validate(original)

    def test_download_verifies_digest_size_format_and_atomic_replace(self):
        asset = receipt()["sources"]["pushbot"]["assets"]["luci-app-pushbot"]
        with tempfile.TemporaryDirectory() as scratch:
            dest = Path(scratch, "release.apk")
            dest.write_bytes(b"old")
            for bad in [DATA[:-1], DATA + b"x", b"ADBd" + b"changed", b"u" * len(DATA)]:
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    releases.download(asset, dest, lambda url: io.BytesIO(bad))
                self.assertEqual(dest.read_bytes(), b"old")
                self.assertEqual(list(dest.parent.iterdir()), [dest])
            releases.download(asset, dest, lambda url: io.BytesIO(DATA))
            self.assertEqual(dest.read_bytes(), DATA)

    def test_retries_interrupted_responses_from_scratch_but_never_retries_a_bad_digest(self):
        class Interrupted(io.BytesIO):
            def read(self, amount):
                if self.tell():
                    raise IncompleteRead(b"partial")
                return super().read(amount)

        asset = receipt()["sources"]["pushbot"]["assets"]["luci-app-pushbot"]
        with tempfile.TemporaryDirectory() as scratch, patch.object(releases.time, "sleep") as sleep:
            dest = Path(scratch, "release.apk")
            dest.write_bytes(b"old")
            fetch = Mock(side_effect=[Interrupted(DATA[:5]), TimeoutError(), io.BytesIO(DATA)])
            releases.download(asset, dest, fetch)
            self.assertEqual(fetch.call_count, 3)
            self.assertEqual(sleep.call_count, 2)
            self.assertEqual(dest.read_bytes(), DATA)
            partial = io.BytesIO(DATA[:-1])
            partial.headers = {"Content-Length": str(len(DATA))}
            fetch = Mock(side_effect=[partial, io.BytesIO(DATA)])
            releases.download(asset, dest, fetch)
            self.assertEqual(fetch.call_count, 2)
            fetch = Mock(return_value=io.BytesIO(b"ADBd" + b"changed"))
            with self.assertRaisesRegex(ValueError, "digest"):
                releases.download(asset, dest, fetch)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(dest.read_bytes(), DATA)
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_split_or_interrupted_apk_header(self):
        class TinyChunks(io.BytesIO):
            headers = {"Content-Length": str(len(DATA))}

            def read(self, amount):
                return super().read(1)

        asset = receipt()["sources"]["pushbot"]["assets"]["luci-app-pushbot"]
        with tempfile.TemporaryDirectory() as scratch, patch.object(releases.time, "sleep"):
            dest = Path(scratch, "test.apk")
            for n in range(4):
                with self.subTest(bytes_received=n):
                    fetch = Mock(side_effect=[TinyChunks(DATA[:n]), TinyChunks(DATA)])
                    releases.download(asset, dest, fetch)
                    self.assertEqual(fetch.call_count, 2)
                    self.assertEqual(dest.read_bytes(), DATA)
            fetch = Mock(side_effect=[TinyChunks(DATA[:n]) for n in (1, 2, 3)])
            with self.assertRaises(releases.NetworkError):
                releases.download(asset, dest, fetch)
            self.assertEqual(fetch.call_count, 3)
            fetch = Mock(return_value=TinyChunks(b"bad!" + DATA[4:]))
            with self.assertRaisesRegex(ValueError, "APK v3"):
                releases.download(asset, dest, fetch)
            self.assertEqual(fetch.call_count, 1)
            self.assertEqual(dest.read_bytes(), DATA)
            self.assertEqual(list(dest.parent.iterdir()), [dest])

    def test_cli_network_status_excludes_certificate_checks_and_local_errors(self):
        with tempfile.TemporaryDirectory() as directory, patch.object(releases.time, "sleep"), \
             redirect_stderr(io.StringIO()):
            for error, expected in ((HTTPError("", 502, "", {}, None), 75), (URLError("name resolution"), 75),
                                    (URLError(ssl.SSLCertVerificationError()), 1), (PermissionError(), 1),
                                    (HTTPError("", 403, "", {}, None), 1)):
                with self.subTest(error=error), patch.object(releases, "request", side_effect=error) as fetch:
                    self.assertEqual(releases.main(["resolve", directory]), expected)
                    self.assertEqual(fetch.call_count, 3 if expected == 75 else 1)
            self.assertEqual(list(Path(directory).iterdir()), [])

    def test_redirect_strips_credentials_and_rejects_other_hosts(self):
        req = Request("https://api.github.com/repos/owner/repo/", headers={"Authorization": "Bearer fixture"})
        redirect = releases.GithubRedirect()
        forwarded = redirect.redirect_request(req, None, 302, "", {}, "https://release-assets.githubusercontent.com/a")
        self.assertIsNone(forwarded.get_header("Authorization"))
        for bad in ("http://github.com/a", "https://evil.example/a", "https://github.com:412/a",
                    "https://github.com@evil.example/file"):
            with self.subTest(url=bad), self.assertRaises(ValueError):
                redirect.redirect_request(req, None, 302, "", {}, bad)


if __name__ == "__main__":
    unittest.main()
