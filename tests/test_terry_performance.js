'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../files/www/luci-static/resources/view/network/terry-performance.js'), 'utf8');
const loadView = new Function('view', 'form', 'rpc', 'poll', 'uci', 'L', 'E', source);
const defaults = { congestion: 'cubic', qdisc: 'fq_codel', shaper: 'off', upload: '110', download: '0' };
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
					taboption(tab, type, key) {
						return fields[key] = {
							tab, type, choices: [],
							value(value) { this.choices.push(value); },
							cfgvalue: () => saved[key],
							formvalue: () => values[key],
							getUIElement: () => ({ setValue(value) { values[key] = value; } })
						};
					}
				};
			}
			checkDepends() {}
			async render() { return formNode; }
			async reset() { Object.assign(values, saved); }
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
	assert.deepEqual(Object.keys(fields), Object.keys(defaults));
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
