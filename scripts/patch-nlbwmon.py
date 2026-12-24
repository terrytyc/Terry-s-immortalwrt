#!/usr/bin/env python3
"""Patch the installed, minified LuCI nlbwmon display without replacing the package."""

import argparse
import json
import os
from pathlib import Path
import re

from luci_fixes import add_web_repairs
from luci_patch_files import PatchSet


VIEW = Path("www/luci-static/resources/view/nlbw/display.js")
TASKS = "this.loadHosts(),this.loadPeriods(),this.loadData()"
BLOCKING = "load(){return Promise.all([" + TASKS + ",this.loadOUI()]);}"
BACKGROUND = "load(){this.loadOUI();return Promise.all([" + TASKS + "]);}"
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

ALIASES = (
    ("'require network';'require request';",
     "'require network';'require tools.terryhosts as terryhosts';'require request';"),
    ("""formatHostname(dns){if(dns===undefined||dns===null||dns==='')
return'-';dns=dns.split('.')[0];if(dns.length>12)
return'<span title="%q">%h…</span>'.format(dns,dns.substr(0,12));return'%h'.format(dns);}""", FORMAT),
    ("E('div',this.formatHostname(dns))", "E('div',{},[this.formatHostname(dns)])"),
)
INDEPENDENT = (
    ("hostInfo[hint[0]]={name:", "hostInfo[hint[0].toUpperCase()]={name:"),
    # The hostname and vendor in the detail tooltip are single-value KPIs.
    ("e.innerHTML=val1;e.parentNode.style.display", "e.textContent=val1;e.parentNode.style.display"),
)


def prepare(source: str):
    # Upstream moved loadOUI() outside Promise.all. Keep the independent
    # launch and its position, guard both synchronous and JSON parse errors,
    # and merge aliases only after network hints have arrived.
    launches = [s for s in (BLOCKING, BACKGROUND, LOAD) if s in source]
    if len(launches) != 1 or source.count("this.loadOUI()") != 1:
        raise ValueError("Unknown or ambiguous nlbwmon OUI scheduling")
    launch, = launches
    installed = launch == LOAD
    for old, new in ALIASES:
        expected, unexpected = (new, old) if installed else (old, new)
        if source.count(expected) != 1 or unexpected in source:
            raise ValueError("Unsupported or partially patched nlbwmon display near " + old[:48])
        source = source.replace(old, new)
    if not installed:
        source = source.replace(launch, LOAD)
    for old, new in INDEPENDENT:
        if source.count(old) + source.count(new) != 1 or (installed and old in source):
            raise ValueError("Unexpected nlbwmon host field near " + old[:48])
        source = source.replace(old, new)
    # Preserve a bounded timeout already supplied by the package.
    requests = re.findall(r"request\.get\(url,\{cache:true(?:,timeout:([1-9][0-9]{3,4}))?\}\)", source)
    if len(requests) != 1 or (installed and not requests[0]):
        raise ValueError("Unknown or ambiguous nlbwmon OUI request")
    if not requests[0]:
        source = source.replace("request.get(url,{cache:true})", "request.get(url,{cache:true,timeout:5000})")
    return source, {"oui": "unchanged" if installed else "native" if launch == BACKGROUND else "patched",
                    "aliases": "unchanged" if installed else "patched"}


def patch(source: str) -> str:
    return prepare(source)[0]


def patch_file(path: Path):
    # A standalone display.js fixture can also be passed to the same CLI.
    path = path.absolute()
    in_root = path.parts[-len(VIEW.parts):] == VIEW.parts
    root = path.parents[len(VIEW.parts) - 1] if in_root else path.parent
    files = PatchSet(root)
    output, status = prepare(files.read_text(path))
    files.write(path, output)
    if in_root:
        add_web_repairs(files, root, {path: output})
    files.commit()
    return status


def main():
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("display", type=Path)
    path = parser.parse_args().display
    try:
        status = patch_file(path)
        if tmp := os.environ.get("RUNNER_TEMP"):
            (Path(tmp) / "terry-nlbwmon-fixes.json").write_text(json.dumps(status))
    except (ValueError, RuntimeError, OSError) as exc:
        parser.error(str(exc))


if __name__ == "__main__":
    main()
