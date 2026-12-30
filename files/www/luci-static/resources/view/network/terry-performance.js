'use strict';
'require view';
'require form';
'require rpc';
'require poll';
'require uci';

const getStatus = rpc.declare({
	object: 'luci.terry_performance',
	method: 'status',
	expect: { '': {} }
});

const grid = 'display:grid;grid-template-columns:repeat(auto-fit,minmax(min(100%,8.5rem),1fr));gap:.85rem;padding:.5rem 1rem 1rem';
const algorithms = { cubic: 'CUBIC', reno: 'Reno', bbr: 'BBR' };
const queues = { fq_codel: 'FQ-CoDel', fq: 'FQ', codel: 'CoDel', sfq: 'SFQ', pfifo_fast: 'pfifo_fast' };
const shapers = { off: '关闭', cake: 'CAKE', htb: 'HTB', tbf: 'TBF' };
const daily = { congestion: 'cubic', qdisc: 'fq_codel', shaper: 'off', upload: '110', download: '0' };
const defaults = {
	...daily, tcp_wmem: '32', tcp_rmem: '32', wmem_max: '32', rmem_max: '32',
	wmem_default: 'max', rmem_default: 'max'
};
const bufferSizes = [ 2, 4, 8, 16, 32, 64, 128 ];
const legacySizes = [ 1, 6, 12, 24, 48 ];
const bufferFields = [
	[ 'tcp_wmem', 'TCP 发送缓冲区上限', '控制路由器本机和代理建立的 TCP 连接，内核按需分配。' ],
	[ 'tcp_rmem', 'TCP 接收缓冲区上限', '控制 TCP 接收自动调优的上限，保留最小值和初始值。' ],
	[ 'wmem_max', 'Core 发送缓冲区上限', '应用通常可为单个套接字申请的发送缓冲区上限。' ],
	[ 'rmem_max', 'Core 接收缓冲区上限', '应用通常可为单个套接字申请的接收缓冲区上限。' ],
	[ 'wmem_default', 'Core 发送缓冲区默认值', '用于采用系统默认值的新套接字，包括 UDP。持续拥堵时，较大的发送缓冲区可能增加排队延迟。', 'wmem_max' ],
	[ 'rmem_default', 'Core 接收缓冲区默认值', '接收缓冲区可容纳突发数据。「跟随上限」使用对应的 Core 上限，已有套接字保持原值。', 'rmem_max' ]
];
const presetKeys = Object.keys(daily);
const proxy = { ...daily, congestion: 'bbr', qdisc: 'fq' };
const presets = [
	{ name: '日常均衡', hint: '网页与影音，恢复默认', values: daily },
	{ name: '代理优先', hint: '适合代理长连接', values: proxy },
	{ name: '多人低延迟', hint: '上传时兼顾游戏和通话', values: { ...daily, shaper: 'cake' } },
	{ name: '代理与多人', hint: '使用代理且多人上传', values: { ...proxy, shaper: 'cake' } }
];

function readStatus() {
	return L.resolveDefault(getStatus(), {}).then(data => data || {});
}

function showStatus(node, data) {
	const states = { off: '已关闭', active: '运行中', pending: '等待 WAN 拨号', idle: '空闲' };
	const shaper = shapers[data.shaper] || '未知';
	const rate = n => n === 0 ? '不限速' : n > 0 ? n + ' Mbps' : '—';
	const buffer = bytes => {
		if (!Number.isSafeInteger(bytes) || bytes <= 0)
			return '—';
		return bytes < 1048576 ? Number((bytes / 1024).toFixed(2)) + ' KiB'
			: Number((bytes / 1048576).toFixed(2)) + ' MiB';
	};
	const metric = (label, value) => E('div', { style: 'overflow-wrap:anywhere' }, [
		E('div', { class: 'cbi-value-description' }, [ label ]), E('strong', {}, [ value || '—' ])
	]);
	const items = [
		metric('TCP 拥塞控制', algorithms[data.congestion] || data.congestion),
		metric('全局默认队列', queues[data.qdisc] || data.qdisc),
		...bufferFields.map(([ key, title ]) => metric(title, buffer(data[key]))),
		metric('WAN 接口 / 根队列', (data.device || '—') + ' / ' + (data.root || '—')),
		metric('WAN 整形', data.state === 'error' ? '当前 · ' + shaper :
			data.state === 'active' ? shaper + ' · 运行中' : states[data.state] || '未知')
	];
	if (data.state === 'active' || data.upload > 0 || data.download > 0)
		items.push(metric('上传 / 下载', rate(data.upload) + ' / ' + rate(data.download)));

	node.replaceChildren(E('div', { style: grid }, items));
	if (data.error || data.state === 'error')
		node.appendChild(E('div', { role: 'alert', style: 'padding:.8rem 1rem;background:#fff0ee;color:#9e2319;border-left:3px solid #c3392c' },
			[ '应用失败。', data.error || '请检查 WAN 接口和整形设置。' ]));
	else if (data.warning || !data.state)
		node.appendChild(E('div', { class: 'alert-message warning', role: 'status' },
			[ data.warning || '暂时无法读取运行状态，正在重试。' ]));
}

return view.extend({
	load() {
		return Promise.all([ readStatus(), uci.load('terry_performance') ]).then(([ status ]) => status);
	},

	render(status) {
		const map = new form.Map('terry_performance');
		const section = map.section(form.NamedSection, 'main', 'settings');
		section.tab('global', '全局设置');
		section.tab('wan', 'WAN 整形');

		const fields = {};
		const choices = (tab, key, title, help, options) => {
			const option = fields[key] = section.taboption(tab, form.ListValue, key, title, help);
			for (const [ value, label ] of Object.entries(options))
				option.value(value, label);
			return option;
		};
		function supportedAlgorithms(data) {
			const available = String(data.available || '').split(/\s+/);
			return Object.keys(algorithms).filter(key => available.includes(key));
		}
		let supported = supportedAlgorithms(status);
		const current = uci.get('terry_performance', 'main', 'congestion') || defaults.congestion;
		const cc = choices('global', 'congestion', 'TCP 拥塞控制',
			'主要影响路由器本机新建的 TCP 连接，包括代理发起的连接。普通转发连接由通信两端控制。', {});
		function setAlgorithms() {
			cc.keylist = [];
			cc.vallist = [];
			cc.readonly = supported.length ? null : true; // null inherits map permissions
			if (!supported.length)
				cc.value(current, '保留原设置，等待获取可用算法');
			else if (!supported.includes(current))
				cc.value('', '原算法不可用，请重新选择');
			for (const key of supported)
				cc.value(key, algorithms[key]);
		}
		setAlgorithms();
		choices('global', 'qdisc', '默认队列',
			'用于新建的默认队列。已有队列和多队列网卡的 mq 根队列会保留。', queues);
		for (const [ key, title, help, limitKey ] of bufferFields) {
			const option = choices('global', key, title, help, { auto: '系统默认' });
			// Existing Core defaults are stored in KiB. Limits use MiB.
			const unit = limitKey ? 1024 : 1;
			for (const mib of bufferSizes)
				option.value(String(mib * unit), mib + ' MiB');
			const saved = uci.get('terry_performance', 'main', key);
			const previous = Number(saved) / unit;
			if (legacySizes.includes(previous))
				option.value(String(saved), previous + ' MiB（原配置）');
			if (limitKey) {
				option.value('max', '跟随上限');
				option.validate = (sid, value) => {
					const limit = fields[limitKey].formvalue(sid);
					if (limit && limit !== 'auto' && value !== 'auto' && value !== 'max' &&
					    Number(value) > Number(limit) * 1024)
						return title + '不能超过对应上限（' + limit + ' MiB）。';
					return true;
				};
			}
		}
		choices('wan', 'shaper', '整形方式',
			'未拨号时自动等待 WAN 上线。请勿与 SQM 同时接管同一接口。关闭时保留下面的速率设置。', shapers);

		for (const [ key, title ] of [ [ 'upload', '上传' ], [ 'download', '下载' ] ]) {
			const rate = fields[key] = section.taboption('wan', form.Value, key, title + '上限（Mbps）',
				'0 表示该方向不限速。' + (key === 'upload' ? '建议从实测上行速率的 90% 开始微调。' : ''));
			rate.validate = (sid, value) => {
				if (!/^(0|[1-9]\d{0,5})$/.test(value) || +value > 100000)
					return '请输入 0 到 100000 之间的整数，不要加前导零。';
				if (fields.shaper.formvalue(sid) !== 'off' && value === '0' &&
				    fields[key === 'upload' ? 'download' : 'upload'].formvalue(sid) === '0')
					return '启用整形时，上传和下载至少有一个方向须大于 0。';
				return true;
			};
		}
		const keys = Object.keys(fields);
		for (const key of keys) {
			fields[key].default = defaults[key];
			fields[key].rmempty = false;
		}

		return map.render().then(formNode => {
			const live = E('div');
			const caption = E('strong', { 'aria-live': 'polite' });
			const cards = presets.map(({ name, values }) => {
				const summary = [ algorithms[values.congestion], queues[values.qdisc] ].join(' + ');
				return E('div', { style: 'min-width:0;line-height:1.6;overflow-wrap:anywhere' }, [
					E('button', {
						type: 'button', class: 'cbi-button',
						style: 'width:100% !important;margin:0 0 .6rem',
						click: () => {
							for (const key of presetKeys)
								fields[key].getUIElement('main').setValue(values[key]);
							map.checkDepends();
							refresh();
						}
					}, [ name ]),
					E('strong', {}, [ summary ]),
					E('div', {}, [ values.shaper === 'off' ? '不限速' : 'CAKE ↑ 110 Mbps' ]),
					E('small', { style: 'opacity:.82' })
				]);
			});
			function updatePresets() {
				cards.forEach((card, i) => {
					const { values, hint } = presets[i];
					const enabled = supported.includes(values.congestion);
					card.firstChild.disabled = !enabled || !!map.readonly;
					card.lastChild.textContent = enabled ? hint : algorithms[values.congestion] + ' 当前不可用';
				});
			}
			function refresh() {
				const match = presets.findIndex(p => presetKeys.every(k => fields[k].formvalue('main') === p.values[k]));
				const dirty = keys.some(k => fields[k].formvalue('main') !== (fields[k].cfgvalue('main') ?? defaults[k]));
				caption.textContent = (dirty ? '待保存方案 · ' : '已保存方案 · ') + (match < 0 ? '自定义' : presets[match].name);
				cards.forEach((card, i) => {
					card.firstChild.setAttribute('aria-pressed', String(i === match));
					card.firstChild.classList.toggle('cbi-button-action', i === match);
				});
			}
			formNode.addEventListener('input', refresh);
			formNode.addEventListener('change', refresh);
			this.handleReset = () => map.reset().then(refresh);
			this.handleSave = () => map.save().then(refresh);
			updatePresets();
			refresh();
			showStatus(live, status);
			poll.add(() => readStatus().then(data => {
				showStatus(live, data);
				if (supported.length) return;
				const available = supportedAlgorithms(data);
				if (!available.length) return;
				// The initial RPC failed. Replace just the read-only widget,
				// without resetting unsaved fields or rebuilding the map.
				const node = cc.getUIElement('main')?.node;
				if (!node) return;
				supported = available;
				setAlgorithms();
				node.replaceWith(cc.renderWidget('main', 0, cc.formvalue('main')));
				updatePresets();
				refresh();
			}), 5);

			return E('div', {}, [
				E('h2', { name: 'content' }, [ '网络性能优化' ]),
				E('div', { class: 'cbi-section' }, [ E('h3', {}, [ '运行状态' ]), live ]),
				E('div', { class: 'cbi-section' }, [
					E('h3', {}, [ '推荐搭配' ]),
					E('div', { class: 'cbi-section-descr' }, [ caption,
						'。切换方案会保留全部缓冲区设置。点击「保存并应用」生效。' ]),
					E('div', { style: grid }, cards),
					E('div', { class: 'cbi-section-descr' }, [
						'整形方案仅限制上传。110 Mbps 是本线路的参考值，其他宽带请按实测上行的 90% 左右调整。'
					])
				]),
				formNode
			]);
		});
	}
});
