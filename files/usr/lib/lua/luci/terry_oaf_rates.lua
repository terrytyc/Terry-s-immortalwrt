-- Live rates and WAN totals for the dashboard. Leave application classification and leases to OAF.
local json = require "luci.jsonc"
local M = {}

local function sample()
	local f = io.open("/var/run/terry-oaf-rates.json")
	if not f then return end
	local v = json.parse(f:read("*a"))
	f:close()
	if not v or not v.time then return end
	local clock = io.open("/proc/uptime")
	if not clock then return end
	local age = clock:read("*n") - v.time
	clock:close()
	if age >= 0 and age < 6 then return v end
end

function M.dashboard(data)
	require("luci.terry_oaf_traffic").dashboard(data)
	local v = sample()
	if v and v.interface_traffic then data.interface_traffic = v.interface_traffic end
end

-- Resolve names by MAC only. Never write inferred labels back to OAF or DHCP.
local function normalize(value)
	local mac = tostring(value or ""):lower():gsub("-", ":")
	if mac ~= "00:00:00:00:00:00" and mac:match("^%x%x:%x%x:%x%x:%x%x:%x%x:%x%x$") then return mac end
end

local function name(value)
	if type(value) ~= "string" then return end
	local s = value:match("^%s*(.-)%s*$")
	if s ~= "" and s ~= "*" and s ~= "?" and s ~= "--" then return s end
end

local function lookup(object, method, args, field)
	local ok, reply = pcall(require("luci.util").ubus, object, method, args)
	return ok and reply and reply[field] or {}
end

function M.names(list)
	if not list or not list[1] then return end
	local fixed, leased = {}, {}
	for _, host in pairs(lookup("uci", "get", {config="dhcp", type="host"}, "values")) do
		local label = name(host.name)
		if label and host.disabled ~= "1" and host.enabled ~= "0" and host.ip ~= "ignore" then
			local macs = type(host.mac) == "table" and table.concat(host.mac, " ") or host.mac or ""
			for value in macs:gmatch("[^,%s]+") do
				local key = normalize(value)
				if key and not fixed[key] then fixed[key] = label end
			end
		end
	end
	for _, lease in ipairs(lookup("luci-rpc", "getDHCPLeases", {family=4}, "dhcp_leases")) do
		local key = normalize(lease.macaddr)
		if key and (lease.expires == false or (tonumber(lease.expires) or 0) > 0) then
			leased[key] = name(lease.hostname)
		end
	end
	for _, user in ipairs(list) do
		local key = normalize(user.mac)
		if key then
			-- The LuCI templates give manual OAF nicknames precedence over hostname.
			user.hostname = fixed[key] or name(user.hostname) or leased[key]
				or ("未命名 · " .. key:gsub(":", ""):sub(-6):upper())
		end
	end
end

function M.users(list)
	M.names(list)
	local v = sample()
	if not v or not v.users then return false end
	for _, user in ipairs(list or {}) do
		local key = (user.mac or ""):lower():gsub("-", ":")
		local rate = v.users[key]
		user.up_rate = rate and rate.up or 0
		user.down_rate = rate and rate.down or 0
	end
	return true
end

function M.active(data, count)
	if not data.users then return end
	if M.users(data.users) then
		table.sort(data.users, function(a, b)
			local x, y = a.up_rate + a.down_rate, b.up_rate + b.down_rate
			if x == y then return (a.mac or "") < (b.mac or "") end
			return x > y
		end)
	end
	for i = #data.users, count + 1, -1 do data.users[i] = nil end
end

return M
