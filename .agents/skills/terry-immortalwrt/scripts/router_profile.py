"""Checked data format shared by offline import, explicit sync and SSH delivery."""
import base64
from dataclasses import dataclass
import hashlib
import io
import ipaddress
import os
from pathlib import Path
import re
import shlex
import stat
import subprocess
import sys
import tarfile
import zipfile

import delivery_config

# No addresses or public keys in this repository. A known target must never
# silently degrade to the legacy PPPoE-only path if its private repo is down.
ICON_DIR = "www/luci-static/resources/oaf/app_icons/"
ICON = re.compile(re.escape(ICON_DIR) + r"(?:default|[0-9]{1,12})\.png")
CONFIGS = """acme aghmanager arpbind autoreboot ddns dhcp dropbear firewall fwx irqbalance
luci msd_lite network nlbwmon omcproxy passwall pushbot system terry_performance ttyd
uhttpd upnpd vlmcsd watchcat""".split()
YAML = "etc/AdGuardHome/AdGuardHome.yaml"
POLICY = "etc/luci-app-adguardhome-core/schedule"
NO_AUTO = "etc/luci-app-adguardhome-core/no-auto"
SCHEDULE = re.compile(rb"auto_(?:on|update|off) ((?:[01]\d|2[0-3]):[0-5]\d)\n")
NETWORK = "etc/config/network"
FSTRIM = "etc/crontabs/root"
GEO_DIR = "/usr/share/v2ray"
EMPTY_CONFIGS = {"etc/config/" + name for name in ("arpbind", "msd_lite", "omcproxy")}
DATA = {"etc/config/" + name for name in CONFIGS} | {
    YAML, POLICY, FSTRIM, "etc/fwxd/feature.bin", "etc/hosts",
    "etc/passwall/rules/domains_excluded", "etc/sysupgrade.conf",
    "usr/bin/pushbot/api/ipv4.list", "usr/bin/pushbot/api/ip_blacklist",
}
RULE = re.compile(r"(?:etc/passwall/rules|etc/fwxd)/[a-zA-Z0-9][a-zA-Z0-9_.-]{0,62}")
LOCAL = {"etc/config/" + name for name in
         "network dhcp firewall acme ddns system uhttpd ttyd pushbot aghmanager arpbind".split()} | {
    "domain", YAML, "etc/hosts", "usr/bin/pushbot/api/ip_blacklist",
}


def shared(name):
    return name not in LOCAL


ITEMS = DATA | {"domain", "authorized_keys", "icons.tar"}
REQUIRED = ITEMS - {POLICY, FSTRIM, "icons.tar"}
MAX = 4 * 1024 * 1024 - 4096
DOMAIN = delivery_config.DOMAIN


class ProfileError(Exception):
    """Only fixed, non-sensitive diagnostics may leave the profile tools."""


def check(ok, message="还原数据格式不符合当前固件要求。"):
    if not ok:
        raise ProfileError(message)


@dataclass(frozen=True, repr=False)
class RouterAccess:
    ssh_port: int
    admin_name: str

    def __post_init__(self):
        check(type(self.ssh_port) is int and 1 <= self.ssh_port <= 65535)
        check(isinstance(self.admin_name, str) and self.admin_name != "root"
              and re.fullmatch(r"[a-z_][a-z0-9_-]{0,30}", self.admin_name))

    def encode(self):
        return (f"terry-v1/access/router\nssh_port={self.ssh_port}\n"
                f"admin_name={self.admin_name}\n").encode("ascii")

    @classmethod
    def decode(cls, data):
        match = re.fullmatch(rb"terry-v1/access/router\nssh_port=([1-9][0-9]{0,4})\n"
                             rb"admin_name=([a-z_][a-z0-9_-]{0,30})\n", data)
        check(match, "私库路由器管理配置格式错误。")
        return cls(int(match[1]), match[2].decode("ascii"))


def check_label(label):
    check(isinstance(label, str) and label != "common" and delivery_config.LABEL.fullmatch(label),
          "配置代号无效。")


def directory_label(directory):
    """Only the complete device domain may name a profile directory."""
    check(DOMAIN.fullmatch(directory), "设备目录名须为完整域名。")
    label = directory.partition(".")[0]
    check_label(label)
    return label


def select(router, explicit=None):
    host = delivery_config.router_host(router)
    if explicit is not None:
        check_label(explicit)
    try:
        ipaddress.ip_address(host)
    except ValueError:
        check(DOMAIN.fullmatch(host), "目标域名格式错误。")
    else:
        check(explicit is not None, "临时 IP 需明确指定设备代号或上传模式。")
        return explicit

    settings = delivery_config.load()
    label, _, suffix = host.partition(".")
    check(explicit is None or explicit == label, "设备与指定的配置不符。")
    if settings.suffix and (host == settings.suffix or host.endswith("." + settings.suffix)):
        check(suffix == settings.suffix, "设备域名须在私有后缀前恰好有一级子域名。")
    elif hashlib.sha256(host.encode()).hexdigest() != settings.target:
        return explicit
    check_label(label)
    return label


def public_key(key):
    match = re.fullmatch(rb"ssh-ed25519 ([A-Za-z0-9+/=]+)\n", key)
    check(match, "恢复包公钥格式错误。")
    blob = base64.b64decode(match[1], validate=True)
    digest = base64.b64encode(hashlib.sha256(blob).digest()).rstrip(b"=").decode()
    check(len(blob) == 51 and blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20")
          and "SHA256:" + digest == delivery_config.load().identity, "恢复包公钥与交付身份不一致。")
    return key


def uci_lines(data):
    # Keep exact source spans for the settings we rewrite. A quoted PassWall
    # rule can include newlines, comments, semicolons and whole UCI commands.
    # Only unquoted delimiters end a statement. Never join a missing argument
    # to the following statement, even if it happens to be a valid word.
    boundary = re.compile(r"""'[^']*'|"(?:[^"\\]|\\.)*"|\\.|#[^\n]*|[;\n'"\\]|\Z""", re.S)
    end_of_line = re.compile(r"[ \t\r]*(?:[#\n]|\Z)")
    error = "无法解析 UCI 配置。"
    try:
        text = data.decode()
        start = part = 0
        fragments, section = [], False
        for match in boundary.finditer(text):
            token = match[0]
            check(token not in ("'", '"', "\\"), error)
            if token.startswith('"') and "\\" in token:
                # In double quotes libuci removes every escape, while shlex
                # only removes escapes of another backslash or double quote.
                check(re.fullmatch(r'"(?:[^"\\]|\\["\\\n])*"', token), error)
                # Double-quoted continuations follow libuci. Only change the
                # parser's view, never the raw bytes of a multiline rule.
                fragments.append(text[part:match.start()])
                fragments.append(re.sub(r'\\(["\\\n])', lambda m: "" if m[1] == "\n" else m[0], token))
                part = match.end()
                continue
            if token == "\\\n":
                # Strip only unquoted line continuations, preserving raw data.
                # A continuation between two spaces starts an empty argument in libuci.
                check(match.start() > start and match.end() < len(text)
                      and not (text[match.start() - 1] in " \t" and text[match.end()] in " \t"), error)
                fragments.append(text[part:match.start()])
                part = match.end()
                continue
            if token not in (";", "\n", "") or match.end() == start:
                continue
            fragments.append(text[part:match.start()])
            statement = "".join(fragments)
            words = shlex.split(statement, comments=True)
            fragments.clear()
            if token == ";":
                # libuci can overwrite a delimiter immediately after a bare
                # word. An anonymous config also consumes it as the absent
                # name. Neither form reliably starts another command.
                check(words, error)
                if not end_of_line.match(text, match.end()):
                    check(len(words) == 3 and statement.endswith(("'", '"', " ", "\t")), error)
            if words:
                check(re.match(r"[ \t]*(?:config|option|list)[ \t]", text[start:match.end()]), error)
                if words[0] == "config":
                    check(len(words) in (2, 3) and re.fullmatch(r"[a-zA-Z0-9_-]+", words[1])
                          and (len(words) == 2 or re.fullmatch(r"[a-zA-Z0-9_]+", words[2])), error)
                    section = True
                else:
                    check(section and words[0] in ("option", "list") and len(words) == 3
                          and re.fullmatch(r"[a-zA-Z0-9_]+", words[1]), error)
            yield text[start:match.end()], words
            start = part = match.end()
    except ValueError:
        raise ProfileError(error) from None


def config_sections(data):
    # Keep lists separate from scalar options, and reject ambiguous names.
    sections, names, options = [], set(), None
    for _, row in uci_lines(data):
        if not row:
            continue
        if row[0] == "config":
            name = row[2] if len(row) == 3 else None
            if name is not None:
                check(name not in names, "UCI 配置段名称重复。")
                names.add(name)
            options = {}
            sections.append((row[1], name, options))
        else:
            command, name, value = row
            if command == "list":
                check(isinstance(options.setdefault(name, []), list))
                options[name].append(value)
            else:
                check(name not in options, "UCI 配置项重复。")
                options[name] = value
    return sections


ON = ("1", "on", "yes", "true")
OFF = ("0", "off", "no", "false")


def check_dropbear(data, access=None):
    # Several listeners are valid. Only the private configuration selects
    # which one is used for delivery. ZIP import can run before provisioning.
    ports = set()
    for kind, _, options in config_sections(data):
        if kind != "dropbear" or "Port" not in options:
            continue
        port = options["Port"]
        check(isinstance(port, str) and re.fullmatch(r"[1-9][0-9]{0,4}", port)
              and int(port) <= 65535, "Dropbear 端口格式错误。")
        if not all(options.get(key, "1") in ON for key in ("enable", "RootLogin")):
            continue
        # ImmortalWrt binds the first logical DirectInterface, if present.
        # Otherwise Interface may provide several address sources or none.
        direct, interfaces = options.get("DirectInterface", ""), options.get("Interface", "")
        check(isinstance(direct, str) and isinstance(interfaces, str), "Dropbear 接口格式错误。")
        bindings = direct.split()[:1] or interfaces.split()
        if not bindings or "wan" in bindings:
            ports.add(int(port))
    check(ports and (access is None or access.ssh_port in ports),
          "指定的 SSH 管理端口未启用、禁止 root 登录或未监听 WAN。")


def conditional_dns(server):
    # Match the manager's is_conditional_dnsmasq_server. An empty selector
    # applies to unqualified names. A catch-all anywhere makes it global.
    selectors = server.split("/")[1:-1]
    return server.startswith("/") and bool(selectors) and all(
        domain not in ("#", "*", "*.") and '"' not in domain and "\\" not in domain
        and (not domain or domain.strip(".")) for domain in selectors)


def validate_services(files):
    manager = config_sections(files["etc/config/aghmanager"])
    core = [opts for kind, name, opts in manager if (kind, name) == ("adguardhome", "config")]
    luci = [opts for kind, name, opts in manager if (kind, name) == ("luci", "luci")]
    check(len(core) == 1 and core[0].get("enabled") == "0"
          and core[0].get("config_file", "/" + YAML) == "/" + YAML
          and core[0].get("work_dir", "/etc/AdGuardHome") == "/etc/AdGuardHome",
          "ADG 核心路径或初始状态不兼容。")
    check(len(luci) == 1 and luci[0].get("redirect") in ("none", "redirect", "dnsmasq-upstream"),
          "ADG 的 DNS 集成模式不兼容。")
    if luci[0]["redirect"] == "dnsmasq-upstream":
        resolvers = [opts for kind, _, opts in config_sections(files["etc/config/dhcp"]) if kind == "dnsmasq"]
        check(len(resolvers) == 1 and resolvers[0].get("port", "53") == "53"
              and resolvers[0].get("disabled", "0") in ("0", "no", "false", "off", "disabled"),
              "ADG 上游模式需要一个启用且监听 53 端口的 dnsmasq。")
        servers = resolvers[0].get("server", [])
        check(isinstance(servers, list) and all(map(conditional_dns, servers)),
              "DHCP 中的默认上游与 ADG 接管模式冲突。")

    sections = config_sections(files["etc/config/passwall"])
    global_settings = [opts for kind, _, opts in sections if kind == "global"]
    check(len(global_settings) == 1, "PassWall 全局配置缺失或重复。")
    # PassWall reads @global_rules[0], even if later sections set a different path.
    rules = next((opts for kind, _, opts in sections if kind == "global_rules"), {})
    location = rules.get("v2ray_location_asset", GEO_DIR)
    check(isinstance(location, str) and location.rstrip("/") == GEO_DIR,
          "PassWall Geo 目录与固件预置的 /usr/share/v2ray/ 不符。")
    selected = global_settings[0].get("node")
    nodes = [opts for kind, name, opts in sections if kind == "nodes" and name == selected]
    check(isinstance(selected, str) and re.fullmatch(r"[A-Za-z0-9_]+", selected) and len(nodes) == 1
          and str(nodes[0].get("type", "")).lower() in ("xray", "sing-box", "ss-rust"),
          "PassWall 全局节点缺失或不受首启检查支持。")
    return luci[0]["redirect"]


def lan_addresses(options):
    # UCI supports a scalar address with a netmask or a list of CIDR addresses.
    addresses = options.get("ipaddr", [])
    if isinstance(addresses, str):
        addresses = [addresses]
    mask = options.get("netmask", "")
    if not addresses or not isinstance(mask, str):
        return False
    try:
        for address in addresses:
            if "/" not in address:
                address += "/" + mask
            host = ipaddress.IPv4Interface(address)
            if mask and mask not in (str(host.netmask), str(host.network.prefixlen)):
                return False
            ip = host.ip
            if (ip.is_unspecified or ip.is_loopback or ip.is_multicast or ip.is_reserved
                    or host.network.prefixlen == 0 or (host.network.prefixlen < 31
                    and ip in (host.network.network_address, host.network.broadcast_address))):
                return False
    except ValueError:
        return False
    return True


def network_template(data):
    output, wan = [], False
    for line, words in uci_lines(data):
        if words and words[0] == "config":
            wan = words == ["config", "interface", "wan"]
        elif words:
            check(len(words) == 3)
            if words[1] in ("username", "password"):
                check(wan and words[0] == "option")
                continue
        output.append(line)
    template = "".join(output).encode()
    network = config_sections(template)
    interfaces = {name: opts for kind, name, opts in network if kind == "interface"}
    wan_options, lan = interfaces.get("wan", {}), interfaces.get("lan", {})
    check(wan_options.get("proto") == "pppoe" and wan_options.get("device") == "eth0"
          and wan_options.get("auto", "1") in ON and wan_options.get("disabled", "0") in OFF,
          "WAN 模板不兼容或未启用自动拨号。")
    check(lan.get("proto") == "static" and lan.get("auto", "1") in ON and lan.get("disabled", "0") in OFF
          and lan_addresses(lan), "LAN 模板缺少有效且自动启用的静态管理地址。")
    bridge = [opts for kind, _, opts in network if kind == "device" and opts.get("name") == "br-lan"]
    check(lan.get("device") == "br-lan" and len(bridge) == 1
          and bridge[0].get("type") == "bridge", "LAN 网桥模板不兼容。")
    # The installer rebuilds br-lan from all physical eth1+ links. Do not
    # silently move a guest port into the management LAN. VLAN subinterfaces
    # such as eth2.50 and per-device attributes such as MTU are independent.
    for kind, _, options in network:
        if kind == "interface":
            fields = ("device", "ifname")
        elif kind == "device" and options.get("name") != "br-lan":
            # netifd uses ifname as the VLAN parent, just as in eth2.50.
            fields = ("ports",) if options.get("type") in ("8021q", "8021ad") else ("ports", "ifname")
        elif kind == "bridge-vlan" and options.get("device") != "br-lan":
            fields = ("ports",)
        else:
            continue
        for key in fields:
            bindings = options.get(key, [])
            if isinstance(bindings, str):
                bindings = [bindings]
            for binding in bindings:
                # br-lan is rebuilt, but other bridges keep every port. Do
                # not let them enslave the WAN or mistake eth0.42 for eth0.
                if key == "ports" or (kind == "device" and options.get("type") == "bridge"):
                    check(not any(re.fullmatch(r"eth0(?::[tu*]+)?", port) for port in binding.split()),
                          "其他网桥占用了 PPPoE 所需的 WAN 网口 eth0。")
                check(not any(re.fullmatch(r"eth[1-9][0-9]*(?::[tu*]+)?", port) for port in binding.split()),
                      "其他接口或网桥占用了首启将加入 br-lan 的物理网口。")
    return template


def normalize(path, data):
    check((path in DATA or RULE.fullmatch(path)) and len(data) <= 512 * 1024)
    check(data or RULE.fullmatch(path) or path in EMPTY_CONFIGS)
    if path.startswith("etc/fwxd/"):
        return data
    check(b"\0" not in data and b"PRIVATE KEY-----" not in data)
    data = data.replace(b"\r\n", b"\n")
    if path.startswith("etc/config/"):
        if path in EMPTY_CONFIGS and not re.search(rb"(?m)^[ \t]*[^# \t\n]", data):
            return data
        check(re.search(rb"(?m)^[ \t]*config[ \t]+", data), "缺少有效的 UCI 配置段。")
        # Check every statement, including packages without field-level checks
        # (e.g. firewall), before an import, a sync or a delivery can proceed.
        named = {}
        for _, row in uci_lines(data):
            if len(row) == 3 and row[0] == "config":
                check(named.setdefault(row[2], row[1]) == row[1], "同名 UCI 配置段类型冲突。")
    if path == NETWORK:
        return network_template(data)
    if path == "etc/config/dhcp":
        # The original upstream and noresolv values can't safely be inferred
        # from dnsmasq's live state while a resolver owns the configuration.
        for _, words in uci_lines(data):
            if len(words) != 3 or words[0] == "config":
                continue
            _, option, value = words
            check(not (option == "luci_adguardhome_owner"
                       or (option == "noresolv" and value.lower() in ("1", "on", "true", "yes", "enabled"))
                       or (option == "server" and value.rsplit("/", 1)[-1].startswith(("127.", "::1", "[::1]")))
                       or (option in ("addnmount", "confdir", "serversfile") and "passwall" in value)),
                  "DHCP 包含运行中的 DNS 接管状态，请使用未接管时的配置。")
    if path == "etc/config/aghmanager":
        # Do not take a live DNS takeover marker into a fresh installation.
        rows = list(uci_lines(data))
        managed = {w[2] for _, w in rows if len(w) == 3 and w[:2] == ["list", "managed_jail_mount"]}
        out, core = [], False
        for line, words in rows:
            if words and words[0] == "config":
                core = words == ["config", "adguardhome", "config"]
            elif len(words) == 3:
                _, option, value = words
                check(not option.startswith("dnsmasq_"), "请先使用未接管 DNS 的 ADG 模板。")
                if option.startswith("managed_dnsmasq_") or option in ("managed_tls_fingerprint", "managed_jail_mount") or (
                        option == "jail_mount" and value in managed):
                    continue
                if core and option == "enabled" and words[0] == "option":
                    line = "\toption enabled '0'\n"
            out.append(line)
        return "".join(out).encode()

    return data


def adg_config(data):
    # Import lazily so plain transfers and SSH checks do not depend on YAML.
    try:
        import yaml
    except ModuleNotFoundError:
        # python -I skips the user site. setup-cloud installs only the signed
        # Debian package's pure Python modules in this dedicated directory.
        import sys
        sys.path.append(str(Path.home() / ".local/lib/terry-pyyaml"))
        try:
            import yaml
        except ImportError:
            raise ProfileError("缺少 PyYAML，请运行 scripts/setup-cloud.sh。") from None
        finally:
            sys.path.pop()

    class ConfigLoader(yaml.SafeLoader):
        def compose_node(self, parent, index):
            check(not self.check_event(yaml.events.AliasEvent), "ADG 配置不支持 YAML 别名。")
            return super().compose_node(parent, index)

        def construct_mapping(self, node, deep=False):
            values = super().construct_mapping(node, deep)
            check(len(values) == len(node.value), "ADG 配置含重复字段。")
            return values

    try:
        config = yaml.load(data, Loader=ConfigLoader)
    except (yaml.YAMLError, ValueError, OverflowError, RecursionError):
        # The parser diagnostic may include a line from the private template.
        raise ProfileError("无法解析 ADG 配置。") from None
    check(isinstance(config, dict) and isinstance(config.get("tls"), dict), "ADG 缺少 TLS 配置段。")
    return config


def web_listener(value, *, adg=False):
    # Both accept IPv4:port and [IPv6]:port. Only uHTTPd accepts a bare port.
    error = "ADG 的 HTTP 监听地址或端口无效。" if adg else "uHTTPd 的监听地址或端口无效。"
    check(isinstance(value, str), error)
    host, sep, port = value.rpartition(":")
    check(re.fullmatch(r"[0-9]{1,5}", port) and (0 if adg else 1) <= int(port) <= 65535, error)
    if not sep and not adg:
        return None, int(port)
    try:
        if host.startswith("[") and host.endswith("]"):
            ip = ipaddress.IPv6Address(host[1:-1])
            ip = ip.ipv4_mapped or ip
        else:
            ip = ipaddress.IPv4Address(host)
    except ValueError:
        raise ProfileError(error) from None
    return ip, int(port)


def web_binds_overlap(adg, web):
    # Go ListenAndServeTLS uses dual-stack wildcard TCP (even for 0.0.0.0).
    # uHTTPd sets IPV6_V6ONLY and binds both families only for a bare port.
    if web is None or adg.is_unspecified:
        return True
    return adg == web or (web.is_unspecified and adg.version == web.version)


def blocks_dnsmasq(dns, local):
    # A nonempty allow list takes precedence. Only report definite IPv4
    # exclusions; the manager handles client IDs and other ACL syntax.
    allowed = dns.get("allowed_clients") or []
    clients = allowed or dns.get("disallowed_clients") or []
    if not isinstance(clients, list):
        return False
    for client in clients:
        try:
            subnet = ipaddress.IPv4Network(str(client), strict=False)
        except ValueError:
            if allowed:
                return False
            continue
        if local in subnet:
            return not allowed
    return bool(allowed)


def check_adg_dns(dns, mode, http_port):
    # Match the manager's activation checks and its install_check probe.
    port = dns.get("port") if isinstance(dns, dict) else None
    check(type(port) is int and 1 <= port <= 65535, "ADG 缺少有效的 DNS 端口。")
    check(port != http_port and (port != 53 or mode == "none"), "ADG 的 DNS 端口与 HTTP 或 DNS 接管模式冲突。")
    if mode == "none":
        return
    hosts = dns.get("bind_hosts", ["0.0.0.0"])
    check(isinstance(hosts, list) and all(isinstance(h, str) for h in hosts), "ADG 的 DNS 监听地址无效。")
    try:
        # With an explicit empty list the core falls back to localhost.
        addresses = [ipaddress.ip_address(h) for h in hosts or ["127.0.0.1"]]
    except ValueError:
        raise ProfileError("ADG 的 DNS 监听地址无效。") from None
    wildcard = any(addr.is_unspecified for addr in addresses)
    if mode == "redirect":
        check(wildcard, "ADG 的 DNS 重定向模式需要通配监听地址。")
        return

    local = ipaddress.IPv4Address("127.0.0.1")
    check(wildcard or local in addresses,
          "dnsmasq 无法通过 127.0.0.1 访问 ADG 的 DNS 端口。")
    if blocks_dnsmasq(dns, local):
        print("ADG 客户端规则阻止本机 dnsmasq 访问，ADG 可能无法启动。其余组件仍将继续还原。", file=sys.stderr)


def check_tls(files, domain, mode):
    base = "/etc/ssl/acme/" + domain
    cert, key = base + ".fullchain.crt", base + ".key"
    config = adg_config(files[YAML])
    tls = config["tls"]
    check(tls.get("enabled") is True and tls.get("certificate_path") == cert
          and tls.get("private_key_path") == key, "ADG 的 TLS 配置与证书不匹配。")
    server = tls.get("server_name")
    check(server in (None, "") or (isinstance(server, str) and server.lower().removesuffix(".") == domain),
          "ADG 的 TLS 服务域名与证书不匹配。")
    # AdGuard Home initializes port_https before unmarshalling the YAML.
    # Only an explicit zero disables HTTPS without disabling other TLS services.
    port = tls.get("port_https", 443)
    check(type(port) is int and 0 <= port <= 65535, "ADG 的 HTTPS 端口无效。")
    http = config.get("http", {})
    check(isinstance(http, dict), "ADG 的 HTTP 配置无效。")
    adg, http_port = web_listener(http.get("address", "0.0.0.0:3000"), adg=True)
    check(not port or port != http_port, "ADG 的 HTTP 和 HTTPS 端口冲突。")
    check_adg_dns(config.get("dns"), mode, http_port)

    instances = [(name, opts) for kind, name, opts in config_sections(files["etc/config/uhttpd"])
                 if kind == "uhttpd" and opts.get("enabled", "1") in ON]
    main = next((opts for name, opts in instances if name == "main"), {})
    check(main.get("cert") == cert and main.get("key") == key, "uHTTPd 的 HTTPS 配置与证书不匹配。")
    check(main.get("listen_https"), "uHTTPd 缺少 HTTPS 监听。")
    # Both protocols bind TCP. Check every enabled instance, including
    # additional HTTP-only sites and lists with several addresses per entry.
    for _, opts in instances:
        for protocol in ("listen_http", "listen_https"):
            listeners = opts.get(protocol) or []
            if isinstance(listeners, str):
                listeners = [listeners]
            for value in listeners:
                check(value.strip(), "uHTTPd 的监听地址或端口无效。")
                for listener in value.split():
                    web, number = web_listener(listener)
                    if number in (http_port, port):
                        check(not web_binds_overlap(adg, web), "ADG 与 uHTTPd 的监听地址和端口冲突。")
    # The uHTTPd service uses config_list_foreach for ucode_prefix.
    prefix = "/cgi-bin/luci"
    mappings = main.get("ucode_prefix", [])
    lua = main.get("lua_prefix", [])
    if isinstance(lua, str):
        lua = [lua]
    check(isinstance(mappings, list)
          and [m for m in mappings if m.partition("=")[0].rstrip("/") == prefix]
          == [prefix + "=/usr/share/ucode/luci/uhttpd.uc"]
          and not any(m.partition("=")[0].rstrip("/") == prefix for m in lua), "LuCI 入口不匹配。")

    for kind, _, opts in config_sections(files["etc/config/ttyd"]):
        if kind == "ttyd" and opts.get("enable", "1") not in OFF:
            check(isinstance(opts.get("command"), str) and opts["command"].strip()
                  and opts.get("ssl") in ON and opts.get("ssl_cert") == cert and opts.get("ssl_key") == key,
                  "ttyd 的 TLS 配置与证书不匹配。")


def validate(files, domain, *, access=None):
    check(DOMAIN.fullmatch(domain) and files.keys() >= REQUIRED and len(files) <= 1600
          and sum(map(len, files.values())) <= MAX)
    check(files["domain"] == (domain + "\n").encode())
    public_key(files["authorized_keys"])
    for name, content in files.items():
        if name in DATA or RULE.fullmatch(name):
            check(normalize(name, content) == content, "数据未规范化或仍包含旧拨号配置。")
        elif name not in REQUIRED:
            check(ICON.fullmatch(name) and len(content) <= 256 * 1024 and content.startswith(b"\x89PNG\r\n\x1a\n"))
    if POLICY in files:
        check(SCHEDULE.fullmatch(files[POLICY]))
    if FSTRIM in files:
        cron = rb"(?:[0-5]?\d) (?:[01]?\d|2[0-3]) \* \* [0-6] "
        trim = b"[ -x /usr/sbin/fstrim ] && /usr/sbin/fstrim -v / 2>&1 | /usr/bin/logger -t fstrim # terry-weekly-fstrim\n"
        check(re.fullmatch(cron + re.escape(trim), files[FSTRIM]))
    # acme-common interprets each credential assignment. Permit just this
    # profile schema, not arbitrary shell expressions or validation providers.
    rows = [w for _, w in uci_lines(files["etc/config/acme"]) if w]
    sections = [w[1] for w in rows if w[0] == "config"]
    check(sections == ["acme", "cert"])
    settings, variables, section = {}, set(), None
    for row in rows:
        if row[0] == "config":
            section = row[1]
            continue
        check(len(row) == 3)
        kind, key, value = row
        check(section == ("acme" if key in ("account_email", "debug") else "cert"))
        check(kind == ("list" if key in ("domains", "credentials") else "option"))
        if key == "credentials":
            match = re.fullmatch(r"""(CF_Token|CF_Zone_ID|CF_Account_ID)=(["']?)[A-Za-z0-9_.-]+\2""", value)
            check(kind == "list" and match and match[1] not in variables, "ACME 凭据格式不兼容。")
            variables.add(match[1])
        else:
            check(key not in settings and key in {"domains", "debug", "enabled", "dns", "validation_method",
                                                  "_dns_options_alt", "account_email", "key_type"})
            settings[key] = value
    check(re.fullmatch(r"[^\s@]+@[^\s@]+", settings.get("account_email", "")), "缺少 ACME 账户邮箱。")
    check(settings.get("key_type", "ec256") in ("ec256", "ec384", "rsa2048", "rsa3072", "rsa4096"),
          "ACME 密钥类型不受支持。")
    check("CF_Token" in variables and settings.get("dns") == "dns_cf" and settings.get("domains") == domain
          and settings.get("validation_method") == "dns" and settings.get("enabled") == "1"
          and settings.get("debug", "0") == "0", "ACME 与目标设备不匹配。")
    # Match verify_target's ddns.@service[0].lookup_host exactly.
    first = next((opts for kind, _, opts in config_sections(files["etc/config/ddns"])
                  if kind == "service"), {})
    # ddns-scripts defaults an absent enabled option to numeric zero.
    check(first.get("lookup_host") == domain and first.get("enabled") == "1"
          and first.get("disabled", "0") in OFF, "首个 DDNS 服务未启用或与目标设备不匹配。")
    mode = validate_services(files)
    check_tls(files, domain, mode)
    check_dropbear(files["etc/config/dropbear"], access)
    # Include USTAR headers, padding and all delivery records in the limit.
    archive(files | {"admin": bytes(128), "admin_name": bytes(32), "device": bytes(18)})


def disabled_policy(previous=b""):
    # The manager retains schedule when disabled. Fold its marker and optional
    # last clock into one record so an old auto_update cannot be re-enabled.
    match = SCHEDULE.fullmatch(previous.replace(b"\r\n", b"\n"))
    return b"auto_off " + (match[1] if match else b"04:00") + b"\n"


def import_zip(path, domain, *, local_only=False):
    check(DOMAIN.fullmatch(domain), "配置包的顶层目录应为完整域名。")
    files = {"domain": (domain + "\n").encode()}
    prefix = domain + "/"
    bat = "router_restore_after_update.bat"
    with zipfile.ZipFile(path) as source:
        entries = source.infolist()
        check(len(entries) <= 1600 and sum(i.file_size for i in entries) <= MAX)
        disabled = prefix + NO_AUTO in source.namelist()
        seen = set()
        for entry in entries:
            name = entry.filename.removeprefix(prefix)
            check(entry.filename.startswith(prefix) and not stat.S_ISLNK(entry.external_attr >> 16)
                  and not name.startswith("/") and ".." not in name.split("/") and "\\" not in name
                  and name not in seen, "配置包路径不合法或重复。")
            seen.add(name)
            if entry.is_dir():
                continue
            if disabled and name in (NO_AUTO, POLICY):
                check(stat.S_IFMT(entry.external_attr >> 16) in (0, stat.S_IFREG) and entry.file_size <= 512 * 1024)
                if name == POLICY:
                    files[POLICY] = disabled_policy(source.read(entry))
                # Only the presence of no-auto matters. Never copy its bytes.
                continue
            check(name == bat or name in DATA or RULE.fullmatch(name) or ICON.fullmatch(name), "配置包含未批准的文件。")
            if local_only and shared(name):
                # The common snapshot, not this ZIP, supplies the SSH key,
                # service defaults, icons and custom rule lists.
                continue
            data = source.read(entry)
            if name == bat:
                # Read a single declarative key. Never evaluate or ship BAT.
                keys = re.findall(rb'(?im)^set "SSH_PUBLIC_KEY=(ssh-ed25519 [A-Za-z0-9+/=]+)(?: [^"\r\n]*)?"\r?$', data)
                check(len(keys) == 1)
                files["authorized_keys"] = public_key(keys[0] + b"\n")
            else:
                files[name] = data if ICON.fullmatch(name) else normalize(name, data)
    if disabled:
        files.setdefault(POLICY, disabled_policy())
    if local_only:
        # Explicit opt-out overrides an inherited schedule for this device only.
        check(files.keys() == (LOCAL | {POLICY} if disabled else LOCAL), "配置包缺少设备独立文件。")
    else:
        validate(files, domain)
    return files


def archive(files):
    out = io.BytesIO()
    with tarfile.open(fileobj=out, mode="w", format=tarfile.USTAR_FORMAT) as tar:
        for path, data in sorted(files.items()):
            member = tarfile.TarInfo(path)
            member.mode, member.size = 0o600, len(data)
            tar.addfile(member, io.BytesIO(data))
    check(out.tell() <= MAX, "还原文件超出预留空间。")
    return out.getvalue()


def items(files):
    records = {k: v for k, v in files.items() if k in REQUIRED or k in (POLICY, FSTRIM) or RULE.fullmatch(k)}
    icons = {k: v for k, v in files.items() if ICON.fullmatch(k)}
    if icons:
        records["icons.tar"] = archive(icons)
    return records


def _unpack(records, profile):
    check(records.keys() >= REQUIRED and all(RULE.fullmatch(n) for n in records.keys() - ITEMS), "私库文件不完整。")
    directory_label(profile)
    check(records["domain"] == (profile + "\n").encode(), "加密域名与设备目录不符。")
    public_key(records["authorized_keys"])
    files = {k: v for k, v in records.items() if k != "icons.tar"}
    if "icons.tar" not in records:
        return files
    with tarfile.open(fileobj=io.BytesIO(records["icons.tar"]), mode="r:") as icons:
        for item in icons:
            check(item.isreg() and ICON.fullmatch(item.name) and item.name not in files
                  and 0 < item.size <= 256 * 1024 and len(files) < 1600)
            files[item.name] = icons.extractfile(item).read()
    return files


def expand(records, profile, *, access=None):
    files = _unpack(records, profile)
    # PassWall's DNS helper takes everything before the last slash.
    # Canonicalize legacy templates in memory, never rewrite the private source.
    output, rules, seen = [], False, False
    for line, words in uci_lines(files["etc/config/passwall"]):
        if words and words[0] == "config":
            rules = not seen and words[1] == "global_rules"
            seen = seen or rules
        elif (rules and words[:2] == ["option", "v2ray_location_asset"]
              and words[2].rstrip("/") == GEO_DIR and words[2] != GEO_DIR + "/"):
            line = f"\toption v2ray_location_asset '{GEO_DIR}/'\n"
        output.append(line)
    files["etc/config/passwall"] = "".join(output).encode()
    validate(files, profile, access=access)
    return files


def age(data, *, recipient=None, identity=None, armor=False):
    check((recipient is None) != (identity is None) and (not armor or recipient is not None))
    env = {"PATH": f"{Path.home()}/.local/bin:/usr/bin:/bin", "LC_ALL": "C"}
    if recipient is not None:
        with os.fdopen(os.memfd_create("recipient"), "wb") as key:
            key.write(recipient)
            key.flush()
            command = ["age", "--armor"] if armor else ["age"]
            result = subprocess.run([*command, "-R", f"/proc/{os.getpid()}/fd/{key.fileno()}"],
                                    input=data, env=env, capture_output=True, timeout=30)
    else:
        result = subprocess.run(["age", "-d", "-i", identity], env=env, input=data,
                                capture_output=True, timeout=30)
    check(result.returncode == 0, "age 处理配置失败，请核对本机工具和已验证的 SSH 身份。")
    return result.stdout


def seal(scope, name, data, recipient):
    check(name in ITEMS or RULE.fullmatch(name))
    # Keep the v1 envelope stable when a directory moves from short to
    # full name. The encrypted domain record binds the complete host.
    if scope != "common":
        scope = directory_label(scope)
    return age(f"terry-v1/{scope}/{name}\n".encode() + data, recipient=recipient)


def decrypt_records(profile, records, identity):
    label = directory_label(profile)
    plain = {}
    for name, (scope, blob) in records.items():
        check((name in ITEMS or RULE.fullmatch(name)) and len(blob) <= MAX)
        check(scope == profile or (scope == "common" and shared(name)))
        header, sep, data = age(blob, identity=identity).partition(b"\n")
        bound = "common" if scope == "common" else label
        check(sep and header == f"terry-v1/{bound}/{name}".encode(), "加密文件被错放或调换。")
        plain[name] = data
    return plain


def open_for_sync(profile, records, identity):
    # Check all envelopes, the immutable identity, file set and domain before
    # reading a candidate. Validate the complete replacement before any write.
    return _unpack(decrypt_records(profile, records, identity), profile)


def unseal(profile, records, identity, *, access):
    check(isinstance(access, RouterAccess))
    return expand(decrypt_records(profile, records, identity), profile, access=access)
