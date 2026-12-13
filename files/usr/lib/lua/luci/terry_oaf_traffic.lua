-- WAN byte counters for the OAF dashboard. Never alter the native OAF database.
local json = require "luci.jsonc"
local M = {}
local memory = "/var/run/terry-oaf-traffic.json"
local disk = "/etc/terry-oaf-traffic.json"

local function load_state(path)
	local f = io.open(path)
	if not f then return end
	local state = json.parse(f:read("*a"))
	f:close()
	if type(state) ~= "table" or state.version ~= 1 or type(state.days) ~= "table" then return end
	local last = state.last
	if type(last) ~= "table" or type(last.up) ~= "number" or type(last.down) ~= "number"
		or type(last.time) ~= "number" then return end
	for key, day in pairs(state.days) do
		if type(key) ~= "string" or type(day) ~= "table" or type(day.hours) ~= "table"
			or type(day.up_bytes) ~= "number" or type(day.down_bytes) ~= "number"
			or type(day.start) ~= "string" or not day.start:match("^%d%d:%d%d:%d%d$") then return end
		for _, h in pairs(day.hours) do
			if type(h) ~= "table" or type(h.up_bytes) ~= "number" or type(h.down_bytes) ~= "number" then return end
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

function M.flush()
	local state = load_state(memory)
	if not state then return end
	-- A runtime snapshot write may have failed before a successful checkpoint.
	local checkpoint = load_state(disk)
	if checkpoint and checkpoint.last.time > state.last.time then return true end
	return save(disk, json.stringify(state))
end

local function date(t)
	return os.date("%Y-%m-%d", t)
end

local function add(state, t, up, down)
	local key, hour = date(t), os.date("%H", t)
	local day = state.days[key]
	if not day then
		day = {start=os.date("%H:%M:%S", t), hours={}, up_bytes=0, down_bytes=0}
		state.days[key] = day
		local oldest = date(t - 29 * 86400)
		for k in pairs(state.days) do
			if k < oldest then state.days[k] = nil end
		end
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
	elseif same and date(old.time) ~= date(t) then
		-- No reliable way to attribute a long outage or a clock jump across days.
		up, down = 0, 0
	end
	local first = not state.days[date(t)]
	add(state, start, up, down)
	state.last = {boot=boot, name=wan.name, idx=wan.idx, up=wan.upload, down=wan.download, time=t}
	return first or not same
end

function M.record(state, wan, t, boot, uptime)
	if not wan or not boot or t < 1704067200 then return end
	local checkpoint = M.update(state, wan, t, boot)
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

local function annotate(data, day, state)
	data.wan_bytes = day.up_bytes + day.down_bytes
	data.wan_start = day.start
	data.wan_paused = not state.last or os.time() - state.last.time > 8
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
