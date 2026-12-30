"""Encrypted file-level snapshots in the private configuration repository."""
import argparse
from contextlib import contextmanager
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
    profile.check_label(scope)
    return Path("profiles") / scope / (name + ".age")


def initial(root, domain, files):
    """Seed an empty, verified private worktree. No source ZIP or BAT is copied."""
    label = domain.split(".")[0]
    check(profile.select(domain, label) == label and root.is_dir())
    check(not any(x.name != ".git" for x in root.iterdir()), "配置目录非空，禁止覆盖。")
    profile.validate(files, domain)
    for name, data in sorted(profile.items(files).items()):
        scope = "common" if profile.shared(name) else label
        target = root / relative(scope, name)
        target.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        with target.open("xb") as output:
            output.write(profile.seal(scope, name, data, files["authorized_keys"]))


@contextmanager
def snapshot(label):
    profile.check_label(label)
    verify_private()
    with tempfile.TemporaryDirectory(prefix="restore-") as name:
        root = Path(name)
        # No hooks, filters, submodules, checkout or plaintext config files.
        run("git", "clone", "-q", "--no-checkout", "--depth=1", "--no-tags", "--single-branch",
            "--branch", "main", remote(), str(root))
        rev = run("git", "rev-parse", "HEAD", directory=root).decode().strip()
        records = read_tree(root, label)
        yield root, rev, records


def read_tree(root, label):
    # Resolve common first. Reject links and malformed filenames, even for
    # overridden records. Bind each encrypted item to its scope and filename.
    records = {}
    total = 0
    for scope, folder in (("common", "common"), (label, "profiles/" + label)):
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
    check(profile.ITEMS <= records.keys(), "缺少完整的加密设备配置。")
    return records


def read_router(config, command):
    result = router_ssh.run(["ssh", "-nT", "-F", config, "terry-router", command])
    if result.returncode == 255:
        router_ssh.check_status(result, "terry-router")
    check(result.returncode == 0, "目标设备或所选文件未通过核对。")
    return result.stdout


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


def verify_target(config, router, domain):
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
permanent=$(LC_ALL=C ethtool -P eth0 2>/dev/null) || permanent=
case "$permanent" in
    'Permanent address: '??:??:??:??:??:??) printf '%s\\n' "${{permanent##* }}" ;;
    *) [ "$(cat /sys/class/net/eth0/addr_assign_type)" = 0 ] || exit 1
       cat /sys/class/net/eth0/address ;;
esac
""")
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
        "commit", "-qm", "Update encrypted " + path, directory=root)
    verify_private()
    run("git", "push", remote(), "HEAD:refs/heads/main", directory=root)
    return run("git", "rev-parse", "HEAD", directory=root).decode().strip()


def sync(router, label, scope, name, *, migration_port=None):
    # Only on an explicit request to copy one named file. Never an implicit
    # side effect of building or uploading firmware.
    check(name in profile.DATA or profile.RULE.fullmatch(name), "该路径不允许从设备同步。")
    router = delivery_config.router_host(router)
    label = profile.select(router, label)
    check(label is not None, "未识别设备，请指定配置代号。")
    scope = label if scope == "device" else scope
    relative(scope, name)
    options = {}
    if migration_port is not None:
        check(name == DROPBEAR and type(migration_port) is int and 1 <= migration_port <= 65535,
              "仅同步 Dropbear 时可显式迁移管理端口。")
        options["migration_port"] = migration_port
    with snapshot(label) as (root, rev, records):
        check(scope == label or name not in records or records[name][0] == scope,
              "当前设备有同名独立覆盖，不能从它自动更新公共项。")
        if migration_port is not None:
            # The current access record is shared. Do not change the port of
            # another enrolled router as a side effect of a single-file sync.
            profiles = run("git", "ls-tree", "-z", "--name-only", rev + ":profiles", directory=root)
            check(profiles == label.encode() + b"\0", "多设备共享管理端口，不能单独迁移。")
        with router_ssh.connection(router, router_arch="x86_64", with_identity=True,
                                   profile_revision=rev, **options) as (config, identity, access):
            files = profile.unseal(label, records, identity, access=access, replacing_dropbear=name == DROPBEAR)
            verify_target(config, router, files["domain"].decode().strip())
            # Fixed data paths only. Validate parents too, and cap the read.
            parents = [str(p) for p in Path("/" + name).parents if str(p) != "/"]
            checks = "".join(f'[ ! -L "{p}" ] && ' for p in parents)
            checks += f'[ -f "/{name}" ] && [ ! -L "/{name}" ] && '
            if name == DROPBEAR:
                checks += '[ ! -s /tmp/.uci/dropbear ] && '
            command = f'head -c 524289 "/{name}"'
            if name == "etc/crontabs/root":
                command = "grep ' # terry-weekly-fstrim$' /etc/crontabs/root | head -c 524289"
            data = read_dhcp(config) if name == "etc/config/dhcp" else read_router(config, checks + command)
            data = profile.normalize(name, data)
        changes = {}
        if migration_port is not None and migration_port != access.ssh_port:
            access = profile.RouterAccess(migration_port, access.admin_name)
            changes["new_access"] = access
        if name == DROPBEAR:
            profile.check_dropbear(data, access)
        # Explicitly pinning an inherited file is a change even if its current
        # bytes match common. Subsequent common edits must not follow it.
        inherited = scope == label and name in records and records[name][0] == "common"
        if files.get(name) == data and not changes and not inherited:
            print("配置无变化，未写入。")
            return
        files[name] = data
        profile.validate(files, files["domain"].decode().strip(), access=access)
        print("已同步加密配置", update(root, rev, scope, name, data, files["authorized_keys"], **changes))


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    actions = parser.add_subparsers(required=True, dest="action")
    create = actions.add_parser("import-zip", help="仅在空的私库克隆中生成初始密文")
    create.add_argument("source", type=Path)
    create.add_argument("root", type=Path)
    edit = actions.add_parser("sync", help="按明确请求同步单个文件并推送私库")
    edit.add_argument("--router", required=True, help="设备短名、完整域名或临时 IP")
    edit.add_argument("--profile", help="临时 IP 或其他域名须提供设备代号")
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
