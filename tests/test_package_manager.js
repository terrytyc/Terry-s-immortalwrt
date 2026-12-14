// Exercise the assembled LuCI UI. Never execute package-manager commands.
'use strict';

const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');
const assert = require('node:assert/strict');

const target = process.argv[2];
assert(target, 'Usage: node tests/test_package_manager.js <root-x86 or package-manager.js>');
const helper = '/usr/libexec/package-manager-call';
const directory = fs.statSync(target).isDirectory();
if (directory) {
    const aclPath = path.join(target, 'usr/share/rpcd/acl.d/luci-app-package-manager.json');
    const acl = JSON.parse(fs.readFileSync(aclPath, 'utf8'))['luci-app-package-manager'];
    const read = acl.read.file;
    assert.deepEqual(read[helper + ' list-upgradable'], ['exec']);
    assert(!Object.keys(read).some(k => k.startsWith(helper) &&
        ![' list-available', ' list-installed', ' list-upgradable'].includes(k.slice(helper.length))));
    const script = fs.readFileSync(path.join(target, helper), 'utf8');
    assert.equal(script.match(/\n\tlist-upgradable\)/g)?.length, 1);
    assert(script.includes("run('apk --simulate --no-progress upgrade 2>&1')"));
    assert.equal(script.split('apk:add:*://*)').length, 2);
    assert(script.includes('apk verify "$file"'));
    if (process.platform !== 'win32') {
        assert.equal(fs.statSync(path.join(target, helper)).mode & 0o7777, 0o755);
        assert.equal(fs.statSync(aclPath).mode & 0o7777, 0o644);
    }
}
const view = directory ? path.join(target, 'www/luci-static/resources/view/package-manager.js') : target;
if (process.platform !== 'win32')
    assert.equal(fs.statSync(view).mode & 0o7777, 0o644);
const source = fs.readFileSync(view, 'utf8');
const end = source.indexOf('return view.extend({load()');
assert(end > 0, 'Unexpected LuCI module structure');

const name = 'luci-app-adguardhome';
const lang = 'luci-i18n-adguardhome-zh-cn';
const inst = (name, version) => ({name, version, status: ['installed']});
const installed = [inst(name, '3.3.0-r4'), inst('kernel', '6.12.103~old-r1'), inst('base-files', '1~stable'),
    inst('appfilter', '7.0.2-r1'), inst('luci-i18n-base-zh-cn', '1'), inst(lang, '3.3.0-r3')];
const available = [{name, version: '26.298.29275~c84adb9', description: 'official'},
    {name: 'kernel', version: '6.12.103~new-r1'}, {name: 'base-files', version: '1950~stable'},
    {name: 'appfilter', version: '2026.04.20~569f93bf-r1'}, {name: lang, version: '3.3.0-r5'}];
const row = {name, from: '3.3.0-r4', version: '3.3.0-r5', tag: '@project',
    info: {name, version: '3.3.0-r5', description: 'Project build', 'file-size': 1234}};

const mock = String.raw`
String.prototype.format = function(...args) {
    let i = 0;
    return this.replace(/%[0-9.]*[hsdm]/g, () => String(args[i++]));
};
let warnings = 0, submission = null, nodes = [], modal = null;
const _ = s => s;
const L = {hasViewPermission: () => true, hasSystemFeature: n => n === 'apk', toArray: a => a};
const rpc = {declare: () => () => Promise.resolve([])};
const ui = {addNotification() { warnings++; }, showModal(title, data) { modal = data; return {}; }, hideModal() {}};
const fs = {exec_direct(bin, args, type) {
    if (args[0] === 'list-installed') return Promise.resolve(JSON.stringify(installed));
    if (args[0] === 'list-available') return Promise.resolve(JSON.stringify(available));
    if (args[0] === 'list-upgradable' && type === 'json')
        return rejectPlan ? Promise.reject(Error('CGI failed')) : Promise.resolve(plan);
    submission = [bin, ...args];
    return new Promise(() => {});
}};
function E(tag, attrs, children) {
    const n = {tag, attrs: attrs || {}, children: children || [],
        getAttribute(k) { return this.attrs[k]; }, get checked() { return this.attrs.checked === true; },
        appendChild(x) { this.firstChild = x; }};
    nodes.push(n);
    return n;
}
const pager = {
    parentNode: {style: {}}, setAttribute(k, v) { this[k] = v; }, getAttribute(k) { return this[k]; },
    querySelector() {
        return {parentNode: pager, classList: {contains: () => false}, firstChild: {}, setAttribute() {}, removeAttribute() {}};
    }
};
const document = {
    querySelectorAll() { return [pager]; }, createTextNode: s => s,
    querySelector(s) {
        if (s.includes('filter_i18n')) return {value: 'lang'};
        if (s.includes('name="filter"')) return {value: ''};
        if (s === '.cbi-progressbar') return {firstElementChild: {style: {}}, setAttribute() {}};
        return nodes.find(e => e.attrs.name && s.includes('"' + e.attrs.name + '"')) || null;
    }
};
const cbi_update_table = () => {};
`;

async function check(plan, rejectPlan = false) {
    const code = mock + source.slice(0, end) + `
    (async () => {
        currentDisplayMode = 'updates';
        await updateLists();
        const visible = currentDisplayRows.map(r => r.slice(0, 4));
        let details;
        const first = currentDisplayRows[0];
        if (first) {
            first[4].attrs.click({target: first[4]});
            details = JSON.stringify(modal);
            const confirm = nodes.find(n => n.attrs['data-command'] === 'upgrade');
            confirm.attrs.click({target: confirm});
        }
        return JSON.stringify({visible, warnings, submission, details});
    })()
    `;
    return JSON.parse(await vm.runInNewContext(code, {installed, available, plan, rejectPlan}, {
        timeout: 5000, contextCodeGeneration: {strings: false, wasm: false}
    }));
}

(async () => {
    const actual = await check([row]);
    assert.equal(actual.visible.length, 1);
    assert.equal(actual.visible[0][1], '3.3.0-r4 » 3.3.0-r5 @project');
    assert.equal(actual.visible[0][2][0], 1234);
    assert.equal(actual.visible[0][3], 'Project build');
    assert(actual.details.includes('3.3.0-r5 @project') && !actual.details.includes('26.298.29275'));
    assert.deepEqual(actual.submission, [helper, 'upgrade', lang, name]);
    const ambiguous = await check([{...row, info: null}]);
    assert.equal(ambiguous.visible.length, 1);
    assert(ambiguous.details.includes('3.3.0-r5 @project') && !ambiguous.details.includes('26.298.29275'));
    const empty = await check([]);
    assert.equal(empty.visible.length, 0);
    assert.equal(empty.warnings, 0);
    for (const bad of [null, [{...row, from: 'stale'}], [{...row, info: available[0]}], [row, null],
        [row, row], [{...row, version: 1, info: null}], [{...row, tag: []}], [{...row, name: [name]}]]) {
        const result = await check(bad);
        assert.equal(result.visible.length, 0);
        assert.equal(result.warnings, 1);
        assert.equal(result.submission, null);
    }
    const failed = await check(null, true);
    assert.equal(failed.visible.length, 0);
    assert.equal(failed.warnings, 1);
    console.log('PASS LuCI package manager, tagged upgrades, pinned versions, empty and failed plans');
})().catch(e => { console.error(e.stack); process.exitCode = 1; });
