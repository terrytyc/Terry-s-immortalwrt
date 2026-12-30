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
import time

if __name__ == "__main__":
    sys.path.insert(0, str(Path(__file__).resolve().parent))

import delivery_config

CLEAN_ENV = {"PATH": "/usr/bin:/bin", "LC_ALL": "C"}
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


def endpoint(host, port, pin):
    if not isinstance(host, str) or not re.fullmatch(r"[1-9][0-9]{0,4}", str(port)) or int(port) > 65535:
        raise SystemExit("VPS 地址或端口配置无效，已停止。")
    address = f"{ipaddress.IPv4Address(host)}:{int(port)}"
    if hashlib.sha256(address.encode()).hexdigest() != pin:
        raise SystemExit("VPS 地址或端口不符，已停止。")
    return address


def proxy(pin_path, host, port):
    # The proxy child has no access to the vault or GitHub session. Recheck
    # OpenSSH's expanded target against the parent's in-memory endpoint pin.
    if not re.fullmatch(r"/proc/[0-9]+/fd/[0-9]+", pin_path):
        raise SystemExit("VPS 校验配置不可用，已停止。")
    with open(pin_path, "rb") as source:
        address = endpoint(host, port, source.read(65).decode("ascii"))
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


def check_router_port(port):
    if type(port) is not int or not 1 <= port <= 65535:
        raise SystemExit("路由器 SSH 端口配置无效，未连接。")


def write_config(directory, host, hostkey, *, vps_port, pin_path, router, router_port, identity=None):
    check_router_port(router_port)
    host = ipaddress.IPv4Address(host)
    if not re.fullmatch(r"[A-Za-z0-9][A-Za-z0-9.-]{0,252}", router):
        router = str(ipaddress.IPv6Address(router))
    (directory / "vps_hosts").write_text(f"terry-vps ssh-ed25519 {hostkey}\n")
    config = directory / "ssh_config"
    helper = shlex.join([sys.executable, "-I", str(Path(__file__).resolve()), "--proxy", pin_path])
    config.write_text(f"""Host terry-vps
    HostName {host}
    Port {int(vps_port)}
    HostKeyAlias terry-vps
    HostKeyAlgorithms ssh-ed25519
    UserKnownHostsFile {directory}/vps_hosts
    StrictHostKeyChecking yes
    ProxyCommand {helper} %h %p

Host terry-router
    HostName {router}
    Port {router_port}
    ProxyJump terry-vps
    UserKnownHostsFile /dev/null
    StrictHostKeyChecking accept-new

Host *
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
        if not result.returncode and result.stdout.split()[1:2] == [delivery_config.load().identity.encode()]:
            return
    raise SystemExit("私钥格式或身份指纹不符，未连接。")


@contextmanager
def router_session(config, *, router_port):
    """One authenticated transport for verification, WAN read and delivery."""
    check_router_port(router_port)
    control = config.parent / "router.sock"
    clients = config.parent / "router_session"
    # OpenSSH silently tries a fresh connection when a ControlPath disappears.
    # Give clients *only* the socket, with no usable fallback transport.
    clients.write_text(f"""Host terry-router
    ControlMaster no
    ControlPath {control}
    User root
    Port {router_port}
    ProxyCommand /bin/false
    BatchMode yes
    IdentityAgent none
    IdentityFile none
    LogLevel ERROR
""")
    args = ["ssh", "-MNT", "-F", config, "-S", control,
            "-o", "ServerAliveInterval=30", "terry-router"]
    with subprocess.Popen(args, stdin=subprocess.DEVNULL, stdout=subprocess.DEVNULL,
                          stderr=subprocess.PIPE, env=CLEAN_ENV) as master:
        try:
            deadline = time.monotonic() + 50
            while not control.is_socket():
                if master.poll() is not None:
                    _, error = master.communicate(timeout=2)
                    check_status(subprocess.CompletedProcess(args, master.returncode, b"", error), "terry-router")
                    raise SystemExit("路由器 SSH 会话提前结束。")
                if time.monotonic() >= deadline:
                    raise SystemExit("路由器 SSH 会话建立超时。")
                time.sleep(0.1)
            yield clients
        finally:
            if master.poll() is None:
                master.terminate()
                try:
                    master.wait(timeout=5)
                except subprocess.TimeoutExpired:
                    master.kill()


def private_settings(identity, revision):
    # Import on demand: the profile store itself uses this SSH helper.
    import profile_store
    try:
        return profile_store.connection_settings(identity, revision)
    except (profile_store.ProfileError, ValueError, OSError, subprocess.SubprocessError):
        raise SystemExit("无法核验私库中的连接配置，未连接。") from None


@contextmanager
def connection(router, *, router_arch=None, with_identity=False, profile_revision=None,
               migration_port=None):
    if migration_port is not None:
        check_router_port(migration_port)
        if not with_identity or not profile_revision:
            raise SystemExit("端口迁移必须绑定私库配置版本。")
    router = delivery_config.normalized_name(router)
    if "." not in router and ":" not in router:
        import profile_store
        try:
            router, profile_revision = profile_store.resolve_short(router, profile_revision)
        except (profile_store.ProfileError, ValueError, OSError, subprocess.SubprocessError):
            raise SystemExit("无法从私库唯一确定设备域名，未连接。") from None
    settings = json.loads(os.environ["VPS_SSH"])
    host, port, key = settings["host"], settings["port"], settings["hostkey"]
    # Both the ssh client and its ProxyJump child open this in-memory file.
    with tempfile.TemporaryDirectory(prefix="terry-ssh-") as name, \
            os.fdopen(os.memfd_create("identity"), "wb") as file, \
            os.fdopen(os.memfd_create("endpoint"), "wb") as pin:
        os.fchmod(file.fileno(), 0o600)
        file.write(normalize_key(os.environ["ID_RSA"]))
        file.flush()
        identity = f"/proc/{os.getpid()}/fd/{file.fileno()}"
        verify_identity(identity)
        endpoint_pin, hostkey_pin, access = private_settings(identity, profile_revision)
        router_port = access.ssh_port if migration_port is None else migration_port
        endpoint(host, port, endpoint_pin)
        if hashlib.sha256(base64.b64decode(key, validate=True)).hexdigest() != hostkey_pin:
            raise SystemExit(CHANGED)
        os.fchmod(pin.fileno(), 0o600)
        pin.write(endpoint_pin.encode("ascii"))
        pin.flush()
        pin_path = f"/proc/{os.getpid()}/fd/{pin.fileno()}"
        config = write_config(Path(name), host, key, identity=identity, router=router,
                              vps_port=port, pin_path=pin_path, router_port=router_port)
        check(config, "terry-vps")
        with router_session(config, router_port=router_port) as clients:
            check(clients, "terry-router", required_arch=router_arch)
            # Reuse the verified private settings for this profile operation.
            yield (clients, identity, access) if with_identity else clients


def check(config, target, *, required_arch=None):
    result = run(["ssh", "-T", "-F", config, target, "id -un && id -u && uname -m"])
    check_status(result, target)
    reply = result.stdout.splitlines()
    if len(reply) != 3 or reply[:2] != [b"root", b"0"] or not re.fullmatch(rb"[\w.-]{1,32}", reply[2]):
        raise SystemExit(f"{target} 身份或架构验证失败。")
    arch = reply[2].decode("ascii")
    print(f"{target} root UID=0 {arch}", flush=True)
    if required_arch and arch != required_arch:
        raise SystemExit(f"目标架构 {arch} 与固件 {required_arch} 不符，已停止上传。")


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
        if len(sys.argv) == 5 and sys.argv[1] == "--proxy":
            proxy(*sys.argv[2:])
        elif len(sys.argv) == 3 and sys.argv[1] == "--router":
            signal.signal(signal.SIGTERM, signal.default_int_handler)
            with connection(sys.argv[2]):
                pass
        else:
            raise SystemExit("请用 --router 指定目标地址。")
    except (KeyError, ValueError, TypeError, OSError, subprocess.SubprocessError, KeyboardInterrupt):
        sys.exit("配置缺失、格式无效或连接中断，已停止。")
