"""Run actual clients against isolated taps; the downloaded image stays read-only."""
import json
import os
import runpy
import shlex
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
# Feed the independent expected record to the test authenticator.
expected = json.loads(os.environ.pop("PPPOE_CREDENTIALS"))
os.environ["PPPOE_PROVISIONING_SCRIPT"] = "\n".join(
    "uci set " + shlex.quote(f"network.wan.{key}={value}") for key, value in expected.items())
runpy.run_path(str(probes / "chap.py"))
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
        upgrade = r"""
check() { label=$1; shift; if "$@" >/dev/null 2>&1; then ok=1; else ok=0; fi; printf '\nTERRY_CHECK %s %s\n' "$label" "$ok"; }
install_saved_password() { printf '%s\n%s\n' 'Terry-Smoke-After-Upgrade-7' 'Terry-Smoke-After-Upgrade-7' | passwd root; }
check saved.password-set install_saved_password
check saved.network-retained test -s /etc/config/network
check saved.defaults-restored cp -a /usr/share/terry-smoke-uci-defaults/. /etc/uci-defaults/
check saved.flushed sync
"""
        machine.probes(upgrade, 4, "upgrade")
        if not all(vm["CHECKS"].values()):
            raise RuntimeError("Could not prepare the saved-configuration guest")
        machine.close()
        machine = vm["Machine"](overlay, code, nvram, 4)
        machine.start_shell()
        hook(luci, "empty-after-upgrade")
        hook(luci, "saved")
    finally:
        if machine:
            machine.close()
        hook(ac, "stop")
        hook(net, "cleanup")
