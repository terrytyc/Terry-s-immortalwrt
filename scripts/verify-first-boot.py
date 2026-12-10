"""Exercise the distributed bytes on fresh UEFI disks. The serial stream stays private."""
import hmac
import os
import re
import shutil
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
    args = [
        "-machine", f"q35,accel={accel}", "-m", "1024", "-smp", "2",
        "-cpu", "host" if accel == "kvm" else "max",
        "-nodefaults", "-display", "none", "-monitor", "none", "-serial", "stdio", "-no-reboot",
        "-drive", f"if=pflash,format=raw,unit=0,readonly=on,file={ovmf}/OVMF_CODE_4M.fd",
        "-drive", f"if=pflash,format=raw,unit=1,file={nvram}",
        "-drive", f"if=virtio,format=raw,snapshot=on,file={disk}",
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
        vm.sendline(f"(sh /tmp/terry-check {ports} {release} {int(expected is not None)} "
                    ">/tmp/terry-results 2>/dev/null; echo $? >/tmp/terry-status) &")
        for _ in range(36):
            vm.sendline("test ! -s /tmp/terry-status || { cat /tmp/terry-results; "
                        "printf '\\n%s%s %s\\n' TERRY_ DONE \"$(cat /tmp/terry-status)\"; }")
            if vm.expect([r"(?m)^TERRY_DONE ([0-9]+)\r?$", pexpect.TIMEOUT], timeout=5) == 0:
                break
        else:
            raise SystemExit(f"{ports}-port guest did not complete its first-boot checks")
        if vm.match.group(1) != "0":
            failed = re.findall(r"(?m)^TERRY_FAIL ([a-z0-9-]+)\r?$", vm.before)
            raise SystemExit(f"{ports}-port guest failed: " + ", ".join(failed))
        if expected is not None:
            actual = re.findall(r"(?m)^TERRY_WAN_DIGEST ([0-9a-f]{64})\r?$", vm.before)
            if len(actual) != 1 or not hmac.compare_digest(actual[0], expected):
                lines = [line for line in vm.before.splitlines() if "TERRY_WAN_DIGEST" in line]
                generic = re.findall(r"TERRY_WAN_DIGEST ([0-9a-f]{64})", vm.before)
                print(f"Digest diagnostics: strict={len(actual)}, matching-lines={len(lines)}, "
                      f"generic={len(generic)}, generic-matches={expected in generic}", flush=True)
                for kind in ("SHA_OK", "HASH_SAMPLE_OK", "HASH_SAMPLE_BAD", "SHA_MISSING"):
                    if kind in vm.before:
                        print("Guest diagnostic: " + kind, flush=True)
                raise SystemExit(f"{ports}-port guest PPPoE credentials differ from the request")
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
        (Path(name) / "checks.raw").write_bytes(script + b"\n" * (-len(script) % 512))
        for ports in (2, 4):
            boot(disk, release, ports, Path(name), expected)
