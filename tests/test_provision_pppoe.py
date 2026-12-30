import importlib.util
import json
import shlex
import subprocess
import sys
import tempfile
import unittest
from pathlib import Path


path = Path(__file__).resolve().parents[1] / "scripts" / "provision-pppoe.py"
spec = importlib.util.spec_from_file_location("provision", path)
provision = importlib.util.module_from_spec(spec)
spec.loader.exec_module(provision)


class ProvisionTest(unittest.TestCase):
    def test_web_form_uses_the_exact_event_values(self):
        submitted = {"pppoe_username": " u' ser ", "pppoe_password": "päss$ 密码"}
        with tempfile.TemporaryDirectory() as temp:
            event = Path(temp) / "event.json"
            event.write_text(json.dumps({"inputs": submitted}), encoding="utf-8")
            raw = provision.form_credentials(event)
            event.write_text(json.dumps({"inputs": submitted | {"expected_sha": ""}}))
            self.assertEqual(provision.form_credentials(event), raw)
            script = provision.private_script(raw)
            assignments = [shlex.split(line)[5] for line in script.splitlines() if line.startswith('uci -q -t "$stage" set ')]
            self.assertEqual(assignments, ["network.wan.username=" + submitted["pppoe_username"],
                                           "network.wan.password=" + submitted["pppoe_password"]])
            event.write_text('{"inputs":{"pppoe_username":"somebody"}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                provision.private_script(provision.form_credentials(event))

    def test_cloud_dispatch_rejects_pppoe_before_compilation_and_at_assembly(self):
        with tempfile.TemporaryDirectory() as tmp:
            event, dest, expected = (Path(tmp, name) for name in ("event", "provision", "expected"))
            env = dict(GITHUB_EVENT_PATH=str(event), PPPOE_EXPECTED_FILE=str(expected))
            for username, password in (("fixture-user", "fixture-pass"), ("fixture-user", ""), ("", " ")):
                event.write_text(json.dumps({"inputs": {
                    "expected_sha": "a" * 40, "pppoe_username": username, "pppoe_password": password,
                }}))
                for arg in ("--check", dest):
                    result = subprocess.run([sys.executable, path, arg], env=env, capture_output=True, timeout=5)
                    self.assertNotEqual(result.returncode, 0)
                    self.assertIn("云端请求".encode(), result.stderr)
                    self.assertNotIn(b"fixture-", result.stdout + result.stderr)
                    self.assertFalse(dest.exists())
                    self.assertFalse(expected.exists())

    def test_shell_literals_preserve_credentials(self):
        fields = {"username": " 例' \" $(echo fake) ", "password": "p\\$`word#🧪"}
        script = provision.private_script(fields)
        assignments = [shlex.split(line) for line in script.splitlines() if line.startswith('uci -q -t "$stage" set ')]
        for words, (key, value) in zip(assignments, fields.items(), strict=True):
            self.assertEqual(words, ["uci", "-q", "-t", "$stage", "set", f"network.wan.{key}={value}", "||", "exit", "1"])
        self.assertIn("[ -f /etc/.terry-network-pending ] || exit 0", script)

    def test_invalid_requests_never_use_another_builds_secret(self):
        for fields in ({}, None, {"username": "", "password": "p"}, {"username": "u", "password": ""},
                       {"username": "u", "password": "猫" * 86}, {"username": "u", "password": "p\nq"}):
            with self.assertRaises(ValueError):
                provision.private_script(fields)

    def test_blank_or_missing_inputs_ignore_legacy_secrets(self):
        blank = {"pppoe_username": "", "pppoe_password": ""}
        pinned = {"expected_sha": "a" * 40}
        for inputs in ({}, blank, pinned, pinned | blank):
            with tempfile.TemporaryDirectory() as tmp:
                event = Path(tmp) / "event"
                event.write_text(json.dumps({"inputs": inputs}))
                dest = Path(tmp) / "provision"
                expected = Path(tmp) / "expected"
                env = dict(GITHUB_EVENT_PATH=str(event), PPPOE_EXPECTED_FILE=str(expected),
                           PPPOE_PROVISIONING_SCRIPT="exit 55", PPPOE_CREDENTIALS="invalid")
                for arg in ("--check", dest):
                    subprocess.run([sys.executable, path, arg], check=True, env=env, capture_output=True)
                self.assertNotIn("exit 55", dest.read_text())
                self.assertNotIn(" set ", dest.read_text())
                self.assertFalse(expected.exists())


if __name__ == "__main__":
    unittest.main()
