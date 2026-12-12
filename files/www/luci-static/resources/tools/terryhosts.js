'use strict';
'require baseclass';
'require rpc';

const getHosts = rpc.declare({
	object: 'uci', method: 'get', params: [ 'config', 'type' ], expect: { values: {} }
});

function normalize(value) {
	const addr = String(value || '').trim().toLowerCase().replace(/-/g, ':');
	return /^(?:[a-f0-9]{2}:){5}[a-f0-9]{2}$/.test(addr) && addr !== '00:00:00:00:00:00' ? addr : '';
}

function hostname(value) {
	const name = String(value || '').trim();
	return name === '*' || name === '?' ? '' : name;
}

return baseclass.extend({
	normalize, hostname,

	async reservations() {
		const hosts = await getHosts('dhcp', 'host');
		const result = new Map();
		for (const host of Object.values(hosts)) {
			if (host.disabled === '1' || host.enabled === '0' || host.ip === 'ignore')
				continue;
			const name = hostname(host.name);
			const ip = typeof host.ip === 'string' ? host.ip : '';
			const permanent = host.leasetime === 'infinite';
			for (const entry of [].concat(host.mac || []).join(' ').split(/[\s,]+/)) {
				const mac = normalize(entry);
				if (mac && (!result.has(mac) || !result.get(mac).name))
					result.set(mac, { name, ip, permanent });
			}
		}
		return result;
	}
});
