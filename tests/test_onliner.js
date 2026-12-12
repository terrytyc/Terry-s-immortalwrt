'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const root = path.join(__dirname, '../files/www/luci-static/resources');
const read = name => fs.readFileSync(path.join(root, name), 'utf8');
const base = { extend: object => object };
const upper = 'AA:BB:CC:11:22:33';
const lower = upper.toLowerCase();
const other = 'cc:dd:ee:12:34:56';
const fixed = '12:34:56:aa:bb:cc';

function testNeighborStatus(merge) {
	const lastSeen = new Map();
	const snapshot = (now, ...states) => merge(states.map((state, i) => ({
		lladdr: i ? lower : upper, dev: 'br-lan', dst: '192.168.1.' + (6 + i), state: [state]
	})), new Map(), [], lastSeen, now).map(row => row.status);

	for (const state of ['STALE', 'DELAY', 'PERMANENT'])
		assert.deepEqual(snapshot(0, state), ['空闲']);
	assert.deepEqual(snapshot(0, 'PROBE'), ['探测中']);
	for (const states of [['PROBE', 'STALE'], ['STALE', 'PROBE']])
		assert.deepEqual(snapshot(0, ...states), ['探测中']);

	assert.deepEqual(snapshot(0, 'PROBE', 'REACHABLE'), ['在线']);
	assert.equal(lastSeen.get(lower), 0);
	assert.deepEqual(snapshot(125000, 'STALE'), ['在线']);
	assert.deepEqual(snapshot(300000, 'PROBE'), ['在线']);
	assert.deepEqual(snapshot(300001, 'PROBE'), ['探测中']);
	assert.deepEqual(snapshot(300002, 'DELAY'), ['空闲']);

	assert.deepEqual(snapshot(310000, 'REACHABLE'), ['在线']);
	assert.deepEqual(snapshot(605000, 'REACHABLE', 'PROBE'), ['在线']);
	assert.equal(lastSeen.get(lower), 605000);
	assert.deepEqual(snapshot(905000, 'DELAY'), ['在线']);
	assert.deepEqual(snapshot(905001, 'STALE'), ['空闲']);

	let now = 910000;
	for (const invalid of [[], ['FAILED'], ['INCOMPLETE']]) {
		assert.deepEqual(snapshot(now++, 'REACHABLE'), ['在线']);
		assert.deepEqual(snapshot(now++, ...invalid), []);
		assert.equal(lastSeen.size, 0);
		assert.deepEqual(snapshot(now++, 'STALE'), ['空闲']);
	}
}

async function run() {
	const fixture = process.argv.includes('--live') ? JSON.parse(fs.readFileSync(0, 'utf8')) : {
		hosts: {
			host1: { name: 'NAS <1>', mac: [upper, '12:34:56:78:90:11'], ip: '192.168.1.5', leasetime: 'infinite' },
			host2: { name: '交换机', mac: fixed.replace(/:/g, '-'), ip: '192.168.1.4', leasetime: 'infinite' },
			host3: { name: '停用', mac: other, disabled: '1' }
		},
		leases: [
			{ macaddr: lower, ipaddr: '192.168.1.6', hostname: 'wrong', expires: 600 },
			{ macaddr: other, ipaddr: '192.168.1.101', hostname: 'laptop', expires: 500 }
		],
		neighbors: [
			{ lladdr: lower, dst: '192.168.1.6', dev: 'br-lan', state: ['REACHABLE'] },
			{ lladdr: fixed, dst: '192.168.1.4', dev: 'br-lan', state: ['STALE'] },
			{ lladdr: other, dst: '192.168.1.101', dev: 'br-lan', state: ['DELAY'] },
			{ lladdr: lower, dst: '192.168.1.7', dev: 'br-lan', state: ['PROBE'] },
			{ lladdr: lower, dst: '192.168.1.8', dev: 'br-lan', state: ['FAILED'] },
			{ lladdr: other, dst: '10.0.0.1', dev: 'eth0', state: ['REACHABLE'] }
		]
	};
	const rpc = { declare: ({method}) => async () => method === 'get' ? fixture.hosts : fixture.leases };
	const lib = new Function('baseclass', 'rpc', read('tools/terryhosts.js'))(base, rpc);
	const aliases = await lib.reservations();
	const { merge, leaseText } = new Function('view', 'rpc', 'terryhosts',
		read('view/status/terry-onliner.js').replace('return view.extend({',
			'return {merge,leaseText}; view.extend({'))(base, rpc, lib);
	const rows = merge(fixture.neighbors, aliases, fixture.leases);
	const bound = rows.filter(row => row.bound);
	assert.ok(bound.every(row => !aliases.get(row.mac).name || row.name === aliases.get(row.mac).name));
	console.log({ devices: rows.length, bound: bound.length, named: rows.filter(r => r.name).length,
		noLease: rows.filter(r => !r.leased).length, permanent: rows.filter(r => leaseText(r) === '永久').length,
		timers: rows.filter(r => leaseText(r).includes(':')).length, mismatchedIP: rows.filter(r => r.mismatch).length });
	if (!process.argv.includes('--live')) {
		assert.equal(aliases.size, 3);
		assert.deepEqual(rows.map(r => r.name), ['交换机', 'NAS <1>', 'laptop']);
		assert.equal(rows[0].leased, false);
		assert.equal(leaseText(rows[0]), '永久');
		assert.equal(leaseText(rows[1]), '00:10:00');
		assert.equal(leaseText({ leased: true, expires: false }), '永久');
		assert.equal(leaseText({ leased: true, expires: 86401 }), '1 天 00:00:01');
		assert.equal(leaseText({ leased: false }), '—');
		assert.deepEqual(rows.map(r => r.status), ['空闲', '在线', '空闲']);
		assert.equal(rows[1].mismatch, true);
		testNeighborStatus(merge);
		assert.deepEqual(rows[1].ips, ['192.168.1.6', '192.168.1.7']);
		assert.equal(merge([], aliases, fixture.leases).length, 0);
		assert.equal(aliases.get(fixed).ip, '192.168.1.4');
		assert.doesNotMatch(read('view/status/terry-onliner.js'), /showModal|\.callSet\(|E\('button'/);
	}
}
run().catch(err => { console.error(err); process.exitCode = 1; });
