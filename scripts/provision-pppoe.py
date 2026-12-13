"""Validate a dispatch and write first-boot credentials only during final assembly."""
import hashlib
import json
import os
import re
import shlex
import subprocess
import sys
from pathlib import Path


def form_credentials(event_path):
    if not event_path:
        return None
    # A reusable workflow receives the original workflow_dispatch event.
    inputs = json.loads(Path(event_path).read_bytes()).get("inputs") or {}
    if "pppoe_username" in inputs or "pppoe_password" in inputs:
        return json.dumps({"username": inputs.get("pppoe_username"), "password": inputs.get("pppoe_password")})
    return None


def first_boot(script):
    # OpenWrt still runs the next uci-defaults script after a failure. Keep a
    # durable acknowledgement even if the network defaults need another boot.
    return "\n".join([
        "#!/bin/sh",
        "[ -f /etc/.terry-network-pending ] || exit 0",
        '[ "$(cat /etc/.terry-network-pending)" != pppoe-ready ] || exit 0',
        "(",
        script.rstrip("\n"),
        ") || exit 1",
        "echo pppoe-ready > /etc/.terry-network-pending",
        "",
    ])


def private_script(request_id, credentials, legacy, from_form=False):
    if not request_id and not from_form:
        if not legacy or subprocess.run(
            ["/bin/sh", "-n"], input=legacy.encode(), capture_output=True
        ).returncode:
            raise ValueError("Missing or invalid saved PPPoE provisioning script.")
        return first_boot(legacy)

    if not from_form and not re.fullmatch(r"[0-9A-F]{32}", request_id):
        raise ValueError("Invalid build request ID.")
    try:
        fields = json.loads(credentials)
    except ValueError:
        raise ValueError("Missing or invalid PPPoE credentials for this request.") from None
    if not isinstance(fields, dict) or fields.keys() != {"username", "password"}:
        raise ValueError("The request must contain a PPPoE username and password.")
    for value in fields.values():
        if (not isinstance(value, str) or not 1 <= len(value.encode("utf-8")) <= 255
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
            raise ValueError("Invalid character or length in PPPoE credentials.")
    assignments = [
        'uci -q -t "$stage" set ' + shlex.quote(f"network.wan.{key}={fields[key]}") + " || exit 1"
        for key in ("username", "password")
    ]
    return first_boot("\n".join([
        '[ "$(uci -q get network.wan.device)" = eth0 ] || exit 1',
        '[ "$(uci -q get network.wan.proto)" = pppoe ] || exit 1',
        "chmod 600 /etc/config/network || exit 1",
        # config_generate sets this pair on a fresh PPPoE interface. Never
        # replace credentials that the administrator supplied between boots.
        'case "$(uci -q get network.wan.username)" in ""|username) ;; *) exit 0 ;; esac',
        'case "$(uci -q get network.wan.password)" in ""|password) ;; *) exit 0 ;; esac',
        # Flush only earlier scripts' pending changes. -t still reads the
        # default delta directory but will not truncate it on commit.
        'uci -q commit network || exit 1',
        # The final global uci commit must not save half a credential pair.
        "umask 077",
        "stage=$(mktemp -d /tmp/terry-pppoe.XXXXXX) || exit 1",
        """trap 'rm -f "$stage/network"; rmdir "$stage"' EXIT""",
        *assignments,
        'uci -q -t "$stage" commit network',
    ]))


if __name__ == "__main__":
    try:
        form = form_credentials(os.environ.get("GITHUB_EVENT_PATH"))
        raw = form if form is not None else os.environ.pop("PPPOE_CREDENTIALS", "")
        script = private_script(os.environ.get("REQUEST_ID", ""),
                                raw,
                                os.environ.pop("PPPOE_PROVISIONING_SCRIPT", ""),
                                from_form=form is not None)
    except (ValueError, UnicodeError) as error:
        # Encoding errors may include fragments of the input.
        sys.exit("Invalid credential encoding." if isinstance(error, UnicodeError) else str(error))
    if sys.argv[1:] != ["--check"]:
        if len(sys.argv) != 2:
            sys.exit("Expected --check or a destination filename.")
        path = Path(sys.argv[1])
        path.parent.mkdir(parents=True, exist_ok=True)
        # The checkpoint is credential-free. Refuse to follow or reuse an existing file.
        with os.fdopen(os.open(path, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "wb") as handle:
            handle.write(script.encode("utf-8"))
        expected_file = os.environ.get("PPPOE_EXPECTED_FILE")
        if expected_file:
            fields = json.loads(raw)
            credentials = (fields["username"] + "\0" + fields["password"]).encode("utf-8")
            with os.fdopen(os.open(expected_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
                handle.write(hashlib.sha256(credentials).hexdigest())
