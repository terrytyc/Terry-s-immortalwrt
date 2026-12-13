import importlib.util
import json
import shlex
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
            script = provision.private_script("", raw, "", from_form=True)
            assignments = [shlex.split(line)[5] for line in script.splitlines() if line.startswith('uci -q -t "$stage" set ')]
            self.assertEqual(assignments, ["network.wan.username=" + submitted["pppoe_username"],
                                           "network.wan.password=" + submitted["pppoe_password"]])
            event.write_text('{"inputs":{"pppoe_username":"somebody"}}', encoding="utf-8")
            with self.assertRaises(ValueError):
                provision.private_script("", provision.form_credentials(event), "exit 0", from_form=True)

    def test_shell_literals_preserve_credentials(self):
        fields = {"username": " 例' \" $(echo fake) ", "password": "p\\$`word#🧪"}
        script = provision.private_script("A" * 32, json.dumps(fields), "")
        assignments = [shlex.split(line) for line in script.splitlines() if line.startswith('uci -q -t "$stage" set ')]
        for words, (key, value) in zip(assignments, fields.items(), strict=True):
            self.assertEqual(words, ["uci", "-q", "-t", "$stage", "set", f"network.wan.{key}={value}", "||", "exit", "1"])
        self.assertIn("[ -f /etc/.terry-network-pending ] || exit 0", script)

    def test_invalid_requests_never_use_another_builds_secret(self):
        for ident, payload in [("a" * 32, "{}"), ("A" * 32, ""), ("A" * 32, "null"),
                               ("A" * 32, json.dumps({"username": "", "password": "p"})),
                               ("A" * 32, json.dumps({"username": "a", "password": "猫" * 86})),
                               ("A" * 32, json.dumps({"username": "a", "password": "p\nq"}))]:
            with self.subTest(ident=ident), self.assertRaises(ValueError):
                provision.private_script(ident, payload, "#!/bin/sh\nexit 0")


if __name__ == "__main__":
    unittest.main()
