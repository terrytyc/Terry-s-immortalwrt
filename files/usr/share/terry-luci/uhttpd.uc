{%
/*
 * Compile LuCI once. Run its imports inside the request worker so each
 * dispatcher gets a private ubus connection even with parallel requests.
 */
const init_luci = loadfile('/usr/share/ucode/luci/uhttpd.uc', { raw_mode: false });

global.handle_request = function(env) {
    global.handle_request = null;
    init_luci();
    if (type(global.handle_request) != 'function')
        die('LuCI uhttpd handler did not initialize');
    return global.handle_request(env);
};
%}
