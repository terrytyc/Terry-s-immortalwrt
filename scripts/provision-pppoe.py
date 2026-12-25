"""Validate a dispatch and write first-boot credentials only during final assembly."""
import hashlib
import json
import os
import shlex
import sys
from pathlib import Path


def form_credentials(event_path):
    # Reusable workflows retain the original form. Never inherit credentials
    # from a repository secret or a previous build.
    inputs = json.loads(Path(event_path).read_bytes()).get("inputs") or {}
    return {key: inputs.get("pppoe_" + key, "") for key in ("username", "password")}


def first_boot(script):
    # OpenWrt still runs the next uci-defaults script after a failure. Keep a
    # durable acknowledgement even if the network defaults need another boot.
    return "\n".join([
        "#!/bin/sh",
        "[ -f /etc/.terry-network-pending ] || exit 0",
        'progress=$(cat /etc/.terry-network-pending) || exit 1',
        'case "$progress" in',
        '    "") ;;',
        '    pppoe-ready|network-ready|dhcp-ready|firewall-ready) exit 0 ;;',
        '    *) exit 1 ;;',
        'esac',
        "(",
        script.rstrip("\n"),
        ") || exit 1",
        "echo pppoe-ready > /etc/.terry-network-pending",
        "",
    ])


def private_script(fields):
    if not isinstance(fields, dict) or fields.keys() != {"username", "password"}:
        raise ValueError("Invalid PPPoE form.")
    for value in fields.values():
        if (not isinstance(value, str) or len(value.encode("utf-8")) > 255
                or any(ord(ch) < 32 or ord(ch) == 127 for ch in value)):
            raise ValueError("Invalid character or length in PPPoE credentials.")
    if bool(fields["username"]) != bool(fields["password"]):
        raise ValueError("PPPoE 账号和密码必须同时填写或同时留空。")
    if fields["username"]:
        assignments = [
            'uci -q -t "$stage" set ' + shlex.quote(f"network.wan.{key}={fields[key]}") + " || exit 1"
            for key in ("username", "password")
        ]
    else:
        # config_generate may have installed the literal defaults. Remove just
        # those placeholders, keeping the normal first-boot acknowledgement.
        assignments = [
            'for key in username password; do',
            '    if uci -q get "network.wan.$key" >/dev/null; then',
            '        uci -q -t "$stage" delete "network.wan.$key" || exit 1',
            '    fi',
            'done',
            '[ -s "$stage/network" ] || exit 0',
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
        fields = form_credentials(os.environ["GITHUB_EVENT_PATH"])
        script = private_script(fields)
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
        if expected_file and fields["username"]:
            credentials = (fields["username"] + "\0" + fields["password"]).encode("utf-8")
            with os.fdopen(os.open(expected_file, os.O_WRONLY | os.O_CREAT | os.O_EXCL, 0o600), "w") as handle:
                handle.write(hashlib.sha256(credentials).hexdigest())
