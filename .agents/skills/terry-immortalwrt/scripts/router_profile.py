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
NETWORK = "etc/config/network"
EMPTY_CONFIGS = {"etc/config/" + name for name in ("arpbind", "msd_lite", "omcproxy")}
DATA = {"etc/config/" + name for name in CONFIGS} | {
    YAML, POLICY, "etc/crontabs/root", "etc/fwxd/feature.bin", "etc/hosts",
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


REQUIRED = DATA | {"domain", "authorized_keys"}
ITEMS = REQUIRED | {"icons.tar"}
MAX = 4 * 1024 * 1024 - 4096
DOMAIN = re.compile(r"(?=.{1,253}$)(?:[a-z0-9](?:[a-z0-9-]{0,61}[a-z0-9])?\.)+[a-z]{2,63}")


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


def select(router, explicit=None):
    host = router.lower().rstrip(".")
    default = host and hashlib.sha256(host.encode()).hexdigest() == delivery_config.load().target
    if default:
        check(explicit in (None, host.split(".")[0]), "设备与指定的配置不符。")
        return host.split(".")[0]
    if explicit is not None:
        check(explicit != "common" and re.fullmatch(r"[a-z0-9][a-z0-9-]{0,31}", explicit), "配置代号无效。")
    else:
        try:
            ipaddress.ip_address(host)
        except ValueError:
            pass
        else:
            raise ProfileError("临时 IP 交付需指定 --restore-profile 或明确选择 --pppoe-only。")
    return explicit


def public_key(key):
    match = re.fullmatch(rb"ssh-ed25519 ([A-Za-z0-9+/=]+)\n", key)
    check(match, "恢复包公钥格式错误。")
    blob = base64.b64decode(match[1], validate=True)
    digest = base64.b64encode(hashlib.sha256(blob).digest()).rstrip(b"=").decode()
    check(len(blob) == 51 and blob.startswith(b"\0\0\0\x0bssh-ed25519\0\0\0\x20")
          and "SHA256:" + digest == delivery_config.load().identity, "恢复包公钥与交付身份不一致。")
    return key


def uci_lines(data):
    # A deliberately narrow reader for the single-line packages we modify.
    for line in data.decode().splitlines(keepends=True):
        words = shlex.split(line, comments=True)
        if words:
            check(len(words) in (2, 3) and words[0] in ("config", "option", "list"))
        yield line, words


def passwall_rows(data):
    # Quoted rules may span lines and even contain text resembling UCI commands.
    # Read whole tokens without treating lines inside a rule as new sections.
    tokens = shlex.split(data.decode(), comments=True)
    index = 0
    while index < len(tokens):
        command = tokens[index]
        check(command in ("config", "option", "list"), "PassWall 配置格式不兼容。")
        end = index + 3
        if command == "config" and (end > len(tokens) or tokens[index+2] in ("config", "option", "list")):
            end -= 1
        check(end <= len(tokens))
        yield tokens[index:end]
        index = end


def config_sections(data, *, passwall=False):
    # Keep lists separate from scalar options, and reject ambiguous names.
    sections, names, options = [], set(), None
    try:
        rows = passwall_rows(data) if passwall else (w for _, w in uci_lines(data) if w)
        for row in rows:
            if row[0] == "config":
                name = row[2] if len(row) == 3 else None
                if name is not None:
                    check(name and name not in names, "UCI 配置段名称为空或重复。")
                    names.add(name)
                options = {}
                sections.append((row[1], name, options))
            else:
                check(options is not None and len(row) == 3)
                command, name, value = row
                if command == "list":
                    check(isinstance(options.setdefault(name, []), list))
                    options[name].append(value)
                else:
                    check(name not in options, "UCI 配置项重复。")
                    options[name] = value
    except ValueError:
        raise ProfileError("无法解析 UCI 配置。") from None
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

    sections = config_sections(files["etc/config/passwall"], passwall=True)
    global_settings = [opts for kind, _, opts in sections if kind == "global"]
    check(len(global_settings) == 1, "PassWall 全局配置缺失或重复。")
    selected = global_settings[0].get("node")
    nodes = [opts for kind, name, opts in sections if kind == "nodes" and name == selected]
    check(isinstance(selected, str) and re.fullmatch(r"[A-Za-z0-9_]+", selected) and len(nodes) == 1
          and str(nodes[0].get("type", "")).lower() in ("xray", "sing-box", "ss-rust"),
          "PassWall 全局节点缺失或不受首启检查支持。")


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
        check(not re.search(rb"(?m)^\s*(?:option|list)\s+['\"]?dnsmasq_", data),
              "请先使用未接管 DNS 的 ADG 模板。")
        rows = list(uci_lines(data))
        managed = {w[2] for _, w in rows if len(w) == 3 and w[:2] == ["list", "managed_jail_mount"]}
        out, core = [], False
        for line, words in rows:
            if words and words[0] == "config":
                core = words == ["config", "adguardhome", "config"]
            elif len(words) == 3:
                _, option, value = words
                if option.startswith("managed_dnsmasq_") or option in ("managed_tls_fingerprint", "managed_jail_mount") or (
                        option == "jail_mount" and value in managed):
                    continue
                if core and option == "enabled" and words[0] == "option":
                    line = "\toption enabled '0'\n"
            out.append(line)
        return "".join(out).encode()

    return data


def adg_tls(data):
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
    return config["tls"]


def check_tls(files, domain):
    base = "/etc/ssl/acme/" + domain
    cert, key = base + ".fullchain.crt", base + ".key"
    tls = adg_tls(files[YAML])
    check(tls.get("enabled") is True and tls.get("certificate_path") == cert
          and tls.get("private_key_path") == key, "ADG 的 TLS 配置与证书不匹配。")

    main = next((opts for kind, name, opts in config_sections(files["etc/config/uhttpd"])
                 if (kind, name) == ("uhttpd", "main")), {})
    listeners = main.get("listen_https", [])
    check(main.get("enabled", "1") in ON and (any(listeners) if isinstance(listeners, list) else listeners)
          and main.get("cert") == cert and main.get("key") == key, "uHTTPd 的 HTTPS 配置与证书不匹配。")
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

    terminals = [opts for kind, _, opts in config_sections(files["etc/config/ttyd"])
                 if kind == "ttyd" and opts.get("enable", "1") in ON]
    check(terminals and all(isinstance(t.get("command"), str) and t["command"].strip()
                            and t.get("ssl") in ON and t.get("ssl_cert") == cert and t.get("ssl_key") == key
                            for t in terminals), "ttyd 的 TLS 配置与证书不匹配。")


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
    check(ICON_DIR + "default.png" in files)
    check(re.fullmatch(rb"auto_(?:on|update) (?:[01]\d|2[0-3]):[0-5]\d\n", files[POLICY]))
    cron = rb"(?:[0-5]?\d) (?:[01]?\d|2[0-3]) \* \* [0-6] "
    trim = b"[ -x /usr/sbin/fstrim ] && /usr/sbin/fstrim -v / 2>&1 | /usr/bin/logger -t fstrim # terry-weekly-fstrim\n"
    check(re.fullmatch(cron + re.escape(trim), files["etc/crontabs/root"]))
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
    services, hosts = 0, []
    for _, row in uci_lines(files["etc/config/ddns"]):
        if row[:2] == ["config", "service"]:
            services += 1
        elif services == 1 and row[:2] == ["option", "lookup_host"]:
            check(len(row) == 3)
            hosts.append(row[2])
    check(hosts == [domain], "DDNS 与目标设备不匹配。")
    check_tls(files, domain)
    check_dropbear(files["etc/config/dropbear"], access)
    validate_services(files)
    # Include USTAR headers, padding and all delivery records in the limit.
    archive(files | {"admin": bytes(128), "admin_name": bytes(32), "device": bytes(18)})


def import_zip(path, domain):
    files = {"domain": (domain + "\n").encode()}
    prefix = domain + "/"
    bat = "router_restore_after_update.bat"
    with zipfile.ZipFile(path) as source:
        entries = source.infolist()
        check(len(entries) <= 1600 and sum(i.file_size for i in entries) <= MAX)
        seen = set()
        for entry in entries:
            name = entry.filename.removeprefix(prefix)
            check(entry.filename.startswith(prefix) and not stat.S_ISLNK(entry.external_attr >> 16)
                  and not name.startswith("/") and ".." not in name.split("/") and "\\" not in name
                  and name not in seen, "配置包路径不合法或重复。")
            seen.add(name)
            if entry.is_dir():
                continue
            check(name == bat or name in DATA or RULE.fullmatch(name) or ICON.fullmatch(name), "配置包含未批准的文件。")
            data = source.read(entry)
            if name == bat:
                # Read a single declarative key. Never evaluate or ship BAT.
                keys = re.findall(rb'(?im)^set "SSH_PUBLIC_KEY=(ssh-ed25519 [A-Za-z0-9+/=]+)(?: [^"\r\n]*)?"\r?$', data)
                check(len(keys) == 1)
                files["authorized_keys"] = public_key(keys[0] + b"\n")
            else:
                files[name] = data if ICON.fullmatch(name) else normalize(name, data)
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
    return {path: files[path] for path in files if path in REQUIRED or RULE.fullmatch(path)} | {
        "icons.tar": archive({path: value for path, value in files.items() if ICON.fullmatch(path)})}


def expand(records, profile, *, access=None):
    check(records.keys() >= ITEMS and all(RULE.fullmatch(n) for n in records.keys() - ITEMS), "私库文件不完整。")
    domain = records["domain"].decode().rstrip("\n")
    check(domain.split(".")[0] == profile, "配置与目标名称不符。")
    files = {k: v for k, v in records.items() if k != "icons.tar"}
    with tarfile.open(fileobj=io.BytesIO(records["icons.tar"]), mode="r:") as icons:
        for item in icons:
            check(item.isreg() and ICON.fullmatch(item.name) and item.name not in files
                  and 0 < item.size <= 256 * 1024 and len(files) < 1600)
            files[item.name] = icons.extractfile(item).read()
    validate(files, domain, access=access)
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
    return age(f"terry-v1/{scope}/{name}\n".encode() + data, recipient=recipient)


def unseal(profile, records, identity, *, access, replacing_dropbear=False):
    check(isinstance(access, RouterAccess))
    plain = {}
    for name, (scope, blob) in records.items():
        check((name in ITEMS or RULE.fullmatch(name)) and len(blob) <= MAX)
        check(scope == profile or (scope == "common" and shared(name)))
        header, sep, data = age(blob, identity=identity).partition(b"\n")
        check(sep and header == f"terry-v1/{scope}/{name}".encode(), "加密文件被错放或调换。")
        plain[name] = data
    # A selected port may have changed before the template was synced.
    # Check the old file's syntax, but compare the selected port only with
    # the replacement. Delivery never takes this path.
    return expand(plain, profile, access=None if replacing_dropbear else access)
