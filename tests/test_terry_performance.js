'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../files/www/luci-static/resources/view/network/terry-performance.js'), 'utf8');
const loadView = new Function('view', 'form', 'rpc', 'poll', 'uci', 'L', 'E', source);
const legacy = { congestion: 'cubic', qdisc: 'fq_codel', shaper: 'off', upload: '110', download: '0' };
const defaults = { ...legacy, tcp_wmem: '32', tcp_rmem: '32', wmem_default: 'max', rmem_default: 'max' };
const status = { available: 'reno cubic bbr', congestion: 'cubic', qdisc: 'fq_codel', state: 'off',
	device: 'pppoe-wan', root: 'noqueue', shaper: 'off', upload: 0, download: 0 };

function E(tag, attrs = {}, children = []) {
	assert.ok(Array.isArray(children), 'LuCI must insert dynamic text as text nodes');
	return {
		tag, attrs, children, classList: { toggle() {} },
		get firstChild() { return this.children[0]; },
		appendChild(child) { this.children.push(child); },
		replaceChildren(...nodes) { this.children = nodes; },
		setAttribute(name, value) { attrs[name] = value; },
		addEventListener(name, fn) { this[name] = fn; }
	};
}

const text = node => typeof node === 'string' ? node : node.textContent ?? node.children.map(text).join(' ');
const find = (node, tag) => typeof node === 'string' ? [] :
	[ ...(node.tag === tag ? [ node ] : []), ...node.children.flatMap(c => find(c, tag)) ];

async function page(initial = status, config = defaults) {
	const fields = {}, saved = { ...config }, values = { ...config }, formNode = E('form');
	let reply = initial, pollStatus;
	const rpc = { declare(spec) {
		assert.deepEqual(spec, { object: 'luci.terry_performance', method: 'status', expect: { '': {} } });
		return async () => { if (reply instanceof Error) throw reply; return reply; };
	} };
	const poll = { add(fn) { pollStatus = fn; } };
	const uci = { load: async () => {}, get: (file, section, key) => saved[key] };
	const form = {
		NamedSection: 'named', ListValue: 'list', Value: 'value',
		Map: class {
			constructor(file) { assert.equal(file, 'terry_performance'); }
			section(...args) {
				assert.deepEqual(args, [ 'named', 'main', 'settings' ]);
				return {
					tab() {},
					taboption(tab, type, key, title) {
						return fields[key] = {
							tab, type, title, choices: [], labels: [],
							value(value, label) { this.choices.push(value); this.labels.push(label); },
							cfgvalue: () => saved[key],
							formvalue: () => values[key],
							getUIElement: () => ({ setValue(value) { values[key] = value; } })
						};
					}
				};
			}
			checkDepends() {}
			async render() { await this.reset(); return formNode; }
			async reset() {
				for (const key in fields) values[key] = saved[key] ?? fields[key].default;
			}
			async save() { Object.assign(saved, values); }
		}
	};
	const view = loadView({ extend: obj => obj }, form, rpc, poll, uci,
		{ resolveDefault: (p, fallback) => p.catch(() => fallback) }, E);
	const root = await view.render(await view.load());
	return { view, fields, saved, values, formNode, root, buttons: find(root, 'button'),
		poll(next) { reply = next; return pollStatus(); } };
}

test('presets fill only the five fields, support editing, saving and resetting', async () => {
	const { fields, saved, values, root, buttons, formNode, view } = await page();
	assert.deepEqual(Object.keys(fields).sort(), Object.keys(defaults).sort());
	assert.deepEqual(fields.qdisc.choices, [ 'fq_codel', 'fq', 'codel', 'sfq', 'pfifo_fast' ]);
	assert.deepEqual(fields.shaper.choices, [ 'off', 'cake', 'htb', 'tbf' ]);
	for (const key in defaults) assert.equal(fields[key].default, defaults[key]);
	assert.match(text(root), /已保存方案 · 日常均衡/);
	const proxy = { ...defaults, congestion: 'bbr', qdisc: 'fq' };
	const expected = [ defaults, proxy, { ...defaults, shaper: 'cake' }, { ...proxy, shaper: 'cake' } ];
	assert.equal(buttons.length, expected.length);
	buttons.forEach((button, i) => {
		button.attrs.click();
		assert.deepEqual(values, expected[i]);
		assert.deepEqual(saved, defaults);
		assert.equal(button.attrs['aria-pressed'], 'true');
	});
	values.upload = '95';
	formNode.input();
	assert.match(text(root), /待保存方案 · 自定义/);
	assert.ok(buttons.every(b => b.attrs['aria-pressed'] === 'false'));
	await view.handleSave();
	assert.match(text(root), /已保存方案 · 自定义/);
	buttons[0].attrs.click();
	assert.match(text(root), /待保存方案 · 日常均衡/);
	await view.handleReset();
	assert.deepEqual(values, { ...proxy, shaper: 'cake', upload: '95' });
	assert.match(text(root), /已保存方案 · 自定义/);
});

test('missing TCP limits default to 32 MiB each and stay independent of presets', async () => {
	const { fields, values, saved, buttons, root, formNode, view } = await page(status, legacy);
	assert.deepEqual(saved, legacy);
	assert.deepEqual(values, defaults);
	assert.match(text(root), /已保存方案 · 日常均衡/);
	for (const key of [ 'tcp_wmem', 'tcp_rmem' ]) {
		assert.equal(fields[key].tab, 'global');
		assert.equal(fields[key].type, 'list');
		assert.deepEqual(fields[key].choices, [ 'auto', '4', '6', '8', '12', '16', '24', '32', '48', '64' ]);
		assert.deepEqual(fields[key].labels, [ '跟随系统', '4 MiB', '6 MiB', '8 MiB', '12 MiB',
			'16 MiB', '24 MiB', '32 MiB', '48 MiB', '64 MiB' ]);
	}
	values.tcp_wmem = '48';
	values.tcp_rmem = '64';
	formNode.change();
	assert.match(text(root), /待保存方案 · 日常均衡/);
	for (const button of buttons) {
		button.attrs.click();
		assert.equal(values.tcp_wmem, '48');
		assert.equal(values.tcp_rmem, '64');
		assert.equal(button.attrs['aria-pressed'], 'true');
	}
	await view.handleSave();
	assert.equal(saved.tcp_wmem, '48');
	assert.equal(saved.tcp_rmem, '64');
	assert.match(text(root), /已保存方案 · 代理与多人/);
	values.tcp_wmem = 'auto';
	await view.handleReset();
	assert.equal(values.tcp_wmem, '48');
	values.tcp_rmem = 'auto';
	await view.handleSave();
	assert.equal(saved.tcp_wmem, '48');
	assert.equal(saved.tcp_rmem, 'auto');
});

test('socket defaults load on older configurations and are independent of presets and TCP limits', async () => {
	const previous = { ...legacy, tcp_wmem: '6', tcp_rmem: '16' };
	const { fields, values, saved, buttons, root, formNode, view } = await page(status, previous);
	assert.deepEqual(saved, previous);
	assert.deepEqual(values, { ...previous, wmem_default: 'max', rmem_default: 'max' });
	assert.match(text(root), /已保存方案 · 日常均衡/);
	for (const [key, title] of [['wmem_default', '系统默认发送缓冲区'], ['rmem_default', '系统默认接收缓冲区']]) {
		assert.equal(fields[key].tab, 'global');
		assert.equal(fields[key].title, title);
		assert.equal(fields[key].type, 'list');
		assert.equal(fields[key].rmempty, false);
		assert.deepEqual(fields[key].choices, [ 'auto', '1024', '2048', '4096', '6144', 'max' ]);
		assert.deepEqual(fields[key].labels, [ '系统默认', '1 MiB', '2 MiB', '4 MiB', '6 MiB', '最大' ]);
	}
	values.wmem_default = '6144';
	values.rmem_default = 'auto';
	formNode.change();
	assert.match(text(root), /待保存方案 · 日常均衡/);
	for (const button of buttons) {
		button.attrs.click();
		assert.equal(values.wmem_default, '6144');
		assert.equal(values.rmem_default, 'auto');
		assert.equal(values.tcp_wmem, '6');
		assert.equal(values.tcp_rmem, '16');
	}
	await view.handleSave();
	assert.equal(saved.wmem_default, '6144');
	assert.equal(saved.rmem_default, 'auto');
	values.wmem_default = 'auto';
	values.rmem_default = '4096';
	await view.handleReset();
	assert.deepEqual(values, saved);
	const refreshed = await page(status, saved);
	assert.deepEqual(refreshed.values, saved);
	assert.match(text(refreshed.root), /已保存方案 · 代理与多人/);
	refreshed.values.wmem_default = 'auto';
	refreshed.values.rmem_default = 'max';
	await refreshed.view.handleSave();
	const reloaded = await page(status, refreshed.saved);
	assert.equal(reloaded.values.wmem_default, 'auto');
	assert.equal(reloaded.values.rmem_default, 'max');
});

test('live socket defaults use kernel bytes and preserve unsaved values during polling', async () => {
	const { values, root, poll } = await page({ ...status, wmem_default: 212992, rmem_default: 2097152 });
	assert.match(text(root), /系统默认发送缓冲区 208 KiB/);
	assert.match(text(root), /系统默认接收缓冲区 2 MiB/);
	values.wmem_default = '1024';
	values.rmem_default = 'auto';
	await poll({ ...status, wmem_default: 7340032, rmem_default: 8388608 });
	assert.match(text(root), /系统默认发送缓冲区 7 MiB/);
	assert.match(text(root), /系统默认接收缓冲区 8 MiB/);
	await poll({ ...status, wmem_default: 0 });
	assert.match(text(root), /系统默认发送缓冲区 —/);
	assert.match(text(root), /系统默认接收缓冲区 —/);
	assert.equal(values.wmem_default, '1024');
	assert.equal(values.rmem_default, 'auto');
});

test('explicit system limits survive loading, selecting a preset and saving', async () => {
	const { values, saved, buttons, view } = await page(status, { ...legacy, tcp_wmem: 'auto', tcp_rmem: 'auto' });
	assert.equal(values.tcp_wmem, 'auto');
	assert.equal(values.tcp_rmem, 'auto');
	buttons[3].attrs.click();
	await view.handleSave();
	assert.equal(saved.tcp_wmem, 'auto');
	assert.equal(saved.tcp_rmem, 'auto');
});

test('live TCP buffer limits show kernel bytes as MiB without overwriting pending edits', async () => {
	const { values, root, poll } = await page({ ...status, tcp_wmem: 4194304, tcp_rmem: 16777216 });
	assert.match(text(root), /TCP 发送缓冲区上限 4 MiB TCP 接收缓冲区上限 16 MiB/);
	values.tcp_rmem = '24';
	await poll({ ...status, tcp_wmem: 6291456, tcp_rmem: 1572864 });
	assert.match(text(root), /TCP 发送缓冲区上限 6 MiB TCP 接收缓冲区上限 1.5 MiB/);
	await poll({ ...status, tcp_wmem: 0 });
	assert.match(text(root), /TCP 发送缓冲区上限 — TCP 接收缓冲区上限 —/);
	assert.equal(values.tcp_rmem, '24');
});

test('bandwidth is an integer and shaping requires at least one positive limit', async () => {
	const { values, fields } = await page();
	const check = key => fields[key].validate('main', values[key]);
	for (const invalid of [ '', '-1', '1.2', '1e2', '000', '100001', '10 Mbps' ]) {
		values.upload = invalid;
		assert.notEqual(check('upload'), true);
	}
	values.upload = '0';
	assert.equal(check('upload'), true);
	for (const mode of [ 'cake', 'htb', 'tbf' ]) {
		values.shaper = mode;
		values.download = '0';
		assert.notEqual(check('upload'), true);
		assert.notEqual(check('download'), true);
		values.download = '100000';
		assert.equal(check('upload'), true);
		assert.equal(check('download'), true);
	}
});

test('unsupported congestion controls and their presets are unavailable', async () => {
	const { fields, buttons } = await page({ ...status, available: 'reno cubic bbr2' });
	assert.deepEqual(fields.congestion.choices, [ 'cubic', 'reno' ]);
	assert.deepEqual(buttons.map(b => !!b.attrs.disabled), [ false, true, false, true ]);
});

test('polling recovers from RPC errors, renders backend errors as text and preserves edits', async () => {
	const { fields, root, values, buttons, poll } = await page(new Error('unavailable'));
	assert.match(text(root), /正在重试/);
	assert.equal(fields.congestion.readonly, true);
	assert.ok(buttons.every(b => b.attrs.disabled));
	values.upload = '87';
	await poll(null);
	assert.match(text(root), /正在重试/);
	await poll({ ...status, state: 'pending', device: '' });
	assert.match(text(root), /等待 WAN 拨号/);
	await poll({ ...status, state: 'active', shaper: 'cake', upload: 110 });
	assert.match(text(root), /110 Mbps \/ 不限速/);
	await poll({ ...status, state: 'error', shaper: 'htb', upload: 80, error: '已回退 <b>测试</b>' });
	assert.match(text(root), /已回退 <b>测试<\/b>/);
	assert.match(text(root), /当前 · HTB/);
	assert.match(text(root), /80 Mbps \/ 不限速/);
	assert.equal(find(root, 'b').length, 0);
	assert.equal(values.upload, '87');
});
