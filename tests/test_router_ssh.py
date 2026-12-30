"""Exercise the router helper offline with synthetic data and OpenSSH's config parser."""
import base64
import hashlib
import json
import os
from pathlib import Path
import shlex
import subprocess
import sys
import tempfile
import unittest
from unittest.mock import patch

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/scripts"))
import router_ssh
import profile_store
from router_profile import RouterAccess


class RouterSSHTest(unittest.TestCase):
    def test_in_memory_identity_lives_only_during_connection(self):
        self.assert_connection(RouterAccess(2223, "demooperator"), with_identity=False)

    def test_profile_delivery_reuses_the_same_private_access_settings(self):
        self.assert_connection(RouterAccess(32013, "demoadmin"), with_identity=True)

    def test_short_name_is_bound_to_the_same_private_revision(self):
        with patch.object(profile_store, "resolve_short", return_value=("router.example.org", "c" * 40)) as lookup:
            self.assert_connection(RouterAccess(2223, "demooperator"), with_identity=False, short=True)
            lookup.assert_called_once_with("router", None)
        with patch.object(profile_store, "resolve_short", side_effect=profile_store.ProfileError("private")), \
                self.assertRaisesRegex(SystemExit, "设备域名"), router_ssh.connection("missing"):
            self.fail("unregistered device unexpectedly connected")

    def test_explicit_migration_changes_only_the_router_transport(self):
        self.assert_connection(RouterAccess(2223, "demooperator"), with_identity=True, migration_port=3333)
        with self.assertRaises(SystemExit), router_ssh.connection("router.example.org", migration_port=3333):
            self.fail("unbound migration unexpectedly connected")

    def assert_connection(self, access, *, with_identity, migration_port=None, short=False):
        blob = base64.b64encode(b"openssh-key-v1\0synthetic").decode()
        key = f"-----BEGIN OPENSSH PRIVATE KEY----- {blob} -----END OPENSSH PRIVATE KEY-----"
        spec = dict(host="192.0.2.17", port=2202, hostkey=blob)
        pin = hashlib.sha256(b"192.0.2.17:2202").hexdigest()
        digest = hashlib.sha256(base64.b64decode(blob)).hexdigest()
        revision = "c" * 40 if with_identity else None
        with patch.dict(os.environ, {"VPS_SSH": json.dumps(spec), "ID_RSA": key}, clear=True), \
                patch.object(profile_store, "connection_settings", return_value=(pin, digest, access)) as load, \
                patch.object(router_ssh, "verify_identity") as verify, patch.object(router_ssh, "check") as check, \
                patch.object(router_ssh.subprocess, "Popen") as spawn, \
                patch.object(Path, "is_socket", return_value=True):
            master = spawn.return_value.__enter__.return_value
            master.poll.return_value = None
            with router_ssh.connection("Router." if short else "router.example.org", router_arch="x86_64", profile_revision=revision,
                                       with_identity=with_identity, migration_port=migration_port) as result:
                path = Path(verify.call_args.args[0])
                load.assert_called_once_with(str(path), "c" * 40 if short else revision)
                if with_identity:
                    clients, identity, settings = result
                    self.assertEqual(identity, str(path))
                    self.assertIs(settings, access)
                else:
                    clients = result
                config = check.call_args_list[0].args[0]
                self.assertEqual(check.call_args_list[1].args[0], clients)
                self.assertNotEqual(config, clients)
                self.assertNotIn("IdentityFile /proc/", clients.read_text())
                self.assertEqual(spawn.call_args.args[0][:5], ["ssh", "-MNT", "-F", config, "-S"])
                self.assertEqual(spawn.call_args.kwargs["env"], router_ssh.CLEAN_ENV)
                master.terminate.assert_not_called()
                helper = next(line for line in config.read_text().splitlines() if "ProxyCommand" in line)
                pin_path = Path(shlex.split(helper)[-3])
                self.assertEqual(pin_path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(pin_path.read_text(), pin)
                self.assertNotIn(pin, config.read_text())
                self.assertNotIn(digest, config.read_text())
                self.assertIn("Port 2202", config.read_text())
                for target in (config, clients):
                    self.assertIn(f"    Port {migration_port or access.ssh_port}", target.read_text().splitlines())
                    self.assertNotIn(access.admin_name, target.read_text())
                self.assertNotIn(access.admin_name, str(spawn.call_args))
                self.assertNotIn(access.admin_name, str(check.call_args_list))
                self.assertEqual(path.parent, Path(f"/proc/{os.getpid()}/fd"))
                self.assertEqual(path.stat().st_mode & 0o777, 0o600)
                self.assertEqual(path.read_bytes(), router_ssh.normalize_key(key))
                self.assertFalse((config.parent / "id_rsa").exists())
                self.assertIn(f"IdentityFile {path}", config.read_text())
                self.assertIn("HostName router.example.org", config.read_text())
                self.assertEqual([call.args[1] for call in check.call_args_list], ["terry-vps", "terry-router"])
                self.assertEqual([call.kwargs for call in check.call_args_list], [{}, {"required_arch": "x86_64"}])
            self.assertFalse(path.exists())
            self.assertFalse(pin_path.exists())
            self.assertFalse(config.exists())
            self.assertFalse(clients.exists())
            spawn.assert_called_once()
            master.terminate.assert_called_once()

    def test_missing_private_record_or_changed_endpoint_or_host_key_stops_before_ssh(self):
        blob = base64.b64encode(b"openssh-key-v1\0synthetic").decode()
        key = f"-----BEGIN OPENSSH PRIVATE KEY----- {blob} -----END OPENSSH PRIVATE KEY-----"
        spec = dict(host="192.0.2.17", port="2202", hostkey=blob)
        settings = (hashlib.sha256(b"192.0.2.17:2202").hexdigest(),
                    hashlib.sha256(base64.b64decode(blob)).hexdigest(), RouterAccess(2223, "demoadmin"))
        for change, reason in (({"port": 2203}, "地址或端口"), ({"host": "192.0.2.18"}, "地址或端口"),
                               ({"port": "2202\n"}, "端口"), ({"port": 65536}, "端口"),
                               ({"hostkey": "YWJj"}, "询问用户"), ({}, "私库")):
            env = {"VPS_SSH": json.dumps(spec | change), "ID_RSA": key}
            with self.subTest(change=change), patch.dict(os.environ, env, clear=True), \
                    patch.object(router_ssh, "verify_identity"), patch.object(router_ssh, "check") as ssh, \
                    patch.object(profile_store, "connection_settings", return_value=settings) as load, \
                    patch.object(router_ssh, "write_config") as config:
                if not change:
                    load.side_effect = profile_store.ProfileError("sensitive")
                with self.assertRaisesRegex(SystemExit, reason) as caught, router_ssh.connection("router.example.org"):
                    self.fail("unexpected connection")
                self.assertNotIn("sensitive", str(caught.exception))
                load.assert_called_once()
                config.assert_not_called()
                ssh.assert_not_called()

    def test_private_read_errors_are_sanitized_without_retry(self):
        for error in (OSError("sensitive"), subprocess.TimeoutExpired("sensitive", 90)):
            with self.subTest(error=type(error)), \
                    patch.object(profile_store, "connection_settings", side_effect=error) as load, \
                    self.assertRaisesRegex(SystemExit, "私库") as caught:
                router_ssh.private_settings("fixture", None)
            load.assert_called_once_with("fixture", None)
            self.assertNotIn("sensitive", str(caught.exception))

    def test_invalid_router_ports_never_write_ssh_options_or_launch_a_master(self):
        with tempfile.TemporaryDirectory() as tmp, patch.object(router_ssh.subprocess, "Popen") as spawn:
            directory = Path(tmp)
            for port in (None, True, 0, -1, 65536, 22.0, "2223", "2223\nUser other"):
                with self.subTest(port=port):
                    with self.assertRaisesRegex(SystemExit, "路由器 SSH 端口"):
                        router_ssh.write_config(directory, "192.0.2.17", "demo", vps_port=2202,
                                                pin_path="/proc/123/fd/4", router="router.example.org",
                                                router_port=port)
                    with self.assertRaisesRegex(SystemExit, "路由器 SSH 端口"), \
                            router_ssh.router_session(directory / "config", router_port=port):
                        self.fail("unexpected connection")
            self.assertFalse(list(directory.iterdir()))
            spawn.assert_not_called()

    def test_proxy_rechecks_private_endpoint_before_connect(self):
        with os.fdopen(os.memfd_create("test-pin"), "wb") as fd, \
                patch.object(router_ssh.socket, "create_connection") as connect:
            fd.write(hashlib.sha256(b"192.0.2.17:2202").hexdigest().encode())
            fd.flush()
            path = f"/proc/{os.getpid()}/fd/{fd.fileno()}"
            for host, port in (("192.0.2.17", "22"), ("192.0.2.18", "2202")):
                with self.assertRaises(SystemExit):
                    router_ssh.proxy(path, host, port)
            connect.assert_not_called()
            connect.side_effect = OSError("fixture")
            with self.assertRaisesRegex(OSError, "fixture"):
                router_ssh.proxy(path, "192.0.2.17", "2202")
            connect.assert_called_once()

    def test_master_cannot_fall_back_to_fresh_connection(self):
        with tempfile.TemporaryDirectory() as tmp:
            config = Path(tmp) / "config"
            # Inspect a local client config with ssh -G, never open a network socket.
            with patch.object(router_ssh.subprocess, "Popen") as spawn, \
                    patch.object(Path, "is_socket", return_value=True):
                master = spawn.return_value.__enter__.return_value
                master.poll.return_value = None
                with self.assertRaisesRegex(SystemExit, "interrupted"), \
                        router_ssh.router_session(config, router_port=2223) as clients:
                    control = spawn.call_args.args[0][5]
                    raise SystemExit("interrupted")
                master.terminate.assert_called_once()
            result = subprocess.run(["ssh", "-G", "-F", clients, "terry-router"], check=True,
                                    text=True, capture_output=True, timeout=5)
            opts = dict(line.split(" ", 1) for line in result.stdout.splitlines())
            self.assertEqual(opts["controlpath"], str(control))
            self.assertEqual(opts["port"], "2223")
            self.assertIn(opts["controlmaster"], {"false", "no"})
            self.assertEqual(opts["proxycommand"], "/bin/false")
            self.assertEqual(opts["identityfile"], "none")
            self.assertEqual(opts["identityagent"], "none")
            self.assertNotIn("proxyjump", opts)

    def test_master_failure_and_startup_timeout_do_not_yield_or_retry(self):
        for code in (255, None):
            with tempfile.TemporaryDirectory() as tmp, patch.object(router_ssh.subprocess, "Popen") as spawn, \
                    patch.object(router_ssh.time, "monotonic", side_effect=[0, 51]):
                master = spawn.return_value.__enter__.return_value
                master.poll.return_value = master.returncode = code
                master.communicate.return_value = (b"", b"Permission denied, hidden")
                with self.assertRaisesRegex(SystemExit, "权限被拒绝" if code else "超时"), \
                        router_ssh.router_session(Path(tmp) / "config", router_port=2223):
                    self.fail("unexpected connected transport")
                spawn.assert_called_once()
                if code is None:
                    master.terminate.assert_called_once()

    def test_firmware_target_architecture_only_applies_to_requested_router(self):
        for arch in (b"aarch64", b"x86_64"):
            reply = subprocess.CompletedProcess([], 0, b"root\n0\n" + arch + b"\n", b"")
            with patch.object(router_ssh, "run", return_value=reply), patch("builtins.print"):
                router_ssh.check("config", "terry-vps")
                router_ssh.check("config", "terry-router")
                if arch == b"aarch64":
                    with self.assertRaisesRegex(SystemExit, "x86_64"):
                        router_ssh.check("config", "terry-router", required_arch="x86_64")
                else:
                    router_ssh.check("config", "terry-router", required_arch="x86_64")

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
            config = router_ssh.write_config(Path(tmp), host, key, router="router.example.org",
                                             router_port=2223, vps_port=2202, pin_path="/proc/123/fd/4")

            def options(alias):
                result = subprocess.run(["ssh", "-G", "-F", config, alias], check=True,
                                        text=True, capture_output=True, timeout=5)
                return dict(line.split(" ", 1) for line in result.stdout.splitlines())

            vps, router = options("terry-vps"), options("terry-router")
            self.assertEqual(vps["port"], "2202")
            self.assertEqual(router["port"], "2223")
            self.assertIn("--proxy /proc/123/fd/4 %h %p", vps["proxycommand"])
            for opts in (vps, router):
                self.assertEqual(opts["user"], "root")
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
