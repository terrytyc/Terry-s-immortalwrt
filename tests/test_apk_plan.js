// Exercise the backported LuCI PR #9020 functions even without a rootfs.
'use strict';

const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const source = fs.readFileSync(path.join(__dirname, '../scripts/package-upgrades.js'), 'utf8');
const pkg = (name, ...flags) => ({ name, version: '1', status: ['installed', ...flags] });
const installed = { pkgs: {
    demo: pkg('demo'), broken: pkg('broken', 'broken-files', 'broken-script'),
    xattr: pkg('xattr', 'broken-xattr')
} };
const packages = { installed };
const { apkProblems, parseApkUpgradable, verifyApkUpgrade } = vm.runInNewContext(
    source + '\n({ apkProblems, parseApkUpgradable, verifyApkUpgrade })', {
        packages, _: s => s, isPkgInstalled: p => p?.status.includes('installed'),
        L: {hasSystemFeature: feature => feature === 'apk'},
        fs: {exec_direct: async () => packages.after},
        parseApkQueryJson: (snapshot, dest) => { dest.pkgs = snapshot; }
    });
const problems = apkProblems(installed);
assert.equal(problems.errors, 1);
assert.deepEqual([...problems.broken.keys()], ['broken', 'xattr']);

const current = { name: 'demo', version: '2', description: 'selected', 'installed-size': 20 };
const others = [{ ...current, version: '3' }, { ...current, name: 'provider' }];
const stdout = [
    '(1/4) Upgrading demo@project (1 -> 2)',
    '(2/4) Upgrading broken (1 -> 2)',
    '(3/4) Upgrading xattr (1 -> 2)',
    '(4/4) Installing dep (2)',
    '1 error; 10 MiB in 4 packages'
].join('\n');
const plan = { code: 1, stdout };
const parse = (result, demo) => parseApkUpgradable(result, problems, { demo });
const changes = parse(plan, [current, ...others]);
assert.deepEqual(Object.keys(changes), ['demo']);
assert.equal(changes.demo.tag, '@project');
assert.equal(changes.demo.installsize, 20);
for (const candidates of [[], others, [current, current]]) {
    const row = parse(plan, candidates).demo;
    assert.equal(row.version, '2');
    assert.equal(row.description, undefined);
}
for (const bad of [null, { ...plan, code: 0 }, { ...plan, stderr: 'warning' },
    { ...plan, stdout: 'WARNING: repository unavailable\n' + stdout },
    { ...plan, stdout: stdout.replace('2/4', '1/4') },
    { ...plan, stdout: stdout.replace('broken (', 'demo (') },
    { ...plan, stdout: stdout.replace('1 ->', '0 ->') }]) {
    assert.equal(parse(bad, [current]), null);
}

// An unrelated broken package can leave the command nonzero. Verify every
// requested target against the plan, including any suggested translation.
(async () => {
    const lang = 'luci-i18n-demo-zh-cn';
    installed.pkgs[lang] = pkg(lang);
    packages.broken = problems.broken;
    packages.upgradable = changes;
    packages.after = { ...installed.pkgs, demo: { ...pkg('demo'), version: '2' } };
    const verify = (...names) => verifyApkUpgrade(plan, ['upgrade', ...names]);
    assert.equal(await verify('demo'), true);
    assert.equal(await verify(lang, 'demo'), false);
    packages.upgradable[lang] = {name: lang, version: '2'};
    assert.equal(await verify(lang, 'demo'), false);
    packages.after[lang] = { ...pkg(lang), version: '2' };
    assert.equal(await verify(lang, 'demo'), true);
    console.log('PASS LuCI APK plan, tags, ambiguous metadata, translation targets and incomplete simulations');
})().catch(error => { console.error(error); process.exitCode = 1; });
