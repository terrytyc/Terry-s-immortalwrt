'use strict';

const assert = require('node:assert/strict');
const test = require('node:test');
const fs = require('node:fs');
const path = require('node:path');

const source = fs.readFileSync(path.join(__dirname, '../files/www/luci-static/resources/view/network/terry-performance.js'), 'utf8');
const loadView = new Function('view', 'form', 'rpc', 'poll', 'uci', 'L', 'E', source);
const legacy = { congestion: 'cubic', qdisc: 'fq_codel', shaper: 'off', upload: '110', download: '0' };
const defaults = { ...legacy, tcp_wmem: '32', tcp_rmem: '32', wmem_max: '32', rmem_max: '32',
	wmem_default: 'max', rmem_default: 'max' };
const status = { available: 'reno cubic bbr', congestion: 'cubic', qdisc: 'fq_codel', state: 'off',
	device: 'pppoe-wan', root: 'noqueue', shaper: 'off', upload: 0, download: 0 };

function E(tag, attrs = {}, children = []) {
	assert.ok(Array.isArray(children), 'LuCI must insert dynamic text as text nodes');
	return {
		tag, attrs, children, classList: { toggle() {} },
		get firstChild() { return this.children[0]; },
		get lastChild() { return this.children[this.children.length - 1]; },
		set disabled(value) { attrs.disabled = value; },
		appendChild(child) { this.children.push(child); },
		replaceChildren(...nodes) { this.children = nodes; },
		setAttribute(name, value) { attrs[name] = value; },
		addEventListener(name, fn) { this[name] = fn; }
	};
}

const text = node => typeof node === 'string' ? node : node.textContent ?? node.children.map(text).join(' ');
const find = (node, tag) => typeof node === 'string' ? [] :
	[ ...(node.tag === tag ? [ node ] : []), ...node.children.flatMap(c => find(c, tag)) ];

async function page(initial = status, config = defaults, readonly = false) {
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
			constructor(file) { assert.equal(file, 'terry_performance'); this.readonly = readonly; }
			section(...args) {
				assert.deepEqual(args, [ 'named', 'main', 'settings' ]);
				return {
					tab() {},
					taboption(tab, type, key, title) {
						return fields[key] = {
							tab, type, title, keylist: [], vallist: [],
							get choices() { return this.keylist; },
							get labels() { return this.vallist; },
							value(value, label) { this.keylist.push(value); this.vallist.push(label); },
							renderWidget(sid, index, selected) {
								assert.equal(key, 'congestion');
								assert.equal(sid, 'main');
								return { selected, disabled: this.readonly ?? readonly };
							},
							cfgvalue: () => saved[key],
							formvalue: () => values[key],
							getUIElement: () => ({
								node: { replaceWith(next) { fields[key].rendered = next; } },
								setValue(value) { values[key] = value; }
							})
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

test('six global buffer fields share MiB choices and only Core defaults can follow their limit', async () => {
	const { fields } = await page();
	const sizes = [ 2, 4, 8, 16, 32, 64, 128 ];
	const titles = {
		tcp_wmem: 'TCP 发送缓冲区上限', tcp_rmem: 'TCP 接收缓冲区上限',
		wmem_max: 'Core 发送缓冲区上限', rmem_max: 'Core 接收缓冲区上限',
		wmem_default: 'Core 发送缓冲区默认值', rmem_default: 'Core 接收缓冲区默认值'
	};
	assert.deepEqual(Object.keys(fields).filter(key => key in titles), Object.keys(titles));
	for (const [key, title] of Object.entries(titles)) {
		const field = fields[key];
		const isDefault = key.endsWith('_default');
		const choices = [ 'auto', ...sizes.map(mib => String(isDefault ? mib * 1024 : mib)) ];
		const labels = [ '系统默认', ...sizes.map(mib => mib + ' MiB') ];
		if (isDefault) {
			choices.push('max');
			labels.push('跟随上限');
		}
		assert.equal(field.tab, 'global');
		assert.equal(field.title, title);
		assert.equal(field.type, 'list');
		assert.equal(field.rmempty, false);
		assert.deepEqual(field.choices, choices, key);
		assert.deepEqual(field.labels, labels, key);
	}
});

test('retired choices only appear on fields using them and disappear after saving 128 MiB', async () => {
	const previous = { ...legacy, tcp_wmem: '6', tcp_rmem: '32', wmem_max: '24', rmem_max: '48',
		wmem_default: '1024', rmem_default: '12288' };
	const { fields, values, saved, view } = await page(status, previous);
	assert.deepEqual(values, previous);
	const next = { ...legacy };
	for (const key of [ 'tcp_wmem', 'tcp_rmem', 'wmem_max', 'rmem_max', 'wmem_default', 'rmem_default' ]) {
		const unit = key.endsWith('_default') ? 1024 : 1;
		for (const mib of [ 1, 6, 12, 24, 48 ]) {
			const value = String(mib * unit);
			const index = fields[key].choices.indexOf(value);
			if (previous[key] === value) {
				assert.equal(fields[key].labels[index], mib + ' MiB（原配置）', key);
			} else {
				assert.equal(index, -1, key);
			}
		}
		values[key] = next[key] = String(128 * unit);
	}
	await view.handleSave();
	assert.deepEqual(saved, next);
	const refreshed = await page(status, saved);
	assert.deepEqual(refreshed.values, next);
	const standard = await page();
	for (const key of Object.keys(fields)) {
		assert.deepEqual(refreshed.fields[key].choices, standard.fields[key].choices, key);
	}
});

test('missing TCP limits default to 32 MiB each and stay independent of presets', async () => {
	const { values, saved, buttons, root, formNode, view } = await page(status, legacy);
	assert.deepEqual(saved, legacy);
	assert.deepEqual(values, defaults);
	assert.match(text(root), /已保存方案 · 日常均衡/);
	values.tcp_wmem = '128';
	values.tcp_rmem = '64';
	formNode.change();
	assert.match(text(root), /待保存方案 · 日常均衡/);
	for (const button of buttons) {
		button.attrs.click();
		assert.equal(values.tcp_wmem, '128');
		assert.equal(values.tcp_rmem, '64');
		assert.equal(button.attrs['aria-pressed'], 'true');
	}
	await view.handleSave();
	assert.equal(saved.tcp_wmem, '128');
	assert.equal(saved.tcp_rmem, '64');
	assert.match(text(root), /已保存方案 · 代理与多人/);
	values.tcp_wmem = 'auto';
	await view.handleReset();
	assert.equal(values.tcp_wmem, '128');
	values.tcp_rmem = 'auto';
	await view.handleSave();
	assert.equal(saved.tcp_wmem, '128');
	assert.equal(saved.tcp_rmem, 'auto');
});

test('socket defaults load on older configurations and are independent of presets and TCP limits', async () => {
	const previous = { ...legacy, tcp_wmem: '6', tcp_rmem: '16' };
	const { values, saved, buttons, root, formNode, view } = await page(status, previous);
	assert.deepEqual(saved, previous);
	assert.deepEqual(values, { ...defaults, ...previous });
	assert.match(text(root), /已保存方案 · 日常均衡/);
	values.wmem_max = '8';
	values.rmem_max = '128';
	values.wmem_default = '4096';
	values.rmem_default = 'auto';
	formNode.change();
	assert.match(text(root), /待保存方案 · 日常均衡/);
	for (const button of buttons) {
		button.attrs.click();
		assert.equal(values.wmem_max, '8');
		assert.equal(values.rmem_max, '128');
		assert.equal(values.wmem_default, '4096');
		assert.equal(values.rmem_default, 'auto');
		assert.equal(values.tcp_wmem, '6');
		assert.equal(values.tcp_rmem, '16');
	}
	await view.handleSave();
	assert.equal(saved.wmem_max, '8');
	assert.equal(saved.rmem_max, '128');
	assert.equal(saved.wmem_default, '4096');
	assert.equal(saved.rmem_default, 'auto');
	values.wmem_default = 'auto';
	values.rmem_default = '4096';
	values.wmem_max = '64';
	values.rmem_max = '8';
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

test('older Core defaults keep their KiB values when new limits are missing', async () => {
	const previous = { ...legacy, tcp_wmem: '32', tcp_rmem: '32', wmem_default: '2048', rmem_default: 'max' };
	const { values, saved, view } = await page(status, previous);
	assert.deepEqual(saved, previous);
	assert.deepEqual(values, { ...previous, wmem_max: '32', rmem_max: '32' });
	values.wmem_max = 'auto';
	values.rmem_max = 'auto';
	await view.handleSave();
	assert.deepEqual((await page(status, saved)).values, { ...previous, wmem_max: 'auto', rmem_max: 'auto' });
});

test('Core defaults use the matching direction and compare KiB against the edited MiB limit', async () => {
	const { fields, values } = await page();
	for (const [key, limit, other] of [
		[ 'wmem_default', 'wmem_max', 'rmem_max' ], [ 'rmem_default', 'rmem_max', 'wmem_max' ]
	]) {
		const check = value => fields[key].validate('main', value);
		values[limit] = '4';
		values[other] = '64';
		assert.notEqual(check('8192'), true);
		assert.equal(check('4096'), true);
		assert.equal(check('2048'), true);
		assert.equal(check('max'), true);
		assert.equal(check('auto'), true);
		values[limit] = '64';
		values[other] = '2';
		assert.equal(check('65536'), true);
	}
});

test('live Core limits and defaults use kernel bytes and preserve unsaved values during polling', async () => {
	const { values, root, poll } = await page({ ...status, wmem_max: 7500000, rmem_max: 33554432,
		wmem_default: 212992, rmem_default: 2097152 });
	assert.match(text(root), /Core 发送缓冲区上限 7\.15 MiB/);
	assert.match(text(root), /Core 接收缓冲区上限 32 MiB/);
	assert.match(text(root), /Core 发送缓冲区默认值 208 KiB/);
	assert.match(text(root), /Core 接收缓冲区默认值 2 MiB/);
	values.wmem_max = '128';
	values.rmem_max = 'auto';
	values.wmem_default = '2048';
	values.rmem_default = 'auto';
	await poll({ ...status, wmem_max: 16777216, rmem_max: 134217728, wmem_default: 7340032, rmem_default: 134217728 });
	assert.match(text(root), /Core 发送缓冲区上限 16 MiB/);
	assert.match(text(root), /Core 接收缓冲区上限 128 MiB/);
	assert.match(text(root), /Core 发送缓冲区默认值 7 MiB/);
	assert.match(text(root), /Core 接收缓冲区默认值 128 MiB/);
	await poll({ ...status, wmem_max: 0, wmem_default: 0 });
	assert.match(text(root), /Core 发送缓冲区上限 —/);
	assert.match(text(root), /Core 接收缓冲区上限 —/);
	assert.match(text(root), /Core 发送缓冲区默认值 —/);
	assert.match(text(root), /Core 接收缓冲区默认值 —/);
	assert.equal(values.wmem_max, '128');
	assert.equal(values.rmem_max, 'auto');
	assert.equal(values.wmem_default, '2048');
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
	values.tcp_rmem = '128';
	await poll({ ...status, tcp_wmem: 134217728, tcp_rmem: 1572864 });
	assert.match(text(root), /TCP 发送缓冲区上限 128 MiB TCP 接收缓冲区上限 1.5 MiB/);
	await poll({ ...status, tcp_wmem: 0 });
	assert.match(text(root), /TCP 发送缓冲区上限 — TCP 接收缓冲区上限 —/);
	assert.equal(values.tcp_rmem, '128');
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

test('a read-only drift warning leaves WAN state and pending edits intact', async () => {
	const active = { ...status, state: 'active', shaper: 'cake', upload: 110 };
	const { root, values, saved, poll } = await page(active, { ...defaults, congestion: 'bbr', qdisc: 'fq' });
	values.upload = '80';
	await poll({ ...active, warning: '全局默认队列与当前运行值不一致' });
	assert.match(text(root), /全局默认队列与当前运行值不一致/);
	assert.match(text(root), /CAKE · 运行中/);
	assert.doesNotMatch(text(root), /应用失败/);
	await poll(active);
	assert.doesNotMatch(text(root), /与当前运行值不一致/);
	assert.equal(values.upload, '80');
	assert.equal(saved.upload, '110');
});

test('first successful poll restores only supported algorithms and leaves the form intact', async () => {
	const { fields, values, buttons, root, poll } = await page(new Error('unavailable'));
	values.upload = '87';
	values.wmem_default = 'auto';
	await poll({ ...status, available: 'notbbr' });
	assert.ok(fields.congestion.readonly);
	await poll({ ...status, available: 'reno cubic' });
	assert.deepEqual(fields.congestion.choices, [ 'cubic', 'reno' ]);
	assert.deepEqual(fields.congestion.rendered, { selected: 'cubic', disabled: false });
	assert.deepEqual(buttons.map(b => !!b.attrs.disabled), [ false, true, false, true ]);
	assert.match(text(root), /网页与影音/);
	assert.match(text(root), /BBR 当前不可用/);
	assert.equal(values.upload, '87');
	assert.equal(values.wmem_default, 'auto');
	buttons[2].attrs.click();
	assert.equal(values.shaper, 'cake');
	assert.equal(values.wmem_default, 'auto');
	const restricted = await page(null, defaults, true);
	await restricted.poll(status);
	assert.ok(restricted.fields.congestion.rendered.disabled);
	assert.ok(restricted.buttons.every(b => b.attrs.disabled));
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
	assert.ok(buttons.every(b => !b.attrs.disabled));
	assert.deepEqual(fields.congestion.choices, [ 'cubic', 'reno', 'bbr' ]);
	assert.equal(fields.congestion.rendered.disabled, false);
	values.congestion = 'reno';
	await poll({ ...status, state: 'active', shaper: 'cake', upload: 110 });
	assert.match(text(root), /110 Mbps \/ 不限速/);
	await poll({ ...status, state: 'error', shaper: 'htb', upload: 80, error: '已回退 <b>测试</b>' });
	assert.match(text(root), /已回退 <b>测试<\/b>/);
	assert.match(text(root), /当前 · HTB/);
	assert.match(text(root), /80 Mbps \/ 不限速/);
	assert.equal(find(root, 'b').length, 0);
	assert.equal(values.upload, '87');
	assert.equal(values.congestion, 'reno');
});
