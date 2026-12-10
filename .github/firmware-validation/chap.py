"""Write test-only CHAP records on the disposable runner without logging either field."""
import os
import shlex
from pathlib import Path

os.umask(0o077)
base = Path("/run/terry-fw-validation")
ppp = base / "ppp"
ppp.mkdir(parents=True, mode=0o700, exist_ok=True)
fields = {}
for line in os.environ.pop("PPPOE_PROVISIONING_SCRIPT").splitlines():
    if not line.lstrip().startswith("uci "):
        continue
    words = shlex.split(line)
    if words[:2] == ["uci", "-q"]:
        words.pop(1)
    if words[-1:] == ["&&"]:
        words.pop()
    if words[:2] == ["uci", "set"] and len(words) == 3:
        name, _, value = words[2].partition("=")
        if name in ("network.wan.username", "network.wan.password"):
            fields[name] = value
if len(fields) != 2 or not all(fields.values()):
    raise SystemExit("Could not obtain both expected CHAP fields")

def quote(value):
    if any(ord(ch) < 32 for ch in value):
        raise SystemExit("Unsupported control character in authentication record")
    return '"' + value.replace("\\", "\\\\").replace('"', '\\"') + '"'

record = " ".join([quote(fields["network.wan.username"]), "terry-lab",
                   quote(fields["network.wan.password"]), "198.18.0.2"])
(ppp / "chap-secrets").write_text(record + "\n")
(ppp / "options").touch()
(ppp / "ac-options").write_text("require-chap\nrefuse-pap\nrefuse-mschap\nrefuse-mschap-v2\nrefuse-eap\nname terry-lab\nnodeflate\nnobsdcomp\nnoipdefault\n")
print("Prepared the isolated CHAP authenticator.")
