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
    finally:
        if machine:
            machine.close()
        hook(ac, "stop")
        hook(net, "cleanup")
