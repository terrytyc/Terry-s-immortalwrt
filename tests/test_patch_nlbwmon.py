"""Exercise the nlbwmon edits without needing a router or an external OUI server."""

import importlib.util
import json
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import luci_fixes as fixes
SPEC = importlib.util.spec_from_file_location("patch_nlbwmon", SCRIPTS / "patch-nlbwmon.py")
module = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(module)

# Minimal LuCI view retaining the relevant minified upstream call sites.
VIEW = """'require network';'require request';
const hostInfo = {};
return {
load(){return Promise.all([this.loadHosts(),this.loadPeriods(),this.loadData(),this.loadOUI()]);},
async loadHosts(){
    await new Promise(resolve => setImmediate(resolve));
    for (const hint of hints) hostInfo[hint[0]]={name:hint[1],ipv4:hint[2]};
},
loadPeriods(){},loadData(){},
loadOUI(){return request.get(url,{cache:true}).then(r => r.json());},
formatHostname(dns){if(dns===undefined||dns===null||dns==='')
return'-';dns=dns.split('.')[0];if(dns.length>12)
return'<span title="%q">%h…</span>'.format(dns,dns.substr(0,12));return'%h'.format(dns);},
cell(dns){return E('div',this.formatHostname(dns));},
kpi(e,val1){if(val1)
e.innerHTML=val1;e.parentNode.style.display=val1?'list-item':'';},
hostInfo
};"""

CHECK = """
const assert = require('node:assert/strict');
const E = (tag, attrs, children) => ({ tag, children });
const url = 'mock';
const hints = [['aa:00:00:00:00:01', 'dynamic', '192.168.1.13'],
               ['aa:00:00:00:00:02', 'fallback', '192.168.1.14']];
const label = '<img src=x onerror=bad()>';
const fixed = new Map([
    [hints[0][0], { name: label, ip: '192.168.1.99' }],
    [hints[1][0], { name: '', ip: '192.168.1.98' }],
    ['aa:00:00:00:00:03', { name: 'printer.1', ip: '192.168.1.97' }]
]);
const reservations = async () => fixed;
(async () => {
    let options;
    const blocked = (_, opts) => {
        options = opts;
        return new Promise(() => {});
    };
    const page = makeView({ reservations }, { get: blocked });
    await page.load();
    assert.equal(options.timeout, 5000);
    const host = page.hostInfo['AA:00:00:00:00:01'];
    assert.deepEqual(host, { name: label, ipv4: '192.168.1.13' });
    assert.equal(page.hostInfo['AA:00:00:00:00:02'].name, 'fallback');
    assert.deepEqual(page.hostInfo['AA:00:00:00:00:03'], { name: 'printer.1' });
    assert.equal(page.formatHostname('printer.1').textContent, 'printer.1');
    assert.equal(page.formatHostname('office.printer.1').title, 'office.printer.1');
    const cell = page.cell(host.name).children[0];
    assert.equal(cell.title, label);
    assert.equal(cell.textContent, label.slice(0, 12) + '…');
    const tip = {parentNode: {style: {}}};
    page.kpi(tip, label);
    assert.equal(tip.textContent, label);
    assert.equal(tip.innerHTML, undefined);
    for (const get of [() => {throw Error('blocked')}, async () => {throw Error('offline')},
                       async () => ({json() {throw Error('bad JSON')}})]) {
        const view = makeView({ reservations: async () => {throw Error('ACL')} }, { get });
        await view.load();
        assert.equal(view.hostInfo['AA:00:00:00:00:01'].name, 'dynamic');
    }
    console.log('PASS');
})();
"""


class Nlbwmon(unittest.TestCase):
    def test_file_reuse_preserves_unsupported_sources(self):
        with tempfile.TemporaryDirectory() as folder:
            path = Path(folder) / module.VIEW
            plan = Path(folder) / fixes.RULES
            plan.parent.mkdir(parents=True)
            plan.write_bytes(b'{"pushbot.uc":{}}')
            path.parent.mkdir(parents=True)
            path.write_bytes(VIEW.encode())
            module.patch_file(path)
            self.assertEqual(path.read_bytes(), module.patch(VIEW).encode())
            manifest = plan.read_bytes()
            self.assertEqual(json.loads(manifest)["display.js"]["hashes"],
                             {fixes.digest(VIEW): fixes.digest(module.patch(VIEW))})
            stamp = path.stat().st_mtime_ns
            module.patch_file(path)
            self.assertEqual(path.stat().st_mtime_ns, stamp)
            path.write_bytes(b"unknown upstream layout")
            with self.assertRaises(ValueError):
                module.patch_file(path)
            self.assertEqual(path.read_bytes(), b"unknown upstream layout")
            self.assertEqual(plan.read_bytes(), manifest)

    def test_patch_is_idempotent_and_rejects_drift_or_partial_install(self):
        patched = module.patch(VIEW)
        self.assertEqual(module.patch(patched), patched)
        for source in (VIEW + VIEW, VIEW + patched, VIEW.replace("loadPeriods()", "getPeriods()"),
                       patched.replace("timeout:5000", "timeout:30"), VIEW + "this.loadOUI();",
                       VIEW.replace("cache:true", "cache:true,timeout:0"),
                       VIEW.replace("e.innerHTML=val1", "unknown(val1)")):
            with self.assertRaises(ValueError):
                module.patch(source)

    def test_native_background_oui_and_partially_improved_display(self):
        # The newer upstream view launches this separately before its other three requests.
        newer = VIEW.replace(module.BLOCKING, "load(){this.loadOUI();return Promise.all(["
                             "this.loadHosts(),this.loadPeriods(),this.loadData()]);}")
        for original, status in ((VIEW, "patched"), (newer, "native")):
            original = original.replace("cache:true", "cache:true,timeout:3000")
            original = original.replace("e.innerHTML=val1", "e.textContent=val1")
            original = original.replace("hostInfo[hint[0]]", "hostInfo[hint[0].toUpperCase()]")
            result, states = module.prepare(original)
            self.assertEqual(states, {"oui": status, "aliases": "patched"})
            self.assertEqual(result.count("this.loadOUI()"), 1)
            self.assertIn("cache:true,timeout:3000", result)
            self.assertIn("terryhosts.reservations()", result)
            self.assertEqual(module.patch(result), result)
            self.assertEqual(module.prepare(result)[1]["aliases"], "unchanged")
            plan = fixes.plan("display.js", original, result)
            for old, new in plan["edits"]:
                self.assertEqual(original.count(old), 1)
                original = original.replace(old, new)
            self.assertEqual(original, result)

    @unittest.skipUnless(shutil.which("node"), "requires Node.js")
    def test_names_and_optional_oui(self):
        js = "function makeView(terryhosts, request) {\n" + module.patch(VIEW) + "\n}\n" + CHECK
        run = subprocess.run(["node", "--unhandled-rejections=strict", "-"], input=js.encode(),
                             stdout=subprocess.PIPE, check=True, timeout=10)
        self.assertEqual(run.stdout.strip(), b"PASS")


if __name__ == "__main__":
    unittest.main()
