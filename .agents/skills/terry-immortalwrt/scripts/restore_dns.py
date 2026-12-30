"""Recover a DHCP template from a verified AdGuard Home takeover, offline."""
import re

import router_profile as profile


ERROR = "ADG 的 DNS 接管记录与 DHCP 不一致，未同步配置。"
OWNER = "luci_adguardhome_owner"


def _marker(manager):
    # aghmanager.luci, restricted to the four options in write_dnsmasq_marker
    # (luci-app-adguardhome v4.0.6). The upstream field is only a port.
    section = False
    fields = {}
    for _, words in profile.uci_lines(manager):
        if not words:
            continue
        if words[0] == "config":
            profile.check(not section and words == ["config", "luci", "luci"], ERROR)
            section = True
            continue
        profile.check(section and len(words) == 3 and words[0] == "option"
                      and words[1].startswith("managed_dnsmasq_"), ERROR)
        name = words[1].removeprefix("managed_dnsmasq_")
        profile.check(name not in fields, ERROR)
        fields[name] = words[2]
    if not fields:
        return None

    present = fields.get("noresolv_present")
    keys = {"upstream", "owner", "noresolv_present"}
    if present == "1":
        keys.add("noresolv_value")
    profile.check(present in ("0", "1") and fields.keys() == keys, ERROR)
    port, owner = fields["upstream"], fields["owner"]
    profile.check(re.fullmatch(r"[1-9][0-9]{0,4}", port) and int(port) <= 65535, ERROR)
    profile.check(re.fullmatch(r"[0-9a-f]{8}(?:-[0-9a-f]{4}){3}-[0-9a-f]{12}", owner), ERROR)
    previous = fields.get("noresolv_value")
    profile.check(previous in (None, "0", "1", "false", "true", "off", "on", "no", "yes"), ERROR)
    return owner, "127.0.0.1#" + port, previous


def _restore(rows, owner, upstream, previous):
    expected = {
        OWNER: ["option", OWNER, owner],
        "server": ["list", "server", upstream],
        "noresolv": ["option", "noresolv", "1"],
    }
    output = []
    in_dnsmasq = False
    instances = 0
    for line, words in rows:
        if words and words[0] == "config":
            in_dnsmasq = words[1] == "dnsmasq"
            instances += int(in_dnsmasq)
        elif words and (words[1] == OWNER or (in_dnsmasq and words[1] in ("server", "noresolv"))):
            profile.check(in_dnsmasq and len(words) == 3, ERROR)
            kind, name, value = words
            if name == "server" and profile.conditional_dns(value):
                profile.check(kind == "list", ERROR)
            else:
                # Consume exactly one of each. Neither an address alone nor a
                # token alone is enough to attribute a live edit to this owner.
                profile.check(expected.pop(name, None) == words, ERROR)
                if name != "noresolv" or previous is None:
                    continue
                line = line.replace("1", previous, 1)
        output.append(line)
    profile.check(instances == 1 and not expected, ERROR)
    return "".join(output).encode()


def clean_dhcp(data: bytes, manager: bytes) -> bytes:
    """Undo just the matching takeover in a copy. Normal profile checks still apply."""
    # Check before removing any lines: the SSH reader returns limit+1 on overflow.
    profile.check(len(data) <= 512 * 1024 and b"\0" not in data and b"\0" not in manager, ERROR)
    try:
        marker = _marker(manager)
        rows = profile.uci_lines(data)
        if marker:
            return _restore(rows, *marker)
        profile.check(not any(w and w[0] != "config" and w[1] == OWNER for _, w in rows), ERROR)
        return data
    except ValueError:
        raise profile.ProfileError(ERROR) from None
