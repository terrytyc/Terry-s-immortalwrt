'use strict';
// Exercise the installed LuCI WAN chart and its bundled ECharts, offline.
const assert = require('node:assert/strict');
const { execFileSync } = require('node:child_process');
const fs = require('node:fs');
const os = require('node:os');
const path = require('node:path');
const { pathToFileURL } = require('node:url');

const root = process.argv[2];
assert(root, 'Usage: node test_oaf_mobile.js <installed-root>');
const page = fs.readFileSync(path.join(root, 'usr/lib/lua/luci/view/oaf/dashboard.htm'), 'utf8');
const library = path.join(root, 'www/luci-static/resources/oaf/echarts.min.js');
assert.match(page, /\bsrc\s*=\s*['"]<%=\s*resource\s*%>\/oaf\/echarts\.min\.js[?'"]/);

function extract(pattern) {
	const found = page.match(pattern);
	assert(found, 'Missing OAF chart code ' + pattern);
	return found[0];
}
const layout = extract(/<style>[\s\S]*?<\/style>/) +
	'<div class="dash"><div><div class="main-grid"><div class="card full">' +
	extract(/<div id="line-wan"[^>]*><\/div>/) + '</div></div></div></div>';
const enhanced = /\bfunction (?:wanRateInterval|syncDashboardPolling)\s*\(/.test(page);
const functions = ['formatRate', 'calculateYAxisInterval', 'updateInterfaceTraffic'];
if (enhanced) functions.push('wanRateInterval');
const chart = [
	extract(/var TRAFFIC_SAMPLE_POINTS\s*=[^;]+;\s*var FWX_ECHART_RENDERER\s*=[^;]+;/),
	extract(/var lineWanEl\s*=[^;]+;\s*var lineWan\s*=[^;]+;/),
	extract(/function getCSSVariable\([\s\S]*?var axis\s*=\s*\{[\s\S]*?\n\s*\};/),
	extract(/^([ \t]*)var x\s*=\s*\[\],\s*up\s*=\s*\[\][\s\S]*?lineWan\.setOption\([\s\S]*?^\1\}/m),
	...functions.map(name =>
		extract(new RegExp('^([ \\t]*)function ' + name + '\\([^)]*\\)\\s*\\{[\\s\\S]*?^\\1\\}', 'm')))
].join('\n');

// Runs inside Chromium. Resizing the same frame tests reflow and live updates
// without relying on the host browser's minimum window size.
function check() {
	for (const width of [320, 375, 430, 320]) {
		frame.width = width;
		lineWan.resize();
		const box = lineWanEl.getBoundingClientRect();
		if (box.width < 150 || box.left < 0 || box.right > width || lineWan.getWidth() !== lineWanEl.clientWidth)
			throw Error(width + 'px: chart does not fit viewport');
		for (const peak of [800, 768 * 1024, Math.floor(9.9 * 1024 ** 2), 10 * 1024 ** 2, 128 * 1024 ** 2, 1024 ** 3]) {
			updateInterfaceTraffic({ interface: currentInterface, traffic: [{ up: 0, down: peak }] });
			const option = lineWan.getOption();
			const top = option.yAxis[0].max;
			if (typeof wanRateInterval === 'function' &&
				(option.yAxis[0].interval !== wanRateInterval(peak) || top !== 6 * wanRateInterval(peak)))
				throw Error(width + 'px: live chart ignored wanRateInterval for ' + peak + ' B/s');
			const ticks = Array.from(lineWanEl.querySelectorAll('svg text')).filter(t => /B\/s$/.test(t.textContent));
			if (!(top >= peak) || option.series[1].data.at(-1) !== peak ||
				ticks.length < 2 || !ticks.some(t => t.textContent === formatRate(top)))
				throw Error(width + 'px: missing refreshed scale for ' + peak + ' B/s');
			for (const tick of ticks) {
				const r = tick.getBoundingClientRect();
				if (!r.width || r.left < box.left || r.right > box.right)
					throw Error(width + 'px: clipped ' + tick.textContent + ' at x=' + (r.left - box.left));
			}
		}
	}
	lineWan.dispose();
}

const script = `
try {
	const frame = document.querySelector('iframe');
	frame.contentDocument.body.innerHTML = ${JSON.stringify(layout)};
	const $ = selector => frame.contentDocument.querySelectorAll(selector);
	const currentInterface = 'pppoe-wan', _Upstream = '上行', _Downstream = '下行';
	function updateWanRealtimeRate() {}
	${chart}
	(${check})();
	document.querySelector('pre').textContent = 'PASS';
} catch (error) {
	document.querySelector('pre').textContent = error.message;
}`;
const tmp = fs.mkdtempSync(path.join(fs.realpathSync(os.tmpdir()), 'oaf-mobile-'));
try {
	const html = path.join(tmp, 'check.html');
	fs.copyFileSync(library, path.join(tmp, 'echarts.js'));
	fs.writeFileSync(path.join(tmp, 'check.js'), script);
	fs.writeFileSync(html, `<!doctype html><meta charset="utf-8">
<meta http-equiv="Content-Security-Policy" content="default-src 'none'; script-src 'self'; style-src 'unsafe-inline'">
<iframe width="320" height="640"></iframe><pre>did not run</pre>
<script src="echarts.js"></script><script src="check.js"></script>`);
	const dom = execFileSync(process.env.CHROME_BIN || 'google-chrome', [
		'--headless', '--disable-background-networking', '--disable-extensions', '--no-first-run',
		'--user-data-dir=' + path.join(tmp, 'profile'), '--dump-dom', pathToFileURL(html).href
	], { encoding: 'utf8', timeout: 30000, windowsHide: true, stdio: ['ignore', 'pipe', 'pipe'] });
	const result = dom.match(/<pre>(.*?)<\/pre>/)?.[1];
	assert.equal(result, 'PASS', 'OAF mobile: ' + (result || 'browser returned no result'));
	console.log('OAF WAN traffic labels fit after redraw at 320, 375 and 430 px');
} finally {
	assert.equal(fs.realpathSync(tmp), tmp);
	fs.rmSync(tmp, { recursive: true, force: true, maxRetries: 3 });
}
