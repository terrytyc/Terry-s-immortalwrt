'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

// Exercise exactly the same script in the offline checks and the installed dashboard.
function checkPolling(script) {
	const timersInUse = new Map(), pending = [], seen = [];
	const ctx = {
		document: { hidden: false }, wanFlow: null, currentTrafficStatsType: 'today', historyRetryAt: 30000,
		setInterval(fn, delay) { assert.ok(!timersInUse.has(delay)); timersInUse.set(delay, fn); return delay; },
		clearInterval(id) { timersInUse.delete(id); },
		XMLHttpRequest: class {
			open(method, url, async) { assert.equal(method, 'GET'); assert.ok(async); this.url = url; }
			setRequestHeader() {}
			send() { assert.equal(this.timeout, 10000); pending.push(this); }
			abort() { this.aborted = true; this.onloadend(); }
		}
	};
	for (const name of ['fetchDashboardCommon', 'fetchActiveUsers', 'fetchDashboardData', 'fetchAllAppTypeStats', 'fetchHistoryTrafficData'])
		ctx[name] = () => ctx.dashboardGet(name, (_, data) => seen.push(data));
	vm.runInNewContext(script, ctx, { timeout: 1000 });
	ctx.syncDashboardPolling();
	assert.equal(timersInUse.size, 2);
	assert.equal(pending.length, 4);
	timersInUse.get(2000)();
	assert.equal(pending.length, 4, 'no duplicate request while waiting');
	pending[0].status = 0; pending[0].onloadend();
	timersInUse.get(2000)();
	assert.equal(pending.length, 5, 'timeout frees the endpoint');
	ctx.document.hidden = true;
	ctx.syncDashboardPolling();
	assert.equal(timersInUse.size, 0);
	assert.ok(pending.slice(1).every(x => x.aborted));
	ctx.pollLiveDashboard();
	assert.equal(pending.length, 5);
	ctx.document.hidden = false;
	ctx.syncDashboardPolling();
	ctx.syncDashboardPolling();
	assert.equal(pending.length, 9, 'resume refreshes only once');
	function reply(xhr, data) { xhr.status = 200; xhr.responseText = data; xhr.onloadend(); }
	reply(pending[4], 'stale');
	reply(pending[5], 'new');
	assert.deepEqual(seen, ['new']);
	for (const unit of [1, 1024, 1024 ** 2, 1024 ** 3]) {
		let last = 0;
		for (const peak of [0, 1, 5, 6, 7, 9.9, 10, 11, 12, 13, 64, 1000, 1024]) {
			const max = ctx.wanRateInterval(peak * unit) * 6;
			assert.ok(max > 0 && max >= last && max >= peak * unit);
			last = max;
		}
		assert.equal(ctx.wanRateInterval(9.9 * unit), ctx.wanRateInterval(10 * unit));
		assert.equal(ctx.wanRateInterval(10 * unit) * 6, 12 * unit);
	}
}

if (require.main === module) {
	checkPolling(fs.readFileSync(path.join(__dirname, '../scripts/oaf-dashboard.js'), 'utf8'));
	console.log('OAF endpoint isolation, visibility, retry and WAN scaling passed');
}
module.exports = checkPolling;
