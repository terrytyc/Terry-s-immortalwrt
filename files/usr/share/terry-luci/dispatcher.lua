-- openwrt/luci#9091. Run the same source check at assembly and after apk.
local declaration = "\nlet ubus = connect();\nlet uci = cursor();"
local deferred = "\nlet ubus;\nlet uci = cursor();"
local entry = "\ndispatch = function(_http, path) {\n"
local http = "\thttp = _http;\n"
local connect = "\tubus ??= connect();\n"
local function unique(text, key)
	local a, b = text:find(key, 1, true)
	if a and not text:find(key, b + 1, true) then return a end
end

local function fix(text)
	local import = unique(text, "import { connect } from 'ubus';")
	local decl = unique(text, "\nlet ubus")
	local start = unique(text, entry)
	local call = unique(text, "connect()")
	if not (import and decl and start and call and import < decl and decl < start)
		or text:sub(1, decl):find("/*", 1, true) then
		return nil, "unknown or ambiguous LuCI dispatcher"
	end
	local body = start + #entry
	local function at(pos, key)
		return text:sub(pos, pos + #key - 1) == key
	end
	if at(decl, deferred) and (at(body, http .. connect) or at(body, connect .. http)) then
		return text
	end
	if not at(decl, declaration) or not at(body, http .. "\n\tlet version = determine_version();")
		or text:find("ubus ??=", 1, true) then
		return nil, "unrecognized LuCI ubus initialization"
	end
	-- Rewrites and aliases dispatch recursively in the same request.
	return text:sub(1, decl - 1) .. deferred .. text:sub(decl + #declaration, body - 1)
		.. http .. connect .. text:sub(body + #http)
end

if ... == "--filter" or ... == "--check" then
	local text = io.read("*a")
	local fixed, reason = fix(text)
	if not fixed then io.stderr:write(reason, "\n"); os.exit(1) end
	if ... == "--filter" then io.write(fixed)
	elseif fixed ~= text then os.exit(1) end
end
return fix
