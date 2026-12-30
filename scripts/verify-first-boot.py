"""Exercise the distributed bytes on fresh UEFI disks. The serial stream stays private."""
import argparse
import hashlib
import os
import re
import shutil
import subprocess
import sys
import tempfile
import uuid
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / ".agents/skills/terry-immortalwrt/scripts"))
import router_image


def boot(disk, release, ports, temp, expected, *, injected):
    ovmf = Path("/usr/share/OVMF")
    nvram = temp / f"vars-{ports}.fd"
    shutil.copyfile(ovmf / "OVMF_VARS_4M.fd", nvram)
    accel = "kvm" if os.access("/dev/kvm", os.R_OK | os.W_OK) else "tcg"
    drive = f"format=raw,snapshot=on,file={disk}"
    repeat = injected and os.getenv("TERRY_REBOOT_TEST") == "1"
    if ports == 4 or repeat:
        # Exercise a larger disk on four ports. The extra two-port boot
        # reopens exactly the same disposable overlay and UEFI variables.
        overlay = temp / f"disk-{ports}.qcow2"
        size = disk.stat().st_size + (128 * 1024**2 if ports == 4 else 0)
        subprocess.run(["qemu-img", "create", "-q", "-f", "qcow2", "-F", "raw", "-b",
                        disk, overlay, str(size)], check=True)
        drive = f"format=qcow2,file={overlay}"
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
    if repeat:
        guest_console(args, release, ports, expected, "injected seed")
        guest_console(args, release, ports, expected, "injected verify")
    else:
        guest_console(args, release, ports, expected, "injected" if injected else "full")


def guest_console(args, release, ports, expected, profile):
    import pexpect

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
        stage = f"{profile} network and package checks"
        # Run in the foreground; the guest reports completion without another serial command.
        for _ in range(3):
            vm.sendline(f"sh /tmp/terry-check {ports} {release} {int(expected is not None)} {profile} 2>/dev/null")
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
        if profile.startswith("injected "):
            marker = "TERRY_CHECK persistence-" + profile.split()[1]
            if marker not in output.splitlines():
                raise SystemExit("Guest skipped the requested persistence check")
        if profile == "injected seed":
            # -no-reboot makes QEMU exit after the guest's orderly restart.
            stage = "guest shutdown before second boot"
            vm.sendline("sync && reboot")
            vm.expect(pexpect.EOF, timeout=120)
            vm.close()
            if vm.exitstatus != 0:
                raise SystemExit("Guest did not shut down cleanly before second boot")
        print(f"PASS {ports}-port UEFI boot ({profile})", flush=True)
    except (pexpect.EOF, pexpect.TIMEOUT):
        # A raw console dump may include private router data.
        raise SystemExit(f"{ports}-port guest stopped responding during {stage}") from None
    finally:
        vm.close(force=True)


def check_boots(disk, release, expected, *, injected=False):
    with tempfile.TemporaryDirectory() as name:
        # Sector-aligned text on a separate disk avoids unreliable multiline serial input.
        script = Path(__file__).with_name("check-guest-defaults.sh").read_bytes()
        if expected is not None:
            # Compare inside the isolated guest; only named pass/fail checks cross the console.
            script += b"\n# TERRY_EXPECTED " + expected.encode("ascii") + b"\n"
        (Path(name) / "checks.raw").write_bytes(script + b"\n" * (-len(script) % 512))
        ports = (2,) if injected else (1, 2, 4)
        for count in ports:
            boot(disk, release, count, Path(name), expected, injected=injected)


def verify_injection(image, release):
    # Check the exact local injection path before publishing the blank image.
    # The extra guest has no uplink and its raw disk never enters the bundle.
    fields = {"username": uuid.uuid4().hex + "@example.invalid", "password": "x'$ " + uuid.uuid4().hex}
    digest = hashlib.sha256((fields["username"] + "\0" + fields["password"]).encode()).hexdigest()
    with tempfile.TemporaryDirectory() as name:
        scratch = Path(name) / "injected.raw"
        with image.open("rb") as source:
            router_image.test_disk(source, scratch, fields)
        print("Verifying first boot after local PPPoE injection using synthetic settings", flush=True)
        check_boots(scratch, release, digest, injected=True)


def main(argv=None):
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("disk", type=Path, help="Raw verification disk or, with --inject, the published gzip image")
    parser.add_argument("release")
    parser.add_argument("--inject", action="store_true", help="Check local provisioning on a temporary copy")
    args = parser.parse_args(argv)
    disk = args.disk.resolve(strict=True)
    release = args.release
    if not re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", release):
        raise SystemExit("Expected stable release number")
    expected = None
    path = os.getenv("PPPOE_EXPECTED_FILE")
    if path:
        expected = Path(path).read_text(encoding="ascii").removesuffix("\n")
        if not re.fullmatch(r"[0-9a-f]{64}", expected):
            raise SystemExit("Invalid private PPPoE verification file")
    if args.inject:
        if expected is not None:
            raise SystemExit("Cannot inject a manually provisioned image")
        verify_injection(disk, release)
    else:
        check_boots(disk, release, expected)


if __name__ == "__main__":
    main()
