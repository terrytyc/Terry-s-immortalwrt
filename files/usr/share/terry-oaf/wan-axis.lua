-- Shared by firmware assembly and the APK hook. Never evaluate template JS.
-- Only read the top-level properties of literal chart options and their grid.
local function fields(object)
	local out, pos = {}, 2
	while pos < #object do
		if object:find("^%s*}$", pos) then break end
		local _, last, key = object:find("^%s*([%w_$]+)%s*:%s*", pos)
		if not key then
			_, last, key = object:find("^%s*'([%w_$]+)'%s*:%s*", pos)
			if not key then _, last, key = object:find('^%s*"([%w_$]+)"%s*:%s*', pos) end
		end
		if not key or out[key] then return end
		pos = last + 1
		local value = object:match("^%b{}", pos) or object:match("^%b[]", pos)
			or object:match("^'[^']*'", pos) or object:match('^"[^"]*"', pos)
			or object:match("^[%w_.$%-]+", pos)
		if not value then return end
		out[key] = {value=value, pos=pos}
		pos = pos + #value
		local _, sep = object:find("^%s*,", pos)
		if not sep then
			if not object:find("^%s*}$", pos) then return end
			break
		end
		pos = sep + 1
	end
	return out
end

local function active(prefix)
	local function last(pattern) return prefix:match("^.*()" .. pattern) or 0 end
	-- Only edit a standalone statement in a script, never an example or comment.
	local start = last("<script[%s>]")
	if start <= last("</script") or not prefix:find("\n[ \t]*$") or
		last("<!%-%-") > last("%-%->") or last("/%*") > last("%*/") then return false end
	local _, ticks = prefix:sub(start):gsub("`", "")
	return ticks % 2 == 0
end

local function fit(text)
	if not text:find([=[%sid%s*=%s*['"]line%-wan['"]]=]) then return nil, "missing WAN chart" end
	local grid, offset
	-- Data-only refreshes also call setOption. Never borrow a grid from another chart.
	for call, start, options in text:gmatch("()lineWan%s*%.%s*setOption%s*%(%s*()(%b{})") do
		if options:find("%f[%w_$]grid%s*:") or options:find([=[['"]grid['"]%s*:]=]) then
			local props = fields(options)
			if grid or not active(text:sub(1,call-1)) or not props or not props.grid
				or not props.xAxis or not props.yAxis or not props.series
				or props.grid.value:sub(1,1) ~= "{" then return nil, "unexpected WAN chart options" end
			grid = fields(props.grid.value)
			if not grid then return nil, "ambiguous WAN grid" end
			offset = start + props.grid.pos - 2
		end
	end
	if not grid or not grid.containLabel then return nil, "unrecognized WAN grid" end
	if grid.containLabel.value == "true" then return text end
	if grid.containLabel.value ~= "false" or not grid.left or
		(grid.left.value ~= "'8%'" and grid.left.value ~= '"8%"') then
		return nil, "unrecognized WAN margins"
	end
	-- Edit from right to left so offsets stay valid, preserving the rest byte-for-byte.
	local function put(field, value)
		local at = offset + field.pos
		text = text:sub(1,at-1) .. value .. text:sub(at+#field.value)
	end
	if grid.left.pos > grid.containLabel.pos then
		put(grid.left, "8")
		put(grid.containLabel, "true")
	else
		put(grid.containLabel, "true")
		put(grid.left, "8")
	end
	return text
end

if ... == "--filter" then
	local text = io.read("*a")
	local result, why = fit(text)
	if not result then io.stderr:write("OAF WAN axis skipped: ", why, "\n") end
	io.write(result or text)
end
return fit
