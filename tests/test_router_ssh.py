"""Exercise the router helper offline with synthetic data and OpenSSH's config parser."""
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
import router_ssh


class RouterSSHTest(unittest.TestCase):
    def test_in_memory_identity_lives_only_during_connection(self):
        blob = base64.b64encode(b"openssh-key-v1\0synthetic").decode()
        key = f"-----BEGIN OPENSSH PRIVATE KEY----- {blob} -----END OPENSSH PRIVATE KEY-----"
        spec = dict(host="100.64.0.17", port=22501, hostkey=blob)
        digest = hashlib.sha256(base64.b64decode(blob)).hexdigest()
        with patch.dict(os.environ, {"VPS_SSH": json.dumps(spec), "ID_RSA": key}, clear=True), \
                patch.object(router_ssh, "endpoint"), patch.object(router_ssh, "HOSTKEY_SHA256", digest), \
                patch.object(router_ssh, "verify_identity") as verify, patch.object(router_ssh, "check") as check:
            with router_ssh.connection("router.example.org") as config:
                path = Path(verify.call_args.args[0])
                self.assertEqual(path.parent, Path(f"/proc/{os.getpid()}/fd"))
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.read_bytes(), router_ssh.normalize_key(key))
                self.assertFalse((config.parent / "id_rsa").exists())
                self.assertIn(f"IdentityFile {path}", config.read_text())
                self.assertIn("HostName router.example.org", config.read_text())
                self.assertEqual([call.args[1] for call in check.call_args_list], ["terry-vps", "terry-router"])
            self.assertFalse(path.exists())
            self.assertFalse(config.exists())

    def test_single_line_key(self):
        begin, end = [f"-----{marker} OPENSSH PRIVATE KEY-----" for marker in ("BEGIN", "END")]
        body = base64.b64encode(b"openssh-key-v1\0" + bytes(range(120))).decode()
        lines = [body[i:i + 70] for i in range(0, len(body), 70)]
        expected = "\n".join([begin, *lines, end, ""]).encode()
        single = f"{begin} {body[:24]}\t{body[24:]} {end}"
        self.assertEqual(router_ssh.normalize_key(single), expected)
        self.assertEqual(router_ssh.normalize_key(expected.decode()), expected)
        for bad in (body, begin + body, f"{begin} ! {end}", f"{begin} {end}"):
            with self.assertRaises(ValueError):
                router_ssh.normalize_key(bad)

    def test_effective_openssh_config(self):
        host = "100.64.0.17"
        blob = b"\0\0\0\x0bssh-ed25519\0\0\0\x20" + bytes(range(32))
        key = base64.b64encode(blob).decode()
        with tempfile.TemporaryDirectory() as tmp:
            config = router_ssh.write_config(Path(tmp), host, key, router="router.example.org")

            def options(alias):
                result = subprocess.run(["ssh", "-G", "-F", config, alias], check=True,
                                        text=True, capture_output=True, timeout=5)
                return dict(line.split(" ", 1) for line in result.stdout.splitlines())

            vps, router = options("terry-vps"), options("terry-router")
            for opts in (vps, router):
                self.assertEqual(opts["user"], "root")
                self.assertEqual(opts["port"], "22501")
                self.assertEqual(opts["batchmode"], "yes")
                self.assertEqual(opts["identitiesonly"], "yes")
                self.assertEqual(opts["forwardagent"], "no")
                self.assertEqual(opts["identityagent"], "none")
            self.assertEqual(Path(vps["userknownhostsfile"]).parent, Path(tmp))
            self.assertEqual(router["userknownhostsfile"], "/dev/null")
            self.assertEqual(vps["hostname"], host)
            self.assertIn(vps["stricthostkeychecking"], {"yes", "true"})
            self.assertIn("ssh-ed25519 " + key, Path(vps["userknownhostsfile"]).read_text())
            self.assertNotIn(vps.get("proxycommand", ""), {"", "none"})
            self.assertEqual(router["hostname"], "router.example.org")
            self.assertEqual(router["proxyjump"], "terry-vps")
            self.assertEqual(router["stricthostkeychecking"], "accept-new")


if __name__ == "__main__":
    unittest.main()
