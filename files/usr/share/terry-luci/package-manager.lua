-- Match the full OpenWrt LuCI PR #9020 protocol before leaving the view intact.
local function unique(text, key)
	local a, b = text:find(key, 1, true)
	if a and not text:find(key, b + 1, true) then return a, b end
end

local function native(helper, view)
	local _, actions = helper:gsub("\n[ \t]*list%-upgradable[ \t]*%)", "")
	local _, versions = helper:gsub("\n[ \t]*list%-available%-versions[ \t]*%)", "")
	if actions ~= 1 or versions ~= 1 then return false end
	local action = helper:match("\n\tlist%-upgradable%)(.-)\n\t;;")
	if not action then return false end
	action = action:gsub("\n[ \t]*#[^\n]*", ""):gsub("%s+", " ")
	local cmd = ' if [ $ipkg_bin = "apk" ]; then json_init ' ..
		'plan=$(LC_ALL=C apk --no-progress --simulate upgrade --no-self-upgrade 2>&1) ' ..
		'json_add_int code $? json_add_string stdout "$plan" json_dump else $ipkg_bin list-upgradable fi'
	local metadata = helper:match("\n\tlist%-available%-versions%)(.-)\n\t;;")
	if not metadata then return false end
	metadata = metadata:gsub("\n[ \t]*#[^\n]*", ""):gsub("%s+", " ")
	local query = ' if [ "$ipkg_bin" = "apk" ]; then $ipkg_bin query --fields all --format json ' ..
		'--available --all-matches \\* 2>/dev/null fi'
	if action ~= cmd or metadata ~= query then
		return false
	end
	local js = view:gsub("%s+", "")
	for _, key in ipairs({
		"['list-upgradable'],'json'", "['list-available-versions']",
		"functionparseApkUpgradable(plan,problems,providers)",
		"plan.code!==problems.errors", "broken-script", "broken-files", "broken-xattr",
		"updateApkStatus(data[3],versions.providers)", "verifyApkUpgrade(res,argv)", "packages.broken.has(pkgname)",
		"installcmd==='upgrade'&&L.hasSystemFeature('apk')?packages.upgradable:packages.available.pkgs",
		"languages.splice(0,languages.length,'en')",
		"current.version===packages.upgradable[name].version", "deletechanges[name]"
	}) do
		if not unique(js, key) then return false end
	end
	return true
end

-- Touch only the command in the known locked transaction. A different URL
-- implementation, a second invocation or an edited guard needs review.
local function url(helper, fragment)
	local prefix = '\n\t\t\tif flock -x 200; then\n\t\t\t\tpkmcmd="$cmd $action $@"\n'
	local suffix = '\n\t\t\t\tcode=$?\n\t\t\t\tstdout=$(cat /tmp/ipkg.out)'
	local _, start = unique(helper, prefix)
	local stop = unique(helper, suffix)
	assert(start and stop and start < stop, "unknown APK installation context")
	local body = helper:sub(start + 1, stop - 1)
	local other = ("\n" .. helper:sub(1, start) .. helper:sub(stop)):gsub("\n[ \t]*#[^\n]*", "")
	assert(not other:find('://', 1, true) and not other:find('$cmd $action "$@"', 1, true),
		"ambiguous APK installation command")
	fragment = fragment:gsub("\n$", "")
	if body == '\t\t\t\t$cmd $action "$@" </dev/null >/tmp/ipkg.out 2>/tmp/ipkg.err' then
		return helper:sub(1, start) .. fragment .. helper:sub(stop), "patched"
	end
	if body == fragment then return helper, "patched" end
	-- Accept a previously integrated equivalent, retaining its comments and
	-- indentation. Never accept a removed signature check or altered options.
	local function normalized(s)
		return s:gsub("\n[ \t]*#[^\n]*", ""):gsub("\n[ \t]+", "\n"):gsub("^[ \t]+", "")
	end
	assert(normalized(body) == normalized(fragment), "unrecognized APK URL implementation")
	return helper, "native"
end

if ... == "--filter" then
	local helper, view = io.read("*a"):match("^([^%z]*)%z([^%z]*)$")
	local source = assert(io.open(arg[2], "rb"))
	local fitted, status = url(assert(helper), source:read("*a"))
	source:close()
	io.write(native(helper, view) and "native" or "local", "\n", status, "\n", fitted)
end
return {native=native, url=url}
