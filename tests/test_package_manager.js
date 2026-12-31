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
const view = directory ? path.join(target, 'www/luci-static/resources/view/package-manager.js') : target;
const source = fs.readFileSync(view, 'utf8');
assert(source.includes("'#apk-status'"));
if (directory) {
    const aclPath = path.join(target, 'usr/share/rpcd/acl.d/luci-app-package-manager.json');
    const acl = JSON.parse(fs.readFileSync(aclPath, 'utf8'))['luci-app-package-manager'];
    const read = acl.read.file;
    for (const query of ['list-available-versions', 'list-upgradable'])
        assert.deepEqual(read[helper + ' ' + query], ['exec']);
    assert(!Object.keys(read).some(k => k.startsWith(helper) &&
        ![' list-available', ' list-installed', ' list-available-versions', ' list-upgradable'].includes(k.slice(helper.length))));
    const script = fs.readFileSync(path.join(target, helper), 'utf8').replace(/[ \t]+/g, ' ');
    assert.equal(script.match(/^ *list-upgradable *\)/gm)?.length, 1);
    assert(script.includes('json_add_string stdout "$plan"'));
    assert.match(script, /LC_ALL=C apk (?:--no-progress --simulate|--simulate --no-progress) upgrade --no-self-upgrade/);
    assert(script.includes('--available --all-matches'));
    assert.equal(script.split('apk:add:*://*)').length, 2);
    assert(script.includes('apk verify "$file"'));
    if (process.platform !== 'win32') {
        assert.equal(fs.statSync(path.join(target, helper)).mode & 0o7777, 0o755);
        assert.equal(fs.statSync(aclPath).mode & 0o7777, 0o644);
    }
}
if (process.platform !== 'win32')
    assert.equal(fs.statSync(view).mode & 0o7777, 0o644);
const end = source.indexOf('return view.extend(');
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
const versions = [row.info, ...available];

const mock = String.raw`
String.prototype.format = function(...args) {
    let i = 0;
    return this.replace(/%[0-9.]*[hsdm]/g, () => String(args[i++]));
};
let warnings = 0, submission = null, nodes = [], modal = null;
const panel = {
    children: [],
    replaceChildren() { this.children = []; },
    appendChild(child) { warnings++; this.children.push(child); }
};
const _ = s => s;
const L = {hasViewPermission: () => true, hasSystemFeature: n => n === 'apk', toArray: a => a};
const rpc = {declare: () => () => Promise.resolve([])};
const ui = {addNotification() { warnings++; }, showModal(title, data) { modal = data; return {}; }, hideModal() {}};
const fs = {exec_direct(bin, args, type) {
    if (args[0] === 'list-installed') return Promise.resolve(JSON.stringify(installed));
    if (args[0] === 'list-available') return Promise.resolve(JSON.stringify(available));
    if (args[0] === 'list-available-versions') return Promise.resolve(JSON.stringify(versions));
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
        if (s === '#apk-status') return panel;
        if (s.includes('filter_i18n')) return {value: 'lang'};
        if (s.includes('name="filter"')) return {value: ''};
        if (s === '.cbi-progressbar') return {firstElementChild: {style: {}}, setAttribute() {}};
        return nodes.find(e => e.attrs.name && s.includes('"' + e.attrs.name + '"')) || null;
    }
};
const cbi_update_table = () => {};
`;

async function check(plan, rejectPlan = false, packages = installed, recovery = null, options = {}) {
    const code = mock + source.slice(0, end) + `
    (async () => {
        currentDisplayMode = 'updates';
        await updateLists();
        if (options.refresh) {
            await updateLists();
            installed = options.refresh;
            await updateLists();
        }
        const visible = currentDisplayRows.map(r => r.slice(0, 4));
        let details;
        const first = currentDisplayRows[options.index || 0];
        if (first) {
            first[4].attrs.click({target: first[4]});
            details = JSON.stringify(modal);
            if (options.uncheck) document.querySelector('input[name="i18ninstall"]').attrs.checked = false;
            const confirm = nodes.find(n => n.attrs['data-command'] === 'upgrade');
            confirm.attrs.click({target: confirm});
        }
        const message = JSON.stringify(panel.children);
        if (recovery) {
            installed = recovery;
            plan = clean;
            await updateLists();
        }
        return JSON.stringify({visible, warnings, submission, details, message, remaining: panel.children.length});
    })()
    `;
    const clean = {code: 0, stdout: 'OK: 10 MiB in 6 packages'};
    return JSON.parse(await vm.runInNewContext(code, {
        installed: packages, available: options.available || available, versions: options.versions || options.available || versions,
        plan, rejectPlan, recovery, clean, options
    }, {
        timeout: 5000, contextCodeGeneration: {strings: false, wasm: false}
    }));
}

async function verify(before, after, response, argv = ['upgrade', name]) {
    const code = mock + source.slice(0, end) + `
    (async () => {
        await updateLists();
        installed = after;
        const result = await verifyApkUpgrade(response, argv);
        return JSON.stringify({verified: result});
    })()`;
    return JSON.parse(await vm.runInNewContext(code, {
        installed: before, available, versions, plan: simulation(1),
        rejectPlan: false, after, response, argv
    }, {timeout: 5000, contextCodeGeneration: {strings: false, wasm: false}}));
}

function simulation(code) {
    return {code, stdout: '(1/1) Upgrading ' + name + '@project (3.3.0-r4 -> 3.3.0-r5)\n' +
        (code ? '1 error;' : 'OK:') + ' 10 MiB in 6 packages'};
}

// LuCI suggests a translation when upgrading the app. The selection is optional.
async function checkPassWall() {
    const main = 'luci-app-passwall', zh = 'luci-i18n-passwall-zh-cn';
    const before = [inst(main, '26.12.13-r1'), inst(zh, '26.12.13'), inst('luci-i18n-base-zh-cn', '1')];
    const candidates = [{name: main, version: '26.12.26-r1'}, {name: zh, version: '26.12.26'}];
    const changes = candidates.map((info, i) => ({ ...info, tag: '@passwall', from: before[i].version, info }));
    const plan = { code: 0, stdout: changes.map((r, i) =>
        `(${i+1}/2) Upgrading ${r.name}@passwall (${r.from} -> ${r.version})\n`).join('') +
        'OK: 10 MiB in 3 packages' };
    const click = (index, uncheck) => check(plan, false, before, null, {index, uncheck, available: candidates});
    assert.deepEqual((await click(0)).submission, [helper, 'upgrade', zh, main]);
    assert.deepEqual((await click(0, true)).submission, [helper, 'upgrade', main]);
    assert.deepEqual((await click(1)).submission, [helper, 'upgrade', zh]);
    const options = { available: candidates, refresh: before.slice(0, 2) };
    const removed = await check(plan, false, before, null, options);
    assert.deepEqual(removed.submission, [helper, 'upgrade', main]);
    assert(!removed.details.includes('Suggested translations'));
}

// PR #9020 returns raw apk output and parses it in the browser.
async function checkNative() {
    const ok = simulation(0);
    const partial = simulation(1);
    const broken = installed.map(pkg => pkg.name === lang ?
        {...pkg, status: ['installed', 'broken-script', 'broken-files']} : pkg);
    const other = await check(partial, false, broken, installed);
    assert.equal(other.visible.length, 1);
    assert.deepEqual(other.submission, [helper, 'upgrade', name]);
    assert(other.message.includes('apk fix ' + lang));
    assert.equal(other.remaining, 0);
    for (const bad of [null, partial, {...ok, code: 1}, {...ok, stderr: 'warning'},
        {...ok, stdout: ok.stdout.replace('1/1', '2/2')},
        {...ok, stdout: ok.stdout.replace('3.3.0-r4', 'stale')},
        {code: 1, stdout: 'ERROR: unable to select packages:'}]) {
        const result = await check(bad);
        assert.equal(result.visible.length, 0);
        assert(result.message.includes('apk --simulate'));
        assert.equal(result.submission, null);
    }
    const after = broken.map(pkg => pkg.name === name ? inst(name, row.version) : pkg);
    assert.equal((await verify(broken, after, partial)).verified, true);
    const unexpected = ['upgrade', 'luci-i18n-base-zh-cn', name];
    assert.equal((await verify(broken, after, partial, unexpected)).verified, false);
    assert.equal((await verify(broken, broken, partial)).verified, false);
    const newFailure = after.map(pkg => pkg.name === name ? {...pkg, status: ['installed', 'broken-script']} : pkg);
    assert.equal((await verify(broken, newFailure, partial)).verified, false);
    console.log('PASS native LuCI package manager, pinned and tagged upgrades, repair hints and failed plans');
}

(async () => {
    await checkPassWall();
    const actual = await check(simulation(0));
    assert.equal(actual.visible.length, 1);
    // jsmin must preserve both spaces around the arrow and the source label.
    assert.equal(actual.visible[0][1], '3.3.0-r4 » 3.3.0-r5 @project');
    assert.equal(actual.visible[0][2][0], 1234);
    assert.equal(actual.visible[0][3], 'Project build');
    assert(actual.details.includes('3.3.0-r5 @project') && !actual.details.includes('26.298.29275'));
    // Repository availability does not imply an upgrade. Neither a pinned
    // translation nor an uninstalled one belongs in an apk upgrade command.
    assert.deepEqual(actual.submission, [helper, 'upgrade', name]);
    assert(!actual.details.includes('Suggested translations'));
    const missing = await check(simulation(0), false, installed.filter(p => p.name !== lang));
    assert.deepEqual(missing.submission, [helper, 'upgrade', name]);
    assert(!missing.details.includes('Suggested translations'));
    const ambiguous = await check(simulation(0), false, installed, null, {versions: [row.info, ...versions]});
    assert.equal(ambiguous.visible.length, 1);
    assert(!ambiguous.details.includes('26.298.29275') && !ambiguous.details.includes('Project build'));
    const empty = await check({code: 0, stdout: 'OK: 10 MiB in 6 packages'});
    assert.equal(empty.visible.length, 0);
    assert.equal(empty.warnings, 0);
    const failed = await check(null, true);
    assert.equal(failed.visible.length, 0);
    assert.equal(failed.warnings, 1);
    await checkNative();
})().catch(e => { console.error(e.stack); process.exitCode = 1; });
