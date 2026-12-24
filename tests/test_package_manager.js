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
const native = source.includes("'#apk-status'");
if (directory) {
    const aclPath = path.join(target, 'usr/share/rpcd/acl.d/luci-app-package-manager.json');
    const acl = JSON.parse(fs.readFileSync(aclPath, 'utf8'))['luci-app-package-manager'];
    const read = acl.read.file;
    assert.deepEqual(read[helper + ' list-upgradable'], ['exec']);
    assert(!Object.keys(read).some(k => k.startsWith(helper) &&
        ![' list-available', ' list-installed', ' list-upgradable'].includes(k.slice(helper.length))));
    const script = fs.readFileSync(path.join(target, helper), 'utf8');
    assert.equal(script.match(/\n\tlist-upgradable\)/g)?.length, 1);
    assert(script.includes(native ? 'json_add_string stdout "$plan"' :
        "run('apk --simulate --no-progress upgrade 2>&1')"));
    assert.equal(script.split('apk:add:*://*)').length, 2);
    assert(script.includes('apk verify "$file"'));
    if (process.platform !== 'win32') {
        assert.equal(fs.statSync(path.join(target, helper)).mode & 0o7777, 0o755);
        assert.equal(fs.statSync(aclPath).mode & 0o7777, 0o644);
    }
}
if (process.platform !== 'win32')
    assert.equal(fs.statSync(view).mode & 0o7777, 0o644);
if (!native) {
    assert(source.includes("'id':'apk-plan-status'"));
    assert(source.includes('.then(res=>verifyApkUpgrade(res,argv))'));
}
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
if (native) available.unshift(row.info);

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
        if (s === '#apk-plan-status' || s === '#apk-status') return panel;
        if (s.includes('filter_i18n')) return {value: 'lang'};
        if (s.includes('name="filter"')) return {value: ''};
        if (s === '.cbi-progressbar') return {firstElementChild: {style: {}}, setAttribute() {}};
        return nodes.find(e => e.attrs.name && s.includes('"' + e.attrs.name + '"')) || null;
    }
};
const cbi_update_table = () => {};
`;

async function check(plan, rejectPlan = false, packages = installed, recovery = null) {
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
        const message = JSON.stringify(panel.children);
        if (recovery) {
            installed = recovery;
            plan = clean;
            await updateLists();
        }
        return JSON.stringify({visible, warnings, submission, details, message, remaining: panel.children.length});
    })()
    `;
    const clean = native ? {code: 0, stdout: 'OK: 10 MiB in 6 packages'} : [];
    return JSON.parse(await vm.runInNewContext(code, {installed: packages, available, plan, rejectPlan, recovery, clean}, {
        timeout: 5000, contextCodeGeneration: {strings: false, wasm: false}
    }));
}

async function verify(before, after, response, argv = ['upgrade', name]) {
    const code = mock + source.slice(0, end) + `
    (async () => {
        await updateLists();
        installed = after;
        const result = await verifyApkUpgrade(response, argv);
        if (typeof result === 'boolean') return JSON.stringify({verified: result});
        return JSON.stringify({ verified: !!result.verified, code: result.code, notice: result.notice });
    })()`;
    return JSON.parse(await vm.runInNewContext(code, {
        installed: before, available, plan: native ? simulation(1) : {errors: 1, rows: [row]},
        rejectPlan: false, after, response, argv
    }, {timeout: 5000, contextCodeGeneration: {strings: false, wasm: false}}));
}

function simulation(code) {
    return {code, stdout: '(1/1) Upgrading ' + name + '@project (3.3.0-r4 -> 3.3.0-r5)\n' +
        (code ? '1 error;' : 'OK:') + ' 10 MiB in 6 packages'};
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
    assert((await verify(broken, after, partial)).verified);
    assert(!(await verify(broken, broken, partial)).verified);
    const newFailure = after.map(pkg => pkg.name === name ? {...pkg, status: ['installed', 'broken-script']} : pkg);
    assert(!(await verify(broken, newFailure, partial)).verified);
    console.log('PASS native LuCI package manager, pinned and tagged upgrades, repair hints and failed plans');
}

(async () => {
    const actual = await check(native ? simulation(0) : [row]);
    assert.equal(actual.visible.length, 1);
    // LuCI's jsmin can strip spaces inside the native version-label template.
    assert.match(actual.visible[0][1], /^3\.3\.0-r4 »\s*3\.3\.0-r5\s*@project$/);
    assert.equal(actual.visible[0][2][0], 1234);
    assert.equal(actual.visible[0][3], 'Project build');
    assert(actual.details.includes('3.3.0-r5 @project') && !actual.details.includes('26.298.29275'));
    assert.deepEqual(actual.submission, [helper, 'upgrade', lang, name]);
    if (native) return checkNative();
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
    const broken = (key, ...flags) => installed.map(pkg => pkg.name === key ?
        {...pkg, status: ['installed', ...flags]} : pkg);
    const badLang = broken(lang, 'broken-script', 'broken-files');
    const langRow = {name: lang, from: '3.3.0-r3', version: '3.3.0-r5', tag: '@project'};
    const partial = await check({errors: 1, rows: [langRow, row]}, false, badLang, installed);
    assert.equal(partial.visible.length, 1);
    assert.deepEqual(partial.submission, [helper, 'upgrade', name]);
    assert.equal(partial.warnings, 1);
    assert(partial.message.includes('apk fix ' + lang));
    assert(partial.message.includes('脚本执行失败') && partial.message.includes('文件不完整'));
    assert.equal(partial.remaining, 0, 'repair and reload must clear the old warning');
    const badApp = broken(name, 'broken-script');
    const other = await check({errors: 1, rows: [row, langRow]}, false, badApp);
    assert.equal(other.visible.length, 1);
    assert.deepEqual(other.submission, [helper, 'upgrade', lang]);
    assert(other.message.includes('apk fix ' + name));
    const noOther = await check({errors: 1, rows: []}, false, badApp);
    assert.equal(noOther.visible.length, 0);
    assert(noOther.message.includes('apk fix ' + name));
    const attr = await check([row], false, broken(lang, 'broken-xattr'));
    assert.equal(attr.visible.length, 1);
    assert(attr.message.includes('扩展属性'));
    assert.deepEqual(attr.submission, [helper, 'upgrade', name]);
    for (const bad of [{errors: 2, rows: [row]}, {errors: '1', rows: [row]}, {errors: 1, rows: null},
        {errors: 1, rows: [row, row]}, {error: 'dependency', errors: 1, rows: [row]},
        {error: 'incomplete'}, {error: 'metadata'}, {error: 'warning'}]) {
        const blocked = await check(bad, false, badLang);
        assert.equal(blocked.visible.length, 0);
        assert.equal(blocked.submission, null);
        assert(blocked.message.includes('apk --simulate') && blocked.message.includes('apk fix ' + lang));
        assert(!blocked.message.includes('仍可使用'));
    }
    assert.equal((await check({errors: 1, rows: [row]})).submission, null);
    assert((await check({error: 'dependency'})).message.includes('依赖冲突'));
    assert(!(await check({error: 'private-output'})).message.includes('private-output'));
    const after = badLang.map(pkg => pkg.name === name ? inst(name, row.version) : pkg);
    const response = {code: 1, stdout: '(1/1) Upgrading ' + name + ' (3.3.0-r4 -> 3.3.0-r5)\n1 error; 10 MiB in 6 packages\n'};
    const receipt = await verify(badLang, after, response);
    assert(receipt.verified && receipt.code === 1 && JSON.stringify(receipt.notice).includes('apk fix ' + lang));
    for (const failure of [{...response, code: 2}, {...response, stderr: 'script failed'},
        {...response, stdout: 'ERROR: dependency\n' + response.stdout}, {...response, stdout: 'incomplete'}])
        assert(!(await verify(badLang, after, failure)).verified);
    assert(!(await verify(badLang, badLang, response)).verified);
    assert(!(await verify(badLang, after, response, ['upgrade', name, lang])).verified);
    const unrelated = broken('appfilter', 'broken-script');
    const success = unrelated.map(pkg => pkg.name === name ? inst(name, row.version) : pkg);
    assert((await verify(unrelated, success, response, ['upgrade', lang, name])).verified);
    const newFailure = after.map(pkg => pkg.name === name ? {...pkg, status: ['installed', 'broken-script']} : pkg);
    const rejected = await verify(badLang, newFailure, response);
    assert(!rejected.verified && JSON.stringify(rejected.notice).includes('apk fix ' + name));
    console.log('PASS LuCI package manager, tagged upgrades, pinned versions, empty and failed plans');
})().catch(e => { console.error(e.stack); process.exitCode = 1; });
