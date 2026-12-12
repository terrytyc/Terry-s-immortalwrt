'use strict';
'require view';
'require fs';
'require rpc';
'require poll';
'require tools.terryhosts as terryhosts';

const getLeases = rpc.declare({
	object: 'luci-rpc', method: 'getDHCPLeases', params: [ 'family' ], expect: { dhcp_leases: [] }
});

function activeLease(lease) {
	return lease.expires === false || lease.expires > 0;
}

function leaseText(row) {
	if (row.expires === false || (!row.leased && row.permanent))
		return '永久';
	if (!row.leased)
		return '—';
	const seconds = Math.floor(row.expires);
	const days = Math.floor(seconds / 86400);
	const clock = [Math.floor(seconds / 3600) % 24, Math.floor(seconds / 60) % 60, seconds % 60]
		.map(v => String(v).padStart(2, '0')).join(':');
	return (days ? days + ' 天 ' : '') + clock;
}

// Only neighbors create rows. A lease, a reservation or a permanent ARP entry
// alone does not establish that a device is currently reachable.
function merge(neighbors, bindings, leases) {
	const byMac = new Map();
	const active = new Map();
	for (const lease of leases) {
		if (activeLease(lease))
			active.set(terryhosts.normalize(lease.macaddr) + '/' + lease.ipaddr, lease);
	}
	for (const n of neighbors) {
		const mac = terryhosts.normalize(n.lladdr);
		const state = [].concat(n.state || []);
		if (n.dev !== 'br-lan' || !mac || !n.dst ||
		    !state.some(s => ['REACHABLE', 'STALE', 'DELAY', 'PROBE', 'PERMANENT'].includes(s)))
			continue;
		const binding = bindings.get(mac);
		const row = byMac.get(mac) || {
			mac, ips: [], name: binding?.name || '', expected: binding?.ip || '',
			permanent: !!binding?.permanent,
			bound: !!binding, leased: false, status: '静态邻居'
		};
		if (!row.ips.includes(n.dst))
			row.ips.push(n.dst);
		if (state.includes('REACHABLE')) {
			row.status = '可达';
		}
		else if (!state.includes('PERMANENT') && row.status !== '可达')
			row.status = '待确认';
		const lease = active.get(mac + '/' + n.dst);
		if (lease) {
			if (!row.leased || n.dst === row.expected)
				row.expires = lease.expires;
			row.leased = true;
			row.name = row.name || terryhosts.hostname(lease.hostname);
		}
		byMac.set(mac, row);
	}
	const compare = (a, b) => a.localeCompare(b, 'en', { numeric: true });
	const rows = Array.from(byMac.values());
	for (const row of rows) {
		row.ips.sort(compare);
		row.mismatch = !!row.expected && !row.ips.includes(row.expected);
	}
	return rows.sort((a, b) => compare(a.ips[0], b.ips[0]));
}

return view.extend({
	render() {
		const summary = E('p', { 'class': 'cbi-section-descr' }, _('正在读取局域网设备…'));
		const query = E('input', { 'class': 'cbi-input-text', type: 'search',
			placeholder: _('搜索名称、IP 或 MAC'), 'aria-label': _('搜索设备') });
		const table = E('table', { 'class': 'table' }, [
			E('tr', { 'class': 'tr table-titles' }, ['设备名称', '当前 IPv4', 'MAC 地址', 'DHCP 绑定', '剩余租约', '邻居状态']
				.map(title => E('th', { 'class': 'th left' }, _(title))))
		]);
		let rows = [];
		const redraw = () => {
			const term = query.value.toLowerCase().trim();
			const visible = rows.filter(r =>
				[r.name, r.mac, r.expected, ...r.ips].join(' ').toLowerCase().includes(term));
			const cell = text => E('span', {}, [document.createTextNode(text)]);
			cbi_update_table(table, visible.map(r => [
				cell(r.name || '—'), cell(r.ips.join(', ')), cell(r.mac.toUpperCase()),
				r.mismatch ? E('span', { 'class': 'label warning' }, [cell(r.expected + ' · 不一致')])
					: cell(r.expected || (r.bound ? '已绑定' : '—')),
				E('span', { title: !r.leased && r.permanent ? _('永久绑定，当前没有活动租约') : '' }, leaseText(r)),
				cell(r.status)
			]), E('em', {}, term ? _('没有匹配的设备') : _('没有局域网邻居记录')));
		};
		query.addEventListener('input', redraw);
		const refresh = async () => {
			try {
				const [result, bindings, leases] = await Promise.all([
					fs.exec('/sbin/ip', ['-4', '-j', 'neigh', 'show']),
					terryhosts.reservations(), getLeases(4)
				]);
				if (result.code !== 0)
					throw new Error('读取邻居表失败');
				rows = merge(JSON.parse(result.stdout), bindings, leases);
				redraw();
				const count = key => rows.filter(r => r[key]).length;
				summary.textContent = 'br-lan · ' + rows.length + ' 台设备 · ' + count('bound') +
					' 台有绑定 · ' + (rows.length - count('leased')) + ' 台无租约 · ' +
					count('mismatch') + ' 台地址不一致 · ' + new Date().toLocaleTimeString() + ' 更新';
			} catch (e) {
				summary.textContent = _('本次刷新失败，5 秒后重试。') + ' ' + e.message;
			}
		};
		poll.add(refresh, 5);
		return E('div', {}, [
			E('h2', {}, _('在线设备')), summary,
			E('div', { 'class': 'cbi-section' }, [
				E('p', {}, [query]), table,
				E('p', { 'class': 'cbi-section-descr' },
					_('名称优先使用 DHCP 静态绑定。永久表示无限租期或永久绑定，横线表示没有租约。待确认和静态邻居均不代表当前可达。'))
			])
		]);
	},
	handleSave: null, handleSaveApply: null, handleReset: null
});
