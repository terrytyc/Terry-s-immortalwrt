-- WAN byte counters for the OAF dashboard. Never alter the native OAF database.
local json = require "luci.jsonc"
local M = {}
local memory = "/var/run/terry-oaf-traffic.json"
local disk = "/etc/terry-oaf-traffic.json"

local function load_state(path)
	local f = io.open(path)
	if not f then return end
	local raw = f:read("*a")
	f:close()
	if not raw then return end
	local ok, state = pcall(json.parse, raw)
	if not ok or type(state) ~= "table" or state.version ~= 1 or type(state.days) ~= "table" then return end
	local last = state.last
	if type(last) ~= "table" or type(last.up) ~= "number" or type(last.down) ~= "number"
		or type(last.time) ~= "number" then return end
	if last.uptime ~= nil and (type(last.uptime) ~= "number" or last.uptime < 0) then return end
	for key, day in pairs(state.days) do
		if type(key) ~= "string" or type(day) ~= "table" or type(day.hours) ~= "table"
			or type(day.up_bytes) ~= "number" or type(day.down_bytes) ~= "number"
			or type(day.start) ~= "string" or not day.start:match("^%d%d:%d%d:%d%d$") then return end
		for hour, h in pairs(day.hours) do
			if type(h) ~= "table" or type(h.up_bytes) ~= "number" or type(h.down_bytes) ~= "number" then return end
			-- Old snapshots kept the original start after a clock correction.
			-- Only the hour of the earlier sample is known in these files.
			if type(hour) == "string" and hour:match("^%d%d$") and hour < day.start:sub(1, 2) then
				day.start = hour .. ":00:00"
			end
		end
	end
	return state
end

function M.load()
	return load_state(memory) or load_state(disk) or {version=1, days={}}
end

local function save(path, raw)
	local f = io.open(path .. ".new", "w")
	if not f then return false end
	local ok = f:write(raw)
	local closed = f:close()
	return ok and closed and os.rename(path .. ".new", path)
end

-- Runtime files are per-boot. Compare monotonic sampling times within a
-- boot, falling back to wall time for old snapshots without uptime.
local function disk_newer(checkpoint, runtime, boot)
	if not checkpoint then return false end
	if not runtime then return true end
	local a, b = checkpoint.last, runtime.last
	if a.boot ~= b.boot then return boot ~= nil and a.boot == boot end
	if a.uptime and b.uptime then return a.uptime > b.uptime end
	return a.time > b.time
end

-- Only the sampler needs to check both copies. Republish a recovered
-- checkpoint even if the WAN is offline and no new sample is available.
function M.resume(boot)
	local runtime, checkpoint = load_state(memory), load_state(disk)
	if disk_newer(checkpoint, runtime, boot) then
		if boot and checkpoint.last.boot == boot then save(memory, json.stringify(checkpoint)) end
		return checkpoint
	end
	return runtime or {version=1, days={}}
end

function M.flush()
	local state = load_state(memory)
	if not state then return end
	-- A runtime snapshot write may have failed before a successful checkpoint.
	local checkpoint = load_state(disk)
	if disk_newer(checkpoint, state) then return true end
	return save(disk, json.stringify(state))
end

local function date(t)
	return os.date("%Y-%m-%d", t)
end

local function add(state, t, up, down)
	local key, start = date(t), os.date("%H:%M:%S", t)
	local hour = start:sub(1, 2)
	local day = state.days[key]
	if not day then
		day = {start=start, hours={}, up_bytes=0, down_bytes=0}
		state.days[key] = day
		local oldest = date(t - 29 * 86400)
		for k in pairs(state.days) do
			if k < oldest then state.days[k] = nil end
		end
	elseif start < day.start then
		-- Keep measured hours visible when the clock moves backwards.
		day.start = start
	end
	local h = day.hours[hour] or {up_bytes=0, down_bytes=0}
	h.up_bytes, h.down_bytes = h.up_bytes + up, h.down_bytes + down
	day.hours[hour] = h
	day.up_bytes, day.down_bytes = day.up_bytes + up, day.down_bytes + down
end

-- Baseline the first reading. A service restart on the same boot can resume
-- from the last raw reading. Never subtract across counter resets or redials.
function M.update(state, wan, t, boot)
	local old = state.last
	local up, down = 0, 0
	local same = old and boot and old.boot == boot and old.name == wan.name and old.idx == wan.idx
	if same then
		up = math.max(0, wan.upload - old.up)
		down = math.max(0, wan.download - old.down)
	elseif old and boot and old.boot == boot and old.name == wan.name and wan.name:match("^pppoe%-") then
		-- A newly created PPPoE interface starts at zero.
		up, down = wan.upload, wan.download
	end
	local start = t
	local boundary = t - tonumber(os.date("%M", t)) * 60 - tonumber(os.date("%S", t))
	if same and old.time < boundary and t - old.time <= 60 then
		-- Share a sample crossing the hour (including midnight), conserving bytes.
		local frac = (boundary - old.time) / (t - old.time)
		local a, b = math.floor(up * frac), math.floor(down * frac)
		add(state, boundary - 1, a, b)
		start = boundary
		up, down = up - a, down - b
	elseif old and date(old.time) ~= date(t) and (t < old.time or t - old.time > 60) then
		-- A long gap across days also makes a new PPPoE interface's initial
		-- counters ambiguous. Start a fresh baseline regardless of ifindex.
		up, down = 0, 0
	end
	local first = not state.days[date(t)]
	add(state, start, up, down)
	state.last = {boot=boot, name=wan.name, idx=wan.idx, up=wan.upload, down=wan.download, time=t}
	return first or not same
end

-- A bad forward clock step can expire the whole history in a single sample.
-- Wait one checkpoint interval for the new time to settle before crossing
-- the date boundary. Keep the last good snapshot available to flush/resume.
local pending
local function clock_ready(old, t, boot, uptime)
	local jump = false
	if old and t > old.time + 60 and date(old.time) ~= date(t) then
		if old.boot == boot and old.uptime then
			jump = t - old.time > uptime - old.uptime + 60
		else
			jump = t - old.time > 86400
		end
	end
	if jump then
		local offset = t - uptime
		if not pending or pending.boot ~= boot or math.abs(offset - pending.offset) > 60 then
			pending = {boot=boot, offset=offset, since=uptime}
		end
		if uptime - pending.since < 900 then return false end
	end
	pending = nil
	return true
end

function M.record(state, wan, t, boot, uptime)
	if not wan or not boot or t < 1704067200 then return end
	if not clock_ready(state.last, t, boot, uptime) then return end
	local checkpoint = M.update(state, wan, t, boot)
	state.last.uptime = uptime
	local raw = json.stringify(state)
	-- A failed runtime snapshot must not also suppress the disk checkpoint.
	if not save(memory, raw) and uptime >= (M.next_warning or 0) then
		io.stderr:write("Cannot publish WAN traffic snapshot\n")
		M.next_warning = uptime + 60
	end
	if checkpoint or not M.next_save or uptime >= M.next_save then
		local ok = save(disk, raw)
		M.next_save = uptime + (ok and 900 or 60)
		if not ok then io.stderr:write("Cannot save WAN traffic history\n") end
	end
end

local function read_proc(path, format)
	local f = io.open(path)
	if not f then return nil end
	local value = f:read(format)
	f:close()
	return value
end

local function paused(last)
	if not last then return true end
	-- Compare like clocks. A checkpoint from another boot is stale even
	-- if the wall clock happens to match its timestamp.
	if last.boot and last.uptime then
		local boot = read_proc("/proc/sys/kernel/random/boot_id", "*l")
		if boot and last.boot ~= boot then return true end
		local now = boot and read_proc("/proc/uptime", "*n")
		if now then return now < last.uptime or now - last.uptime > 8 end
	end
	local elapsed = os.time() - last.time
	return elapsed < 0 or elapsed > 8
end

local function annotate(data, day, state)
	data.wan_bytes = day.up_bytes + day.down_bytes
	data.wan_start = day.start
	data.wan_paused = paused(state.last)
end

function M.dashboard(data)
	local state = M.load()
	local today = date(os.time())
	local day = state.days[today]
	local sys = data.system_status
	if not day or not sys then return end
	sys.flow = sys.flow or {}
	local flow = sys.flow
	annotate(flow, day, state)
	flow.date_str, flow.up_bytes, flow.down_bytes = today, day.up_bytes, day.down_bytes
	flow.hourly_traffic = {}
	for hour, h in pairs(day.hours) do
		table.insert(flow.hourly_traffic, {hour=tonumber(hour), traffic=h})
	end
end

function M.hourly(data)
	local state = M.load()
	local day = state.days[date(tonumber(data.date) or os.time())]
	if not day then return end
	annotate(data, day, state)
	data.hourly_traffic = {}
	for i=0,23 do
		local h = day.hours[string.format("%02d", i)]
		data.hourly_traffic[i+1] = {hour=i, traffic=h or {up_bytes=0, down_bytes=0}}
	end
end

function M.history(data)
	local state = M.load()
	local now = os.time()
	local today = date(now)
	local requested = tonumber(data.days)
	local days = math.max(1, math.min(30, math.floor(requested or 30)))
	local start = os.date("*t", now)
	start.day, start.hour, start.isdst = start.day - days + 1, 12, nil
	local oldest = date(os.time(start))
	local by_date, dates = {}, {}
	-- Keep native-only days and extra attributes. Native OAF may return a
	-- sparse or empty list on networks where most traffic uses a proxy.
	if type(data.list) ~= "table" then data.list = {}; data.wan_fallback = true end
	for _, item in ipairs(data.list) do
		if type(item) == "table" and type(item.date_str) == "string" and
			(not requested or requested > 30 or (item.date_str >= oldest and item.date_str <= today)) then
			by_date[item.date_str] = item
		end
	end
	for key in pairs(state.days) do
		if key >= oldest and key <= today and key:match("^%d%d%d%d%-%d%d%-%d%d$") and not by_date[key] then
			by_date[key] = {date_str=key, is_today=key == today and 1 or 0}
		end
	end
	for key in pairs(by_date) do dates[#dates+1] = key end
	table.sort(dates)
	local up, down = 0, 0
	data.list = {}
	for _, key in ipairs(dates) do
		local item, day = by_date[key], state.days[key]
		if by_date[today] then item.is_today = key == today and 1 or 0 end
		if day then
			item.up_bytes, item.down_bytes = day.up_bytes, day.down_bytes
			item.total_bytes = day.up_bytes + day.down_bytes
			item.wan_start = day.start
			if item.is_today == 1 then annotate(data, day, state) end
		end
		data.list[#data.list+1] = item
		up = up + (tonumber(item.up_bytes) or 0)
		down = down + (tonumber(item.down_bytes) or 0)
	end
	data.total_up_bytes, data.total_down_bytes, data.total_bytes = up, down, up + down
end

return M
