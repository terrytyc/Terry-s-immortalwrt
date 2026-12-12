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
	assert.match(read('controller/' + name + '.lua'), /require\s*\(?\s*['"]luci\.terry_oaf_rates['"]/);
assert.match(read('controller/oaf_user.lua'), /\.names\(\{resp_obj\.data\}\)/);
assert.match(read('controller/oaf_dashboard.lua'), /\.names\(resp_obj\.data\.users\)/);
assert.match(users, /list_display_name = nickname \|\| hostname/);

const markup = dashboard.replace(/<!--[\s\S]*?-->/g, '');
for (const id of ['line-wan', 'wan-up-rate', 'wan-down-rate'])
	assert.ok(markup.includes('id="' + id + '"'), 'Missing visible WAN element ' + id);
assert.match(source(dashboard, 'updateInterfaceTraffic'), /updateWanRealtimeRate\(lastUp, lastDown\)/);
assert.match(source(dashboard, 'fetchDashboardCommon'), /\/dashboard\/get_dashboard_common/);
assert.match(source(dashboard, 'fetchActiveUsers'), /\/dashboard\/get_active_users/);
assert.match(timers(dashboard), /\bfetchDashboardCommon\b/);
assert.match(timers(dashboard), /\bfetchActiveUsers\b/);
assert.match(timers(users), /getAllUsersData\(\s*cur_page\s*\)/);
assert.match(source(users, 'getAllUsersData'), /\/get_all_users.*page:\s*page,\s*page_size:\s*page_size/);
const pages = [];
vm.runInNewContext(source(users, 'goToPage') + '\ngoToPage(2); goToPage(2); goToPage(4);',
	{ cur_page: 1, total_page: 3, getAllUsersData: page => pages.push(page) }, { timeout: 1000 });
assert.deepEqual(pages, [2]);
console.log('OAF rate formatting, two-second polling, pagination and Lua integration passed');
