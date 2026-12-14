import { popen } from 'fs';

function run(cmd) {
	let p = popen(cmd, 'r');
	if (!p) return null;
	let data = p.read('all');
	return { data, code: p.close() };
}

function upgrades() {
	let plan = run('apk --simulate --no-progress upgrade 2>&1');
	if (!plan || !plan.data) return { error: 'solver' };
	let changes = {}, count = 0, total = 0, errors = 0, summary = false;
	for (let line in split(plan.data, '\n')) {
		if (!length(line)) continue;
		if (summary) return { error: 'incomplete' };
		if (match(line, /^WARNING:/)) return { error: 'warning' };
		if (match(line, /^ERROR: unable to select packages/)) return { error: 'dependency' };
		if (match(line, /^ERROR:/)) return { error: 'solver' };

		// apk 3 reports existing broken packages even in a successful dry run.
		let end = match(line, /^(OK:|([1-9][0-9]*) errors?;) [0-9.]+ [KMGT]?i?B in [0-9]+ packages?$/);
		if (end) {
			summary = true;
			errors = end[2] ? int(end[2]) : 0;
			continue;
		}
		let step = match(line, /^\([[:space:]]*([0-9]+)\/([0-9]+)\) (.+)$/);
		if (!step || int(step[1]) != count + 1) return { error: 'incomplete' };
		if (!count) total = int(step[2]);
		count++;
		if (int(step[2]) != total || count > total) return { error: 'incomplete' };
		if (match(step[3], /^(Installing|Reinstalling|Purging|Downgrading|Replacing) [^[:space:]]+ \(.+\)$/))
			continue;
		let m = match(step[3], /^Upgrading ([a-zA-Z0-9_+.][a-zA-Z0-9_.+-]*)(@[a-zA-Z0-9_.+-]+)? \(([^[:space:]]+) -> ([^[:space:]]+)\)$/);
		if (!m || m[1] in changes) return { error: 'incomplete' };
		changes[m[1]] = { name: m[1], tag: m[2] || '', from: m[3], version: m[4] };
	}
	if (!summary || count != total || plan.code !== errors) return { error: 'incomplete' };

	let names = keys(changes);
	if (length(names)) {
		// Only names matched by the strict package-name pattern enter the command.
		let result = run('apk query --all-matches --from repositories --available --format json --fields name,version,description,file-size,installed-size,depends,provides,origin,url,repositories ' + join(' ', names) + ' 2>/dev/null');
		if (!result || result.code != 0) return { error: 'metadata' };
		let candidates = json(result.data);
		if (type(candidates) != 'array') return { error: 'metadata' };
		for (let pkg in candidates) {
			let change = changes[pkg.name];
			if (!change || change.version != pkg.version) continue;
			// Multiple builds may share a version. Do not guess the source.
			change.info = ('info' in change) ? null : pkg;
		}
		for (let name in names)
			if (!('info' in changes[name])) return { error: 'metadata' };
	}
	// Only the view has the installed snapshot. It must account for every
	// reported error before displaying any rows. Older views reject objects.
	return errors ? { errors, rows: values(changes) } : values(changes);
}

try { print(sprintf('%J\n', upgrades())); }
catch (err) { print('{"error":"solver"}\n'); }
