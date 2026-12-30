// Based on OpenWrt LuCI PR #9020, 0d234e9896efb8aa040dbbdd1c8f34fadafb0611 (terrytyc).
function apkProblems(installed)
{
	const broken = new Map();
	let errors = 0;

	for (const pkg of Object.values(installed.pkgs)) {
		if (!isPkgInstalled(pkg))
			continue;

		const issues = [];
		if (pkg.status.includes('broken-script'))
			issues.push(_('Package script failed'));
		if (pkg.status.includes('broken-files'))
			issues.push(_('Incomplete package files'));

		// apk counts affected packages once, and ignores xattr-only failures.
		if (issues.length)
			errors++;

		if (pkg.status.includes('broken-xattr'))
			issues.push(_('Could not set extended attributes'));

		if (issues.length)
			broken.set(pkg.name, { version: pkg.version, issues });
	}

	return { broken, errors };
}

function apkSummary(result)
{
	if (typeof result?.stdout !== 'string' || result.stderr)
		return null;

	const lines = result.stdout.trim().split(/\r?\n/);
	const summary = lines.pop().match(/^(?:OK:|([1-9]\d*) errors?;) [\d.]+ [KMGT]?i?B in \d+ packages?$/);
	if (!summary || +(summary[1] || 0) !== result.code)
		return null;

	return lines;
}

function parseApkUpgradable(plan, problems, providers)
{
	const lines = apkSummary(plan);
	if (!lines || plan.code !== problems.errors)
		return null;

	const changes = Object.create(null);
	for (const [i, line] of lines.entries()) {
		const step = line.match(/^\(\s*(\d+)\/(\d+)\) (.+)$/);
		if (!step || +step[1] !== i + 1 || +step[2] !== lines.length)
			return null;

		if (/^(?:Installing|Reinstalling|Purging|Updating pinning|Downgrading|Replacing) \S+ \(.+\)$/.test(step[3]))
			continue;

		const match = step[3].match(/^Upgrading ([\w.+][\w.+-]*)(@[\w.+-]+)? \((\S+) -> ([\w.+~-]+)\)$/);
		if (!match)
			return null;

		const [, name, tag, from, version] = match;
		const installed = packages.installed.pkgs[name];
		if (name in changes || !isPkgInstalled(installed) || installed.version !== from)
			return null;

		// Do not borrow metadata from another version or guess between builds.
		const matches = (providers[name] || [])
			.filter(pkg => pkg.name === name && pkg.version === version);
		const pkg = matches.length === 1 ? matches[0] : {};
		changes[name] = { ...pkg, name, tag, version, installsize: pkg['installed-size'] };
	}

	for (const name of problems.broken.keys())
		delete changes[name];

	return changes;
}

function updateApkStatus(plan, providers)
{
	const problems = apkProblems(packages.installed);
	const changes = parseApkUpgradable(plan, problems, providers);
	packages.upgradable = changes || Object.create(null);
	packages.broken = problems.broken;

	const status = document.querySelector('#apk-status');
	status.replaceChildren();

	if (!changes) {
		let message = _('Unable to verify the APK upgrade list. Check the upgrade plan with this command.');
		if (/^ERROR: unable to select packages/m.test(plan?.stdout))
			message = _('APK could not resolve dependencies. Check package constraints and repositories.');
		else if (/^WARNING:/m.test(plan?.stdout))
			message = _('APK reported a warning. Check the configured repositories and update the package lists.');

		status.appendChild(E('p', { 'class': 'alert-message warning' }, [
			message, ' ', E('code', {}, 'apk --simulate --no-progress upgrade --no-self-upgrade')
		]));
	}

	if (problems.broken.size) {
		const items = [];
		for (const [name, { version, issues }] of problems.broken) {
			const item = [ document.createTextNode('%s %s: %s'.format(name, version, issues.join(', '))) ];
			if (/^[\w.+][\w.+-]*$/.test(name))
				item.push(' ', E('code', {}, [ document.createTextNode('apk fix ' + name) ]));
			items.push(E('li', {}, item));
		}

		status.appendChild(E('div', { 'class': 'alert-message warning' }, [
			_('These packages need repair. Resolve the reported issues before running the suggested commands, then reload this page.'),
			E('ul', {}, items)
		]));
	}
}

// A previous failure can also affect the exit status of a real upgrade.
async function verifyApkUpgrade(result, argv)
{
	if (!L.hasSystemFeature('apk') || argv[0] !== 'upgrade' || !result.code || !packages.broken.size)
		return false;

	const lines = apkSummary(result);
	if (!lines || lines.some(line => (/^\s*(?:ERROR|WARNING):/.test(line))))
		return false;

	const installed = { providers: {}, pkgs: {} };
	parseApkQueryJson(await fs.exec_direct('/usr/libexec/package-manager-call', [ 'list-installed' ]), installed);
	const { broken, errors } = apkProblems(installed);
	if (errors !== result.code || broken.size !== packages.broken.size)
		return false;

	for (const [name, problem] of broken)
		if (JSON.stringify(problem) !== JSON.stringify(packages.broken.get(name)))
			return false;

	const targets = argv.slice(1).filter(name => !name.startsWith('-'));
	return targets.length > 0 && targets.every(name => {
		const current = installed.pkgs[name];
		if (!isPkgInstalled(current) || broken.has(name) || !packages.upgradable[name])
			return false;

		return current.version === packages.upgradable[name].version;
	});
}
