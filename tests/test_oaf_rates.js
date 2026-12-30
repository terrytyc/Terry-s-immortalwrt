'use strict';
const assert = require('node:assert/strict');
const fs = require('node:fs');
const path = require('node:path');
const vm = require('node:vm');

const root = process.argv[2];
assert.ok(root, 'Usage: node test_oaf_rates.js <root>');
const read = file => fs.readFileSync(path.join(root, 'usr/lib/lua/luci', file), 'utf8');
const dashboard = read('view/oaf/dashboard.htm');
const users = read('view/oaf/user_status.htm');

// LuCI templates mix Lua and JS. Extract the actual function through its matching indent.
function source(page, name) {
	const match = page.match(new RegExp('^([ \\t]*)function ' + name + '\\([^)]*\\)\\s*\\{[\\s\\S]*?^\\1\\}', 'm'));
	assert.ok(match, 'Missing function ' + name);
	return match[0];
}

function timers(page) {
	return Array.from(page.matchAll(/setInterval\(\s*(function\s*\(\)\s*\{[^{}]*\}|\w+)\s*,\s*2000\s*\)/g), m => m[1]).join('\n');
}

for (const page of [dashboard, users]) {
	const rates = vm.runInNewContext(source(page, 'formatRate') +
		'\n[2.9 * 1024 ** 2, 1.25 * 1024, 0].map(formatRate)', {}, { timeout: 1000 });
	assert.deepEqual(Array.from(rates), ['2.90 MB/s', '1.25 KB/s', '0 B/s']);
}
for (const name of ['oaf_dashboard', 'oaf_user'])
	assert.match(read('controller/' + name + '.lua'), /require\s*\(?\s*['"]luci\.(?:terry_oaf_rates|model\.oaf\.rates)['"]/);
assert.match(read('controller/oaf_user.lua'), /\.names\(\{resp_obj\.data\}\)/);
assert.match(read('controller/oaf_dashboard.lua'), /\.names\(resp_obj\.data\.users\)/);
assert.match(users, /list_display_name = nickname \|\| hostname/);

const markup = dashboard.replace(/<!--[\s\S]*?-->/g, '');
// Inspect the live rate grid, not the separate historical and ranking charts.
const wanCalls = markup.match(/\blineWan\s*\.\s*setOption\s*\(\s*\{[\s\S]*?\}\s*\)\s*;/g) || [];
const wanGrids = wanCalls.flatMap(call => call.match(/(?:\bgrid|"grid"|'grid')\s*:\s*\{[^{}]+\}/g) || []);
assert.equal(wanGrids.length, 1, 'Expected one WAN grid');
assert.match(wanGrids[0], /(?:\bcontainLabel|"containLabel"|'containLabel')\s*:\s*true\b/, 'WAN rate labels must fit on narrow screens');
assert.match(markup, /historyTraffic\s*=\s*echarts\.init\(\$\('#history-traffic-chart'\)\[0\], null, \{ renderer: 'canvas' \}\)/);
for (const id of ['line-wan', 'wan-up-rate', 'wan-down-rate', 'mini-traffic', 'mini-traffic-label'])
	assert.ok(markup.includes('id="' + id + '"'), 'Missing visible WAN element ' + id);
assert.match(source(dashboard, 'updateInterfaceTraffic'), /updateWanRealtimeRate\(lastUp, lastDown\)/);
assert.match(source(dashboard, 'fetchDashboardCommon'), /\/dashboard\/get_dashboard_common/);
assert.match(source(dashboard, 'fetchActiveUsers'), /\/dashboard\/get_active_users/);
const controller = read('controller/oaf_dashboard.lua');
const improved = dashboard.includes('function syncDashboardPolling()');
if (!controller.includes('luci.model.oaf.rates')) assert.ok(improved, 'Missing optimized dashboard poller');
if (improved) {
	assert.match(timers(dashboard), /\bpollLiveDashboard\b/);
	assert.match(source(dashboard, 'pollLiveDashboard'), /\bfetchDashboardCommon\b/);
	assert.match(source(dashboard, 'pollLiveDashboard'), /\bfetchActiveUsers\b/);
	assert.match(source(dashboard, 'updateInterfaceTraffic'), /wanRateInterval\(maxValue\)/);
	for (const name of ['fetchDashboardCommon', 'fetchActiveUsers', 'fetchDashboardData',
		'fetchHistoryTrafficData', 'fetchAppTypeStats', 'fetchAllAppTypeStats'])
		assert.match(source(dashboard, name), /\bdashboardGet\(/);
	require('./test_oaf_polling.js')(dashboard.slice(dashboard.indexOf('var dashboardPending ='),
		dashboard.indexOf('function fetchDashboardCommon()')));
	const box = { clientWidth: 320, clientHeight: 180 };
	let changes = 0;
	const charts = { pieApp: null, historyTraffic: null, barUserTraffic: null,
		lineWan: { isDisposed: () => false, getDom: () => box, getWidth: () => 320,
			getHeight: () => 180, resize() { changes++; } } };
	vm.runInNewContext(source(dashboard, 'resizeDashboardCharts'), charts, { timeout: 1000 });
	charts.resizeDashboardCharts();
	assert.equal(changes, 0);
	box.clientWidth = 375;
	charts.resizeDashboardCharts();
	assert.equal(changes, 1);
} else {
	assert.match(timers(dashboard), /\bfetchDashboardCommon\b/);
	assert.match(timers(dashboard), /\bfetchActiveUsers\b/);
}
assert.match(timers(users), /getAllUsersData\(\s*cur_page\s*\)/);
assert.match(source(users, 'getAllUsersData'), /\/get_all_users.*page:\s*page,\s*page_size:\s*page_size/);
const pages = [];
vm.runInNewContext(source(users, 'goToPage') + '\ngoToPage(2); goToPage(2); goToPage(4);',
	{ cur_page: 1, total_page: 3, getAllUsersData: page => pages.push(page) }, { timeout: 1000 });
assert.deepEqual(pages, [2]);

for (const [api, hook] of [['global', 'hourly'], ['history', 'history']]) {
	const body = controller.match(new RegExp('^function get_' + api + '_traffic_stats\\(\\)[\\s\\S]*?^end', 'm'));
	assert.ok(body && body[0].includes('.' + hook + '(resp_obj.data)'), 'Missing OAF ' + api + ' traffic hook');
}
assert.match(source(dashboard, 'updateDashboardData'), /\bupdateTodayTraffic\(/);

// Keep exact byte values visible at the formatting boundary, before UI rounding.
const text = {};
const ui = {
	wanFlow: null, nativeHistoryRequested: false, trafficHistory: null,
	currentTrafficStatsType: 'today', renderWanTraffic() {}, fetchHistoryTrafficData() {},
	_Today: 'Today',
	$: id => ({ text(value) { text[id] = value; return this; } }),
	formatTraffic: bytes => bytes + ' B', _TodayTraffic: 'Today', _Upstream: 'Up', _Downstream: 'Down', _Total: 'Total',
	userTrafficUpColor: '', userTrafficDownColor: '', axisLabelColor: '', splitLineDashedColor: '',
	tooltipBg: '', tooltipText: '', axis: {}, calculateYAxisInterval: () => 1024, resizeDashboardCharts() {},
	historyTraffic: { setOption(option) { ui.chart = option; } }
};
vm.runInNewContext(source(dashboard, 'updateTodayTraffic') + '\n' +
	source(dashboard, 'updateHistoryTrafficChart'), ui, { timeout: 1000 });

const legacy = { today_up: '2', today_down: '3' };
for (const [flow, bytes, origin] of [[legacy, 5120, 'OAF'], [{ ...legacy, wan_bytes: 1027 }, 1027, 'WAN'],
	[{ ...legacy, wan_bytes: 0 }, 0, 'WAN']]) {
	ui.updateTodayTraffic(flow);
	assert.equal(text['#mini-traffic'], bytes + ' B');
	assert.ok(text['#mini-traffic-label'].includes(origin), 'Wrong daily total source');
}

const tip = index => ui.chart.tooltip.formatter([{ dataIndex: index }]);
const day = { date_str: '2026-01-01', up_bytes: 11, down_bytes: 23 };
ui.updateHistoryTrafficChart({ list: [day, { ...day, date_str: '2026-01-02', wan_start: '01:05:12' }] }, 'days30');
assert.match(tip(0), /OAF/);
assert.match(tip(1), /WAN/);
assert.match(tip(1), /34 B/);
for (const [meta, origin] of [[{}, 'OAF'], [{ wan_start: '01:05:12' }, 'WAN']]) {
	ui.updateHistoryTrafficChart({ ...meta, hourly_traffic: [{ hour: 7, traffic: { up_bytes: 17, down_bytes: 29 } }] }, 'today');
	assert.equal(ui.chart.series[0].data.length, 24);
	assert.deepEqual(Array.from(ui.chart.series, s => s.data[7]), [17, 29]);
	assert.ok(tip(7).includes(origin), 'Wrong hourly traffic source');
	assert.match(tip(7), /46 B/);
	if (meta.wan_start) {
		assert.equal(ui.chart.series[0].data[0], null);
		assert.equal(ui.chart.series[1].data[8], null);
		assert.ok(ui.chart.series[0].showSymbol);
	}
}
// Leading, interior and future gaps must stay empty. A measured zero is valid.
ui.updateHistoryTrafficChart({ wan_start: '01:19:26', hourly_traffic: [
	{ hour: 2, traffic: { up_bytes: 12, down_bytes: 25 } },
	{ hour: 1, traffic: { up_bytes: 0, down_bytes: 40 } },
	{ hour: 4, traffic: { up_bytes: 9, down_bytes: 30 } }
] }, 'today');
assert.equal(ui.chart.animation, false);
for (const series of ui.chart.series) {
	assert.equal(series.type, 'line');
	assert.ok(!series.connectNulls);
	assert.equal(series.data.length, 24);
}
assert.deepEqual(Array.from(ui.chart.series[0].data).slice(0, 6), [null, 0, 12, null, 9, null]);
assert.deepEqual(Array.from(ui.chart.series[1].data).slice(0, 6), [null, 40, 25, null, 30, null]);
const flow = { date_str: '2026-01-02', wan_bytes: 46, wan_start: '01:05:12', up_bytes: 17, down_bytes: 29 };
const requests = [];
Object.assign(ui, {
	wanFlow: flow, currentTrafficStatsType: 'days30', fetchHistoryTrafficData: type => requests.push(type),
	historyDay: flow.date_str, historyRequest: 0, historyRetryAt: 0,
	trafficHistory: { list: [day, { date_str: flow.date_str, up_bytes: 0, down_bytes: 0 }] }
});
vm.runInNewContext(source(dashboard, 'renderWanTraffic'), ui, { timeout: 1000 });
ui.renderWanTraffic();
assert.deepEqual(Array.from(ui.chart.series, s => s.data[1]), [17, 29]);
assert.match(tip(1), /WAN/);
if (controller.includes('luci.model.oaf.rates')) {
	// Native OAF owns its rollover logic.
	ui.wanFlow = { ...flow, date_str: '2026-01-03' };
	ui.renderWanTraffic();
	assert.deepEqual(requests, ['days30']);
	assert.equal(ui.trafficHistory, null);
} else {
	assert.match(controller, /wan_fallback = true/);
	let now = 1000;
	ui.Date = { now: () => now, parse: Date.parse };
	ui.dashboardGet = (url, callback) => new ui.XHR().get(url, null, callback);
	ui.XHR = function() {
		this.get = (url, _, callback) => {
			assert.match(url, /get_history_traffic_stats.*days=30/);
			requests.push(data => callback(null, data));
		};
	};
	vm.runInNewContext(source(dashboard, 'fetchHistoryTrafficData'), ui, { timeout: 1000 });
	ui.wanFlow = { ...flow, date_str: '2026-01-03' };
	ui.renderWanTraffic();
	ui.renderWanTraffic();
	assert.equal(requests.length, 1, 'rollover requests only one refresh');
	assert.deepEqual(Array.from(ui.chart.series[0].data), [11, 17, 17]);
	requests.shift()({ list: [day] });
	ui.renderWanTraffic();
	assert.equal(requests.length, 0, 'missing native today must not cause a request loop');
	assert.deepEqual(Array.from(ui.chart.series[0].data), [11, 17]);
	ui.trafficHistory = null;
	ui.renderWanTraffic();
	requests.shift()({ list: [] });
	ui.renderWanTraffic();
	assert.deepEqual(Array.from(ui.chart.series[0].data), [17]);
	assert.equal(requests.length, 0);
	ui.wanFlow = { ...flow, date_str: '2026-01-04' };
	ui.renderWanTraffic();
	const lost = requests.shift();
	now += 29000;
	ui.renderWanTraffic();
	assert.equal(requests.length, 0);
	now += 1000;
	ui.renderWanTraffic();
	requests.shift()({ wan_fallback: true, list: [day, day] });
	lost({ list: [] });
	ui.renderWanTraffic();
	assert.deepEqual(Array.from(ui.chart.series[0].data), [11, 17, 17]);
	assert.equal(requests.length, 0, 'fallback is rate limited');
	now += 30000;
	ui.renderWanTraffic();
	requests.shift()({ list: [day, { ...flow, date_str: '2026-01-03' }] });
	now += 60000;
	ui.renderWanTraffic();
	assert.equal(requests.length, 0, 'native success stops retries');
}
const format = vm.runInNewContext(source(dashboard, 'formatTraffic') + '\nformatTraffic', {}, { timeout: 1000 });
assert.equal(format(123.75 * 1024 ** 3, true), '123.75 GB');
console.log('OAF rates, polling, pagination, Lua integration, daily totals and chart sources passed');
