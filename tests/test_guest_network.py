"""Run the VM's network service checks against local process and socket fixtures."""
import os
from pathlib import Path
import subprocess
import unittest


GUEST = (Path(__file__).resolve().parents[1] / "scripts/check-guest-defaults.sh").read_text()
SHELL = [os.environ["BUSYBOX"], "ash"] if os.environ.get("BUSYBOX") else ["sh"]
CHECK = GUEST[GUEST.index("check() {"):GUEST.index("eq() {")]
START = GUEST[GUEST.index("wait_for_services() {"):GUEST.index("check uefi ")]
START = START.replace("/etc/.terry-network-pending", "/dev/null/missing").replace("/sys/class/net/br-lan/brif", ".")
END = GUEST[GUEST.index("check dnsmasq-running "):]
MOCK = r'''
failed=0
sleep() { :; }
nft() { return 0; }
pidof() {
    [ "$1" != dnsmasq ] || [ "$state" != down ]
}
ss() {
    [ "$*" = "-4 -lunp" ] || return 1
    echo 'UNCONN 0 0 0.0.0.0:53 0.0.0.0:* users:(("dnsmasq",pid=1,fd=2))'
    if [ "$state" = netid ]; then
        echo 'udp UNCONN 0 0 0.0.0.0:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    elif [ "$state" = no_dhcp ]; then
        echo 'UNCONN 0 0 0.0.0.0:67 0.0.0.0:* users:(("other",pid=2,fd=3))'
    else
        echo 'UNCONN 0 0 0.0.0.0%br-lan:67 0.0.0.0:* users:(("dnsmasq",pid=1,fd=3))'
    fi
}
timeout() {
    [ "$*" = "5 drill @127.0.0.1 localhost. A" ] || return 1
    case "$state" in
        no_dns) return 124 ;;
        wrong_dns) echo 'localhost. 0 IN A 192.0.2.1' ;;
        *) echo 'localhost. 0 IN A 127.0.0.1' ;;
    esac
}
'''


class GuestNetwork(unittest.TestCase):
    def probe(self, initial="up", final="up", failure=None):
        script = MOCK + CHECK + START + '\nstate=$final\n' + END
        result = subprocess.run(SHELL, input=script, text=True, capture_output=True, timeout=5,
                                env=dict(os.environ, state=initial, final=final))
        failures = [line for line in result.stdout.splitlines() if line.startswith("TERRY_FAIL ")]
        self.assertEqual(failures, ["TERRY_FAIL " + failure] if failure else [])
        self.assertEqual(result.returncode, int(bool(failure)), result.stderr)
        self.assertEqual(result.stdout.splitlines()[-1], f"TERRY_DONE {result.returncode}")

    def test_services_reach_readiness_and_stay_up(self):
        self.probe()
        self.probe(final="netid")

    def test_startup_timeout_is_not_lost_if_service_later_appears(self):
        self.probe(initial="down", failure="service-startup")

    def test_daemon_or_local_service_failure_after_startup(self):
        for state, name in (("down", "running"), ("no_dhcp", "dhcp-listener"),
                            ("no_dns", "local-dns"), ("wrong_dns", "local-dns")):
            with self.subTest(state=state):
                self.probe(final=state, failure="dnsmasq-" + name)


if __name__ == "__main__":
    unittest.main()
