"""Offline validation of the independent delivery bootstrap."""
import base64
import hashlib
import json
import os
from pathlib import Path
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/scripts"))
import delivery_config as config
from dispatch_firmware import gh_environment
import router_profile
import router_ssh
import profile_store


class DeliverySettingsTest(unittest.TestCase):
    def setUp(self):
        home = Path(self.enterContext(tempfile.TemporaryDirectory()))
        self.path = home / ".config/terry-immortalwrt/delivery.json"
        self.path.parent.mkdir(parents=True)
        self.enterContext(patch.dict(os.environ, {"HOME": str(home)}, clear=True))
        self.data = dict(repository="example/settings", target=hashlib.sha256(b"edge.example.org").hexdigest(),
                         identity="SHA256:" + base64.b64encode(bytes(32)).decode().rstrip("="))
        self.raw = json.dumps(self.data)
        config.load.cache_clear()
        self.addCleanup(config.load.cache_clear)

    def test_config_missing_never_downgrades_a_router(self):
        with self.assertRaises(ValueError):
            router_profile.select("edge.example.org")
        with patch.object(profile_store, "run") as run, self.assertRaises(ValueError):
            profile_store.verify_private()
        run.assert_not_called()

    def test_private_file_permissions_and_symlinks(self):
        self.path.write_text(self.raw)
        self.path.chmod(0o640)
        with self.assertRaises(ValueError):
            config.load()
        self.path.chmod(0o600)
        target = self.path.rename(self.path.with_suffix(".other"))
        self.path.symlink_to(target)
        with self.assertRaises(ValueError):
            config.load()
        self.path.unlink()
        target.rename(self.path)
        self.assertEqual(router_profile.select("EDGE.EXAMPLE.ORG."), "edge")
        self.assertIsNone(router_profile.select("other.example.org"))
        self.assertEqual(profile_store.remote(), "https://github.com/example/settings.git")
        self.assertNotIn("example/settings", repr(config.load()))
        self.path.unlink()
        self.assertEqual(config.load().identity, self.data["identity"])

    def test_invalid_input_is_sanitized_without_fallback(self):
        self.path.write_text(self.raw)
        self.path.chmod(0o600)
        for bad in ("", "{}", "x"*4097, self.raw[:-1]+', "target":"example/settings"}',
                    json.dumps(self.data | {"unknown": True}),
                    json.dumps(self.data | {"target": "invalid"}),
                    json.dumps(self.data | {"identity": "bad"}),
                    *(json.dumps(self.data | {"repository": r}) for r in
                      ("example/../foo", "example/settings.git", "file://example/settings", "example/.."))):
            os.environ["TERRY_RESTORE_CONFIG"] = bad
            with self.assertRaises(ValueError) as raised:
                config.load()
            self.assertNotIn("example/settings", str(raised.exception))

    def test_private_pin_is_checked_independently_before_connecting(self):
        os.environ["TERRY_RESTORE_CONFIG"] = self.raw
        self.assertNotIn("TERRY_RESTORE_CONFIG", gh_environment())
        self.assertNotIn("TERRY_RESTORE_CONFIG", router_ssh.CLEAN_ENV)
        public = subprocess.CompletedProcess([], 0, b"placeholder")
        def fingerprint(value):
            return subprocess.CompletedProcess([], 0, ("256 " + value + " mock").encode())
        with patch.object(router_ssh, "run", side_effect=[
                public, fingerprint(self.data["identity"]), public, fingerprint("other")]):
            router_ssh.verify_identity("in-memory")
            with self.assertRaises(SystemExit):
                router_ssh.verify_identity("not-matched")
