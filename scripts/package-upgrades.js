let apkPlanError = false, apkBroken = new Map();

function apkHealth(installed)
{
	const broken = new Map();
	let failures = 0;
	for (const pkg of Object.values(installed.pkgs)) {
		if (!isPkgInstalled(pkg)) continue;
		const problems = [];
		if (pkg.status.includes('broken-script')) problems.push(_('安装或升级脚本执行失败'));
		if (pkg.status.includes('broken-files')) problems.push(_('软件包文件不完整'));
		// APK counts packages, not flags. An xattr issue alone does not affect its exit code.
		if (problems.length) failures++;
		if (pkg.status.includes('broken-xattr')) problems.push(_('文件扩展属性异常'));
		if (problems.length) broken.set(pkg.name, { version: pkg.version, problems });
	}
	return { broken, failures };
}

function apkStatusMessage(reason, broken)
{
	const messages = {
		dependency: _('APK 无法解决依赖冲突，已暂停显示升级项。请检查软件源和版本锁。'),
		warning: _('APK 模拟升级时出现警告，已暂停显示升级项。请检查软件源和索引。'),
		incomplete: _('APK 升级计划不完整或错误数量不符，已暂停显示升级项。'),
		metadata: _('无法核对待升级版本的软件包信息，请更新软件包索引。'),
		stale: _('已安装版本与升级计划不一致。请等待当前操作结束后重新加载页面。'),
		solver: _('无法获取 APK 升级计划。请检查软件包管理器的输出。')
	};
	const lines = [];
	if (reason) {
		lines.push(E('strong', {}, [messages[reason] || messages.solver]));
		lines.push(E('p', {}, [_('可在终端查看详情'), ' ', E('code', {}, ['apk --simulate --no-progress upgrade'])]));
	}
	if (broken.size) {
		lines.push(E('strong', {}, [reason ? _('以下软件包需要单独修复。') :
			_('以下软件包需要单独修复，其他已确认的升级项仍可使用。')]));
		const items = [];
		for (const [name, { version, problems }] of broken) {
			const item = [document.createTextNode(name + ' ' + version + ' · ' + problems.join('、'))];
			if (/^[a-zA-Z0-9_+.][a-zA-Z0-9_.+-]*$/.test(name))
				item.push(E('div', {}, [E('code', {}, [document.createTextNode('apk fix ' + name)])]));
			items.push(E('li', {}, item));
		}
		lines.push(E('ul', {}, items));
		lines.push(E('p', {}, [_('请先排除故障，再在终端运行对应命令重新安装。修复成功后重新加载此页面。刷新软件源不会清除异常状态。')]));
	}
	return lines.length ? E('div', {'class': 'alert-message warning', 'role': 'alert'}, lines) : null;
}

// After a real upgrade APK also counts pre-existing errors. Preserve the raw
// result and only acknowledge versions we can verify against a fresh snapshot.
async function verifyApkUpgrade(res, argv)
{
	if (!L.hasSystemFeature('apk') || argv[0] !== 'upgrade' || !res.code) return res;
	try {
		const installed = { providers: {}, pkgs: {} };
		parsePackageData(await fs.exec_direct('/usr/libexec/package-manager-call', ['list-installed']), installed);
		const { broken, failures } = apkHealth(installed);
		const targets = argv.slice(1).filter(name => !name.startsWith('-'));
		const summary = /(?:^|\n)([1-9]\d*) errors?; [^\n]+$/.exec((res.stdout || '').trim());
		const verified = !res.stderr && !!summary && +summary[1] === res.code && failures === res.code &&
			!/(?:^|\n)\s*(?:ERROR|WARNING):/.test(res.stdout) &&
			broken.size === apkBroken.size && Array.from(broken).every(([name, issue]) =>
				JSON.stringify(issue) === JSON.stringify(apkBroken.get(name))) &&
			targets.length > 0 && targets.every((name, i) => {
				const current = installed.pkgs[name], expected = packages.upgradable[name];
				if (!isPkgInstalled(current) || broken.has(name)) return false;
				if (expected) return current.version === expected.version;
				// LuCI adds suggested translations before the requested package,
				// including translations that were already up to date.
				const prior = packages.installed.pkgs[name];
				return i < targets.length - 1 && name.startsWith('luci-i18n-') &&
					isPkgInstalled(prior) && prior.version === current.version;
			});
		return { ...res, verified, notice: apkStatusMessage(null, broken) };
	}
	catch (err) { return res; }
}

function parseApkUpgradable(plan)
{
	const changes = Object.create(null);
	const { broken, failures } = apkHealth(packages.installed);
	apkBroken = broken;

	let rows = plan, reason = null;
	if (!Array.isArray(plan)) {
		if (plan && Number.isSafeInteger(plan.errors) && plan.errors > 0 && !plan.error &&
		    Array.isArray(plan.rows) && plan.errors === failures)
			rows = plan.rows;
		else
			reason = plan && ['dependency', 'warning', 'metadata', 'incomplete'].includes(plan.error)
				? plan.error : (plan && plan.errors ? 'incomplete' : 'solver');
	}
	if (!reason) {
		for (const row of rows) {
			if (!row || typeof row.name !== 'string' || !row.name || row.name in changes ||
			    typeof row.from !== 'string' || typeof row.version !== 'string' || !row.version ||
			    (row.tag != null && typeof row.tag !== 'string') ||
			    (row.info && (row.info.name !== row.name || row.info.version !== row.version))) {
				reason = 'incomplete';
				break;
			}
			const inst = packages.installed.pkgs[row.name];
			if (!isPkgInstalled(inst) || inst.version !== row.from) {
				reason = 'stale';
				break;
			}
			const info = row.info || {};
			changes[row.name] = {
				...info, name: row.name, version: row.version, tag: row.tag,
				size: info['file-size'], installsize: info['installed-size']
			};
		}
	}
	for (const name of apkBroken.keys()) delete changes[name];
	apkPlanError = !!reason;
	packages.upgradable = reason ? Object.create(null) : changes;
	const panel = document.querySelector('#apk-plan-status');
	const message = apkStatusMessage(reason, broken);
	if (panel) {
		panel.replaceChildren();
		if (message) panel.appendChild(message);
	}
	else if (message) ui.addNotification(null, message, 'warning');
}
