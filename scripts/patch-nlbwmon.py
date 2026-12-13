#!/usr/bin/env python3
"""Patch the installed, minified LuCI nlbwmon display without replacing the package."""

import argparse
from pathlib import Path

from luci_fixes import add_web_repairs
from luci_patch_files import PatchSet


VIEW = Path("www/luci-static/resources/view/nlbw/display.js")
LOAD = """load(){
    // Vendor data is optional and may never arrive on a restricted network.
    Promise.resolve().then(() => this.loadOUI()).catch(() => {});
    const fixed = Promise.resolve().then(() => terryhosts.reservations()).catch(() => new Map());
    return Promise.all([this.loadHosts(), this.loadPeriods(), this.loadData(), fixed]).then(results => {
        // Merge after network hints arrive. A reservation identifies a name, not a traffic record.
        for (const [mac, host] of results[3]) {
            if (!host.name) continue;
            const key = mac.toUpperCase();
            if (!hostInfo[key]) hostInfo[key] = {};
            hostInfo[key].name = host.name;
        }
        return results;
    });
}"""

FORMAT = """formatHostname(dns){
    const label = E('span');
    const chars = Array.from(dns || '-');
    label.textContent = chars.length > 12 ? chars.slice(0, 12).join('') + '…' : chars.join('');
    if (chars.length > 12) label.title = dns;
    return label;
}"""

EDITS = (
    ("'require network';'require request';",
     "'require network';'require tools.terryhosts as terryhosts';'require request';"),
    ("load(){return Promise.all([this.loadHosts(),this.loadPeriods(),this.loadData(),this.loadOUI()]);}", LOAD),
    ("hostInfo[hint[0]]={name:", "hostInfo[hint[0].toUpperCase()]={name:"),
    ("request.get(url,{cache:true})", "request.get(url,{cache:true,timeout:5000})"),
    ("""formatHostname(dns){if(dns===undefined||dns===null||dns==='')
return'-';dns=dns.split('.')[0];if(dns.length>12)
return'<span title="%q">%h…</span>'.format(dns,dns.substr(0,12));return'%h'.format(dns);}""", FORMAT),
    ("E('div',this.formatHostname(dns))", "E('div',{},[this.formatHostname(dns)])"),
    # The hostname and vendor in the detail tooltip are single-value KPIs.
    ("e.innerHTML=val1;e.parentNode.style.display", "e.textContent=val1;e.parentNode.style.display"),
)


def patch(source: str) -> str:
    """Accept only a complete upstream layout or an already patched copy."""
    if all(source.count(new) == 1 and old not in source for old, new in EDITS):
        return source
    for old, new in EDITS:
        if source.count(old) != 1 or new in source:
            raise ValueError("Unsupported or partially patched nlbwmon display near " + old[:48])
        source = source.replace(old, new)
    return source


def patch_file(path: Path):
    # A standalone display.js fixture can also be passed to the same CLI.
    path = path.absolute()
    in_root = path.parts[-len(VIEW.parts):] == VIEW.parts
    root = path.parents[len(VIEW.parts) - 1] if in_root else path.parent
    files = PatchSet(root)
    output = patch(files.read_text(path))
    files.write(path, output)
    if in_root:
        add_web_repairs(files, root, {path: output})
    files.commit()


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("display", type=Path)
    path = parser.parse_args().display
    try:
        patch_file(path)
    except (ValueError, RuntimeError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
