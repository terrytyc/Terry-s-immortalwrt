"""Encrypted file-level snapshots in the private configuration repository."""
import argparse
from contextlib import contextmanager
from dataclasses import dataclass
import ipaddress
import json
import os
from pathlib import Path
import re
import subprocess
import sys
import tempfile
import zipfile

sys.path.insert(0, str(Path(__file__).resolve().parent))
from dispatch_firmware import gh_environment
import delivery_config
import restore_dns
import router_profile as profile
from router_profile import ProfileError, check
import router_ssh

DROPBEAR = "etc/config/dropbear"


@dataclass(frozen=True, repr=False)
class Target:
    label: str
    host: str

    def bind(self, directory):
        """Resolve only against the directory from the pinned private tree."""
        check(profile.directory_label(directory) == self.label, "配置目录与设备不符。")
        profile.select(directory, self.label)
        if self.host == self.label:
            return directory
        if self.host != directory:
            try:
                ipaddress.ip_address(self.host)
            except ValueError:
                raise ProfileError("设备域名与配置目录不符。") from None
        return self.host


def target(router, explicit=None):
    # A short name needs no local suffix if the directory supplies the FQDN.
    host = delivery_config.normalized_name(router)
    if "." not in host and ":" not in host:
        profile.check_label(host)
        check(explicit is None or explicit == host, "设备与指定的配置不符。")
        return Target(host, host)
    known = profile.select(host, explicit)
    label = known or host.partition(".")[0]
    profile.check_label(label)
    return Target(label, host)


def remote():
    return f"https://github.com/{delivery_config.load().repository}.git"


def run(*args, directory=None):
    env = gh_environment()
    env.update(GIT_TERMINAL_PROMPT="0", LC_ALL="C")
    result = subprocess.run(args, cwd=directory, env=env, stdin=subprocess.DEVNULL,
                            capture_output=True, timeout=90)
    check(not result.returncode, "私库操作未完成，请核对读取权限、分支版本或推送结果。")
    return result.stdout


def verify_private():
    repo = delivery_config.load().repository
    meta = json.loads(run("gh", "api", "--hostname", "github.com", "--method", "GET", "repos/" + repo))
    check(meta.get("full_name") == repo and meta.get("private") is True and
          meta.get("visibility") == "private" and meta.get("default_branch") == "main" and
          not meta.get("archived"), "无法确认目标是指定私库的 main，停止操作。")


def connection_settings(identity, revision=None):
    # Pin both access records even when the caller has no restore snapshot.
    sha = re.compile(r"[0-9a-f]{40}(?:[0-9a-f]{24})?")
    check(revision is None or sha.fullmatch(revision))
    verify_private()
    repo = delivery_config.load().repository
    api = ("gh", "api", "--hostname", "github.com", "--method", "GET")
    if revision is None:
        revision = run(*api, f"repos/{repo}/commits/main", "--jq", ".sha").decode("ascii").strip()
        check(sha.fullmatch(revision))

    def read(name):
        blob = run(*api, "-H", "Accept: application/vnd.github.raw+json",
                   f"repos/{repo}/contents/access/{name}.age?ref={revision}")
        check(len(blob) <= 4096 and blob.startswith(b"-----BEGIN AGE ENCRYPTED FILE-----\n"))
        return profile.age(blob, identity=identity)

    match = re.fullmatch(rb"terry-v1/access/vps\n([0-9a-f]{64})\n([0-9a-f]{64})\n", read("vps"))
    check(match)
    return match[1].decode("ascii"), match[2].decode("ascii"), profile.RouterAccess.decode(read("router"))


def relative(scope, name):
    check(name in profile.ITEMS or profile.RULE.fullmatch(name))
    if scope == "common":
        check(profile.shared(name), "设备专用配置不能进入公共目录。")
        return Path("common") / (name + ".age")
    profile.directory_label(scope)
    return Path("profiles") / scope / (name + ".age")


def initial(root, domain, files):
    """Seed an empty, verified private worktree. No source ZIP or BAT is copied."""
    label = domain.split(".")[0]
    check(profile.select(domain, label) == label and root.is_dir())
    check(not any(x.name != ".git" for x in root.iterdir()), "配置目录非空，禁止覆盖。")
    profile.validate(files, domain)
    for name, data in sorted(profile.items(files).items()):
        scope = "common" if profile.shared(name) else domain
        target = root / relative(scope, name)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(profile.seal(scope, name, data, files["authorized_keys"]))


@contextmanager
def checkout():
    verify_private()
    with tempfile.TemporaryDirectory(prefix="restore-") as name:
        root = Path(name)
        # No hooks, filters, submodules, checkout or plaintext config files.
        run("git", "clone", "-q", "--no-checkout", "--depth=1", "--no-tags", "--single-branch",
            "--branch", "main", remote(), str(root))
        rev = run("git", "rev-parse", "HEAD", directory=root).decode().strip()
        yield root, rev


def directories(root):
    raw = run("git", "ls-tree", "-d", "-z", "--name-only", "HEAD:profiles", directory=root)
    result = {}
    for directory in raw.decode().split("\0"):
        if not directory:
            continue
        label = profile.directory_label(directory)
        check(label not in result, "私库有重复设备短名，请先核对配置目录。")
        result[label] = directory
    return result


def registered_directory(root, label):
    folder = directories(root).get(label)
    check(folder, "未登记设备，请先核对私库的完整域名目录。")
    return folder


def resolve_short(router, revision=None):
    """Resolve direct SSH and explicit upload modes without loading any template."""
    requested = target(router)
    with checkout() as (root, rev):
        check(revision is None or revision == rev, "私库版本已变化，请重新核对。")
        return requested.bind(registered_directory(root, requested.label)), rev


@contextmanager
def snapshot(label):
    profile.check_label(label)
    with checkout() as (root, rev):
        folder = registered_directory(root, label)
        yield root, rev, read_tree(root, folder)


def read_tree(root, directory=None):
    # Resolve common first. Reject links and malformed filenames, even for
    # overridden records. Bind each encrypted item to its scope and filename.
    records = {}
    total = 0
    folders = [("common", "common")]
    if directory is not None:
        profile.directory_label(directory)
        folders.append((directory, "profiles/" + directory))
    for scope, folder in folders:
        raw = run("git", "ls-tree", "-r", "-z", "HEAD", "--", folder, directory=root)
        for row in raw.split(b"\0"):
            if not row:
                continue
            meta, path = row.decode().split("\t", 1)
            mode, kind, oid = meta.split()
            check(mode == "100644" and kind == "blob" and path.endswith(".age"))
            name = path[len(folder)+1:-4]
            check(str(relative(scope, name)) == path)
            blob = run("git", "cat-file", "blob", oid, directory=root)
            total += len(blob)
            check(blob.startswith(b"age-encryption.org/v1\n") and total <= 3 * profile.MAX)
            records[name] = (scope, blob)
    required = profile.REQUIRED if directory else profile.REQUIRED - profile.LOCAL
    check(required <= records.keys(), "缺少完整的加密设备配置。")
    return records


def read_router(config, command):
    result = router_ssh.run(["ssh", "-nT", "-F", config, "terry-router", command])
    if result.returncode == 255:
        router_ssh.check_status(result, "terry-router")
    check(result.returncode == 0, "目标设备或所选文件未通过核对。")
    return result.stdout


def read_policy(config):
    # core-cron.sh gives no-auto precedence and defaults to a daily check.
    raw = read_router(config, r"""
set -e
dir=/etc/luci-app-adguardhome-core
[ ! -L /etc ] && [ -d "$dir" ] && [ ! -L "$dir" ] || exit 1
for file in "$dir/no-auto" "$dir/schedule"; do
    [ ! -L "$file" ] && { [ ! -e "$file" ] || [ -f "$file" ]; } || exit 1
done
if [ -f "$dir/no-auto" ]; then echo off; else echo on; fi
if [ -f "$dir/schedule" ]; then head -c 19 "$dir/schedule"; else echo 'auto_on 04:00'; fi
""")
    state, sep, schedule = raw.partition(b"\n")
    check(sep and state in (b"on", b"off"))
    return profile.disabled_policy(schedule) if state == b"off" else schedule


def read_dhcp(config):
    # Read only the selected file and the manager's ownership metadata. Check
    # both sides of the read for committed and uncommitted configuration edits.
    raw = read_router(config, r"""
set -e
[ "$(id -u)" = 0 ]
[ ! -L /etc ]
[ ! -L /etc/config ]
snapshot_dns() {
    for name in dhcp aghmanager; do
        [ -f "/etc/config/$name" ] && [ ! -L "/etc/config/$name" ] &&
            [ ! -s "/tmp/.uci/$name" ] || return 1
    done
    sha256sum /etc/config/dhcp /etc/config/aghmanager
}
before=$(snapshot_dns)
settings=$(uci -q -C '' show aghmanager.luci)
[ "$(printf '%s\n' "$settings" | sed -n '1p')" = 'aghmanager.luci=luci' ]
head -c 524289 /etc/config/dhcp
printf "\000config luci 'luci'\n"
printf '%s\n' "$settings" | sed -nE 's/^aghmanager\.luci\.(managed_dnsmasq_(upstream|owner|noresolv_present|noresolv_value))=/option \1 /p'
after=$(snapshot_dns)
[ -n "$before" ] && [ "$before" = "$after" ]
""")
    data, sep, manager = raw.partition(b"\0")
    check(sep and manager.startswith(b"config luci 'luci'\n") and len(manager) <= 1024, restore_dns.ERROR)
    return restore_dns.clean_dhcp(data, manager)


# Keep this test in sync with prepare_network in terry-restore-files. Only
# return whether a LAN port will be added, not the device's interface list.
LAN_PROBE = r"""
[ -d /sys/class/net/eth0 ] || exit 1
has_lan=0
for path in /sys/class/net/eth[1-9]*; do
    [ -d "$path" ] || continue
    port=${path##*/}
    case "${port#eth}" in *[!0-9]*) continue ;; esac
    has_lan=1
    break
done
echo "$has_lan"
"""


def check_single_nic_bridge(network):
    bridges = [opts for kind, _, opts in profile.config_sections(network)
               if kind == "device" and opts.get("name") == "br-lan"]
    check(len(bridges) == 1 and bridges[0].get("type") == "bridge", "LAN 网桥模板不兼容。")

    # Match UCI get and shell word splitting. First boot discards every
    # literal ethN from the template, even if it was present at import.
    def value(key):
        data = bridges[0].get(key, "")
        return (" ".join(data) if isinstance(data, list) else data).rstrip("\n")

    ports = re.findall(r"[^ \t\n]+", value("ports"))
    check(any(not re.fullmatch(r"eth[0-9]+", port) for port in ports)
          or value("bridge_empty") in profile.ON,
          "目标没有可加入 br-lan 的物理网口，模板未保留其他端口且未启用 bridge_empty，未上传。")


def verify_target(config, router, domain, *, network=None):
    # An explicit IP override changes the transport, not the profile identity.
    if router.lower().rstrip(".") != domain:
        try:
            ipaddress.ip_address(router)
        except ValueError:
            raise ProfileError("恢复包域名与路由器不符。") from None
    check(profile.DOMAIN.fullmatch(domain))
    # Never select a profile by address or CPU architecture alone.
    result = read_router(config, f"""
set -e
[ "$(id -u)" = 0 ]
[ "$(uci -q get network.wan.device)" = eth0 ]
[ "$(uci -q get network.wan.proto)" = pppoe ]
[ "$(uci -q get 'acme.@cert[0].domains')" = '{domain}' ]
[ "$(uci -q get 'ddns.@service[0].lookup_host')" = '{domain}' ]
{LAN_PROBE if network is not None else ""}
permanent=$(LC_ALL=C ethtool -P eth0 2>/dev/null) || permanent=
case "$permanent" in
    'Permanent address: '??:??:??:??:??:??) printf '%s\\n' "${{permanent##* }}" ;;
    *) [ "$(cat /sys/class/net/eth0/addr_assign_type)" = 0 ] || exit 1
       cat /sys/class/net/eth0/address ;;
esac
""")
    if network is not None:
        has_lan, sep, result = result.partition(b"\n")
        check(sep and has_lan in (b"0", b"1"), "不能确认目标 LAN 网口，未上传。")
        if has_lan == b"0":
            check_single_nic_bridge(network)
    check(re.fullmatch(rb"[0-9a-f][02468ace](?::[0-9a-f]{2}){5}\n", result)
          and result != b"00:00:00:00:00:00\n", "不能确认 WAN 设备标识。")
    return result


def delivery(files, config, device, access):
    check(isinstance(access, profile.RouterAccess))
    profile.check_dropbear(files["etc/config/dropbear"], access)
    # Only the current admin's supported password field is migrated. Never
    # transmit /etc/shadow, put the value in argv or persist it in Git.
    admin = read_router(config, """[ "$(id -u)" = 0 ] &&
awk -F: '$1 == "root" {n++; v=$2} END {if (n!=1) exit 1; print v}' /etc/shadow""")
    check(re.fullmatch(rb"\$(?:5|6)\$(?:rounds=[1-9][0-9]{3,8}\$)?[./A-Za-z0-9]{1,16}\$[./A-Za-z0-9]+\n",
                       admin) and len(admin.rsplit(b"$", 1)[1]) == (44 if admin.startswith(b"$5$") else 87),
          "管理密码为空、锁定或格式不兼容，未上传。")
    return profile.archive(files | {"device": device, "admin": admin,
                                    "admin_name": (access.admin_name + "\n").encode("ascii")})


def update(root, rev, scope, name, content, recipient, *, new_access=None):
    path = str(relative(scope, name))
    blobs = {path: profile.seal(scope, name, content, recipient)}
    if new_access is not None:
        check(name == DROPBEAR and isinstance(new_access, profile.RouterAccess))
        profile.check_dropbear(content, new_access)
        blobs["access/router.age"] = profile.age(new_access.encode(), recipient=recipient, armor=True)
    return commit_encrypted(root, rev, blobs, "Update encrypted " + path)


def commit_encrypted(root, rev, blobs, message):
    for filename, blob in blobs.items():
        target = root / filename
        target.parent.mkdir(parents=True, exist_ok=True)
        with target.open("xb") as out:
            out.write(blob)
    # Use an index from exactly the revision that was checked. No force push.
    run("git", "read-tree", rev, directory=root)
    run("git", "add", "--", *blobs, directory=root)
    expected = b"".join(n.encode() + b"\0" for n in sorted(blobs))
    check(run("git", "diff", "--cached", "--name-only", "-z", directory=root) == expected)
    run("git", "-c", "user.name=terrytyc", "-c", "user.email=62924565+terrytyc@users.noreply.github.com",
        "commit", "-qm", message, directory=root)
    verify_private()
    run("git", "push", remote(), "HEAD:refs/heads/main", directory=root)
    return run("git", "rev-parse", "HEAD", directory=root).decode().strip()


def enroll(source, router, identity):
    """Add just the new device to one verified snapshot, without any SSH session."""
    requested = target(router)
    with zipfile.ZipFile(source) as archive:
        entries = archive.namelist()
        check(entries, "设备配置包为空。")
        domain = entries[0].partition("/")[0]
    check(profile.DOMAIN.fullmatch(domain) and requested.bind(domain) == domain,
          "配置包顶层目录与指定设备不符。")
    local = profile.import_zip(source, domain, local_only=True)
    router_ssh.verify_identity(identity)
    with checkout() as (root, rev):
        check(requested.label not in directories(root), "设备代号或域名已登记，禁止覆盖。")
        common = profile.decrypt_records(domain, read_tree(root), identity)
        _, _, access = connection_settings(identity, rev)
        files = profile.expand(common | local, domain, access=access)
        blobs = {str(relative(domain, name)): profile.seal(domain, name, data, files["authorized_keys"])
                 for name, data in local.items()}
        return commit_encrypted(root, rev, blobs, "Register encrypted device profile")


def validate_inheritors(root, source, name, data, identity, access):
    # The same common file can fit one device but overflow a larger profile.
    # A device override on the other hand will not receive this edit.
    for directory in directories(root).values():
        if directory == source:
            continue
        records = read_tree(root, directory)
        if name in records and records[name][0] == directory:
            continue
        files = profile.open_for_sync(directory, records, identity)
        files[name] = data
        profile.validate(files, directory, access=access)


def sync(router, label, scope, name, *, migration_port=None):
    # Only on an explicit request to copy one named file. Never an implicit
    # side effect of building or uploading firmware.
    check(name in profile.DATA or profile.RULE.fullmatch(name), "该路径不允许从设备同步。")
    requested = target(router, label)
    check(scope in ("common", "device"))
    check(name != DROPBEAR or scope == "common", "设备共用 SSH 管理端口，Dropbear 只能同步到公共层。")
    if scope == "common":
        relative(scope, name)
    options = {}
    if migration_port is not None:
        check(name == DROPBEAR and type(migration_port) is int and 1 <= migration_port <= 65535,
              "仅同步 Dropbear 时可显式迁移管理端口。")
        options["migration_port"] = migration_port
    with snapshot(requested.label) as (root, rev, records):
        directory = records["domain"][0]
        router = requested.bind(directory)
        scope = directory if scope == "device" else scope
        check(scope == directory or name not in records or records[name][0] == scope,
              "当前设备有同名独立覆盖，不能从它自动更新公共项。")
        if migration_port is not None:
            # The current access record is shared. Do not change the port of
            # another enrolled router as a side effect of a single-file sync.
            check(directories(root) == {requested.label: directory}, "多设备共享管理端口，不能单独迁移。")
        with router_ssh.connection(router, router_arch="x86_64", with_identity=True,
                                   profile_revision=rev, **options) as (config, identity, access):
            files = profile.open_for_sync(directory, records, identity)
            verify_target(config, router, files["domain"].decode().strip())
            # Fixed data paths only. Validate parents too, and cap the read.
            parents = [str(p) for p in Path("/" + name).parents if str(p) != "/"]
            checks = "".join(f'[ ! -L "{p}" ] && ' for p in parents)
            checks += f'[ -f "/{name}" ] && [ ! -L "/{name}" ] && '
            if name == DROPBEAR:
                checks += '[ ! -s /tmp/.uci/dropbear ] && '
            command = f'head -c 524289 "/{name}"'
            if name == profile.FSTRIM:
                command = "grep ' # terry-weekly-fstrim$' /etc/crontabs/root | head -c 524289"
            if name == profile.POLICY:
                data = read_policy(config)
            elif name == "etc/config/dhcp":
                data = read_dhcp(config)
            else:
                data = read_router(config, checks + command)
            data = profile.normalize(name, data)
            changes = {}
            if migration_port is not None and migration_port != access.ssh_port:
                access = profile.RouterAccess(migration_port, access.admin_name)
                changes["new_access"] = access
            previous = files.get(name)
            files[name] = data
            profile.validate(files, directory, access=access)
            # Pinning a previously inherited file is a change even if the
            # bytes match common today. Subsequent common edits must not follow it.
            inherited = scope == directory and name in records and records[name][0] == "common"
            if previous == data and not changes and not inherited:
                print("配置无变化，未写入。")
                return
            if scope == "common":
                validate_inheritors(root, directory, name, data, identity, access)
        print("已同步加密配置", update(root, rev, scope, name, data, files["authorized_keys"], **changes))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True, dest="action")
    create = actions.add_parser("import-zip", help="仅在空的私库克隆中生成初始密文")
    create.add_argument("source", type=Path)
    create.add_argument("root", type=Path)
    add = actions.add_parser("enroll-zip", help="将新设备的独立配置加密登记到现有私库，继承公共配置")
    add.add_argument("source", type=Path)
    add.add_argument("--router", required=True, help="新设备短名或完整域名")
    add.add_argument("--identity", required=True, help="已核准的本地 SSH 身份文件路径，可使用内存文件")
    edit = actions.add_parser("sync", help="按明确请求同步单个文件并推送私库")
    edit.add_argument("--router", required=True, help="设备短名、完整域名或临时 IP")
    edit.add_argument("--profile", help="临时 IP 须提供设备代号")
    edit.add_argument("--scope", choices=("common", "device"), required=True)
    edit.add_argument("--item", required=True)
    edit.add_argument("--migrate-port", action="store_true",
                      help="仅同步 Dropbear 时从标准输入读取已生效的新管理端口，并同步更新私库连接设置")
    args = parser.parse_args()
    os.umask(0o077)
    if args.action == "sync":
        port = None
        if args.migrate_port:
            line = sys.stdin.buffer.read(7)
            check(re.fullmatch(rb"[1-9][0-9]{0,4}\n?", line), "缺少有效的新管理端口。")
            port = int(line)
        sync(args.router, args.profile, args.scope, args.item, migration_port=port)
    elif args.action == "enroll-zip":
        print("已登记新设备", enroll(args.source, args.router, args.identity))
    else:
        verify_private()
        check(run("git", "remote", "get-url", "origin", directory=args.root).strip() == remote().encode())
        with zipfile.ZipFile(args.source) as source:
            domain = source.namelist()[0].split("/")[0]
        initial(args.root, domain, profile.import_zip(args.source, domain))
        print("已生成加密文件，尚未推送。")


if __name__ == "__main__":
    try:
        main()
    except ProfileError as exc:
        sys.exit(str(exc))
    except (Exception, KeyboardInterrupt):
        sys.exit("配置操作未完成，请核实格式、依赖、权限和私库版本。")
