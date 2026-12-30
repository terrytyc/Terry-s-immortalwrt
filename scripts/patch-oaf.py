#!/usr/bin/env python3
"""Patch the final OAF LuCI files, including prebuilt APK installs and package reuse."""

import argparse
import re
from pathlib import Path

from luci_fixes import POLL_INIT, RESIZE_ALL, RESIZE_CHANGED, fit_wan_axis, prepare, upstream_ready
from luci_patch_files import PatchSet

VIEWS = "usr/lib/lua/luci/view/oaf/"
CONTROLLERS = "usr/lib/lua/luci/controller/"
MARK = "luci.terry_oaf_rates"
TRAFFIC = "luci.terry_oaf_traffic"
RATE = """function formatRate(bytesPerSec) {
    var value = Math.max(0, Number(bytesPerSec) || 0);
    if (value >= 1024 * 1024) return (value / (1024 * 1024)).toFixed(2) + ' MB/s';
    if (value >= 1024) return (value / 1024).toFixed(2) + ' KB/s';
    return Math.round(value) + ' B/s';
}"""


def change(text, old, new):
    if text.count(old) != 1:
        raise ValueError("Unexpected OAF layout near " + old[:70])
    return text.replace(old, new)


def format_rate(text):
    pattern = r"^([ \t]*)function formatRate\(bytesPerSec\) \{.*?^\1\}"

    def replace(m):
        return m[1] + RATE.replace("\n", "\n" + m[1])

    text, count = re.subn(pattern, replace, text, flags=re.M | re.S)
    if count != 1:
        raise ValueError("Unexpected OAF rate formatter")
    return text


def patch_dashboard(text):
    # v7.0.2 ships the WAN chart and update logic but comments out its HTML.
    title = '            <div class="card full">\n                <h3 id="traffic-title">'
    text = change(text, "            <!--\n" + title, title)
    history = '            <div class="card full" id="history-traffic-card">'
    text = change(text, "            -->\n" + history, history)
    # Newer upstream builds already render this name as a text node.
    if ".addClass('traffic-rank-name').attr('title', rawName).text(rawName)" not in text:
        text = change(text, "return displayName + '<br/>' +", "return escapeHtml(displayName) + '<br/>' +")
    # Keep reports on the original cadence. Active clients must update even
    # when the application/host animation blocks the historical charts.
    start = """        new XHR().get('<%=url("admin/services/oaf/api/dashboard/get_active_users")%>?count=8'"""
    text = change(text, "\n\n" + start, "\n    }\n\n    function fetchActiveUsers(){\n" + start)
    text = change(text, "    fetchDashboardCommon();\n    fetchDashboardData();",
                  "    fetchDashboardCommon();\n    fetchActiveUsers();\n    fetchDashboardData();")
    text = change(text, "        fetchDashboardCommon();\n    }, 3000);",
                  "        fetchDashboardCommon();\n        fetchActiveUsers();\n    }, 2000);")
    return format_rate(text)


def tune_dashboard(text):
    """Only replace the known polling loop. Leave the history scale and POSTs alone."""
    helper = Path(__file__).with_name("oaf-dashboard.js").read_text(encoding="utf-8")
    if "function syncDashboardPolling()" in text:
        # A reused installation can contain the first, today-only poller.
        old = """    function pollDashboardReports(initial) {
        fetchDashboardData();
        fetchAllAppTypeStats();
        if (!initial && !wanFlow && currentTrafficStatsType === 'today')
            fetchHistoryTrafficData(currentTrafficStatsType);
    }"""
        if old not in text:
            return text
        start = helper.index("    function pollDashboardReports(")
        end = helper.index("\n    }", start) + len("\n    }")
        return change(text, old, helper[start:end])
    old = """    fetchDashboardCommon();
    fetchActiveUsers();
    fetchDashboardData();
    fetchAllAppTypeStats();
    initAppStatsCustomSwitch();
    initTrafficStatsCustomSwitch();
    bindTopStatNav();

    setInterval(function(){
        fetchDashboardCommon();
        fetchActiveUsers();
    }, 2000);

    setTimeout(function(){
        setInterval(function(){
            fetchDashboardData();
            fetchAllAppTypeStats();
            if (!wanFlow && currentTrafficStatsType === 'today') {
                fetchHistoryTrafficData(currentTrafficStatsType);
            }
        }, 3000);
    }, 1500);"""
    text = change(text, old, POLL_INIT)
    # Define the pending map ahead of even the first request.
    anchor = "    function fetchDashboardCommon(){"
    text = change(text, anchor, helper.rstrip() + "\n\n" + anchor)
    for name in ("fetchDashboardCommon", "fetchDashboardData", "fetchActiveUsers", "fetchHistoryTrafficData",
                 "fetchAppTypeStats", "fetchAllAppTypeStats"):
        start = text.index("    function " + name + "(")
        end = text.index("\n    }", start)
        old = text[start:end]
        new, count = re.subn(r"new XHR\(\)\.get\(([^,\n]+), null, function\(x, data\)",
                             r"dashboardGet(\1, function(x, data)", old)
        if count != 1:
            raise ValueError("Unexpected OAF request in " + name)
        text = change(text, old, new)
    # Both known templates have exactly one live update and a separate sample/demo function.
    start = text.index("    function updateInterfaceTraffic(")
    end = text.index("\n    }", start)
    old = text[start:end]
    text = change(text, old, change(old, "calculateYAxisInterval(maxValue)", "wanRateInterval(maxValue)"))
    return change(text, RESIZE_ALL, RESIZE_CHANGED)


def patch_list(text):
    text = change(text, '\t\t\t\t\tconsole.log("get user data");\n', '')
    text = change(text, 'getAllUsersData(cur_page);\n\t\t\t\t}, 3000);',
                  'getAllUsersData(cur_page);\n\t\t\t\t}, 2000);')
    return format_rate(text)


def patch_history_renderer(text):
    # With a leading gap ECharts 4.9 emits an invalid SVG area path ("Z M ...").
    # Keep gaps and isolated samples, and redraw only this chart without transitions.
    from luci_fixes import HISTORY_INIT, HISTORY_CANVAS
    text = change(text, HISTORY_INIT, HISTORY_CANVAS)
    return change(text, "        historyTraffic.setOption({",
                  "        historyTraffic.setOption({\n            animation: false,")


def patch_traffic(text):
    text = patch_history_renderer(text)
    text = change(text, '<span class="stat-label"><%:Today Traffic%></span>',
                  '<span class="stat-label" id="mini-traffic-label"><%:Today Traffic%></span>')
    title = '                <div id="history-traffic-chart" class="chart-container"></div>'
    text = change(text, title, '                <div id="traffic-source" style="font-size:12px;opacity:.8;margin-bottom:6px"></div>\n' + title)
    text = change(text, """        if(sys.flow) {
            var todayUp = parseInt(sys.flow.today_up) || 0; // KB
            var todayDown = parseInt(sys.flow.today_down) || 0; // KB
            var totalFlowKB = todayUp + todayDown;
            $('#mini-traffic').text(formatTraffic(totalFlowKB * 1024));
        }""", """        if (sys.flow) {
            updateTodayTraffic(sys.flow);
            wanFlow = typeof sys.flow.wan_bytes === 'number' ? sys.flow : null;
            if (wanFlow) renderWanTraffic();
        }""")
    marker = "    function fetchHistoryTrafficData(type){"
    text = change(text, marker, """    var wanFlow = null, trafficHistory = null;
    var historyDay = '', historyRetryAt = 0, historyRequest = 0;

    function renderWanTraffic(fromRequest) {
        if (currentTrafficStatsType === 'today') {
            updateHistoryTrafficChart(wanFlow, 'today');
            return;
        }
        var today = wanFlow.date_str;
        if (!fromRequest && Date.now() >= historyRetryAt &&
            (!trafficHistory || historyDay !== today || trafficHistory.wan_fallback)) {
            fetchHistoryTrafficData('days30');
        }
        // Keep the current snapshot visible during a rollover or a missing native day.
        var history = trafficHistory || {}, days = Object.create(null);
        var cutoff = Date.parse(today) - 29 * 86400000;
        (history.list || []).forEach(function(item) {
            if (item && item.date_str < today && Date.parse(item.date_str) >= cutoff)
                days[item.date_str] = item;
        });
        days[today] = wanFlow;
        history.list = Object.keys(days).sort().map(function(date) { return days[date]; });
        history.wan_start = wanFlow.wan_start;
        history.wan_paused = wanFlow.wan_paused;
        updateHistoryTrafficChart(history, 'days30');
    }

    function updateTodayTraffic(flow) {
        var wan = typeof flow.wan_bytes === 'number';
        var bytes = wan ? flow.wan_bytes : ((Number(flow.today_up) || 0) + (Number(flow.today_down) || 0)) * 1024;
        $('#mini-traffic-label').text(_TodayTraffic + (wan ? ' · WAN' : ' · OAF'));
        $('#mini-traffic').text(formatTraffic(bytes, wan));
    }

""" + marker)
    # A lost callback must not permanently block updates. Ignore late responses
    # superseded by a retry, and bound retries even if OAF itself is unavailable.
    text = change(text, marker, marker + """
        var request, requestedDay = wanFlow && wanFlow.date_str;
        if (type === 'days30') {
            if (Date.now() < historyRetryAt) return;
            historyRetryAt = Date.now() + 30000;
            request = ++historyRequest;
        }""")
    text = change(text, "                    updateHistoryTrafficChart(json, type);",
                  """                    if (type !== currentTrafficStatsType) return;
                    if (type === 'days30') {
                        if (request !== historyRequest || !json || !Array.isArray(json.list)) return;
                        if (json.wan_fallback && trafficHistory && wanFlow)
                            json.list = trafficHistory.list.concat(json.list);
                        trafficHistory = json;
                        historyDay = requestedDay || (wanFlow && wanFlow.date_str);
                        if (!json.wan_fallback) historyRetryAt = 0;
                    }
                    if (wanFlow) renderWanTraffic(true);
                    else updateHistoryTrafficChart(json, type);""")
    text = change(text, "    fetchDashboardData();\n    fetchHistoryTrafficData(currentTrafficStatsType);",
                  "    fetchDashboardData();")
    text = change(text, "            if (currentTrafficStatsType === 'today') {",
                  "            if (!wanFlow && currentTrafficStatsType === 'today') {")
    text = change(text, """        currentTrafficStatsType = $(this).val() || 'today';
        fetchHistoryTrafficData(currentTrafficStatsType);""",
                  """        currentTrafficStatsType = $(this).val() || 'today';
        if (wanFlow) renderWanTraffic();
        else fetchHistoryTrafficData(currentTrafficStatsType);""")
    text = change(text, "        var labelInterval = 0;\n\n        if (type === 'days30') {",
                  """        var labelInterval = 0;
        var start = data && data.wan_start;
        var source = start ? 'WAN · ' + start + ' 起' : 'OAF';
        if (data && data.wan_paused) source += ' · 采样暂停';
        $('#traffic-source').text(type === 'days30' ? '今日 ' + source + ' · 各日来源见图表提示' : source);

        if (type === 'days30') {""")
    text = change(text, """                upData.push(upBytes);
                downData.push(downBytes);
                list.push({
                    date_str: hourLabel,""", """                var missing = start && (!hourMap[hour] || hour < parseInt(start, 10));
                upData.push(missing ? null : upBytes);
                downData.push(missing ? null : downBytes);
                list.push({
                    missing: missing,
                    date_str: hourLabel,""")
    text = change(text, """                    return label + '<br/>' +
                           _Upstream + ': ' + formatTraffic(up) + '<br/>' +""",
                  """                    var origin = type === 'days30' ? (item.wan_start ? 'WAN · ' + item.wan_start + ' 起' : 'OAF') : source;
                    if (item.missing) return label + ' · WAN · 未采样';
                    return label + ' · ' + origin + '<br/>' +
                           _Upstream + ': ' + formatTraffic(up) + '<br/>' +""")
    # Avoid lines extending to fictitious zeros before sampling or in future hours.
    symbol = "showSymbol: type === 'days30',"
    if text.count(symbol) != 2:
        raise ValueError("Unexpected OAF traffic chart")
    text = text.replace(symbol, "showSymbol: type === 'days30' || !!start,")
    text = change(text, "function formatTraffic(bytes) {", "function formatTraffic(bytes, precise) {")
    text = change(text, "        if (val >= 100) {",
                  "        if (precise) return val.toFixed(2) + unit;\n        if (val >= 100) {")
    for expr in ("up", "down", "item.total_bytes || (up + down)"):
        text = change(text, f"formatTraffic({expr})", f"formatTraffic({expr}, true)")
    return text


def hook(text, name, call, module=MARK):
    start = text.index("function " + name + "(")
    end = text.index("\nend", start)
    body = text[start:end]
    if name == "get_history_traffic_stats":
        # An unavailable native history must not hide the independent WAN archive.
        body = change(body, '''\tlocal resp_obj = utl.ubus("fwx", "common", req_obj)

\tif resp_obj and resp_obj.code == 2000 and resp_obj.data then
\t\tluci.http.write_json(resp_obj.data)
\telse
\t\tluci.http.write_json({
\t\t\tdays = req_obj.data.days,
\t\t\ttotal_up_bytes = 0,
\t\t\ttotal_down_bytes = 0,
\t\t\ttotal_bytes = 0,
\t\t\tlist = {}
\t\t})
\tend''', f'''\tlocal ok, resp_obj = pcall(utl.ubus, "fwx", "common", req_obj)
\tif not ok or type(resp_obj) ~= "table" or resp_obj.code ~= 2000 or type(resp_obj.data) ~= "table" then
\t\tresp_obj = {{data = {{list = {{}}, wan_fallback = true}}}}
\tend
\tresp_obj.data.days = req_obj.data.days
\trequire("{module}").{call}
\tluci.http.write_json(resp_obj.data)''')
        return text[:start] + body + text[end:]
    if name == "get_active_users":
        # OAF limits the number of returned clients before we can re-sort by LAN rates.
        marker = 'local resp_obj = utl.ubus("fwx", "common", req_obj)'
        body = change(body, marker, 'local limit = math.max(1, math.min(100, math.floor(req_obj.data.count)))\n'
                      '\treq_obj.data.count = 100\n\t' + marker)
    payload = "{data = resp_obj.data}" if name == "get_all_users" else "resp_obj.data"
    marker = f"\t\tluci.http.write_json({payload})"
    body = change(body, marker, f'\t\trequire("{module}").{call}\n' + marker)
    return text[:start] + body + text[end:]


def patch(root, install_hook=False):
    dashboard = root / (VIEWS + "dashboard.htm")
    users = root / (VIEWS + "user_status.htm")
    ctrl = root / (CONTROLLERS + "oaf_dashboard.lua")
    user = root / (CONTROLLERS + "oaf_user.lua")
    files = PatchSet(root)
    data = {path: files.read_text(path) for path in (dashboard, users, ctrl, user)}
    original = data.copy()
    native = upstream_ready(root, data[ctrl], data[user], data[dashboard], data[users], files=files)
    markers = [MARK in data[ctrl], MARK in data[user], "function fetchActiveUsers()" in data[dashboard],
               "toFixed(2) + ' KB/s'" in data[users]]
    base = all(markers) and data[ctrl].count(MARK) == 3 and data[user].count(MARK) == 2
    if native or (base and data[ctrl].count(TRAFFIC) == 2 and 'id="traffic-source"' in data[dashboard]):
        data[dashboard] = fit_wan_axis(data[dashboard])
        if not native and "function calculateYAxisInterval(max)" in data[dashboard]:
            data[dashboard] = tune_dashboard(data[dashboard])
        if install_hook:
            prepare(files, root, {}, {} if native else data, reuse=not native)
        if data[dashboard] != original[dashboard]:
            files.write(dashboard, data[dashboard])
        files.commit()
        return
    if (any(markers) and not base) or TRAFFIC in data[ctrl] or 'id="traffic-source"' in data[dashboard]:
        raise ValueError("Partially patched OAF installation")
    if not base:
        data[dashboard] = patch_dashboard(data[dashboard])
        data[users] = patch_list(data[users])
        data[ctrl] = hook(data[ctrl], "get_dashboard_common", "dashboard(resp_obj.data)")
        data[ctrl] = hook(data[ctrl], "get_active_users", "active(resp_obj.data, limit)")
        data[ctrl] = hook(data[ctrl], "get_daily_top_users", "names(resp_obj.data.users)")
        data[user] = hook(data[user], "get_user_basic_info", "names({resp_obj.data})")
        data[user] = hook(data[user], "get_all_users", "users(resp_obj.data.list)")
    data[dashboard] = tune_dashboard(fit_wan_axis(patch_traffic(data[dashboard])))
    data[ctrl] = hook(data[ctrl], "get_global_traffic_stats", "hourly(resp_obj.data)", TRAFFIC)
    data[ctrl] = hook(data[ctrl], "get_history_traffic_stats", "history(resp_obj.data)", TRAFFIC)
    if install_hook:
        prepare(files, root, original, data)
    for path, payload in data.items():
        files.write(path, payload)
    files.commit()


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    parser.add_argument("--install-hook", action="store_true")
    args = parser.parse_args()
    patch(args.root, args.install_hook)
