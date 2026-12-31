-- Run the real Lua 5.1 repair helper against a memory-only filesystem.
local helper = assert(loadfile("files/usr/libexec/terry-luci-fixes"))
local base = "/usr/lib/lua/luci/"
local bot = "/usr/share/ucode/luci/controller/pushbot.uc"
local dispatch = "/usr/share/ucode/luci/dispatcher.uc"
local stock = "import { connect } from 'ubus';\n\nlet ubus = connect();\nlet uci = cursor();\n" ..
	"dispatch = function(_http, path) {\n\thttp = _http;\n\n\tlet version = determine_version();\n};\n"
local patched = stock:gsub("let ubus = connect%(%);", "let ubus;"):gsub("http = _http;", "http = _http;\n\tubus ??= connect();")
local d, u = base.."controller/oaf_dashboard.lua", base.."controller/oaf_user.lua"
local view, list = base.."view/oaf/dashboard.htm", base.."view/oaf/user_status.htm"
local manager = "/usr/libexec/package-manager-call"
local acl = "/usr/share/rpcd/acl.d/luci-app-package-manager.json"
local packages = "/www/luci-static/resources/view/package-manager.js"
local url = "/usr/share/terry-luci/apk-url.sh"
local fragment = assert(io.open("files"..url, "rb"))
local install = assert(fragment:read("*a"))
fragment:close()
local display = "/www/luci-static/resources/view/nlbw/display.js"
local tools = "/www/luci-static/resources/tools/terryhosts.js"
local plan = "/usr/share/terry-oaf/luci-fixes.json"
local before = "/var/run/terry-luci.before"
local retry = "/usr/share/terry-oaf/luci-fixes.retry"
local id = "1234567890abcdef1234567890abcdef"
local broken = "validate_bark() {\n\tbad\n}\n"
local wan = [[
    lineWan.setOption({
        backgroundColor: 'transparent',
        grid: {
            left: '8%',
            right: '3%',
            top: '15%',
            bottom: '3%',
            containLabel: false
        },
        xAxis:{ type:'category', data:x },
        yAxis:{ type:'value', axisLabel:{formatter:function(v){return formatRate(v);}} },
        series:[{data:up},{data:down}]
    });
]]
local fitted = wan:gsub("left: '8%%'", "left: 8"):gsub("containLabel: false", "containLabel: true")
local function dashboard(chart)
	return [[<div id="line-wan"></div>
<script>
    function fetchActiveUsers() {}
    function renderWanTraffic() { return flow.wan_bytes; }
    var lineWanEl = $('#line-wan')[0];
    var lineWan = lineWanEl ? echarts.init(lineWanEl, null, { renderer: FWX_ECHART_RENDERER }) : null;
]] .. chart .. wan:gsub("lineWan", "historyTraffic") .. "</script>"
end
local fixed = {
	[manager]="solver", [acl]="read ACL", [packages]="upgrades", [display]="aliases",
	[bot] = "validate_bark() {\n\tgood\n}\n",
	[d] = "luci.terry_oaf_rates.dashboard(resp_obj.data) .active(resp_obj.data, limit) " ..
		".names(resp_obj.data.users) luci.terry_oaf_traffic.hourly(resp_obj.data) .history(resp_obj.data)",
	[u] = "luci.terry_oaf_rates.users(resp_obj.data.list) .names({resp_obj.data})",
	[view] = dashboard(fitted),
	[list] = "getAllUsersData(cur_page);\n}, 2000);"
}

local function sandbox()
	local files = {[bot]=fixed[bot], [plan]="plan", [tools]="hosts", [dispatch]=patched, [url]=install,
		["/proc/sys/kernel/random/uuid"]=id.."\n",
		[base.."terry_oaf_rates.lua"]="rates", [base.."terry_oaf_traffic.lua"]="history"}
	local rules = {["pushbot.uc"]={bad="bad", good="good", guard="validate_bark() {"}}
	local hashes, fs, io_mock, outputs = {}, {modes={[manager]=755}, inos={}, reads={}}, {}, {}
	for i, path in ipairs({d, u, view, list, manager, acl, packages, display}) do
		local original = "source"..i
		files[path] = i <= 4 and original or fixed[path]
		local old, new = "a"..i, "b"..i
		hashes[original], hashes[fixed[path]] = old, new
		rules[path:match("[^/]+$")] = {hashes={[old]=new}, optional={}, edits={{original, fixed[path]}}}
	end
	local environment = {io=io_mock, os={exit=function(n) error("exit "..n, 0) end}}
	function environment.os.execute(cmd)
		assert(cmd == "/usr/bin/ucode -cmodule -o /dev/null "..dispatch..".terry-new."..id
			or cmd == "/bin/busybox ash -n "..manager..".terry-new."..id)
		return fs.compile_error and 1 or 0
	end
	local writes = 0
	local function reader(s)
		return {read=function() return s end, close=function() return true end}
	end
	function io_mock.open(path, mode)
		assert(mode == "rb")
		fs.reads[path] = true
		return reader(assert(files[path]))
	end
	function io_mock.popen(cmd)
		local text = assert(files[cmd:match(" ([^ ]+)$")])
		if cmd:match("^/usr/bin/sha256sum ") then return reader((hashes[text] or "00").."  file") end
		assert(cmd:match("^/usr/bin/ucode "))
		return reader(text == fixed[bot] and "ok" or "broken")
	end
	io_mock.stderr = {write=function() end}
	function fs.lstat(p)
		if files[p] then return {uid=0,gid=0,type="reg",size=#files[p],modedec=fs.modes[p] or 644,
			dev=1,ino=fs.inos[p] or 1,mtime=1,ctime=1} end
	end
	function fs.glob(pattern)
		local prefix, names = pattern:sub(1,-2), {}
		for path in pairs(files) do
			if path:sub(1,#prefix) == prefix then names[#names+1] = path end
		end
		local i = 0
		return function() i=i+1; return names[i] end
	end
	function fs.link(src, dst)
		if files[dst] then return nil end
		files[dst] = assert(files[src])
		fs.modes[dst] = fs.modes[src]
		return true
	end
	function fs.rename(src, dst)
		files[dst], files[src] = assert(files[src]), nil
		fs.modes[dst], fs.modes[src] = fs.modes[src], nil
		return true
	end
	function fs.unlink(p) files[p],fs.modes[p] = nil,nil; return true end
	function fs.chmod(p, mode)
		assert(mode == 644 or mode == 755)
		fs.modes[p] = mode
		return true
	end
	local nx = {fs=fs,open_flags=function() return 1 end}
	function nx.open(path, flags, mode)
		if path == plan then
			assert(flags == "r+")
			return {lock=function(_, how) assert(how == "tlock"); return not fs.busy end,
				close=function() return true end}
		end
		assert(mode == 600)
		if files[path] then return nil end
		if path ~= before and path ~= retry then writes = writes + 1 end
		return {write=function(_, s) files[path] = s; return #s end, close=function() return true end,
			sync=function() return not fs.sync_error end}
	end
	function environment.require(name)
		if name == "nixio" then return nx end
		assert(name == "luci.jsonc")
		return {parse=function(text)
			if text == "plan" then return rules end
			local permission = text:match(" list%-upgradable (.*)")
			return {["luci-app-package-manager"]={read={file={[manager.." list-upgradable"]={permission},
				[manager.." list-available-versions"]={text:match(" list%-available%-versions (%w+)")}}}}}
		end}
	end
	function environment.dofile(path)
		assert(path == "/usr/share/terry-oaf/wan-axis.lua" or path == "/usr/share/terry-luci/dispatcher.lua"
			or path == "/usr/share/terry-luci/package-manager.lua")
		return setfenv(assert(loadfile("files"..path)), environment)()
	end
	function environment.print(line) outputs[#outputs+1] = line end
	setmetatable(environment, {__index=_G})
	local function run(option, expected, parent)
		environment.arg = {option, parent}
		setfenv(helper, environment)
		local ok, err = pcall(helper)
		if expected then assert(not ok and err == "exit "..expected, tostring(err)) else assert(ok, err) end
		return writes, table.concat(outputs, "\n")
	end
	return files, run, fs
end

local files, run, fs = sandbox()
files[bot] = broken
assert(run("--check", 1) == 0 and run("--typo", 2) == 0)
assert(run() == 5)
for path, text in pairs(fixed) do assert(files[path] == text) end
assert(run() == 5 and run("--check") == 5)
-- An implementation with another namespace and changed file hashes is valid.
for _, path in ipairs({d, u}) do files[path] = fixed[path]:gsub("luci%.terry_oaf_", "luci.model.oaf.") end
files[base.."model/oaf/rates.lua"], files[base.."model/oaf/traffic.lua"] = "native", "native"
assert(run("--check") == 5)
-- Upstream integrated traffic and names, but retained the clipped WAN axis.
-- The unrelated history grid and package edits must survive the repair.
local extra = "\n<!-- unrelated upstream changes -->"
files[view], fs.modes[view] = dashboard(wan)..extra, 755
assert(run("--check", 1) == 5 and files[view] == dashboard(wan)..extra)
assert(run() == 6 and files[view] == dashboard(fitted)..extra and fs.modes[view] == 755)
assert(run("--check") == 6 and run() == 6)
files[list] = "getAllUsersData(cur_page);\n}, 3000); /* unrelated 2000 */"
assert(run("--check", 1) == 6)

-- An unfamiliar controller must not block a recognisable, independent axis fix.
files, run = sandbox()
files[d], files[view] = "unrecognised controller", dashboard(wan)
assert(run() == 1 and files[view] == dashboard(fitted))
assert(files[d] == "unrecognised controller" and files[u] == "source2" and files[list] == "source4")
assert(run("--check", 1) == 1 and run() == 1)

-- When only the axis is unknown, the integration markers cannot mask the warning.
local function quote_grid(chart)
	return chart:gsub("grid:", '"grid":'):gsub("left:", "'left':"):gsub("containLabel:", '"containLabel":')
end
local quoted = quote_grid(wan)
local quote_fit = dofile("files/usr/share/terry-oaf/wan-axis.lua")
assert(quote_fit(dashboard(quoted)) == dashboard(quote_grid(fitted)))
for _, chart in ipairs({wan..quoted, quoted..wan, wan..wan, wan:gsub("%s+$", "") .. wan, "/*\n"..wan.."*/\n",
	"const example = `\n"..wan.."`;\n", (wan:gsub("grid:", "unknownGrid:")),
	(wan:gsub("left: '8%%'", "left: '15%%'")), (wan:gsub("left:", "left: 4, left:"))}) do
	files, run = sandbox()
	for path, text in pairs(fixed) do files[path] = text end
	files[view] = dashboard(chart)
	assert(run("--check", 1) == 0)
	local count, log = run()
	assert(count == 0 and files[view] == dashboard(chart))
	assert(log:find("OAF WAN axis skipped", 1, true))
end

-- Respect a native fix even if upstream chose another left margin.
files, run = sandbox()
for path, text in pairs(fixed) do files[path] = text end
local upstream = dashboard((fitted:gsub("left: 8", "left: '3%%'")))
files[view] = upstream
assert(run("--check") == 0 and run() == 0 and files[view] == upstream)

files, run = sandbox()
files[bot] = "validate_bark() {\n}\n\tbad\n"
files[base.."terry_oaf_traffic.lua"] = nil
assert(run() == 0) -- out-of-scope validator and missing runtime dependency
files, run = sandbox()
files[view] = "unknown package"
assert(run() == 0)

for _, failure in ipairs({"backup", "edit", "rename", "conflict"}) do
	files, run, fs = sandbox()
	local link, rename = fs.link, fs.rename
	function fs.link(src, dst)
		if src == u and failure == "backup" then return nil end
		if src == list and failure == "edit" then files[view] = "concurrent" end
		return link(src, dst)
	end
	function fs.rename(src, dst)
		if dst == u and failure == "rename" then return nil end
		if dst == u and failure == "conflict" then files[d] = "concurrent"; return nil end
		return rename(src, dst)
	end
	local _, log = run()
	assert(log:find("OAF skipped", 1, true))
	assert(files[d] == (failure == "conflict" and "concurrent" or "source1"))
	assert(files[view] == (failure == "edit" and "concurrent" or "source3"))
	assert(files[u] == "source2" and files[list] == "source4")
	for _, path in ipairs({d, u, view, list}) do
		assert(not files[path..".terry-new."..id])
		if path == d and failure == "conflict" then
			assert(files[path..".terry-before."..id] == "source1" and log:find("rollback needed", 1, true))
		else
			assert(not files[path..".terry-before."..id])
		end
	end
end
local function reinstall()
	local files, run, fs = sandbox()
	for path, text in pairs(fixed) do files[path] = text end
	files[manager], files[acl], files[packages], files[display] = "source5", "source6", "source7", "source8"
	fs.modes[manager] = 644
	return files, run, fs
end

-- APK only supplies the phase. Unrelated transactions don't even read the
-- plan or run any validators, even if an older file needs manual repair.
do
	local f, phase, trace = sandbox()
	phase("pre-commit", 2, "invalid")
	phase("pre-commit", nil, "701")
	assert(f[before] and not f[before]:find("source1", 1, true) and not next(trace.reads))
	f["/usr/bin/unrelated"] = "new"
	assert(phase("post-commit", nil, "701") == 0)
	assert(not f[before] and trace.reads[before] and not trace.reads[plan] and f[d] == "source1")
	phase("pre-commit", nil, "702")
	f[dispatch], f[bot] = stock, broken
	assert(phase("post-commit", nil, "702") == 2)
	assert(f[dispatch] == patched and f[bot] == fixed[bot] and f[d] == "source1")
	assert(not trace.reads[d] and not trace.reads[manager] and not trace.reads[display])
	phase("pre-commit", nil, "703")
	assert(phase("--check", 1) == 2 and f[before])
	trace.inos[view] = 2  -- same-size reinstall within one second
	assert(phase("post-commit", nil, "703") == 6 and not f[before])
	for _, path in ipairs({d, u, view, list}) do assert(f[path] == fixed[path]) end
	phase("pre-commit", nil, "704")
	f[view] = dashboard(wan)
	assert(phase("post-commit", nil, "704") == 7 and f[view] == fixed[view])
end

do
	local f, phase, trace = reinstall()
	phase("pre-commit", nil, "711")
	trace.inos[acl] = 2
	assert(phase("post-commit", nil, "711") == 3 and trace.modes[manager] == 755)
	for _, path in ipairs({manager, acl, packages}) do assert(f[path] == fixed[path]) end
	assert(f[display] == "source8" and not trace.reads[display] and not trace.reads[bot])
	phase("pre-commit", nil, "712")
	trace.inos[tools] = 2
	assert(phase("post-commit", nil, "712") == 4 and f[display] == fixed[display])
	trace.reads = {}
	phase("pre-commit", nil, "713")
	trace.inos[base.."terry_oaf_rates.lua"] = 3
	assert(phase("post-commit", nil, "713") == 4 and trace.reads[d] and not trace.reads[manager])
end

-- If a previous transaction was interrupted, the next pass can clean up
-- verified leftovers. Missing or unrelated snapshots cannot suppress work.
for _, reason in ipairs({"missing", "mismatch", "interrupted", "busy"}) do
	local f, phase, trace = reinstall()
	if reason ~= "missing" then phase("pre-commit", nil, "721") end
	if reason == "busy" then
		trace.inos[manager], trace.busy = 2, true
		assert(phase("post-commit", nil, "721") == 0 and f[before])
		trace.busy = false
	end
	if reason == "interrupted" or reason == "busy" then phase("pre-commit", nil, "722") end
	if reason == "interrupted" then phase("pre-commit", nil, "723") end
	f[acl..".terry-before"] = f[acl]
	assert(phase("post-commit", nil, reason == "interrupted" and "723" or "722") == 4)
	assert(not f[before] and not f[acl..".terry-before"])
	assert(phase("--check") == 4)
end

-- A temporary staging failure gets one chance on the next transaction.
-- Exercise all ten package files; an unrelated group must stay untouched.
for i, path in ipairs({d, u, view, list, manager, acl, packages, display, dispatch, bot}) do
	local f, phase, trace = sandbox()
	for file, text in pairs(fixed) do f[file] = text end
	phase("pre-commit", nil, "731")
	f[path] = i == 9 and stock or i == 10 and broken or "source"..i
	trace.inos[path], trace.sync_error = 2, true
	phase("post-commit", nil, "731")
	assert(f[retry] and not f[before])
	phase("--check", 1)
	assert(f[retry])
	trace.sync_error, trace.reads = false, {}
	phase("pre-commit", nil, "732")
	phase("post-commit", nil, "732")
	assert(not f[retry] and f[path] == (fixed[path] or patched))
	assert(not trace.reads[path == bot and dispatch or bot])
	phase("--check")
end

do
	local f, phase, trace = sandbox()
	phase("pre-commit", nil, "741")
	f[dispatch], f[bot], trace.compile_error = stock, broken, true
	phase("post-commit", nil, "741")
	assert(f[retry] == "ubus\n" and f[bot] == fixed[bot] and f[dispatch] == stock)
	trace.reads = {}
	phase("pre-commit", nil, "742")
	trace.inos[view] = 2
	phase("post-commit", nil, "742")
	assert(trace.reads[dispatch] and not trace.reads[bot] and f[view] == fixed[view])
	assert(not f[retry] and f[dispatch] == stock)
	trace.reads, trace.compile_error = {}, false
	phase("pre-commit", nil, "743")
	phase("post-commit", nil, "743")
	assert(not trace.reads[plan] and f[dispatch] == stock)
	phase("pre-commit", nil, "744")
	f[dispatch] = "unrecognised upstream revision"
	phase("post-commit", nil, "744")
	assert(not f[retry] and f[dispatch] == "unrecognised upstream revision")
end

files, run, fs = reinstall()
fs.busy = true
assert(run() == 0 and run("--check", 1) == 0)
fs.busy = false
assert(run() == 4 and run("--check") == 4 and run() == 4)
for path, text in pairs(fixed) do
	assert(files[path] == text)
	assert(fs.lstat(path).modedec == (path == manager and 755 or 644))
end
fs.modes[manager] = 644
assert(run("--check", 1) == 4 and run() == 5 and fs.modes[manager] == 755)

files, run, fs = reinstall()
files[acl] = "unreviewed ACL"
local _, log = run()
assert(log:find("unrecognized file", 1, true))
assert(files[acl] == "unreviewed ACL" and files[manager] == "source5" and files[packages] == "source7")
assert(files[display] == fixed[display]) -- separate package still repaired
files[tools], files[display] = nil, "source8"
assert(run() == 1 and files[display] == "source8")

-- An APK with a native plan uses entirely different hashes from this image.
-- Apply just the URL fix and never modify the view or authorize new actions.
do
	local source = [[#!/bin/sh
	list-available-versions)
		if [ "$ipkg_bin" = "apk" ]; then
			$ipkg_bin query --fields all --format json --available --all-matches \* 2>/dev/null
		fi
	;;
	list-upgradable)
		if [ $ipkg_bin = "apk" ]; then
		json_init
		plan=$(LC_ALL=C apk --no-progress --simulate upgrade --no-self-upgrade 2>&1)
		json_add_int code $?
		json_add_string stdout "$plan"
		json_dump
		else
			$ipkg_bin list-upgradable
		fi
	;;
	install|update|upgrade|remove)
			if flock -x 200; then
				pkmcmd="$cmd $action $@"
				$cmd $action "$@" </dev/null >/tmp/ipkg.out 2>/tmp/ipkg.err
				code=$?
				stdout=$(cat /tmp/ipkg.out)
			fi
	;;
]]
	local js = [[fs.exec_direct('helper', ['list-upgradable'], 'json');
	fs.exec_direct('helper', ['list-available-versions']);
	function parseApkUpgradable(plan, problems, providers) { if (plan.code !== problems.errors) return null; }
	'broken-script'; 'broken-files'; 'broken-xattr'; updateApkStatus(data[3], versions.providers); verifyApkUpgrade(res, argv);
	languages.splice(0, languages.length, 'en');
	const candidates = installcmd === 'upgrade' && L.hasSystemFeature('apk') ? packages.upgradable : packages.available.pkgs;
	packages.broken.has(pkgname); current.version === packages.upgradable[name].version; delete changes[name];]]
	files, run, fs = reinstall()
	files[display], files[manager], files[packages], files[acl] = fixed[display], source, js, " list-upgradable write"
	assert(run() == 0 and files[manager] == source)
	files[acl] = " list-upgradable exec"
	assert(run() == 0 and files[manager] == source)
	files[acl] = " list-available-versions exec list-upgradable exec"
	assert(run("--check", 1) == 0 and run() == 1 and run("--check") == 1)
	assert(files[manager]:find(install, 1, true) and files[packages] == js and files[acl] == " list-available-versions exec list-upgradable exec")
	assert(fs.modes[manager] == 755 and run() == 1)
	files[manager], files[packages] = source, js:gsub("verifyApkUpgrade", "unknown")
	assert(run() == 1 and files[manager] == source)
end

-- Simulate an interrupted rename and a mix of legacy and unique leftovers.
files, run, fs = reinstall()
local suffix = "."..string.rep("f", 32)
files[manager], fs.modes[manager] = fixed[manager], 755
files[manager..".terry-before"..suffix] = "source5"
files[acl..".terry-new"], files[acl..".terry-before"] = fixed[acl], "source6"
files[packages..".terry-before"..suffix] = "unrelated local edit"
files[bot..".terry-before"] = broken
files[display..".terry-new.unsafe"] = fixed[display]
assert(run("--check", 1) == 0 and files[acl..".terry-new"] == fixed[acl])
assert(run() == 3 and run("--check") == 3)
assert(not files[manager..".terry-before"..suffix] and not files[bot..".terry-before"])
assert(not files[acl..".terry-new"] and not files[acl..".terry-before"])
assert(files[packages..".terry-before"..suffix] == "unrelated local edit")
assert(files[display..".terry-new.unsafe"] == fixed[display])

files, run, fs = reinstall()
fs.sync_error = true
run()
assert(files[manager] == "source5" and files[display] == "source8" and fs.modes[manager] == 644)
fs.sync_error = false
local rename = fs.rename
function fs.rename(src, dst)
	if dst == packages then return nil end
	return rename(src, dst)
end
run()
assert(files[manager] == "source5" and files[acl] == "source6" and fs.modes[manager] == 644)
assert(files[packages] == "source7" and files[display] == fixed[display])
-- Reinstallation, syntax failure, interrupted repair and a future native fix.
files, run, fs = sandbox()
for path, text in pairs(fixed) do files[path] = text end
files[dispatch], fs.modes[dispatch] = stock, 755
assert(run("--check", 1) == 0 and files[dispatch] == stock)
fs.compile_error = true
local _, errors = run()
assert(errors:find("failed compilation", 1, true) and files[dispatch] == stock)
fs.compile_error = false
files[dispatch..".terry-before"..suffix] = stock
assert(run() == 2 and files[dispatch] == patched and fs.modes[dispatch] == 755)
assert(not files[dispatch..".terry-before"..suffix] and run() == 2 and run("--check") == 2)
local native = patched:gsub("http = _http;\n\tubus %?%?= connect%(%);", "ubus ??= connect();\n\thttp = _http;")
files[dispatch] = native
assert(run() == 2 and run("--check") == 2 and files[dispatch] == native)
for _, unknown in ipairs({stock..stock, "/*\n"..stock.."*/", stock:gsub("http = _http;", "unknown();"),
	stock .. "\nubus ??= connect();", (stock:gsub("let ubus =", "const ubus ="))}) do
	files[dispatch] = unknown
	assert(run("--check", 1) == 2 and run() == 2 and files[dispatch] == unknown)
end
files[bot] = broken
assert(run() == 3 and files[bot] == fixed[bot])
print("PASS: LuCI repair checks, dispatcher, interrupted upgrades, concurrent changes and rollback")
