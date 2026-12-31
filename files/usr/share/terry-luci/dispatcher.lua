-- openwrt/luci#9091. Run the same source check at assembly and after apk.
local function unique(text, pattern)
	local a, b = text:find(pattern)
	if a and not text:find(pattern, b + 1) then return a, b end
end

local function fix(text)
	-- Mask standalone block comments, including a leading license, without
	-- changing offsets or treating a quoted path glob as a comment.
	local source = "\n" .. text
	local code = source:gsub("\n[ \t]*/%*.-%*/", function(s) return (" "):rep(#s) end)
	local import = unique(code, "\n[ \t]*import { connect } from 'ubus';")
	local decl, name = unique(code, "\n[ \t]*let ubus")
	local start, entry = unique(code, "\n[ \t]*dispatch = function%(_http, path%) {\n")
	local call = unique(code, "connect%(%s*%)")
	if not (import and decl and start and call and import < decl and decl < start)
		or code:sub(1, decl):find("/*", 1, true) then
		return nil, "unknown or ambiguous LuCI dispatcher"
	end
	local declaration, body = source:sub(name + 1, start), source:sub(entry + 1)
	local cursor = ";\n[ \t]*let uci = cursor%(%);"
	local http = "([ \t]*)http = _http;\n"
	local connect = "[ \t]*ubus %?%?= connect%(%);\n"
	if declaration:match("^" .. cursor) and (body:match("^" .. http .. connect)
			or body:match("^" .. connect .. http)) then
		return text
	end
	local indent = body:match("^" .. http .. "\n[ \t]*let version = determine_version%(%);")
	if not indent or not declaration:match("^ = connect%(%)" .. cursor)
		or code:find("ubus[ \t]*%?%?=") then
		return nil, "unrecognized LuCI ubus initialization"
	end
	-- Rewrites and aliases dispatch recursively in the same request.
	return source:sub(2, name) .. source:sub(name + #" = connect()" + 1, entry)
		.. body:gsub("^" .. http, "%0" .. indent .. "ubus ??= connect();\n")
end

if ... == "--filter" or ... == "--check" then
	local text = io.read("*a")
	local fixed, reason = fix(text)
	if not fixed then io.stderr:write(reason, "\n"); os.exit(1) end
	if ... == "--filter" then io.write(fixed)
	elseif fixed ~= text then os.exit(1) end
end
return fix
