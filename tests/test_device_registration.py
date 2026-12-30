"""Real local Git and age, ephemeral identities, no network or SSH sessions."""
from contextlib import nullcontext
import io
import os
import subprocess
import sys
import unittest
from unittest.mock import patch
import zipfile

import test_router_profile as fixtures

p, store = fixtures.p, fixtures.store
DOMAIN, ACCESS = fixtures.DOMAIN, fixtures.ACCESS
SECOND = "branch.example.org"
DDNS = "etc/config/ddns"


class Registration(unittest.TestCase):
    def setUp(self):
        sample = fixtures.Profile()
        self.addCleanup(sample.doCleanups)
        sample.setUp()
        self.sample = sample
        self.identity = sample.identity
        os.chmod(self.identity, 0o600)
        self.tmp = sample.tmp
        self.zip = self.tmp / "input.zip"
        self.output = self.enterContext(patch("sys.stdout", new_callable=io.StringIO))
        self.connect = self.enterContext(patch.object(store.router_ssh, "connection",
                                                      side_effect=AssertionError("unexpected connection")))
        self.enterContext(patch.object(store, "verify_private"))
        self.remote = self.tmp / "remote.git"
        self.enterContext(patch.object(store, "remote", return_value=str(self.remote)))
        self.settings = self.enterContext(patch.object(store, "connection_settings",
                                                       return_value=("unused", "unused", ACCESS)))
        self.enterContext(patch.object(store, "gh_environment",
                                       side_effect=lambda: {"PATH": os.environ["PATH"], "HOME": str(self.tmp),
                                                            "GIT_CONFIG_NOSYSTEM": "1", "GIT_ALLOW_PROTOCOL": "file"}))

    def git(self, *args, directory=None):
        return subprocess.check_output(["git", *args], cwd=directory or self.remote, stderr=subprocess.DEVNULL)

    def seed(self):
        repo = self.tmp / "seed"
        repo.mkdir()
        self.git("init", "-q", "-b", "main", directory=repo)
        store.initial(repo, DOMAIN, self.sample.files)
        self.git("add", "common", "profiles", directory=repo)
        self.git("-c", "user.name=Fixture", "-c", "user.email=test@example.org",
                 "commit", "-qm", "seed", directory=repo)
        self.git("clone", "--bare", str(repo), str(self.remote), directory=repo)
        return self.git("rev-parse", "HEAD").decode().strip()

    def source(self, domain=SECOND, *, full=False, skip=None, extra=None):
        with zipfile.ZipFile(self.zip, "w") as archive:
            for name, data in self.sample.original.items():
                if name != skip and (full or name in p.LOCAL):
                    data = data.replace(DOMAIN.encode(), domain.encode()).replace(b"192.0.2.1", b"192.0.2.94")
                    if name == "etc/config/passwall":
                        data = b"do not copy my local service or nodes"
                    archive.writestr(domain + "/" + name, data)
            for name, data in (extra or {}).items():
                archive.writestr(domain + "/" + name, data)

    def test_enroll_full_zip_keeps_common_and_old_device_then_syncs_one_file(self):
        first = self.seed()
        self.source(full=True)
        command = ["profile_store.py", "enroll-zip", str(self.zip), "--router", "BRANCH",
                   "--identity", self.identity]
        with patch.object(sys, "argv", command), patch.object(store.os, "umask"):
            store.main()
        self.connect.assert_not_called()
        self.settings.assert_called_once_with(self.identity, first)
        paths = self.git("diff", "--name-only", first, "HEAD").decode().splitlines()
        self.assertCountEqual(paths, [f"profiles/{SECOND}/{name}.age" for name in p.LOCAL])
        for path in paths:
            encrypted = self.git("show", "HEAD:" + path)
            self.assertTrue(encrypted.startswith(b"age-encryption.org/v1\n"))
            self.assertNotIn(b"mock-old", encrypted)
        with store.snapshot("fixture") as (_, _, old):
            self.assertEqual(p.unseal(DOMAIN, old, self.identity, access=ACCESS), self.sample.files)
        with store.snapshot("branch") as (_, revision, records):
            files = p.unseal(SECOND, records, self.identity, access=ACCESS)
            self.assertEqual(files["domain"], (SECOND + "\n").encode())
            self.assertIn(b"192.0.2.94", files[p.NETWORK])
            self.assertNotIn(b"mock-old", files[p.NETWORK])
            for name, data in files.items():
                if p.shared(name):
                    self.assertEqual(data, self.sample.files[name])
        # Select the new directory by short name even without a local suffix.
        live = files[DDNS] + b" option check_interval '5'\n"
        self.connect.side_effect = None
        self.connect.return_value = nullcontext(("mock", self.identity, ACCESS))
        with patch.object(store, "read_router", side_effect=[fixtures.TEST_LAN, live]):
            store.sync("branch", None, "device", DDNS)
        self.connect.assert_called_once_with(SECOND, router_arch="x86_64", with_identity=True, profile_revision=revision)
        self.assertEqual(self.git("diff", "--name-only", revision, "HEAD").decode().splitlines(),
                         [f"profiles/{SECOND}/{DDNS}.age"])
        with store.snapshot("branch") as (_, _, updated):
            self.assertEqual(p.unseal(SECOND, updated, self.identity, access=ACCESS)[DDNS], live)
        self.assertNotIn("mock-old", self.output.getvalue())
        self.assertNotIn(self.identity, self.output.getvalue())

    def test_enroll_only_device_files_and_reject_duplicate_labels_or_domain(self):
        self.seed()
        self.source()
        revision = store.enroll(self.zip, SECOND, self.identity)
        with patch.object(store, "read_tree", side_effect=AssertionError("templates not required")):
            self.assertEqual(store.resolve_short("branch"), (SECOND, revision))
            self.assertEqual(store.resolve_short("FIXTURE", revision), (DOMAIN, revision))
            for host, rev in (("absent", None), ("branch", "0"*40)):
                with self.assertRaises(p.ProfileError):
                    store.resolve_short(host, rev)
        for domain in (SECOND, "branch.other.invalid", DOMAIN):
            self.source(domain)
            with self.subTest(domain=domain), self.assertRaisesRegex(p.ProfileError, "已登记"):
                store.enroll(self.zip, domain, self.identity)
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), revision)
        self.connect.assert_not_called()

    def test_enroll_never_commits_an_invalid_merge_or_mismatched_zip(self):
        first = self.seed()
        self.source()
        for host in ("other", "branch.other.invalid", "192.0.2.8", "common"):
            with self.subTest(host=host), self.assertRaises(p.ProfileError):
                store.enroll(self.zip, host, self.identity)
        for options in ({"skip": DDNS}, {"extra": {"../credentials": b"forbidden"}},
                        {"extra": {"etc/shadow": b"forbidden"}}):
            self.source(**options)
            with self.assertRaises(p.ProfileError):
                store.enroll(self.zip, SECOND, self.identity)
        self.settings.assert_not_called()
        self.source()
        self.settings.return_value = ("unused", "unused", p.RouterAccess(3333, ACCESS.admin_name))
        with self.assertRaises(p.ProfileError):
            store.enroll(self.zip, SECOND, self.identity)
        self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), first)
        self.connect.assert_not_called()

    def test_private_suffix_depth_is_consistent_for_both_names(self):
        settings = fixtures.delivery_config.Settings("fixture/private-store", self.sample.settings.identity,
                                                    self.sample.settings.target, "example.org")
        with patch.object(fixtures.delivery_config, "load", return_value=settings):
            for name in ("branch", "branch.sub.example.org"):
                with self.assertRaises(p.ProfileError):
                    store.target(name).bind("branch.sub.example.org")

    def test_collision_moved_domain_and_misplaced_ciphertext_fail_closed(self):
        for names in ((DOMAIN, "fixture"), (DOMAIN, "fixture.other.example")):
            folders = b"".join(name.encode() + b"\0" for name in names)
            with patch.object(store, "run", return_value=folders), self.assertRaises(p.ProfileError):
                store.directories(self.tmp)
        self.seed()
        with store.snapshot("fixture") as (_, _, records):
            # Existing v1 envelopes keep their original device binding even
            # though the private folder now carries the complete domain.
            old = p.age(b"terry-v1/fixture/domain\n" + DOMAIN.encode() + b"\n", recipient=self.sample.pub)
            records["domain"] = (DOMAIN, old)
            self.assertEqual(p.unseal(DOMAIN, records, self.identity, access=ACCESS), self.sample.files)
            wrong_host = "fixture.other.example"
            moved = {k: (wrong_host if scope == DOMAIN else scope, blob) for k, (scope, blob) in records.items()}
            with self.assertRaises(p.ProfileError):
                p.unseal(wrong_host, moved, self.identity, access=ACCESS)
            for item, blob in ((DDNS, records["etc/config/dhcp"][1]),
                               (DDNS, p.seal(SECOND, DDNS, self.sample.files[DDNS], self.sample.pub)),
                               ("domain", records["domain"][1][:-2])):
                damaged = records | {item: (DOMAIN, blob)}
                with self.assertRaises(p.ProfileError):
                    p.open_for_sync(DOMAIN, damaged, self.identity)

    def test_sync_repairs_stale_file_but_still_validates_every_candidate(self):
        self.seed()
        with store.snapshot("fixture") as (root, rev, records):
            stale = self.sample.files[DDNS].replace(b"enabled '1'", b"enabled '0'")
            self.assertNotEqual(stale, self.sample.files[DDNS])
            revision = store.update(root, rev, DOMAIN, DDNS, stale, self.sample.pub)
        with store.snapshot("fixture") as (_, _, records):
            with self.assertRaises(p.ProfileError):
                p.unseal(DOMAIN, records, self.identity, access=ACCESS)
        self.connect.side_effect = None
        self.connect.return_value = nullcontext(("mock", self.identity, ACCESS))
        with patch.object(store, "read_router") as read:
            for name, value in ((DDNS, stale), ("etc/config/firewall", b"config zone\n")):
                read.side_effect = [fixtures.TEST_LAN, value]
                with self.assertRaises(p.ProfileError):
                    store.sync("fixture", None, "device", name)
                self.assertEqual(self.git("rev-parse", "HEAD").decode().strip(), revision)
            read.side_effect = [fixtures.TEST_LAN, self.sample.files[DDNS]]
            store.sync(DOMAIN, None, "device", DDNS)
        self.assertEqual(self.git("diff", "--name-only", revision, "HEAD").decode().splitlines(),
                         [f"profiles/{DOMAIN}/{DDNS}.age"])
        with store.snapshot("fixture") as (_, _, records):
            self.assertEqual(p.unseal(DOMAIN, records, self.identity, access=ACCESS), self.sample.files)

    def test_common_sync_checks_size_of_each_inheritor_but_skips_overrides(self):
        name = "etc/fwxd/feature.bin"
        chunk = b"x" * (512 * 1024)
        source = self.sample.files | {f"etc/fwxd/rule{i}": chunk for i in range(6)}
        second = {k: v.replace(DOMAIN.encode(), SECOND.encode()) for k, v in source.items()}
        second["etc/hosts"] = b"#" * (480 * 1024)
        p.validate(second, SECOND, access=ACCESS)
        p.validate(source | {name: chunk}, DOMAIN, access=ACCESS)
        records = {"domain": (DOMAIN, b"mock"), name: ("common", b"mock")}
        self.enterContext(patch.object(store, "snapshot", return_value=nullcontext((self.tmp, "rev", records))))
        self.enterContext(patch.object(store, "directories", return_value={"fixture": DOMAIN, "branch": SECOND}))
        self.enterContext(patch.object(p, "open_for_sync", side_effect=lambda host, *_:
                                       (source if host == DOMAIN else second).copy()))
        other = self.enterContext(patch.object(store, "read_tree", return_value={name: ("common", b"mock")}))
        self.enterContext(patch.object(store, "read_router", side_effect=[fixtures.TEST_LAN, chunk] * 2))
        write = self.enterContext(patch.object(store, "update"))
        self.connect.side_effect = None
        self.connect.return_value = nullcontext(("mock", self.identity, ACCESS))
        with self.assertRaises(p.ProfileError):
            store.sync("fixture", None, "common", name)
        write.assert_not_called()
        other.return_value = {name: (SECOND, b"mock")}
        store.sync("fixture", None, "common", name)
        write.assert_called_once_with(self.tmp, "rev", "common", name, chunk, self.sample.pub)
