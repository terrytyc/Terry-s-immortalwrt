"""Offline checks of the firmware ZIP and the router's stdin receiver."""
import gzip
import hashlib
import io
import os
from contextlib import nullcontext
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import Mock, patch
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/scripts"))
import upload_firmware as upload
from upload_firmware import RECEIVER, unpack

NAME = "terry-immortalwrt-25.12.2-x86_64_ext4_efi-20261212.img.gz"
DATA = gzip.compress(b"synthetic firmware")
DIGEST = hashlib.sha256(DATA).hexdigest()
SUMS = f"{DIGEST}  {NAME}\n"


def archive(entries):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as bundle:
        for name, content in entries.items():
            bundle.writestr(name, content)
    raw.seek(0)
    return raw


class FirmwareUploadTest(unittest.TestCase):
    def setUp(self):
        self.api = Mock(repo=upload.REPO)
        self.sha = "a" * 40
        self.run = dict(id=17, run_attempt=2, head_sha=self.sha, event="workflow_dispatch", head_branch="main",
                        repository={"full_name": upload.REPO}, head_repository={"full_name": upload.REPO},
                        path=".github/workflows/build-router.yml", status="completed", conclusion="success")
        self.bundle = archive({NAME: DATA, "SHA256SUMS": SUMS}).getvalue()
        self.asset = dict(id=19, name=NAME.removesuffix(".img.gz") + "-attempt-2", expired=False,
                          digest="sha256:" + hashlib.sha256(self.bundle).hexdigest(), size_in_bytes=len(self.bundle))
        self.api.api.side_effect = {"/actions/runs/17/attempts/2": self.run,
                                    "/actions/runs/17/artifacts?per_page=100":
                                    {"total_count": 1, "artifacts": [self.asset]}}.__getitem__
        self.api.optional.return_value = None
        self.api.open.side_effect = lambda *a, **kw: io.BytesIO(self.bundle)

    def test_bound_artifact_and_exact_bytes_to_ssh(self):
        def ssh(args, *, stdin, env, **kwargs):
            self.assertEqual(args[:5], ["ssh", "-T", "-F", "config", "terry-router"])
            self.assertEqual(os.read(stdin.fileno(), len(DATA) + 1), DATA)
            self.assertNotIn("ID_RSA", env)
            self.assertNotIn("GH_TOKEN", env)
            return subprocess.CompletedProcess(args, 0, f"uploaded {NAME} {DIGEST}\n".encode(), b"")

        with patch.object(upload.router_ssh, "connection", return_value=nullcontext("config")), \
                patch.object(upload.subprocess, "run", side_effect=ssh) as run, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            upload.deliver(self.api, 17, 2, self.sha, "test.invalid")
            self.assertIn("/root/" + NAME, output.getvalue())
            run.assert_called_once()
        self.api.open.assert_called_once_with("GET", "/actions/artifacts/19/zip", binary=True)

    def test_release_preferred_for_matching_run(self):
        self.run["path"] = ".github/workflows/build.yml"
        self.api.optional.return_value = {"draft": False, "published_at": "2026-12-12"}
        meta = dict(filename=NAME.removesuffix(".img.gz") + ".zip", size=len(self.bundle),
                    sha256=self.asset["digest"][7:], parts=[{"name": "part"}])
        with patch.object(upload.release, "check_tag"), \
                patch.object(upload.release, "sealed", return_value=(meta, {"part": {}})), \
                patch.object(upload.release, "fetch", side_effect=lambda *a: a[-1].write(self.bundle)):
            self.assertEqual(upload.fetch_bundle(self.api, 17, 2, self.sha, io.BytesIO()), NAME)
        self.api.optional.assert_called_once_with("/releases/tags/terry-ci-firmware-17-2")
        self.api.open.assert_not_called()

    def test_no_connection_for_wrong_failed_or_corrupt_build(self):
        for source, fields in [(self.run, {"conclusion": "cancelled"}), (self.run, {"conclusion": "failure"}),
                               (self.run, {"head_sha": "b" * 40}), (self.run, {"run_attempt": 1}),
                               (self.run, {"path": ".github/workflows/check-fixes.yml"}),
                               (self.asset, {"name": NAME.removesuffix(".img.gz")}),
                               (self.asset, {"expired": True}), (self.asset, {"digest": "sha256:" + "0" * 64})]:
            with self.subTest(fields=fields), patch.dict(source, fields), \
                    patch.object(upload.router_ssh, "connection") as connect:
                with self.assertRaises(ValueError):
                    upload.deliver(self.api, 17, 2, self.sha, "test.invalid")
                connect.assert_not_called()

    def test_extract_only_verified_image(self):
        bundle = archive({NAME: DATA, "SHA256SUMS": SUMS, "components.json": "{}"})
        image = io.BytesIO()
        self.assertEqual(unpack(bundle, image), (NAME, DIGEST))
        self.assertEqual(image.getvalue(), DATA)

    def test_reject_incomplete_ambiguous_or_corrupt_bundle(self):
        other = NAME.replace("20261212", "20261213")
        cases = {
            "missing image": {"SHA256SUMS": SUMS},
            "missing checksum": {NAME: DATA},
            "two images": {NAME: DATA, other: DATA, "SHA256SUMS": SUMS},
            "bad checksum": {NAME: DATA + b"bad", "SHA256SUMS": SUMS},
            "two checksums": {NAME: DATA, "SHA256SUMS": SUMS * 2},
            "wrong target": {other: DATA, "SHA256SUMS": SUMS},
            "unsafe name": {"../" + NAME: DATA, "SHA256SUMS": SUMS.replace(NAME, "../" + NAME)},
        }
        for reason, entries in cases.items():
            with self.subTest(reason=reason), self.assertRaises(ValueError):
                unpack(archive(entries), io.BytesIO())

    def receive(self, folder, payload, digest, size):
        # Refuse to run if the production directory or privilege check cannot be isolated.
        script, checks = re.subn(r'(?m)^\[ "\$\(id -u\)" = 0 \].*$', ':', RECEIVER)
        script, changes = re.subn(r'(?m)^cd /root(?: \|\| .*)?$', 'cd "$TEST_ROOT" || exit 1', script)
        self.assertEqual((checks, changes), (1, 1))
        self.assertNotIn("/root", script)
        env = dict(PATH=os.environ["PATH"], TEST_ROOT=folder, HOME=folder, TMPDIR=folder)
        return subprocess.run([os.environ.get("BUSYBOX", "busybox"), "ash", "-c", script, "uploader",
                               NAME, digest, str(size), "17", "2"], input=payload, cwd=folder, timeout=5,
                              env=env, capture_output=True)

    def test_idempotent_and_preserve_previous_firmware(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            other = gzip.compress(b"new image")
            for data in (DATA, DATA, other, other):
                result = self.receive(folder, data, hashlib.sha256(data).hexdigest(), len(data))
                self.assertEqual(result.returncode, 0, result.stderr)
            files = {p.name: p.read_bytes() for p in folder.iterdir()}
            self.assertEqual(files, {NAME: DATA, NAME.replace(".img.gz", "-run-17-2.img.gz"): other})

    def test_receiver_rejects_bad_hash_and_truncation_without_residue(self):
        with tempfile.TemporaryDirectory() as tmp:
            folder = Path(tmp)
            for bad in (DATA[:-1], DATA[:-1] + b"!"):
                self.assertNotEqual(self.receive(folder, bad, DIGEST, len(DATA)).returncode, 0)
                self.assertEqual(list(folder.iterdir()), [])


if __name__ == "__main__":
    unittest.main()
