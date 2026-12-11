import copy
import hashlib
import importlib.util
import io
import tempfile
import unittest
from pathlib import Path
from urllib.request import Request


spec = importlib.util.spec_from_file_location(
    "third_party_releases", Path(__file__).resolve().parents[1] / "scripts/third-party-releases.py")
releases = importlib.util.module_from_spec(spec)
spec.loader.exec_module(releases)
SHA = "e" * 40
DATA = b"ADBd" + b"fixture"


def release(key, tag, *names):
    repo = releases.PROJECTS[key][0]
    return {"id": 1, "draft": False, "prerelease": False, "published_at": "2026-12-01T00:00:00Z",
            "tag_name": tag, "assets": [
                {"id": i + 1, "state": "uploaded", "name": name, "size": len(DATA),
                 "digest": "sha256:" + hashlib.sha256(DATA).hexdigest(),
                 "browser_download_url": releases.public_url(repo, tag, name)} for i, name in enumerate(names)]}


def receipt():
    sources = {}
    for key, tag in {"adguardhome": "v3.3.0-r3", "oaf": "v7.0.2", "pushbot": "luci-app-pushbot-v6.01-r26",
                     "onliner": "luci-app-kodexplore"}.items():
        name = "luci-app-onliner_1_all.ipk" if key == "onliner" else f"luci-app-{key}-1-r1.apk"
        sources[key] = dict(releases.release_source(key, release(key, tag, name)), commit=SHA)
    return {"schema": 1, "sources": sources}


class ThirdPartyReleases(unittest.TestCase):
    def test_onliner_uses_attachment_from_matching_release_never_head_or_ipk(self):
        wrong = release("onliner", "luci-app-misc", "luci-app-misc_1_all.ipk")
        actual = release("onliner", "luci-app-kodexplore", "luci-app-onliner_1_all.ipk")
        refs = {"releases/latest": wrong,
                "releases?per_page=100&page=1": [dict(actual, prerelease=True), dict(actual, draft=True), wrong, actual],
                "git/ref/tags/luci-app-kodexplore": {"object": {"type": "tag", "sha": "a" * 40}},
                "git/tags/" + "a" * 40: {"object": {"type": "commit", "sha": SHA}}}
        source = releases.resolve_project("onliner", lambda repo, path: refs[path])
        self.assertEqual((source["tag"], source["commit"], source["witness"], source["assets"]),
                         ("luci-app-kodexplore", SHA, "luci-app-onliner_1_all.ipk", {}))
        self.assertIsNone(releases.release_source("onliner", dict(wrong, tag_name="../foo")))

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
        original["sources"]["onliner"]["witness"] = "luci-app-kodexplore_1_all.ipk"
        with self.assertRaises(ValueError):
            releases.validate(original)
        original = receipt()
        original["sources"]["onliner"]["repo"] = "untrusted/luci-app-onliner"
        with self.assertRaises(ValueError):
            releases.validate(original)

    def test_download_verifies_digest_size_format_and_atomic_replace(self):
        data = receipt()
        with tempfile.TemporaryDirectory() as scratch:
            dest = Path(scratch, "release.apk")
            dest.write_bytes(b"old")
            for bad in [DATA[:-1], DATA + b"x", b"ADBd" + b"changed", b"u" * len(DATA)]:
                with self.subTest(bad=bad), self.assertRaises(ValueError):
                    releases.download(data, "luci-app-pushbot", dest, lambda url: io.BytesIO(bad))
                self.assertEqual(dest.read_bytes(), b"old")
                self.assertEqual(list(dest.parent.iterdir()), [dest])
            releases.download(data, "luci-app-pushbot", dest, lambda url: io.BytesIO(DATA))
            self.assertEqual(dest.read_bytes(), DATA)
            with self.assertRaises(ValueError):
                releases.download(data, "luci-app-onliner", dest)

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
