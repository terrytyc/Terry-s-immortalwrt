#!/usr/bin/env python3
"""Boot clean overlays of a private ImmortalWrt image. Only named test results leave the serial console."""
import argparse
import os
import re
import select
import shutil
import subprocess
import sys
import tempfile
import time
import uuid
from pathlib import Path

HERE = Path(__file__).resolve().parent
CHECKS = {}

def record(name, ok):
    CHECKS[name] = bool(ok)
    print(f"{'PASS' if ok else 'FAIL'} {name}", flush=True)

def run(args, **kwargs):
    return subprocess.run([str(x) for x in args], check=True, **kwargs)

def hook(path, action, timeout=130):
    return subprocess.run(["bash", str(path), action], timeout=timeout).returncode == 0

def firmware_files():
    root = Path("/usr/share/OVMF")
    for suffix in ("_4M", ""):
        code, var = root / f"OVMF_CODE{suffix}.fd", root / f"OVMF_VARS{suffix}.fd"
        if code.is_file() and var.is_file():
            return code, var
    raise RuntimeError("Missing matching OVMF_CODE and OVMF_VARS files")

class Machine:
    def __init__(self, disk, firmware, nvram, ports):
        accel = "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
        cmd = ["qemu-system-x86_64", "-machine", f"q35,accel={accel}", "-cpu", "host" if accel == "kvm" else "max",
               "-m", "1024" if ports == 2 else "1536", "-smp", "2", "-display", "none", "-monitor", "none",
               "-serial", "stdio", "-boot", "order=c,menu=off", "-no-reboot",
               "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={firmware}",
               "-drive", f"if=pflash,format=raw,unit=1,file={nvram}",
               "-drive", f"if=virtio,format=qcow2,file={disk}"]
        taps = ["ttywan0", "ttylan1", "ttylan2", None]
        for num, tap in enumerate(taps[:ports]):
            net = f"tap,id=n{num},ifname={tap},script=no,downscript=no" if tap else f"hubport,id=n{num},hubid=7"
            cmd += ["-netdev", net, "-device", f"virtio-net-pci,netdev=n{num},mac=52:54:00:54:00:{num+1:02x},addr=0x{6+num:x}"]
        print(f"BOOT ports={ports} acceleration={accel}", flush=True)
        self.proc = subprocess.Popen(cmd, stdin=subprocess.PIPE, stdout=subprocess.PIPE, stderr=subprocess.STDOUT, bufsize=0)
        self.boot_evidence = set()

    def send(self, line):
        self.proc.stdin.write(line.encode() + b"\n")
        self.proc.stdin.flush()

    def wait_for(self, needle, timeout, prompt=False):
        end = time.monotonic() + timeout
        retry = 0
        buf = b""
        while time.monotonic() < end:
            if prompt and time.monotonic() >= retry:
                self.send("")
                self.send("printf '\\n%s%s\\n' '" + needle[:12] + "' '" + needle[12:] + "'")
                retry = time.monotonic() + 4
            ready, _, _ = select.select([self.proc.stdout], [], [], 1)
            if ready:
                data = os.read(self.proc.stdout.fileno(), 65536)
                if not data:
                    break
                buf = (buf + data)[-256000:]
                for label, pattern in [("firmware", b"BdsDxe"), ("grub", b"GRUB"), ("kernel", b"Linux version"), ("init", b"procd:"), ("console", b"activate this console"), ("prompt", b"root@")]:
                    if pattern in buf:
                        self.boot_evidence.add(label)
                if re.search(rb"(?:terry-network-pending.{0,85}Read-only file system|Read-only file system.{0,85}terry-network-pending)", buf, re.I):
                    self.boot_evidence.add("marker-readonly")
                if needle.encode() in buf:
                    return buf
            if self.proc.poll() is not None:
                break
        raise RuntimeError("Guest serial readiness timed out or QEMU exited; observed=" + ",".join(sorted(self.boot_evidence)) + f", exit={self.proc.poll()}")

    def start_shell(self):
        # Wait for init before entering characters, protecting the GRUB/failsafe menus.
        self.wait_for("procd:", 360)
        self.wait_for("TERRY_READY_" + uuid.uuid4().hex, 240, prompt=True)
        self.send("stty -echo; export PS1=''")
        self.send("for i in $(seq 1 100); do [ -d /sys/class/net/br-lan/brif ] && ip -4 addr show br-lan | grep -q '192.168.1.254/' && pidof dnsmasq >/dev/null && pidof uhttpd >/dev/null && nft list table inet fw4 >/dev/null 2>&1 && break; sleep 1; done")
        token = "TERRY_NET_" + uuid.uuid4().hex
        self.send("printf '\\n%s%s\\n' '" + token[:8] + "' '" + token[8:] + "'")
        self.wait_for(token, 115)
        if "marker-readonly" in self.boot_evidence:
            print("OBSERVED early boot could not create the network defaults marker on the read-only root", flush=True)

    def probes(self, script, count, scope):
        token = "TERRY_DONE_" + uuid.uuid4().hex
        self.send("cat >/tmp/terry-validation.sh <<'END_TERRY_VM_TEST'")
        for line in script.replace("GUEST_PORTS", str(count)).splitlines():
            self.send(line)
            time.sleep(.005)
        self.send("END_TERRY_VM_TEST")
        self.send("sh /tmp/terry-validation.sh 2>/dev/null; printf '\\n%s%s\\n' '" + token[:9] + "' '" + token[9:] + "'")
        data = self.wait_for(token, 150)
        rows = re.findall(rb"(?m)^TERRY_CHECK ([A-Za-z0-9_.-]+) ([01])\r?$", data)
        expected = re.findall(r"^check ([a-zA-Z0-9_.-]+) ", script, re.M)
        seen = {name.decode(): value == b"1" for name, value in rows}
        for key in expected:
            record(scope + "." + key, seen.get(key, False))
        # Selected numerical facts, never general-purpose guest text.
        for key, val in re.findall(rb"(?m)^TERRY_NUMBER (tmp_kib|ram_kib|ports_count) ([0-9]+)\r?$", data):
            print(scope + "." + key.decode() + "=" + val.decode(), flush=True)
        for key, val in re.findall(rb"(?m)^TERRY_SETTING ([A-Za-z0-9_.-]+) ([A-Za-z0-9_., -]{1,95})\r?$", data):
            print(scope + ".observed." + key.decode() + "=" + val.decode(), flush=True)
        for host, release in sorted(set(re.findall(rb"(?m)^TERRY_FEED ([a-zA-Z0-9.-]+) ([0-9.]+|other)\r?$", data))):
            print(scope + ".apk.feed=" + host.decode() + " release=" + release.decode(), flush=True)

    def close(self):
        if self.proc.poll() is None:
            try:
                self.send("sync; poweroff")
                self.proc.wait(timeout=25)
            except (BrokenPipeError, subprocess.TimeoutExpired):
                self.proc.terminate()
                try:
                    self.proc.wait(timeout=7)
                except subprocess.TimeoutExpired:
                    self.proc.kill()
                    self.proc.wait()
        self.proc.stdin.close()
        self.proc.stdout.close()

GUEST = r"""
check() { label=$1; shift; if "$@" >/dev/null 2>&1; then ok=1; else ok=0; fi; printf '\nTERRY_CHECK %s %s\n' "$label" "$ok"; }
eq() { [ "$(uci -q get "$1")" = "$2" ]; }
bothcreds() { [ -n "$(uci -q get network.wan.username)" ] && [ -n "$(uci -q get network.wan.password)" ]; }
lan_ports() {
  set -- /sys/class/net/eth[0-9]*; [ "$#" -eq GUEST_PORTS ] || return 1
  [ ! -e /sys/class/net/br-lan/brif/eth0 ] || return 1
  i=1; while [ "$i" -lt GUEST_PORTS ]; do [ -e "/sys/class/net/br-lan/brif/eth$i" ] || return 1; i=$((i+1)); done
  set -- /sys/class/net/br-lan/brif/*; [ "$#" -eq "$((GUEST_PORTS-1))" ]
}
ipv4() { ip -4 addr show dev br-lan | grep -q 'inet 192\.168\.1\.254/24'; }
no_v6() { ! ip -6 addr show dev "$1" | grep -q 'inet6 '; }
fw_rule() { nft list table inet fw4 | grep -Eq '(^|[[:blank:]])fullcone([[:blank:]]|$)'; }
no_flowtable() { nft list table inet fw4 >/dev/null && ! nft list table inet fw4 | grep -q 'flowtable '; }
tmp_on_ram() { awk '$2=="/tmp" && $3=="tmpfs" {found=1} END {exit !found}' /proc/mounts; }
root_ext4() { awk '$2=="/" && $3=="ext4" {found=1} END {exit !found}' /proc/mounts; }
os_signature() { grep -Eq '^PRETTY_NAME="ImmortalWrt 25\.12\.2 by Terry"$' /etc/os-release; }
apk_release() { grep -hsE '^[[:space:]]*https?://' /etc/apk/repositories /etc/apk/repositories.d/*.list | grep -q '/releases/25\.12\.2/'; }
repository_check() {
    urls="$(grep -hsE '^[[:space:]]*https?://' /etc/apk/repositories /etc/apk/repositories.d/*.list)"
    [ -n "$urls" ] && ! printf '%s\n' "$urls" | grep -Evq '^https://(downloads|mirror)\.immortalwrt\.org/releases/25\.12\.2/'
}
dns_runtime() { pidof dnsmasq >/dev/null && grep -hsE '^cache-size=0$' /var/etc/dnsmasq.conf.* | grep -q .; }
for key in network.globals.packet_steering dhcp.lan.start dhcp.lan.limit dhcp.lan.leasetime dhcp.lan.ra dhcp.lan.dhcpv6 dhcp.lan.ndp; do
  val="$(uci -q get "$key" || echo absent)"; printf '\nTERRY_SETTING %s %s\n' "$key" "$val"
done
for key in flow_offloading flow_offloading_hw fullcone; do
  printf '\nTERRY_SETTING fw.%s %s\n' "$key" "$(uci -q get "firewall.@defaults[0].$key" || echo absent)"
done
for key in interface localservice cachesize rebind_protection sequential_ip; do
  printf '\nTERRY_SETTING dns.%s %s\n' "$key" "$(uci -q get "dhcp.@dnsmasq[0].$key" || echo absent)"
done
printf '\nTERRY_SETTING bridge %s\n' "$(ls /sys/class/net/br-lan/brif | tr '\n' ' ')"
if [ -f /etc/uci-defaults/98-terry-network-defaults ]; then echo 'TERRY_SETTING defaults98 present'; else echo 'TERRY_SETTING defaults98 removed'; fi
check efi test -d /sys/firmware/efi
check root.ext4 root_ext4
check os.signature os_signature
check apk.stable apk_release
check apk.official.urls repository_check
check tmp.tmpfs tmp_on_ram
check pending.cleared test ! -e /etc/.terry-network-pending
check credentials.applied bothcreds
check credentials.firstboot.removed test ! -f /etc/uci-defaults/99-terry-pppoe-local
check wan.eth0 eq network.wan.device eth0
check wan.pppoe eq network.wan.proto pppoe
check lan.device eq network.lan.device br-lan
check lan.members lan_ports
check lan.ipv4 ipv4
check steering eq network.globals.packet_steering 2
check lan.disable_ipv6 no_v6 br-lan
check wan.disable_ipv6 no_v6 eth0
check wan6.absent sh -c '! uci -q get network.wan6 >/dev/null'
check dhcp.ra eq dhcp.lan.ra disabled
check dhcp.v6 eq dhcp.lan.dhcpv6 disabled
check dhcp.ndp eq dhcp.lan.ndp disabled
check dhcp.start eq dhcp.lan.start 100
check dhcp.count eq dhcp.lan.limit 100
check dhcp.lease eq dhcp.lan.leasetime 24h
check dhcp.authoritative eq 'dhcp.@dnsmasq[0].authoritative' 1
check dhcp.sequential eq 'dhcp.@dnsmasq[0].sequential_ip' 1
check dns.lan_only eq 'dhcp.@dnsmasq[0].interface' lan
check dns.local_service eq 'dhcp.@dnsmasq[0].localservice' 1
check dns.domain eq 'dhcp.@dnsmasq[0].domain' lan
check dns.local eq 'dhcp.@dnsmasq[0].local' /lan/
check dns.rebind_off eq 'dhcp.@dnsmasq[0].rebind_protection' 0
check dns.cache_off eq 'dhcp.@dnsmasq[0].cachesize' 0
check dns.running.cache_off dns_runtime
check firewall.fullcone eq 'firewall.@defaults[0].fullcone' 1
check firewall.live_fullcone fw_rule
check firewall.software_offload_off eq 'firewall.@defaults[0].flow_offloading' 0
check firewall.hardware_offload_off eq 'firewall.@defaults[0].flow_offloading_hw' 0
check firewall.live_no_flowtable no_flowtable
check web.service pidof uhttpd
adguard_rpc() {
  v="$(ubus call luci.adguardhome get_version)" && [ -n "$(echo "$v" | jsonfilter -e '@.version')" ] && [ -n "$(echo "$v" | jsonfilter -e '@.plugin_version')" ]
}
oaf_rpc() {
  reply="$(ubus call fwx common '{"api":"get_init_status","data":{}}')" && [ "$(echo "$reply" | jsonfilter -e '@.code')" = 2000 ] && [ -n "$(echo "$reply" | jsonfilter -e '@.data.init_status')" ]
}
check app.adguard_rpc adguard_rpc
check app.oaf_rpc oaf_rpc
check app.xray xray version
check app.sing_box sing-box version
check app.adguardhome sh -c 'for bin in AdGuardHome adguardhome; do command -v "$bin" >/dev/null && exec "$bin" --version; done; exit 1'
grep -hsE '^https?://' /etc/apk/repositories /etc/apk/repositories.d/*.list |
    awk -F/ '{v="other"; for(i=4;i<NF;i++) if($i=="releases" && $(i+1) ~ /^[0-9.]+$/) v=$(i+1); if ($3 ~ /^[a-zA-Z0-9.-]+$/) print "TERRY_FEED", $3, v}' | sort -u
printf '\nTERRY_NUMBER tmp_kib %s\n' "$(df -k /tmp | awk 'END {print $2}')"
printf '\nTERRY_NUMBER ram_kib %s\n' "$(awk '/^MemTotal:/ {print $2}' /proc/meminfo)"
set -- /sys/class/net/eth[0-9]*; printf '\nTERRY_NUMBER ports_count %s\n' "$#"
"""
WAN = r"""
check() { label=$1; shift; if "$@" >/dev/null 2>&1; then ok=1; else ok=0; fi; printf '\nTERRY_CHECK %s %s\n' "$label" "$ok"; }
has_wan() { [ "$(ubus call network.interface.wan status | jsonfilter -e '@.up')" = true ]; }
dev_wan() { [ "$(ubus call network.interface.wan status | jsonfilter -e '@.l3_device')" = pppoe-wan ]; }
ipv4_wan() { ip -4 addr show dev pppoe-wan | grep -Eq '[[:space:]]198\.18\.0\.2([[:space:]]|/)'; }
check pppoe.session.up has_wan
check pppoe.l3_device dev_wan
check pppoe.address ipv4_wan
"""
def main():
    parser = argparse.ArgumentParser()
    parser.add_argument("image", type=Path)
    parser.add_argument("--wan-hook", type=Path, default=HERE / "wan-test.sh")
    args = parser.parse_args()
    if os.geteuid() != 0 or not args.image.is_file():
        raise SystemExit("Expected sudo and an existing raw .img")
    net = HERE / "test-net.sh"
    code, template = firmware_files()
    with tempfile.TemporaryDirectory(prefix="terry-uefi-") as temp:
        for count in (4, 2):
            scope = f"ports{count}"
            disk, var = Path(temp) / f"{scope}.qcow2", Path(temp) / f"{scope}.fd"
            run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", args.image.resolve(), disk])
            shutil.copyfile(template, var)
            machine = None
            try:
                if not hook(net, "setup"):
                    raise RuntimeError("Isolated LAN setup failed")
                if count == 4 and args.wan_hook.is_file():
                    record(scope + ".ac.start", hook(args.wan_hook, "start"))
                machine = Machine(disk, code, var, count)
                machine.start_shell()
                machine.probes(GUEST, count, scope)
                if count == 4 and args.wan_hook.is_file():
                    record(scope + ".ac.verify", hook(args.wan_hook, "verify"))
                    machine.probes(WAN, count, scope)
                record(scope + ".clients", hook(net, "run" if count == 4 else "run2", 240))
                if count == 2:
                    password_fixture = r"""
check() { label=$1; shift; if "$@" >/dev/null 2>&1; then ok=1; else ok=0; fi; printf '\nTERRY_CHECK %s %s\n' "$label" "$ok"; }
set_test_password() { printf '%s\n%s\n' 'Terry-Disposable-VM-Test-Only-9Qx' 'Terry-Disposable-VM-Test-Only-9Qx' | passwd root; }
check disposable.login_fixture set_test_password
"""
                    machine.probes(password_fixture, count, scope)
                    record(scope + ".authenticated_ui", hook(net, "login", 135))
                if count == 4:
                    machine.send("echo retained >/etc/.terry-vm-test-marker; sync")
                    machine.close()
                    machine = Machine(disk, code, var, count)
                    machine.start_shell()
                    persist = GUEST + "\ncheck retained.mark grep -qx retained /etc/.terry-vm-test-marker\n"
                    machine.probes(persist, count, "reboot4")
            except (RuntimeError, OSError, subprocess.SubprocessError) as exc:
                record(scope + ".execution", False)
                print(str(exc)[:350], flush=True)
            finally:
                if machine:
                    machine.close()
                if count == 4 and args.wan_hook.is_file():
                    hook(args.wan_hook, "stop")
                hook(net, "cleanup")
    bad = [key for key,val in CHECKS.items() if not val]
    print(f"CHECKS={len(CHECKS)} FAILURES={len(bad)}", flush=True)
    return int(bool(bad))

if __name__ == "__main__":
    sys.exit(main())
