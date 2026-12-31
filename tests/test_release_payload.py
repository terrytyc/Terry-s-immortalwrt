import copy
import hashlib
import http.client
import importlib.util
import io
import json
import os
from pathlib import Path
import tempfile
import unittest
from unittest.mock import patch
import urllib.parse
import urllib.request


spec = importlib.util.spec_from_file_location("release_payload", Path(__file__).resolve().parents[1] / "scripts/release-payload.py")
mod = importlib.util.module_from_spec(spec)
spec.loader.exec_module(mod)
SHA = "b" * 40
TAG = "terry-ci-firmware-17-2"
CHECKPOINT = "terry-ci-checkpoint-llvm-17-2-" + "a" * 64


class Repo:
    repo = "example/qa"

    def __init__(self):
        self.release = self.ref = None
        self.blobs, self.objects, self.calls = {}, {}, []
        self.repository = dict(id=123, full_name=self.repo, private=False)
        self.workflow = dict(id=17, run_attempt=2, head_sha=SHA, repository={"full_name": self.repo},
                             path=".github/workflows/build-router.yml", event="workflow_dispatch", head_branch="main",
                             head_repository={"full_name": self.repo})
        self.fail_after_write = False

    def optional(self, path):
        if path.startswith("/git/ref/tags/"):
            return self.ref
        if path.startswith("/releases/tags/"):
            return self.release if self.release and not self.release["draft"] else None
        raise AssertionError(path)

    def pages(self, path):
        if path == "/releases":
            return [copy.deepcopy(self.release)] if self.release else []
        assert path == "/releases/31/assets"
        return list(copy.deepcopy(self.objects).values())

    def api(self, path, method="GET", body=None, length=None):
        self.calls.append((method, path))
        if path == "":
            return self.repository
        if path == "/actions/runs/17/attempts/2":
            return self.workflow
        if path == "/git/tags/" + "f"*40:
            return dict(sha="f"*40, object=dict(type="commit", sha=SHA))
        if path == "/releases" and method == "POST":
            assert self.release is None and body["make_latest"] == "false"
            self.release = dict(**body, id=31, author={"login": mod.BOT}, published_at=None)
            return copy.deepcopy(self.release)
        if path == "/releases/31":
            if method == "PATCH":
                assert body["make_latest"] == "false" and "manifest.json" in self.objects
                self.release.update(**body, published_at="2026-12-11T00:00:00Z")
                self.ref = dict(ref="refs/tags/"+self.release["tag_name"], object=dict(type="commit", sha=self.release["target_commitish"]))
            return copy.deepcopy(self.release)
        if path.startswith("/releases/31/assets?name=") and method == "POST":
            name = urllib.parse.parse_qs(path.partition("?")[2])["name"][0]
            assert name not in self.objects
            blob = body if isinstance(body, bytes) else b"".join(body)
            assert len(blob) == length
            obj = dict(id=len(self.blobs)+41, name=name, size=length, uploader={"login": mod.BOT}, state="uploaded",
                       digest="sha256:" + hashlib.sha256(blob).hexdigest())
            self.objects[name], self.blobs[obj["id"]] = obj, blob
            if self.fail_after_write:
                self.fail_after_write = False
                raise mod.APIError(502)
            return copy.deepcopy(obj)
        raise AssertionError(path)

    def open(self, method, path, binary=False):
        assert method == "GET" and binary
        return io.BytesIO(self.blobs[int(path.rsplit("/", 1)[1])])


class Payloads(unittest.TestCase):
    def setUp(self):
        temp = tempfile.TemporaryDirectory()
        self.addCleanup(temp.cleanup)
        self.tmp = Path(temp.name)
        self.src = self.tmp / "input"
        self.src.write_bytes(b"original verified firmware bytes")
        self.dest = self.tmp / "sub" / "image.zip"
        self.api = Repo()
        self.enterContext(patch.dict(os.environ, GITHUB_RUN_ID="17", GITHUB_RUN_ATTEMPT="2",
                                     GITHUB_SHA=SHA, GITHUB_OUTPUT=str(self.tmp / "output")))
        self.enterContext(patch.object(mod.time, "sleep", lambda _: None))

    def upload(self):
        mod.upload(self.api, TAG, self.src, "image.zip")

    def test_other_dispatch_workflows_cannot_publish_firmware_or_checkpoints(self):
        self.api.workflow.update(path=".github/workflows/build.yml", status="completed", conclusion="success")
        for tag in (TAG, CHECKPOINT):
            with self.subTest(tag=tag), self.assertRaises(mod.ValidationError):
                mod.source(self.api, tag, SHA)
        self.assertIsNone(mod.source(self.api, TAG, SHA, previous_firmware=True))

    def test_probe_reads_only_the_bound_manifest_and_checks_every_part(self):
        tag = CHECKPOINT.replace("-llvm-", "-toolchain-")
        with patch.object(mod, "PART_BYTES", 12):
            mod.upload(self.api, tag, self.src, "state.tar.zst")
            manifest = self.api.objects["manifest.json"]
            with patch.object(self.api, "open", wraps=self.api.open) as get:
                mod.download(self.api, "31", self.dest, probe_only=True, expected_manifest=manifest["digest"])
                get.assert_called_once_with("GET", f"/releases/assets/{manifest['id']}", binary=True)
                self.assertFalse(self.dest.exists())
                with self.assertRaises(mod.PayloadError):
                    mod.download(self.api, "31", self.dest, probe_only=True, expected_manifest="sha256:" + "f" * 64)
                with patch.dict(self.api.objects["state.tar.zst.part0002"], digest="sha256:" + "f" * 64), \
                        self.assertRaises(mod.PayloadError):
                    mod.download(self.api, "31", self.dest, probe_only=True, expected_manifest=manifest["digest"])
                with self.assertRaises(mod.PayloadError):
                    mod.download(self.api, "31", self.dest, expected_manifest="sha256:" + "f" * 64)
                self.assertFalse(self.dest.exists())
                mod.download(self.api, "31", self.dest, expected_manifest=manifest["digest"])
                self.assertEqual(self.dest.read_bytes(), self.src.read_bytes())

    def test_metadata_only_treats_explicit_404_as_missing(self):
        def reply(data, length=None, status=200):
            class Socket:
                def makefile(self, mode):
                    size = b"" if length is None else f"Content-Length: {length}\r\n".encode()
                    return io.BytesIO(f"HTTP/1.1 {status} Test\r\n".encode() + size + b"\r\n" + data)

            response = http.client.HTTPResponse(Socket())
            response.begin()
            return response

        client = mod.GitHub(self.api.repo, "fixture")
        for body, length in ((b"", None), (b"", 8), (b"{}", 8), (b'{"id":', 8), (b"{", None),
                             (b"null", None), (b'{"id":"\xff"}', None)):
            responses = [reply(body, length), reply(body, length), reply(b'{"id":1}', 8)]
            with self.subTest(body=body, length=length), patch.object(client, "open", side_effect=responses) as get:
                self.assertEqual(client.optional("/releases/tags/test"), {"id": 1})
                self.assertEqual(get.call_count, 3)
        with patch.object(client, "open", side_effect=[reply(b"") for _ in range(3)]) as get, \
                self.assertRaises(mod.APIError):
            client.optional("/releases/tags/test")
        self.assertEqual(get.call_count, 3)
        with patch.object(client, "open", side_effect=mod.APIError(404)) as get:
            self.assertIsNone(client.optional("/releases/tags/test"))
            get.assert_called_once()
        with patch.object(client, "open", return_value=reply(b"", status=204)):
            self.assertIsNone(client.api("/test", "DELETE"))
        for method in ("POST", "PATCH"):
            with patch.object(client, "open", return_value=reply(b"bad response")) as write, \
                    self.assertRaises(mod.ValidationError):
                client.api("/test", method)
            write.assert_called_once()

    def test_prebuild_allows_its_own_active_checkpoints_and_verified_history(self):
        self.api.workflow.update(event="schedule", path=".github/workflows/prebuild.yml", status="in_progress")
        mod.upload(self.api, CHECKPOINT, self.src, "state.tar.zst")
        mod.download(self.api, "31", self.dest)
        self.assertEqual(self.dest.read_bytes(), self.src.read_bytes())
        for key, value in [("GITHUB_RUN_ID", "18"), ("GITHUB_RUN_ATTEMPT", "3"), ("GITHUB_SHA", "a" * 40)]:
            with self.subTest(key=key), patch.dict(os.environ, {key: value}), self.assertRaises(mod.ValidationError):
                mod.download(self.api, "31", self.dest)
        self.api.workflow.update(status="completed", conclusion="success")
        with patch.dict(os.environ, GITHUB_RUN_ID="18"):
            mod.download(self.api, "31", self.dest)
            self.assertEqual(self.dest.read_bytes(), self.src.read_bytes())
            for field, value in [("event", "workflow_dispatch"), ("path", ".github/workflows/build-router.yml"),
                                 ("path", ".github/workflows/unknown.yml"), ("conclusion", "failure"),
                                 ("conclusion", "cancelled"), ("head_branch", "other")]:
                with self.subTest(field=field, value=value), patch.dict(self.api.workflow, {field: value}), \
                        self.assertRaises(mod.ValidationError):
                    mod.download(self.api, "31", self.dest)

    def test_prebuild_cannot_publish_firmware_or_supply_a_component_baseline(self):
        self.api.workflow.update(event="schedule", path=".github/workflows/prebuild.yml",
                                 status="completed", conclusion="success")
        with self.assertRaises(mod.ValidationError):
            self.upload()
        with self.assertRaises(mod.ValidationError):
            mod.upload(self.api, CHECKPOINT, self.src, "image.zip")
        self.assertIsNone(self.api.release)
        for tag in (TAG, CHECKPOINT):
            self.assertIsNone(mod.source(self.api, tag, SHA, previous_firmware=True))
        with patch.dict(self.api.workflow, event="workflow_dispatch"), self.assertRaises(mod.ValidationError):
            self.upload()

    def test_public_repository_cli_requires_current_release_marker(self):
        env = dict(GITHUB_REPOSITORY=self.api.repo, GITHUB_REPOSITORY_ID="123", GH_TOKEN="fixture")
        with patch.dict(os.environ, env), patch.object(mod, "GitHub", return_value=self.api):
            with patch("sys.argv", ["release", "upload", TAG, str(self.src), "--filename", "image.zip"]):
                mod.main()
            self.assertTrue(self.api.release["body"].startswith("terry-ci-payload-v1 "))
            legacy = self.api.release["body"].replace("terry-ci-payload-v1", "terry-ci-private-payload-v1")
            with patch("sys.argv", ["release", "download", "31", str(self.dest)]):
                with patch.dict(self.api.release, body=legacy), self.assertRaisesRegex(mod.ValidationError, "provenance"):
                    mod.main()
                mod.main()
                self.assertEqual(self.dest.read_bytes(), self.src.read_bytes())
                for change in ({"id": 321}, {"full_name": "someone/fork"}):
                    with patch.dict(self.api.repository, change), self.assertRaisesRegex(mod.ValidationError, "identity"):
                        mod.main()
                for change in ({"head_branch": "experiment"}, {"event": "pull_request"}):
                    with patch.dict(self.api.workflow, change), self.assertRaisesRegex(mod.ValidationError, "producer"):
                        mod.main()

    def test_single_asset_direct_name_retry_and_annotated_tag(self):
        self.api.fail_after_write = True
        self.upload()
        self.assertEqual(set(self.api.objects), {"image.zip", "manifest.json"})
        self.assertIn("release-id=31\n", (self.tmp / "output").read_text())
        self.assertIn("release-url=https://github.com/example/qa/releases/tag/" + TAG, (self.tmp / "output").read_text())
        self.api.ref["object"] = dict(type="tag", sha="f"*40)
        self.upload()
        self.assertEqual(sum(x[0] == "PATCH" for x in self.api.calls), 1)
        mod.download(self.api, "31", self.dest)
        self.assertEqual(self.dest.read_bytes(), self.src.read_bytes())
        self.src.write_bytes(b"changed")
        with self.assertRaises(mod.ValidationError):
            self.upload()

    def test_short_asset_retries_only_current_part_and_preserves_prefix(self):
        self.upload()
        asset = self.api.objects["image.zip"]
        body = self.src.read_bytes()
        expected = dict(name=asset["name"], size=len(body), sha256=asset["digest"][7:])
        output = io.BytesIO()
        output.write(b"prior part")
        with patch.object(self.api, "open", side_effect=[io.BytesIO(body[:-1]), TimeoutError(),
                                                       io.BytesIO(body)]) as opened:
            mod.fetch(self.api, asset, expected, output)
            self.assertEqual(opened.call_count, 3)
        self.assertEqual(output.getvalue(), b"prior part" + body)

    def test_cli_distinguishes_transfer_errors_corruption_and_provenance(self):
        self.upload()
        self.dest.parent.mkdir()
        self.dest.write_bytes(b"previous")
        manifest = self.api.blobs[self.api.objects["manifest.json"]["id"]]
        body = self.src.read_bytes()
        with patch.dict(os.environ, GITHUB_REPOSITORY=self.api.repo, GITHUB_REPOSITORY_ID="123", GH_TOKEN="fixture"), \
                patch.object(mod, "GitHub", return_value=self.api), \
                patch("sys.argv", ["release", "download", "31", str(self.dest)]), patch("sys.stderr", io.StringIO()):
            for data, code, attempts in [(body[:-1], 75, 3), (body + b"!", 65, 1),
                                         (b"X" * len(body), 65, 1)]:
                responses = [io.BytesIO(manifest)] + [io.BytesIO(data) for _ in range(3)]
                with self.subTest(code=code, size=len(data)), patch.object(self.api, "open", side_effect=responses) as fetch:
                    self.assertEqual(mod.cli(), code)
                    self.assertEqual(fetch.call_count, 1 + attempts)
                    self.assertEqual(self.dest.read_bytes(), b"previous")
                    self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])
            for error in (TimeoutError(), OSError(), mod.APIError(503)):
                with patch.object(self.api, "open", side_effect=error):
                    self.assertEqual(mod.cli(), 75)
            with patch.dict(self.api.workflow, head_branch="other"):
                self.assertEqual(mod.cli(), 1)

    def test_component_baseline_is_sealed_without_extra_assets(self):
        path = self.tmp / "components.json"
        baseline = dict(schema=1, packages={"kernel": ["6.12.103", "source", "feeds/base"]},
                        sources={}, fixes={}, checkpoints={})
        path.write_text(json.dumps(baseline))
        mod.upload(self.api, TAG, self.src, "image.zip", path)
        self.assertEqual(set(self.api.objects), {"image.zip", "manifest.json"})
        src = mod.source(self.api, TAG, SHA)
        data, _ = mod.sealed(self.api, self.api.release, src)
        self.assertEqual(data["components"], baseline)
        mod.download(self.api, "31", self.dest)
        self.assertEqual(self.src.read_bytes(), self.dest.read_bytes())
        baseline["packages"]["kernel"][0] = "6.12.104"
        path.write_text(json.dumps(baseline))
        with self.assertRaisesRegex(mod.ValidationError, "different payload"):
            mod.upload(self.api, TAG, self.src, "image.zip", path)

    def test_validate_optional_component_hashes_and_timings(self):
        path = self.tmp / "components.json"
        baseline = dict(schema=1, packages={"ddns": ["1.0", "official", "ImmortalWrt/base"]},
                        sources={}, fixes={}, checkpoints={})
        for bad in (dict(payload_sha256={"unknown": "f"*64}), dict(payload_sha256={"ddns": "invalid"}),
                    dict(stage_seconds={"secret?": 1}), dict(stage_seconds={"stage": -1}),
                    dict(stage_seconds={"stage": True}), dict(unexpected={})):
            path.write_text(json.dumps(baseline | bad))
            with self.assertRaises(mod.ValidationError):
                mod.upload(self.api, TAG, self.src, "image.zip", path)
            self.assertIsNone(self.api.release)
        baseline.update(payload_sha256={"ddns": "e"*64, "GeoSite": "f"*64}, stage_seconds={"编译 LLVM": 12})
        path.write_text(json.dumps(baseline))
        mod.upload(self.api, TAG, self.src, "image.zip", path)
        data, _ = mod.sealed(self.api, self.api.release, mod.source(self.api, TAG, SHA))
        self.assertEqual(data["components"], baseline)

    def test_reject_unrelated_or_oversized_component_data_before_publishing(self):
        path = self.tmp / "components.json"
        for bad in ('{"username":"forbidden"}', 'x' * (mod.BUFFER + 1)):
            path.write_text(bad)
            with self.assertRaises(mod.ValidationError):
                mod.upload(self.api, TAG, self.src, "image.zip", path)
            self.assertIsNone(self.api.release)
        path.write_text('{}')
        with self.assertRaises(mod.ValidationError):
            mod.upload(self.api, "terry-ci-checkpoint-rust-17-2-" + "a"*64, self.src, "state.tar.zst", path)
        self.assertIsNone(self.api.release)

    def test_multipart_and_atomic_corruption_failure(self):
        with patch.object(mod, "PART_BYTES", 10):
            self.upload()
            self.assertEqual(set(self.api.objects), {"image.zip.part0001", "image.zip.part0002",
                             "image.zip.part0003", "image.zip.part0004", "manifest.json"})
            mod.download(self.api, "31", self.dest)
            self.assertEqual(self.src.read_bytes(), self.dest.read_bytes())
            self.dest.write_bytes(b"previous known good")
            part = self.api.objects["image.zip.part0002"]
            self.api.blobs[part["id"]] = b"x" * part["size"]
            with self.assertRaisesRegex(mod.ValidationError, "SHA-256"):
                mod.download(self.api, "31", self.dest)
            self.assertEqual(self.dest.read_bytes(), b"previous known good")
            self.assertEqual(list(self.dest.parent.iterdir()), [self.dest])

    def test_refuse_foreign_draft_unowned_tag_and_wrong_run(self):
        src = mod.source(self.api, TAG, SHA)
        self.api.ref = dict(ref="refs/tags/"+TAG, object=dict(type="commit", sha=SHA))
        with self.assertRaisesRegex(mod.ValidationError, "pre-existing"):
            self.upload()
        self.api.ref = None
        mod.draft(self.api, src)
        self.api.release["author"]["login"] = "different-user"
        with self.assertRaisesRegex(mod.ValidationError, "ownership"):
            self.upload()
        self.api.workflow["head_repository"]["full_name"] = "someone/fork"
        with self.assertRaisesRegex(mod.ValidationError, "producer"):
            self.upload()
        self.assertFalse(self.api.blobs)

    def test_sealed_manifest_has_to_match_release_and_files(self):
        self.upload()
        obj = self.api.objects["manifest.json"]
        raw = self.api.blobs[obj["id"]].replace(b'"attempt":2', b'"attempt":1')
        self.api.blobs[obj["id"]] = raw
        obj["digest"] = "sha256:" + hashlib.sha256(raw).hexdigest()
        with self.assertRaisesRegex(mod.ValidationError, "manifest"):
            mod.download(self.api, "31", self.dest)
        self.assertFalse(self.dest.exists())
        self.api.release["draft"] = True
        with self.assertRaisesRegex(mod.ValidationError, "published"):
            mod.download(self.api, "31", self.dest)

    def test_redirects_and_tag_validation(self):
        req = urllib.request.Request("https://api.github.com/repos/example/qa/releases/assets/12",
                                     headers={"Authorization": "Bearer example"})
        redir = mod.DownloadsOnly()
        forwarded = redir.redirect_request(req, None, 302, "", {},
                                           "https://release-assets.githubusercontent.com/object?sig=placeholder")
        self.assertFalse(forwarded.has_header("Authorization"))
        for target in ("http://release-assets.githubusercontent.com/a", "https://evil.test/x", "https://a.githubusercontent.com:81/x"):
            with self.subTest(target=target), self.assertRaises(mod.ValidationError):
                redir.redirect_request(req, None, 302, "", {}, target)
        self.assertEqual(mod.tag_origin("terry-ci-checkpoint-packages-17-2-" + "a"*64 + "-" + "b"*64), (17, 2))
        with self.assertRaises(mod.ValidationError):
            mod.tag_origin("terry-ci-checkpoint-packages-17-2-" + "a"*64)
        with self.assertRaises(mod.ValidationError):
            mod.tag_origin("terry-ci-checkpoint-llvm-17-2-" + "a"*64 + "-" + "b"*64)
        for name in ("../state.tar.zst", "manifest.json", "MANIFEST.JSON", "injected\nfilename"):
            self.assertFalse(mod.filename_ok(name))


if __name__ == "__main__":
    unittest.main()
