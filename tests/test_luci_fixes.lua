-- Run the real Lua 5.1 repair helper against a memory-only filesystem.
local helper = assert(loadfile("files/usr/libexec/terry-luci-fixes"))
local base = "/usr/lib/lua/luci/"
local bot = "/usr/share/ucode/luci/controller/pushbot.uc"
local d, u = base.."controller/oaf_dashboard.lua", base.."controller/oaf_user.lua"
local view, list = base.."view/oaf/dashboard.htm", base.."view/oaf/user_status.htm"
local broken = "validate_bark() {\n\tbad\n}\n"
local fixed = {
	[bot] = "validate_bark() {\n\tgood\n}\n",
	[d] = "luci.terry_oaf_rates.dashboard(resp_obj.data) .active(resp_obj.data, limit) " ..
		".names(resp_obj.data.users) luci.terry_oaf_traffic.hourly(resp_obj.data) .history(resp_obj.data)",
	[u] = "luci.terry_oaf_rates.users(resp_obj.data.list) .names({resp_obj.data})",
	[view] = 'id="line-wan" function fetchActiveUsers() flow.wan_bytes function renderWanTraffic(',
	[list] = "getAllUsersData(cur_page);\n}, 2000);"
}

local function sandbox()
	local files = {[bot]=fixed[bot], ["/usr/share/terry-oaf/luci-fixes.json"]="plan",
		[base.."terry_oaf_rates.lua"]="rates", [base.."terry_oaf_traffic.lua"]="history"}
	local rules = {["pushbot.uc"]={bad="bad", good="good", guard="validate_bark() {"}}
	local hashes, fs, io_mock, outputs = {}, {}, {}, {}
	for i, path in ipairs({d, u, view, list}) do
		files[path] = "source"..i
		local old, new = "a"..i, "b"..i
		hashes[files[path]], hashes[fixed[path]] = old, new
		rules[path:match("[^/]+$")] = {hashes={[old]=new}, optional={}, edits={{files[path], fixed[path]}}}
	end
	local environment = {io=io_mock, os={exit=function(n) error("exit "..n, 0) end}}
	local writes = 0
	local function reader(s)
		return {read=function() return s end, close=function() return true end}
	end
	function io_mock.open(path, mode)
		assert(mode == "rb")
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
		if files[p] then return {uid=0,gid=0,type="reg",size=#files[p]} end
	end
	function fs.link(src, dst)
		if files[dst] then return nil end
		files[dst] = assert(files[src])
		return true
	end
	function fs.rename(src, dst)
		files[dst], files[src] = assert(files[src]), nil
		return true
	end
	function fs.unlink(p) files[p] = nil end
	function fs.chmod(_, mode) return mode == 420 end
	local nx = {fs=fs,open_flags=function() return 1 end}
	function nx.open(path)
		if files[path] then return nil end
		writes = writes + 1
		return {write=function(_, s) files[path] = s; return #s end, close=function() return true end}
	end
	function environment.require(name)
		if name == "nixio" then return nx end
		assert(name == "luci.jsonc")
		return {parse=function() return rules end}
	end
	function environment.print(line) outputs[#outputs+1] = line end
	setmetatable(environment, {__index=_G})
	local function run(option, expected)
		environment.arg = {option}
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
files[list] = "getAllUsersData(cur_page);\n}, 3000); /* unrelated 2000 */"
assert(run("--check", 1) == 5)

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
		assert(not files[path..".terry-new"])
		if path == d and failure == "conflict" then
			assert(files[path..".terry-before"] == "source1" and log:find("rollback needed", 1, true))
		else
			assert(not files[path..".terry-before"])
		end
	end
end
print("PASS: LuCI repair checks, upgrade compatibility, concurrent changes and rollback")
