-- Lua 5.1. No real filesystem writes, network, nftables or service control.
local function run(path, env)
	local chunk = assert(loadfile(path))
	setfenv(chunk, setmetatable(env, {__index=_G}))
	return chunk()
end

local noon = os.time({year=2026, month=7, day=9, hour=12})
local function history_tests()
	local now = noon
	local clock = setmetatable({time=function(t) if t then return os.time(t) end return now end}, {__index=os})
	local m = run("files/usr/lib/lua/luci/terry_oaf_traffic.lua", {
		require=function(name) assert(name == "luci.jsonc"); return {} end,
		os=clock, io={}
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
			load=function() return {} end,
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
sampler_tests()
print("PASS: WAN history merge, midnight, ubus reconnect, isolated sampler failures and recovery")
