"""Exercise the distributed bytes on fresh UEFI disks. The serial stream stays private."""
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

import pexpect


def boot(disk, release, ports, temp, expected):
    ovmf = Path("/usr/share/OVMF")
    nvram = temp / f"vars-{ports}.fd"
    shutil.copyfile(ovmf / "OVMF_VARS_4M.fd", nvram)
    accel = "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
    drive = f"format=raw,snapshot=on,file={disk}"
    if ports == 4:
        # Exercise a full flash onto a larger disk. All writes stay in the disposable overlay.
        expanded = temp / "larger.qcow2"
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b",
                        disk, expanded, str(disk.stat().st_size + 128 * 1024**2)], check=True)
        drive = f"format=qcow2,file={expanded}"
    args = [
        "-machine", f"q35,accel={accel}", "-m", "1024", "-smp", "2",
        "-cpu", "host" if accel == "kvm" else "max",
        "-nodefaults", "-display", "none", "-monitor", "none", "-serial", "stdio", "-no-reboot",
        "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={ovmf}/OVMF_CODE_4M.fd",
        "-drive", f"if=pflash,format=raw,unit=1,file={nvram}",
        "-drive", f"if=virtio,{drive}",
        "-drive", f"if=virtio,format=raw,readonly=on,file={temp}/checks.raw",
    ]
    for port in range(ports):
        # Each port gets its own isolated hub. The guest has no uplink to the runner.
        args += ["-netdev", f"hubport,id=n{port},hubid={port}",
                 "-device", f"virtio-net-pci,netdev=n{port},addr=0x{6+port:x}"]
    print(f"Booting an isolated {ports}-port UEFI router with {accel}", flush=True)
    vm = pexpect.spawn("qemu-system-x86_64", args, encoding="utf-8", codec_errors="replace",
                       echo=False, timeout=360)
    stage = "UEFI/kernel startup"
    try:
        vm.expect_exact("procd:")
        stage = "serial login"
        marker = uuid.uuid4().hex
        for _ in range(50):
            vm.sendline("")
            vm.sendline(f"printf '\\n%s%s\\n' '{marker[:16]}' '{marker[16:]}'")
            if vm.expect_exact([marker, pexpect.TIMEOUT], timeout=5) == 0:
                break
        else:
            raise SystemExit(f"Could not enter the {ports}-port guest console")
        stage = "loading the read-only test disk"
        vm.sendline("stty -echo; export PS1=''; dmesg -n 1")
        vm.sendline("dd if=/dev/vdb of=/tmp/terry-check 2>/dev/null && test -s /tmp/terry-check "
                    "&& printf '\\n%s%s\\n' TERRY_ MEDIA_OK")
        vm.expect_exact("TERRY_MEDIA_OK", timeout=30)
        stage = "first-boot network and package checks"
        # Run in the foreground; the guest reports completion without another serial command.
        for _ in range(3):
            vm.sendline(f"sh /tmp/terry-check {ports} {release} {int(expected is not None)} 2>/dev/null")
            if vm.expect([r"(?m)^TERRY_START\r*$", pexpect.TIMEOUT], timeout=10) == 0:
                break
        else:
            raise SystemExit(f"{ports}-port guest did not acknowledge the first-boot checks")
        # Service readiness and two LuCI attempts can legitimately take over 180 seconds.
        result = vm.expect([r"(?m)^TERRY_DONE ([01])\r*$", pexpect.TIMEOUT], timeout=360)
        output = vm.before
        if result:
            checks = re.findall(r"(?m)^TERRY_CHECK ([a-z0-9-]{1,48})\r*$", output)
            last = checks[-1] if checks else "startup"
            raise SystemExit(f"{ports}-port guest timed out during check {last}")
        if vm.match.group(1) != "0":
            failed = re.findall(r"(?m)^TERRY_FAIL ([a-z0-9-]{1,48})\r*$", output)
            raise SystemExit(f"{ports}-port guest failed: " + ", ".join(failed))
        # Only relay allowlisted skip codes. The guest console may include private data.
        for reason in ("unknown-or-ambiguous-layout", "different-upstream-margins"):
            if f"TERRY_SKIP luci-apk-post-commit {reason}" in output.splitlines():
                print(f"SKIP {ports}-port LuCI APK post-commit check ({reason})", flush=True)
                break
        if "TERRY_SKIP luci-dispatcher-post-commit different-upstream-layout" in output.splitlines():
            print(f"SKIP {ports}-port LuCI dispatcher replay (different upstream layout)", flush=True)
        print(f"PASS {ports}-port UEFI first boot and factory settings", flush=True)
    except (pexpect.EOF, pexpect.TIMEOUT):
        # A raw console dump may include private router data.
        raise SystemExit(f"{ports}-port guest stopped responding during {stage}") from None
    finally:
        vm.close(force=True)


if __name__ == "__main__":
    disk = Path(sys.argv[1]).resolve(strict=True)
    release = sys.argv[2]
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", release):
        raise SystemExit("Expected stable release number")
    expected = None
    path = os.getenv("PPPOE_EXPECTED_FILE")
    if path:
        expected = Path(path).read_text(encoding="ascii").removesuffix("\n")
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise SystemExit("Invalid private PPPoE verification file")
    with tempfile.TemporaryDirectory() as name:
        # Sector-aligned text on a separate disk avoids unreliable multiline serial input.
        script = Path(__file__).with_name("check-guest-defaults.sh").read_bytes()
        if expected is not None:
            # Compare inside the isolated guest; only named pass/fail checks cross the console.
            script += b"\n# TERRY_EXPECTED " + expected.encode("ascii") + b"\n"
        (Path(name) / "checks.raw").write_bytes(script + b"\n" * (-len(script) % 512))
        for ports in (1, 2, 4):
            boot(disk, release, ports, Path(name), expected)
