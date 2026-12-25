"""Shared OpenSSH connection for Codex. Direct invocation is read-only."""
import base64
from contextlib import contextmanager
import hashlib
import ipaddress
import json
import os
from pathlib import Path
import re
import select
import shlex
import signal
import socket
import subprocess
import sys
import tempfile
import textwrap

CLEAN_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
IDENTITY = "SHA256:xX4zSZ6GVSXvTmA7RzRET5vq7zLC6xyuhQw2cbvDCg4"
# Bind both the endpoint and its public key without copying the vault into Git.
ENDPOINT_SHA256 = "6cc26a47c573464c8f0af8bd80626462c2da9e00fa27d5477f56d2da44eff438"
HOSTKEY_SHA256 = "2efdea412f4bb055aa54254067968043fadf99c33e56e38c99b3ac8d919e817e"
CHANGED = "VPS 主机公钥已变化。连接已停止，请询问用户是否接受新指纹。"


def normalize_key(value):
    begin, end = "-----BEGIN OPENSSH PRIVATE KEY-----", "-----END OPENSSH PRIVATE KEY-----"
    value = value.strip()
    if not value.startswith(begin) or not value.endswith(end):
        raise ValueError("Invalid key markers")
    body = "".join(value[len(begin):-len(end)].split())
    if not base64.b64decode(body, validate=True).startswith(b"openssh-key-v1\0"):
        raise ValueError("Invalid OpenSSH key")
    return ("\n".join([begin, *textwrap.wrap(body, 70), end, ""])).encode("ascii")


def endpoint(host, port):
    address = f"{ipaddress.IPv4Address(host)}:{int(port)}"
    if hashlib.sha256(address.encode()).hexdigest() != ENDPOINT_SHA256:
        raise SystemExit("VPS 地址或端口不符，已停止。")
    return address


def proxy(host, port):
    address = endpoint(host, port)
    with socket.create_connection(("proxy", 8088), timeout=12) as sock:
        sock.sendall(f"CONNECT {address} HTTP/1.1\r\nHost: {address}\r\n\r\n".encode("ascii"))
        # Do not buffer the SSH banner along with the proxy's HTTP response.
        with sock.makefile("rb", buffering=0) as source:
            if source.readline(4096).split()[1:2] != [b"200"]:
                raise SystemExit("CONNECT denied")
            for _ in range(100):
                if source.readline(4096) == b"\r\n":
                    break
            else:
                raise SystemExit("CONNECT failed")
        sock.settimeout(None)
        inputs = [sock, 0]
        while True:
            for stream in select.select(inputs, [], [])[0]:
                if stream == 0:
                    data = os.read(0, 65536)
                    if data:
                        sock.sendall(data)
                    else:
                        inputs.remove(0)
                        sock.shutdown(socket.SHUT_WR)
                else:
                    data = sock.recv(65536)
                    if not data:
                        return
                    sys.stdout.buffer.write(data)
                    sys.stdout.buffer.flush()


def write_config(directory, host, hostkey, *, router, identity=None):
    host = ipaddress.IPv4Address(host)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", router):
        router = str(ipaddress.IPv6Address(router))
    (directory / "vps_hosts").write_text(f"terry-vps ssh-ed25519 {hostkey}\n")
    config = directory / "ssh_config"
    helper = shlex.join([sys.executable, "-I", str(Path(__file__).resolve()), "--proxy"])
    config.write_text(f"""Host terry-vps
    HostName {host}
    HostKeyAlias terry-vps
    HostKeyAlgorithms ssh-ed25519
    UserKnownHostsFile {directory}/vps_hosts
    StrictHostKeyChecking yes
    ProxyCommand {helper} %h %p

Host terry-router
    HostName {router}
    ProxyJump terry-vps
    UserKnownHostsFile /dev/null
    StrictHostKeyChecking accept-new

Host *
    Port 22501
    User root
    IdentityFile {identity or directory / 'id_rsa'}
    IdentitiesOnly yes
    IdentityAgent none
    ForwardAgent no
    BatchMode yes
    GlobalKnownHostsFile /dev/null
    UpdateHostKeys no
    ConnectTimeout 18
    LogLevel ERROR
""")
    return config


def run(args, data=None):
    return subprocess.run(args, input=data, capture_output=True, env=CLEAN_ENV, timeout=50)


def verify_identity(key):
    pub = run(["ssh-keygen", "-y", "-P", "", "-f", key])
    if not pub.returncode:
        result = run(["ssh-keygen", "-E", "sha256", "-lf", "-"], pub.stdout)
        if not result.returncode and result.stdout.split()[1:2] == [IDENTITY.encode()]:
            return
    raise SystemExit("私钥格式或身份指纹不符，未连接。")


@contextmanager
def connection(router):
    settings = json.loads(os.environ["VPS_SSH"])
    host, key = settings["host"], settings["hostkey"]
    endpoint(host, settings["port"])
    if hashlib.sha256(base64.b64decode(key, validate=True)).hexdigest() != HOSTKEY_SHA256:
        raise SystemExit(CHANGED)
    # Both the ssh client and its ProxyJump child open this in-memory file.
    with tempfile.TemporaryDirectory(prefix="terry-ssh-") as name, \
            os.fdopen(os.memfd_create("identity"), "wb") as file:
        os.fchmod(file.fileno(), 0o600)
        file.write(normalize_key(os.environ["ID_RSA"]))
        file.flush()
        identity = f"/proc/{os.getpid()}/fd/{file.fileno()}"
        verify_identity(identity)
        config = write_config(Path(name), host, key, identity=identity, router=router)
        check(config, "terry-vps")
        check(config, "terry-router")
        yield config


def check(config, target):
    result = run(["ssh", "-T", "-F", config, target, "id -un && id -u && uname -m"])
    check_status(result, target)
    reply = result.stdout.splitlines()
    if len(reply) != 3 or reply[:2] != [b"root", b"0"] or not re.fullmatch(rb"[\w.-]{1,32}", reply[2]):
        raise SystemExit(f"{target} 身份或架构验证失败。")
    print(f"{target} root UID=0 {reply[2].decode('ascii')}", flush=True)


def check_status(result, target):
    if result.returncode:
        if b"REMOTE HOST IDENTIFICATION HAS CHANGED" in result.stderr:
            match = re.search(rb"SHA256:[A-Za-z0-9+/]{43}", result.stderr)
            raise SystemExit(CHANGED + (" " + match[0].decode() if match else ""))
        if b"Permission denied" in result.stderr:
            raise SystemExit(f"{target} 权限被拒绝，已停止。")
        raise SystemExit(f"{target} 连接失败，检查代理、网络及主机校验策略。")


if __name__ == "__main__":
    try:
        if len(sys.argv) == 4 and sys.argv[1] == "--proxy":
            proxy(*sys.argv[2:])
        elif len(sys.argv) == 3 and sys.argv[1] == "--router":
            signal.signal(signal.SIGTERM, signal.default_int_handler)
            with connection(sys.argv[2]):
                pass
        else:
            raise SystemExit("请用 --router 指定目标地址。")
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError, KeyboardInterrupt):
        sys.exit("配置缺失、格式无效或连接中断，已停止。")
