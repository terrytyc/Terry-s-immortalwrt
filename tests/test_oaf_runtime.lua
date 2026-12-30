-- Lua 5.1. No real filesystem writes, network, nftables or service control.
local function run(path, env)
	local chunk = assert(loadfile(path))
	setfenv(chunk, setmetatable(env, {__index=_G}))
	return chunk()
end

local noon = os.time({year=2026, month=7, day=9, hour=12})
local function history_tests()
	local now, boot, uptime = noon, "A", 100
	local function open(path)
		if not boot then return nil end
		return {read=function(_, format)
			if path == "/proc/sys/kernel/random/boot_id" then assert(format == "*l"); return boot end
			assert(path == "/proc/uptime" and format == "*n")
			return uptime
		end, close=function() end}
	end
	local clock = setmetatable({time=function(t) if t then return os.time(t) end return now end}, {__index=os})
	local m = run("files/usr/lib/lua/luci/terry_oaf_traffic.lua", {
		require=function(name) assert(name == "luci.jsonc"); return {} end,
		os=clock, io={open=open}
	})
	local function day(up, down)
		return {start="00:00:00", up_bytes=up, down_bytes=down, hours={}}
	end
	local state = {last={time=now}, days={
		["2026-06-09"]=day(500,500), ["2026-06-10"]=day(1,2),
		["2026-07-07"]=day(3,4), ["2026-07-09"]=day(5,6),
		["2026-07-10"]=day(9,10)
	}}
	m.load = function() return state end
	local native = {date_str="2026-07-08", up_bytes=7, down_bytes=8, extra="keep", is_today=1}
	local data = {days=30, list={native, {date_str="2026-07-07", up_bytes=100}, native,
		{date_str="2026-06-09", up_bytes=100}}}
	m.history(data)
	assert(#data.list == 4 and data.list[1].date_str == "2026-06-10")
	assert(data.list[2].up_bytes == 3 and data.list[2].total_bytes == 7)
	assert(data.list[3].extra == "keep" and not data.list[3].wan_start and data.list[3].is_today == 0)
	assert(data.list[4].is_today == 1 and data.wan_bytes == 11)
	assert(data.total_up_bytes == 16 and data.total_down_bytes == 20 and data.total_bytes == 36)
	m.history(data)
	assert(data.total_bytes == 36 and #data.list == 4)
	local fallback = {days=3, list={}, wan_fallback=true}
	m.history(fallback)
	assert(fallback.wan_fallback and #fallback.list == 2 and fallback.total_bytes == 18)
	now = noon + 12*3600
	local next_day = {days=2}
	m.history(next_day)
	assert(#next_day.list == 2 and next_day.list[1].date_str == "2026-07-09")
	assert(next_day.list[2].date_str == "2026-07-10" and next_day.wan_bytes == 19)
	assert(next_day.wan_paused and next_day.total_bytes == 30)

	state.last = {time=noon, boot=boot, uptime=uptime}
	now, uptime = noon - 3600, 108
	local dashboard = {system_status={}}
	m.dashboard(dashboard)
	assert(not dashboard.system_status.flow.wan_paused)
	uptime = 110
	m.dashboard(dashboard)
	assert(dashboard.system_status.flow.wan_paused, "wall clock rollback hid a paused sampler")
	now, uptime = noon + 3600, 102
	m.hourly(data)
	assert(not data.wan_paused)
	now, boot = noon, "B"
	m.history(data)
	assert(data.wan_paused)
	boot = nil
	m.history(data)
	assert(not data.wan_paused)
	now = noon - 600
	m.history(data)
	assert(data.wan_paused)
end

local function resume_tests()
	-- Keep in-memory copies independent, just as JSON serialization does.
	local function copy(o)
		if type(o) ~= "table" then return o end
		local t = {}
		for k, v in pairs(o) do t[k] = copy(v) end
		return t
	end
	local ram = "/var/run/terry-oaf-traffic.json"
	local disk = "/etc/terry-oaf-traffic.json"
	local files, fail, reads = {}, false, 0
	local function open(path, mode)
		if mode == "w" then
			if fail and path == ram .. ".new" then return nil end
			return {write=function(_, data) files[path]=copy(data); return true end, close=function() return true end}
		end
		if path == disk then reads = reads + 1 end
		if files[path] then return {read=function() return files[path] end, close=function() end} end
	end
	local function rename(src, dst)
		files[dst], files[src] = files[src], nil
		return true
	end
	local function sampler()
		return run("files/usr/lib/lua/luci/terry_oaf_traffic.lua", {
			require=function() return {parse=copy, stringify=copy} end,
			io={open=open, stderr={write=function() end}},
			os=setmetatable({rename=rename}, {__index=os})
		})
	end
	local function sample(module, state, idx, up, time, uptime)
		module.record(state, {name="pppoe-wan", idx=idx, upload=up, download=0}, time, "A", uptime)
	end
	local function today(state) return state.days[os.date("%Y-%m-%d", noon)].up_bytes end
	local m = sampler()
	local s = m.resume("A")
	sample(m, s, "1", 0, noon, 1)
	sample(m, s, "1", 100, noon+2, 3)
	-- The wall clock moves backwards. The next disk save succeeds while
	-- the in-memory snapshot remains at the preceding sample.
	fail = true
	sample(m, s, "1", 1100, noon-600, 901)
	assert(today(files[ram]) == 100 and today(files[disk]) == 1100)
	local day = files[disk].days[os.date("%Y-%m-%d", noon)]
	assert(day.start == "11:50:00" and day.hours["11"].up_bytes == 1000)
	-- Older snapshots recorded the hour but not a corrected start time.
	day.start = "12:00:00"
	local recovered = m.resume("A").days[os.date("%Y-%m-%d", noon)]
	assert(recovered.start == "11:00:00")
	local visible = 0
	for hour, sample in pairs(recovered.hours) do
		if hour >= recovered.start:sub(1, 2) then visible = visible + sample.up_bytes end
	end
	assert(visible == recovered.up_bytes and visible == 1100)
	day.start = "11:50:00"
	assert(m.flush() and today(files[disk]) == 1100)
	fail = false
	m = sampler()
	s = m.resume("A")
	assert(today(s) == 1100 and today(files[ram]) == 1100)
	sample(m, s, "2", 10, noon-598, 903)
	assert(today(files[disk]) == 1110, "redial must retain the newer checkpoint")
	sample(m, s, "2", 30, noon-700, 905)
	assert(s.days[os.date("%Y-%m-%d", noon)].start == "11:48:20")
	local before = reads
	assert(today(m.load()) == 1130 and reads == before, "dashboard must not probe disk")
	assert(today(sampler().resume("A")) == 1130)
	assert(m.flush() and today(files[disk]) == 1130)
	-- Even across a sampler restart, a stray clock jump must never expire
	-- all historical counters on disk or in RAM.
	local jump = 40 * 86400
	sample(m, s, "3", 99, noon+jump, 907)
	sample(m, s, "3", 199, noon+jump+60, 967)
	assert(s.last.uptime == 905 and today(s) == 1130)
	assert(m.flush() and today(files[disk]) == 1130 and today(files[ram]) == 1130)
	m = sampler()
	s = m.resume("A")
	sample(m, s, "3", 200, noon+jump+62, 969)
	assert(today(s) == 1130 and s.last.uptime == 905)
	sample(m, s, "3", 201, noon-634, 971)
	assert(today(s) == 1331 and today(files[disk]) == 1331)
	-- Legacy files without uptime can still use their timestamps.
	files[ram].last.uptime, files[disk].last.uptime = nil, nil
	files[disk].last.time = noon + 10
	assert(sampler().resume("A").last.time == noon+10)
	files[disk].last.boot, files[disk].last.time = "old", noon+1000
	assert(sampler().resume("A").last.boot == "A")
	assert(m.flush() and files[disk].last.boot == "A")
	files[ram].last.uptime = "invalid"
	assert(sampler().resume("A").last.time == noon+10)
	files[disk] = {version=1}
	assert(sampler().resume("A").last.time == noon+10)

	-- A genuine correction is eventually accepted. A real elapsed gap
	-- with steady monotonic time does not need the guard interval at all.
	m = sampler()
	s = {days={}, version=1}
	sample(m, s, "1", 10, noon, 1)
	sample(m, s, "1", 20, noon+jump, 3)
	sample(m, s, "1", 30, noon+jump+899, 902)
	assert(s.last.time == noon)
	sample(m, s, "1", 40, noon+jump+900, 903)
	assert(s.last.time == noon+jump+900)
	sample(m, s, "1", 50, noon+2*jump+900, 903+jump)
	assert(s.last.time == noon+2*jump+900)

	-- Do not assign a redial's entire accumulated byte count to today.
	local midnight = os.time({year=2026, month=7, day=9, hour=0})
	s = {days={}, version=1}
	sample(m, s, "7", 2000, midnight-180, 1)
	sample(m, s, "8", 5000, midnight+5, 186)
	assert(today(s) == 0 and s.last.up == 5000)
	sample(m, s, "8", 5042, midnight+7, 188)
	assert(today(s) == 42)
end

local function sampler_tests()
	local now, mac = 0, "02:12:34:56:78:90"
	local stop, attempts, warnings, samples = {}, {}, {}, {}
	local closed, recorded, signals = 0, {}, 0
	local function connect()
		attempts[#attempts + 1] = now
		if now == 0 then return nil end
		if now == 2 then error("ubus offline") end
		return {
			call=function()
				if now == 6 then return nil end
				if now == 20 then error("socket closed") end
				return {up=now ~= 14, l3_device="pppoe-wan"}
			end,
			close=function() closed = closed + 1 end
		}
	end
	local function raw(path)
		if path == "/proc/uptime" then return tostring(now) end
		if path == "/proc/sys/kernel/random/boot_id" then return "test" end
		if path == "/sys/class/net/br-lan/address" then return mac end
		if path:match("pppoe%-wan/ifindex$") then return "1" end
		if path:match("statistics/tx_bytes$") then return tostring(now*11) end
		if path:match("statistics/rx_bytes$") then return tostring(now*13) end
		error(path)
	end
	local function open(path, mode)
		if mode == "w" then
			assert(path == "/var/run/terry-oaf-rates.new")
			if now == 8 then return nil end
			return {write=function(_, obj) samples[now] = obj; return true end, close=function() return true end}
		end
		return {read=function() return raw(path) end, close=function() end}
	end
	local function counters()
		if now == 18 then error("invalid nft response") end
		local function counter(name, rate)
			return {set={name=name, elem={{elem={val=mac,counter={bytes=now*rate}}}}}}
		end
		return {nftables={{table={handle=123}}, counter("upload", 3), counter("download", 7)}}
	end
	local deps = {
		["luci.jsonc"]={parse=counters, stringify=function(obj) return obj end},
		["luci.terry_oaf_traffic"]={
			resume=function(boot) assert(boot == "test"); return {} end,
			record=function(_,wan)
				if now == 16 then error("temporary failure") end
				if wan then recorded[now] = wan.upload end
			end
		},
		ubus={connect=connect},
		nixio={
			const={SIGTERM=15}, signal=function() signals = signals + 1 end, umask=function() end,
			nanosleep=function()
				if now == 24 then error(stop) end
				now = now + 2
			end
		}
	}
	local ok, err = pcall(run, "files/usr/libexec/terry-oaf-rates", {
		require=function(name) return assert(deps[name]) end,
		os={execute=function() return 0 end, time=function() return noon + now end, rename=function() return true end},
		io={open=open, popen=function() return {read=function() return "" end, close=function() end} end,
			stderr={write=function(_,msg) warnings[#warnings+1] = msg end}}
	})
	assert(not ok and err == stop, tostring(err))
	assert(table.concat(attempts,",") == "0,2,6,14,22" and closed == 2 and signals == 4)
	assert(samples[4].users[mac].up == 3 and samples[4].users[mac].down == 7)
	assert(not samples[8] and samples[10] and samples[16].users)
	assert(samples[18].interface_traffic.traffic[1].down == 13 and not samples[18].users)
	assert(not samples[20].interface_traffic and not samples[22].interface_traffic)
	assert(samples[24].interface_traffic.traffic[1].up == 11 and samples[24].users[mac].up == 3)
	assert(recorded[18] == 18*11 and recorded[24] == 24*11 and not recorded[14])
	assert(#warnings == 4, "one warning per failing source per minute")
end

history_tests()
resume_tests()
sampler_tests()
print("PASS: WAN history merge, midnight, ubus reconnect, isolated sampler failures and recovery")
