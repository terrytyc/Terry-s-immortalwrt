"""Run actual clients against isolated taps; the downloaded image stays read-only."""
import runpy
import shutil
import subprocess
import sys
import tempfile
from pathlib import Path

disk = Path(sys.argv[1]).resolve(strict=True)
probes = Path("baseline-probes/.github/firmware-validation").resolve()
vm = runpy.run_path(str(probes / "vm-test.py"))
net = probes / "test-net.sh"
ac = probes / "wan-test.sh"
def hook(script, action):
    subprocess.run(["bash", str(script), action], timeout=240, check=True)

with tempfile.TemporaryDirectory() as dirname:
    temp = Path(dirname)
    code, template = vm["firmware_files"]()
    overlay = temp / "disk.qcow2"
    nvram = temp / "vars.fd"
    subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b", disk, overlay], check=True)
    shutil.copyfile(template, nvram)
    machine = None
    try:
        hook(net, "setup")
        hook(ac, "start")
        machine = vm["Machine"](overlay, code, nvram, 4)
        machine.start_shell()
        hook(ac, "verify")
        hook(net, "run")
        luci = Path("scripts/smoke-luci.sh").resolve()
        hook(luci, "factory")
        preserve = r"""
check() { label=$1; shift; if "$@" >/dev/null 2>&1; then ok=1; else ok=0; fi; printf '\nTERRY_CHECK %s %s\n' "$label" "$ok"; }
oaf() { reply="$(ubus call fwx common '{"api":"get_init_status","data":{}}')" && [ "$(echo "$reply" | jsonfilter -e '@.code')" = 2000 ] && [ -n "$(echo "$reply" | jsonfilter -e '@.data.init_status')" ]; }
wait_oaf() { for i in $(seq 1 15); do oaf && return 0; sleep 1; done; return 1; }
adguard() { reply="$(ubus call luci.adguardhome get_version)" && [ -n "$(echo "$reply" | jsonfilter -e '@.version')" ]; }
check oaf-rpc wait_oaf
check adguard-rpc adguard
check xray xray version
check sing-box sing-box version
install_saved_password() { printf '%s\n%s\n' 'Terry-Disposable-VM-Test-Only-9Qx' 'Terry-Disposable-VM-Test-Only-9Qx' | passwd root; }
check saved.password-set install_saved_password
check saved.network-retained test -s /etc/config/network
check saved.flushed sync
"""
        machine.probes(preserve, 4, "reboot")
        if not all(vm["CHECKS"].values()):
            raise RuntimeError("A component or saved-configuration test failed")
        machine.close()
        machine = vm["Machine"](overlay, code, nvram, 4)
        machine.start_shell()
        hook(luci, "empty-after-reboot")
        hook(net, "login")
    finally:
        if machine:
            machine.close()
        hook(ac, "stop")
        hook(net, "cleanup")
