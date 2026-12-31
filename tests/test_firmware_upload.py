"""Offline checks of the firmware ZIP and the router's stdin receiver."""
import gzip
import hashlib
import io
import os
from contextlib import contextmanager, nullcontext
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
ACCESS = upload.router_profile.RouterAccess(2222, "testadmin")


def archive(entries):
    raw = io.BytesIO()
    with zipfile.ZipFile(raw, "w") as bundle:
        for name, content in entries.items():
            bundle.writestr(name, content)
    raw.seek(0)
    return raw


class FirmwareUploadTest(unittest.TestCase):
    def setUp(self):
        self.settings = self.enterContext(patch.object(upload.router_profile.delivery_config, "load"))
        self.settings.return_value.target = hashlib.sha256(b"edge.example.invalid").hexdigest()
        self.settings.return_value.suffix = "example.invalid"
        self.api = Mock(repo=upload.REPO)
        self.sha = "a" * 40
        self.run = dict(id=17, run_attempt=2, head_sha=self.sha, event="workflow_dispatch", head_branch="main",
                        repository={"full_name": upload.REPO}, head_repository={"full_name": upload.REPO},
                        path=".github/workflows/build-router.yml", status="completed", conclusion="success")
        self.bundle = archive({NAME: DATA, "SHA256SUMS": SUMS}).getvalue()
        self.asset = dict(id=19, name=NAME.removesuffix(".img.gz") + "-attempt-2", expired=False,
                          digest="sha256:" + hashlib.sha256(self.bundle).hexdigest(), size_in_bytes=len(self.bundle))
        self.listing = "/actions/runs/17/artifacts?per_page=100&page="
        self.responses = {"/actions/runs/17/attempts/2": self.run,
                          self.listing + "1": {"total_count": 1, "artifacts": [self.asset]}}
        self.api.api.side_effect = self.responses.__getitem__
        self.api.optional.return_value = None
        self.api.open.side_effect = lambda *a, **kw: io.BytesIO(self.bundle)

    def test_restore_auth_matches_dispatch_without_leaking_other_settings(self):
        for env, expected in (({"GH_TOKEN": "preferred", "GITHUB_TOKEN": "other"}, "preferred"),
                              ({"GITHUB_TOKEN": "other"}, "other"), ({}, "logged-in")):
            hidden = dict.fromkeys(("GH_DEBUG", "VPS_SSH", "VPS_SSH_PASSPHRASE", "ID_RSA", "PPPOE_USERNAME"), "mock")
            with patch.dict(os.environ, env | hidden, clear=True), \
                    patch.object(upload.subprocess, "check_output", return_value=b"logged-in\n") as cli:
                self.assertEqual(upload.github_client().token, expected)
                if env:
                    cli.assert_not_called()
                else:
                    self.assertEqual(cli.call_args.args[0], ["gh", "auth", "token", "--hostname", "github.com"])
                    self.assertEqual(cli.call_args.kwargs["stderr"], subprocess.DEVNULL)
                    self.assertTrue(hidden.keys().isdisjoint(cli.call_args.kwargs["env"]))

    def test_failed_cli_login_is_sanitized(self):
        for failure in (FileNotFoundError(), subprocess.TimeoutExpired("gh", 20),
                        subprocess.CalledProcessError(1, "gh", output=b"hidden")):
            with patch.dict(os.environ, {}, clear=True), patch.object(upload.subprocess, "check_output", side_effect=failure), \
                    self.assertRaisesRegex(upload.release.ValidationError, "GitHub") as error:
                upload.github_client()
            self.assertNotIn("hidden", str(error.exception))

    def test_only_the_exact_factory_pair_is_rejected(self):
        for raw in (b"username\ncustom\n", b"custom\npassword\n"):
            result = subprocess.CompletedProcess([], 0, raw, b"")
            with patch.object(upload.router_ssh, "run", return_value=result):
                self.assertEqual(list(upload.read_wan("config").values()), raw.decode().splitlines())

    def test_incomplete_local_write_stops_before_delivery(self):
        target = Mock()
        target.write.return_value = len(DATA) - 1
        with self.assertRaisesRegex(upload.release.ValidationError, "写入不完整"):
            unpack(io.BytesIO(self.bundle), target)

    def test_bound_artifact_and_exact_bytes_to_ssh(self):
        def ssh(args, *, stdin, env, **kwargs):
            self.assertEqual(args[:5], ["ssh", "-T", "-F", "config", "terry-router"])
            self.assertEqual(os.read(stdin.fileno(), len(DATA) + 1), DATA)
            self.assertNotIn("ID_RSA", env)
            self.assertNotIn("GH_TOKEN", env)
            return subprocess.CompletedProcess(args, 0, f"uploaded {NAME} {DIGEST}\n".encode(), b"")

        with patch.object(upload.router_ssh, "connection", return_value=nullcontext("config")), \
                patch.object(upload.router_profile, "select") as select, \
                patch.object(upload.profile_store, "snapshot") as snapshot, \
                patch.object(upload, "read_wan") as read, \
                patch.object(upload.router_image, "verify_original") as verify, \
                patch.object(upload.subprocess, "run", side_effect=ssh) as run, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            upload.deliver(self.api, 17, 2, self.sha, "test.invalid", as_published=True)
            self.assertIn("/root/" + NAME, output.getvalue())
            select.assert_not_called()
            snapshot.assert_not_called()
            read.assert_not_called()
            run.assert_called_once()
            verify.assert_called_once()
        self.api.open.assert_called_once_with("GET", "/actions/artifacts/19/zip", binary=True)

    @contextmanager
    def profile_delivery(self, directory="edge.example.invalid"):
        """Isolate the profile store, personalization and all SSH calls."""
        ops = Mock()
        host = "edge.example.invalid"
        rev = "1234567890abcdef" + "b" * 24
        records = {"domain": (directory, b"synthetic-ciphertext")}
        files = {"domain": (host + "\n").encode(), "etc/config/ddns": b"private-setting",
                 upload.router_profile.NETWORK: b"private-network"}
        fields = {"username": "mock-subscriber", "password": "mock-sensitive"}
        device = b"02:00:00:00:00:01\n"
        payload = b"synthetic-private-archive"
        private = gzip.compress(payload)
        digest = hashlib.sha256(private).hexdigest()
        name = NAME.removesuffix(".img.gz") + f"-edge-{rev[:8]}-{digest[:10]}.img.gz"
        connected = False

        @contextmanager
        def session():
            nonlocal connected
            connected = True
            try:
                yield "master-only", "private-identity", ACCESS
            finally:
                connected = False

        ops.snapshot.return_value = nullcontext((None, rev, records))
        ops.connect.return_value = session()
        ops.unseal.return_value = files
        ops.verify.return_value = device
        ops.wan.return_value = fields
        ops.delivery.return_value = payload

        def personalize(source, target, read_fields, *, read_restore):
            self.assertEqual(source.read(), DATA)
            self.assertEqual(read_fields(), fields)
            self.assertEqual(read_restore(), payload)
            target.write(private)
            target.seek(0)

        def ssh(args, *, stdin, env, **kwargs):
            self.assertTrue(connected)
            self.assertEqual(args[:5], ["ssh", "-T", "-F", "master-only", "terry-router"])
            self.assertIn(f"{name} {digest} {len(private)} 17 2", args[-1])
            self.assertEqual(env, {"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
            self.assertEqual(os.read(stdin.fileno(), len(private) + 1), private)
            return subprocess.CompletedProcess(args, 0, f"uploaded {name} {digest}\n".encode(), b"private-stderr")

        ops.personalize.side_effect = personalize
        ops.send.side_effect = ssh
        with patch.object(upload.profile_store, "snapshot", ops.snapshot), \
                patch.object(upload.router_ssh, "connection", ops.connect), \
                patch.object(upload.router_profile, "unseal", ops.unseal), \
                patch.object(upload.profile_store, "verify_target", ops.verify), \
                patch.object(upload, "read_wan", ops.wan), \
                patch.object(upload.profile_store, "delivery", ops.delivery), \
                patch.object(upload.router_image, "personalize", ops.personalize), \
                patch.object(upload.subprocess, "run", ops.send), \
                patch("sys.stdout", new_callable=io.StringIO) as output, \
                patch("sys.stderr", new_callable=io.StringIO) as errors:
            yield ops, output
        self.assertFalse(connected)
        visible = output.getvalue() + errors.getvalue() + str(ops.send.call_args_list) + str(self.api.mock_calls)
        for value in (*fields.values(), ACCESS.admin_name, "private-identity", "private-setting", "synthetic-ciphertext",
                      device.decode().strip(), payload.decode(), "private-stderr", "private-network"):
            self.assertNotIn(value, visible)

    def test_profile_upload_pins_revision_target_and_session(self):
        host = "edge.example.invalid"
        for router, explicit in ((host, None), ("EDGE", None), ("192.0.2.17", "edge")):
            with self.subTest(router=router), self.profile_delivery() as (ops, output):
                upload.deliver(self.api, 17, 2, self.sha, router, restore_profile=explicit)
                target = router if explicit else host
                self.assertEqual([call[0] for call in ops.method_calls],
                                 ["personalize", "snapshot", "connect", "unseal", "verify", "wan", "delivery", "send"])
                ops.snapshot.assert_called_once_with("edge")
                ops.connect.assert_called_once_with(target, router_arch="x86_64", with_identity=True,
                                                    profile_revision="1234567890abcdef" + "b" * 24)
                ops.unseal.assert_called_once_with(host, {"domain": (host, b"synthetic-ciphertext")},
                                                   "private-identity", access=ACCESS)
                ops.verify.assert_called_once_with("master-only", target, host, network=b"private-network")
                ops.wan.assert_called_once_with("master-only")
                ops.delivery.assert_called_once_with(ops.unseal.return_value, "master-only", ops.verify.return_value, ACCESS)
                self.assertIn("edge @ 1234567890ab", output.getvalue())
                self.assertIn("/root/" + NAME.removesuffix(".img.gz") + "-edge-12345678-", output.getvalue())

    def test_short_folder_and_mismatched_directory_stop_before_connection(self):
        for suffix, host, directory in (("", "branch.example.invalid", "branch"),
                                        ("other.invalid", "branch.example.invalid", "branch"),
                                        ("example.invalid", "branch.other.invalid", "branch.example.invalid")):
            with self.subTest(suffix=suffix, host=host), self.profile_delivery(directory) as (ops, _):
                self.settings.return_value.suffix = suffix
                with self.assertRaises(upload.router_profile.ProfileError):
                    upload.deliver(self.api, 17, 2, self.sha, host)
                ops.snapshot.assert_called_once_with("branch")
                ops.connect.assert_not_called()
                ops.wan.assert_not_called()
                ops.send.assert_not_called()

    def test_domain_directory_resolves_short_and_full_names_without_a_suffix(self):
        host = "edge.example.invalid"
        self.settings.return_value.target = hashlib.sha256(b"other.example.invalid").hexdigest()
        for suffix in ("", "other.invalid"):
            self.settings.return_value.suffix = suffix
            for router, explicit in (("EDGE", None), (host.upper() + ".", None), ("192.0.2.14", "edge")):
                with self.subTest(router=router, suffix=suffix), self.profile_delivery(host) as (ops, _):
                    upload.deliver(self.api, 17, 2, self.sha, router, restore_profile=explicit)
                    ops.snapshot.assert_called_once_with("edge")
                    self.assertEqual(ops.connect.call_args.args[0], router if explicit else host)
                    self.assertEqual(ops.unseal.call_args.args[0], host)
                    ops.delivery.assert_called_once()
                    ops.send.assert_called_once()

    def test_pinned_host_and_explicit_profile_work_without_matching_suffix(self):
        host = "edge.example.invalid"
        for suffix in ("", "other.invalid"):
            for explicit in (None, "edge"):
                with self.subTest(suffix=suffix, explicit=explicit), self.profile_delivery() as (ops, _):
                    self.settings.return_value.suffix = suffix
                    pinned = host if explicit is None else "other.example.invalid"
                    self.settings.return_value.target = hashlib.sha256(pinned.encode()).hexdigest()
                    upload.deliver(self.api, 17, 2, self.sha, host, restore_profile=explicit)
                    ops.snapshot.assert_called_once_with("edge")
                    ops.verify.assert_called_once_with("master-only", host, host, network=b"private-network")
                    ops.delivery.assert_called_once()
                    ops.send.assert_called_once()

    def test_sibling_missing_profile_never_falls_back_to_pppoe(self):
        for host in ("branch", "branch.example.invalid"):
            with self.profile_delivery() as (ops, _):
                ops.snapshot.side_effect = upload.router_profile.ProfileError("missing profile")
                with self.assertRaisesRegex(upload.router_profile.ProfileError, "missing profile"):
                    upload.deliver(self.api, 17, 2, self.sha, host)
                ops.snapshot.assert_called_once_with("branch")
                ops.connect.assert_not_called()
                ops.wan.assert_not_called()
                ops.send.assert_not_called()

    def test_profile_failure_never_downgrades_or_uploads(self):
        stages = ["personalize", "snapshot", "connect", "unseal", "verify", "wan", "delivery"]
        for index, stage in enumerate(stages):
            with self.subTest(stage=stage), self.profile_delivery() as (ops, output):
                error = {"personalize": upload.router_image.ImageError, "connect": SystemExit,
                         "wan": upload.release.ValidationError}.get(stage, upload.router_profile.ProfileError)
                getattr(ops, stage).side_effect = error("test failure")
                with self.assertRaisesRegex(error, "test failure"):
                    upload.deliver(self.api, 17, 2, self.sha, "edge.example.invalid")
                self.assertEqual([call[0] for call in ops.method_calls], stages[:index + 1])
                ops.send.assert_not_called()
                self.assertNotIn("/root/", output.getvalue())

    def test_profile_and_as_published_rejected_before_any_io(self):
        with self.profile_delivery() as (ops, _), self.assertRaises(upload.release.ValidationError):
            upload.deliver(self.api, 17, 2, self.sha, "edge.example.invalid", as_published=True, restore_profile="edge")
        self.assertEqual(ops.method_calls, [])
        self.assertEqual(self.api.mock_calls, [])

    def test_explicit_pppoe_only_reads_wan_once_and_only_sends_private_bytes(self):
        fields = {"username": " u'中文 ", "password": " $mock\\secret "}
        answer = ("\n".join(fields.values()) + "\n").encode()
        private = gzip.compress(b"stand-in for the private copy")
        checksum = hashlib.sha256(private).hexdigest()
        name = NAME.removesuffix(".img.gz") + "-router.img.gz"

        def provision(source, target, read_fields):
            self.assertEqual(source.read(), DATA)
            self.assertTrue(read_fields() == fields)
            target.write(private)
            target.seek(0)

        def ssh(args, *, stdin, env, **kwargs):
            self.assertEqual(args[:5], ["ssh", "-T", "-F", "config", "terry-router"])
            self.assertEqual(os.read(stdin.fileno(), len(private) + 1), private)
            self.assertEqual(env, {"PATH": "/usr/bin:/bin", "LC_ALL": "C"})
            self.assertIn(f"{name} {checksum} {len(private)} 17 2", args[-1])
            self.assertFalse(any(value in str(args) for value in fields.values()))
            return subprocess.CompletedProcess(args, 0, f"uploaded {name} {checksum}\n".encode(), b"")

        response = subprocess.CompletedProcess([], 0, answer, b"")
        with patch.object(upload.router_ssh, "connection", return_value=nullcontext("config")) as connect, \
                patch.object(upload.router_ssh, "run", return_value=response) as read, \
                patch.object(upload.router_image, "personalize", side_effect=provision), \
                patch.object(upload.subprocess, "run", side_effect=ssh) as send, \
                patch("sys.stdout", new_callable=io.StringIO) as output:
            upload.deliver(self.api, 17, 2, self.sha, "test.invalid", pppoe_only=True)
        connect.assert_called_once_with("test.invalid", router_arch="x86_64")
        read.assert_called_once_with(["ssh", "-nT", "-F", "config", "terry-router", upload.READ_WAN])
        send.assert_called_once()
        self.assertIn("/root/" + name, output.getvalue())
        for digest in (DIGEST, checksum):
            self.assertIn(digest, output.getvalue())
        self.assertFalse(any(value in output.getvalue() for value in fields.values()))

    def test_ip_requires_explicit_mode_and_preserves_pppoe_only(self):
        with self.assertRaises(upload.router_profile.ProfileError):
            upload.deliver(self.api, 17, 2, self.sha, "192.0.2.14")
        with patch.object(upload.profile_store, "snapshot") as snapshot, \
                patch.object(upload.router_image, "personalize", side_effect=RuntimeError("legacy")) as inject, \
                patch("sys.stdout", new_callable=io.StringIO):
            with self.assertRaisesRegex(RuntimeError, "legacy"):
                upload.deliver(self.api, 17, 2, self.sha, "192.0.2.14", pppoe_only=True)
            self.assertEqual(inject.call_args.kwargs, {})
            snapshot.assert_not_called()

    def test_session_loss_after_wan_does_not_reconnect(self):
        def personalize(source, target, read):
            read()
            target.write(DATA)
            target.seek(0)

        with patch.object(upload.router_ssh, "connection", return_value=nullcontext("master-only")) as connect, \
                patch.object(upload.router_ssh, "run", return_value=subprocess.CompletedProcess([], 0, b"u\np\n", b"")) as read, \
                patch.object(upload.router_image, "personalize", side_effect=personalize), \
                patch.object(upload.subprocess, "run", return_value=subprocess.CompletedProcess([], 255, b"", b"")) as send, \
                patch("sys.stdout", new_callable=io.StringIO), self.assertRaisesRegex(SystemExit, "连接失败"):
            upload.deliver(self.api, 17, 2, self.sha, "test.invalid", pppoe_only=True)
        connect.assert_called_once()
        read.assert_called_once()
        send.assert_called_once()
        self.assertEqual(read.call_args.args[0][3], "master-only")
        self.assertEqual(send.call_args.args[0][3], "master-only")

    def test_invalid_wan_never_changes_to_unprovisioned_upload(self):
        for code, data in [(0, b"username\npassword\n"), (1, b"name\npass\n"), (0, b"\npass\n"), (0, b"name\n\n"),
                           (0, b"name\npass"), (0, b"name\npass\nextra\n"), (0, b"name\npass\r\n"),
                           (0, b"name\n\xff\n"), (0, b"name\n" + b"x" * 256 + b"\n")]:
            result = subprocess.CompletedProcess([], code, data, b"private diagnostic")
            with self.subTest(code=code, length=len(data)), \
                    patch.object(upload.router_ssh, "connection", return_value=nullcontext("config")), \
                    patch.object(upload.router_ssh, "run", return_value=result), \
                    patch.object(upload.router_image, "personalize", side_effect=lambda src, dst, read: read()), \
                    patch.object(upload.subprocess, "run") as send, \
                    patch("sys.stdout", new_callable=io.StringIO) as output, \
                    self.assertRaises(upload.release.ValidationError) as error:
                upload.deliver(self.api, 17, 2, self.sha, "test.invalid", pppoe_only=True)
            send.assert_not_called()
            self.assertNotRegex(output.getvalue() + str(error.exception), r"name|pass|private diagnostic")

    def test_wrong_router_architecture_stops_both_modes_before_read_or_send(self):
        for original in (False, True):
            with self.subTest(as_published=original), \
                    patch.object(upload.router_ssh, "connection", side_effect=SystemExit("wrong architecture")) as connect, \
                    patch.object(upload.router_image, "personalize", side_effect=lambda src, dst, read: read()), \
                    patch.object(upload.router_image, "verify_original"), patch.object(upload, "read_wan") as read, \
                    patch.object(upload.subprocess, "run") as send, patch("sys.stdout", new_callable=io.StringIO), \
                    self.assertRaisesRegex(SystemExit, "wrong architecture"):
                upload.deliver(self.api, 17, 2, self.sha, "test.invalid", as_published=original, pppoe_only=not original)
            connect.assert_called_once_with("test.invalid", router_arch="x86_64")
            read.assert_not_called()
            send.assert_not_called()

    def test_bad_image_with_valid_zip_checksum_never_reads_wan(self):
        for published in (True, False):
            with self.subTest(published=published), patch.object(upload.router_ssh, "connection") as connect, \
                    patch("sys.stdout", new_callable=io.StringIO), self.assertRaises(ValueError):
                upload.deliver(self.api, 17, 2, self.sha, "edge.example.invalid", as_published=published)
            connect.assert_not_called()

    def test_release_preferred_for_matching_run(self):
        self.api.optional.return_value = {"draft": False, "published_at": "2026-12-12"}
        meta = dict(filename=NAME.removesuffix(".img.gz") + ".zip", size=len(self.bundle),
                    sha256=self.asset["digest"][7:], parts=[{"name": "part"}])
        with patch.object(upload.release, "check_tag"), \
                patch.object(upload.release, "sealed", return_value=(meta, {"part": {}})), \
                patch.object(upload.release, "fetch", side_effect=lambda *a: a[-1].write(self.bundle)):
            self.assertEqual(upload.fetch_bundle(self.api, 17, 2, self.sha, io.BytesIO()), NAME)
        self.api.optional.assert_called_once_with("/releases/tags/terry-ci-firmware-17-2")
        self.api.open.assert_not_called()

    def test_visible_draft_uses_attempt_specific_artifact_and_retries_transfers(self):
        self.api.optional.return_value = {"draft": True, "published_at": None}
        self.api.open.side_effect = [io.BytesIO(self.bundle[:20]), TimeoutError(), io.BytesIO(self.bundle)]
        out = io.BytesIO()
        with patch.object(upload.release.time, "sleep"), patch.object(upload.release, "sealed") as check:
            self.assertEqual(upload.fetch_bundle(self.api, 17, 2, self.sha, out), NAME)
            check.assert_not_called()
            self.assertEqual(out.getvalue(), self.bundle)
            self.assertEqual(self.api.open.call_count, 3)
        with patch.dict(self.asset, name=NAME.removesuffix(".img.gz")), self.assertRaises(ValueError):
            upload.fetch_bundle(self.api, 17, 2, self.sha, io.BytesIO())

    def test_assembly_and_delivery_agree_on_release_and_retry_names(self):
        root = Path(__file__).resolve().parents[1]
        action = (root / ".github/actions/assemble-firmware/action.yml").read_text()
        naming = action[action.index("name=$(bash "):action.index('cat "$RUNNER_TEMP"/{intel-ucode,passwall-geo}')]
        base = NAME.removesuffix(".img.gz")
        for attempt, artifact in ((1, base), (2, self.asset["name"])):
            with self.subTest(attempt=attempt), tempfile.TemporaryDirectory() as tmp:
                folder = Path(tmp)
                image = "immortalwrt-25.12.2-x86-64-generic-ext4-combined-efi.img.gz"
                (folder / image).write_bytes(DATA)
                (folder / "packages.manifest").write_text("test - 1\n")
                (folder / ".terry-source-versions").write_text("test release\n")
                output = folder / "env"
                env = dict(PATH=os.environ["PATH"], GITHUB_ENV=str(output), GITHUB_RUN_ATTEMPT=str(attempt),
                           GITHUB_WORKSPACE=str(root), SOURCE_DIR=tmp, image=image, build_date="2026-12-12",
                           artifact="artifact")
                subprocess.run(["bash", "-euc", "manifests=(packages.manifest)\n" + naming],
                               cwd=tmp, env=env, check=True)
                self.assertEqual(output.read_text().splitlines(), ["FIRMWARE_NAME=" + base, "ARTIFACT_NAME=" + artifact])
                self.assertEqual((folder / "artifact" / NAME).read_bytes(), DATA)

    def test_fallback_checks_every_page_for_the_exact_attempt(self):
        others = [dict(self.asset, id=i, name=NAME.removesuffix(".img.gz")) for i in range(100, 200)]
        for records in ([self.asset, *others], [*others, self.asset], [self.asset, *others[:-1]]):
            with self.subTest(total=len(records), first=records[0]["id"]):
                for offset in range(0, len(records), 100):
                    self.responses[self.listing + str(1 + offset // 100)] = {
                        "total_count": len(records), "artifacts": records[offset:offset + 100]}
                self.api.api.reset_mock()
                self.assertEqual(upload.fetch_bundle(self.api, 17, 2, self.sha, io.BytesIO()), NAME)
                self.assertEqual(self.api.api.call_count, 3 if len(records) > 100 else 2)

    def test_inconsistent_or_ambiguous_fallback_listing_stops_before_download(self):
        other = dict(self.asset, id=200, name="checkpoint")
        first = [self.asset] + [dict(other, id=i) for i in range(100, 199)]
        self.responses[self.listing + "1"] = {"total_count": 101, "artifacts": first}
        for count, items in ((101, []), (102, [other, dict(other, id=201)]), (101, [first[-1]]),
                             (101, [dict(other, id=True)]), (101, [dict(self.asset, id=200)])):
            self.responses[self.listing + "2"] = {"total_count": count, "artifacts": items}
            with self.subTest(count=count, size=len(items)), self.assertRaises(upload.release.ValidationError):
                upload.fetch_bundle(self.api, 17, 2, self.sha, io.BytesIO())
        self.api.open.assert_not_called()

    def test_broken_published_release_never_uses_artifact(self):
        self.api.optional.return_value = {"draft": False, "published_at": "2026-12-12"}
        with patch.object(upload.release, "check_tag"), \
                patch.object(upload.release, "sealed", side_effect=upload.release.ValidationError("bad manifest")), \
                self.assertRaisesRegex(ValueError, "bad manifest"):
            upload.fetch_bundle(self.api, 17, 2, self.sha, io.BytesIO())
        self.api.api.assert_called_once_with("/actions/runs/17/attempts/2")
        self.api.open.assert_not_called()

    def test_corrupt_artifact_never_retries_or_connects(self):
        self.api.optional.return_value = {"draft": True, "published_at": None}
        self.api.open.side_effect = [io.BytesIO(b"x" * len(self.bundle)), io.BytesIO(self.bundle)]
        with patch.object(upload.router_ssh, "connection") as connect:
            with self.assertRaisesRegex(ValueError, "SHA-256"):
                upload.deliver(self.api, 17, 2, self.sha, "edge.example.invalid")
            connect.assert_not_called()
        self.api.open.assert_called_once()

    def test_no_connection_for_wrong_failed_or_corrupt_build(self):
        for source, fields in [(self.run, {"conclusion": "cancelled"}), (self.run, {"conclusion": "failure"}),
                               (self.run, {"head_sha": "b" * 40}), (self.run, {"run_attempt": 1}),
                               (self.run, {"path": ".github/workflows/build.yml"}),
                               (self.run, {"path": ".github/workflows/check-fixes.yml"}),
                               (self.asset, {"name": NAME.removesuffix(".img.gz")}),
                               (self.asset, {"expired": True}), (self.asset, {"digest": "sha256:" + "0" * 64})]:
            with self.subTest(fields=fields), patch.dict(source, fields), \
                    patch.object(upload.router_ssh, "connection") as connect:
                with self.assertRaises(ValueError):
                    upload.deliver(self.api, 17, 2, self.sha, "edge.example.invalid")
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
