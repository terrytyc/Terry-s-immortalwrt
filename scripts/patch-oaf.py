#!/usr/bin/env python3
"""Patch the final OAF LuCI files, including prebuilt APK installs and package reuse."""

import argparse
import re
from pathlib import Path

VIEWS = "usr/lib/lua/luci/view/oaf/"
CONTROLLERS = "usr/lib/lua/luci/controller/"
MARK = "luci.terry_oaf_rates"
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


def patch_list(text):
    text = change(text, '\t\t\t\t\tconsole.log("get user data");\n', '')
    text = change(text, 'getAllUsersData(cur_page);\n\t\t\t\t}, 3000);',
                  'getAllUsersData(cur_page);\n\t\t\t\t}, 2000);')
    return format_rate(text)


def hook(text, name, call):
    start = text.index("function " + name + "(")
    end = text.index("\nend", start)
    body = text[start:end]
    if name == "get_active_users":
        # OAF limits the number of returned clients before we can re-sort by LAN rates.
        marker = 'local resp_obj = utl.ubus("fwx", "common", req_obj)'
        body = change(body, marker, 'local limit = math.max(1, math.min(100, math.floor(req_obj.data.count)))\n'
                      '\treq_obj.data.count = 100\n\t' + marker)
    payload = "{data = resp_obj.data}" if name == "get_all_users" else "resp_obj.data"
    marker = f"\t\tluci.http.write_json({payload})"
    body = change(body, marker, f'\t\trequire("{MARK}").{call}\n' + marker)
    return text[:start] + body + text[end:]


def patch(root):
    dashboard = root / (VIEWS + "dashboard.htm")
    users = root / (VIEWS + "user_status.htm")
    ctrl = root / (CONTROLLERS + "oaf_dashboard.lua")
    user = root / (CONTROLLERS + "oaf_user.lua")
    data = {path: path.read_text(encoding="utf-8") for path in (dashboard, users, ctrl, user)}
    markers = [MARK in data[ctrl], MARK in data[user], "function fetchActiveUsers()" in data[dashboard],
               "toFixed(2) + ' KB/s'" in data[users]]
    if all(markers) and data[ctrl].count(MARK) == 3 and data[user].count(MARK) == 2:
        return
    if any(markers):
        raise ValueError("Partially patched OAF installation")
    data[dashboard] = patch_dashboard(data[dashboard])
    data[users] = patch_list(data[users])
    data[ctrl] = hook(data[ctrl], "get_dashboard_common", "dashboard(resp_obj.data)")
    data[ctrl] = hook(data[ctrl], "get_active_users", "active(resp_obj.data, limit)")
    data[ctrl] = hook(data[ctrl], "get_daily_top_users", "names(resp_obj.data.users)")
    data[user] = hook(data[user], "get_user_basic_info", "names({resp_obj.data})")
    data[user] = hook(data[user], "get_all_users", "users(resp_obj.data.list)")
    for path, payload in data.items():
        path.write_text(payload, encoding="utf-8", newline="\n")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    patch(parser.parse_args().root)
