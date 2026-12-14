#!/usr/bin/env python3
"""Patch LuCI's APK upgrade list and URL installs in an assembled rootfs."""

import argparse
import json
from pathlib import Path
import re

from luci_fixes import add_web_repairs
from luci_patch_files import PatchSet


HELPER = "usr/libexec/package-manager-call"
ACL = "usr/share/rpcd/acl.d/luci-app-package-manager.json"
VIEW = "www/luci-static/resources/view/package-manager.js"

# The LuCI manual-install dialog passes the URL as a single argument. Keep
# upstream option parsing, locking and JSON output for all operations.
RUN_PACKAGE = r'''				$cmd $action "$@" </dev/null >/tmp/ipkg.out 2>/tmp/ipkg.err'''
RUN_WITH_URL = r'''				case "$ipkg_bin:$action:$1" in
					apk:add:*://*)
						pkmcmd="$cmd add [URL]"
						(
							# apk add only recognises an existing local file.
							[ "$#" -eq 1 ] || { echo "Expected a single APK URL" >&2; exit 1; }
							case "$1" in
								https://*) redirects='=https' ;;
								http://*) redirects='=http,https' ;;
								*) echo "Only HTTP and HTTPS APK URLs are supported" >&2; exit 1 ;;
							esac
							dir=$(mktemp -d /tmp/luci-apk.XXXXXX) || exit 1
							file="$dir/package.apk"
							trap 'rm -f "$file"; rmdir "$dir"' EXIT
							trap 'exit 1' HUP INT TERM
							curl -q -fsSL --globoff --disallow-username-in-url \
								--proto '=http,https' --proto-redir "$redirects" \
								--connect-timeout 10 --max-time 90 --max-redirs 8 \
								--max-filesize 134217728 -o "$file" -- "$1" || exit 1
							apk verify "$file" || { echo "APK verification failed" >&2; exit 1; }
							$cmd add "$file"
						)
						;;
					*) $cmd $action "$@" ;;
				esac </dev/null >/tmp/ipkg.out 2>/tmp/ipkg.err'''

PLAN_V1 = r"""	list-upgradable)
		if [ $ipkg_bin = "apk" ]; then
			# Reuse the upgrade solver. A newer repository version can be pinned out.
			LC_ALL=C ucode - <<'PLAN'
import { popen } from 'fs';

function run(cmd) {
	let p = popen(cmd, 'r');
	if (!p) return null;
	let data = p.read('all');
	return p.close() == 0 ? data : null;
}

function upgrades() {
	let plan = run('apk --simulate --no-progress upgrade 2>&1');
	if (plan == null) return null;
	let changes = {}, complete = false;
	for (let line in split(plan, '\n')) {
		if (match(line, /^OK:/)) { complete = true; continue; }
		if (match(line, /^(WARNING|ERROR):/)) return null;
		if (!match(line, /Upgrading/)) continue;
		let m = match(line, /^[[:space:]]*\([[:space:]]*[0-9]+\/[0-9]+\) Upgrading ([a-zA-Z0-9_+.][a-zA-Z0-9_.+-]*)(@[^[:space:]]+)? \(([^[:space:]]+) -> ([^[:space:]]+)\)$/);
		if (!m || m[1] in changes) return null;
		changes[m[1]] = { name: m[1], tag: m[2] || '', from: m[3], version: m[4] };
	}
	if (!complete) return null;
	let names = keys(changes);
	if (!length(names)) return [];

	// Only names from the strict pattern above are passed to the shell.
	let raw = run('apk query --all-matches --from repositories --available --format json --fields name,version,description,file-size,installed-size,depends,provides,origin,url,repositories ' + join(' ', names) + ' 2>/dev/null');
	if (raw == null) return null;
	let candidates = json(raw);
	if (type(candidates) != 'array') return null;
	for (let pkg in candidates) {
		let change = changes[pkg.name];
		if (!change || change.version != pkg.version) continue;
		// If there are multiple builds of the same version, don't guess the source.
		change.info = ('info' in change) ? null : pkg;
	}
	return values(changes);
}

try { print(sprintf('%J\n', upgrades())); }
catch (err) { print('null\n'); }
PLAN
		else
			$ipkg_bin list-upgradable
		fi
	;;
"""

PARSE_PLAN_V1 = """let apkPlanError = false;

function parseApkUpgradable(rows)
{
	const changes = Object.create(null);
	apkPlanError = !Array.isArray(rows);
	if (!apkPlanError) {
		for (const row of rows) {
			const inst = row && packages.installed.pkgs[row.name];
			if (!isPkgInstalled(inst) || inst.version !== row.from || !row.version ||
			    (row.info && (row.info.name !== row.name || row.info.version !== row.version))) {
				apkPlanError = true;
				break;
			}
			const info = row.info || {};
			changes[row.name] = {
				...info, name: row.name, version: row.version, tag: row.tag,
				size: info['file-size'], installsize: info['installed-size']
			};
		}
	}
	packages.upgradable = apkPlanError ? Object.create(null) : changes;
	if (apkPlanError)
		ui.addNotification(null, E('p', {}, _('无法确认 APK 升级计划，请刷新软件包列表后重试。')), 'warning');
}

"""

# Older assembled trees contain the original parser. Upgrade only that exact
# implementation, and reject ambiguous or malformed rows before rendering.
PARSE_PLAN_V2 = PARSE_PLAN_V1.replace(
    "const inst = row && packages.installed.pkgs[row.name];",
    """if (!row || typeof row.name !== 'string' || !row.name || row.name in changes ||
			    typeof row.from !== 'string' || typeof row.version !== 'string' ||
			    (row.tag != null && typeof row.tag !== 'string')) {
				apkPlanError = true;
				break;
			}
			const inst = packages.installed.pkgs[row.name];""")


def plan_source(name):
    return Path(__file__).with_name(name).read_text(encoding="utf-8").rstrip() + "\n"


# Existing installations can have either parser. Match only known versions,
# including the enclosing shell syntax for the old ucode here-document.
PLAN = (PLAN_V1[:PLAN_V1.index("import { popen }")] + plan_source("package-upgrades.uc")
        + PLAN_V1[PLAN_V1.index("PLAN\n\t\telse"):])
PARSE_PLAN = plan_source("package-upgrades.js") + "\n"


def replace_once(text, old, new):
    """Reject missing or ambiguous upstream anchors, including partial duplicate patches."""
    if text.count(new) == 1 and old not in text.replace(new, ""):
        return text
    if new in text or text.count(old) != 1:
        raise ValueError(f"Unexpected LuCI package-manager input near {old[:65]!r}")
    return text.replace(old, new)


def patch_helper(text):
    anchor = "\tinstall|update|upgrade|remove)\n"
    text = text.replace(PLAN_V1, PLAN)
    if re.search(r"(?m)^[ \t]*list-upgradable[ \t]*\)", text.replace(PLAN, "")):
        raise ValueError("Unexpected existing list-upgradable implementation")
    text = replace_once(text, anchor, PLAN + anchor)
    text = replace_once(text, RUN_PACKAGE, RUN_WITH_URL)
    return replace_once(text, "list-installed|list-available|update", "list-installed|list-available|list-upgradable|update")


def patch_acl(text):
    # Authorize just the additional read action. Leave the write ACL untouched.
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Ambiguous duplicate package-manager ACL entry")
        return fields

    expected = json.loads(text, object_pairs_hook=unique_fields)
    files = expected["luci-app-package-manager"]["read"]["file"]
    cmd = "/" + HELPER + " list-upgradable"
    if cmd in files:
        if files[cmd] != ["exec"]:
            raise ValueError("Unexpected list-upgradable ACL")
        return text
    files[cmd] = ["exec"]
    anchor = '\t\t\t\t"/usr/libexec/package-manager-call list-available": [ "exec" ],\n'
    result = replace_once(text, anchor, anchor + anchor.replace("list-available", "list-upgradable"))
    if json.loads(result, object_pairs_hook=unique_fields) != expected:
        raise ValueError("Unexpected change to package-manager permissions")
    return result


def patch_view(text):
    # The installed view is minified. Keep upstream updates outside these exact expressions.
    anchor = "function display(pattern)\n"
    for parser in (PARSE_PLAN_V1, PARSE_PLAN_V2):
        text = text.replace(parser, PARSE_PLAN)
    if "function parseApkUpgradable(" in text.replace(PARSE_PLAN, ""):
        raise ValueError("Unexpected existing upgrade parser")
    edits = [
        ("installed:{providers:{},pkgs:{}}", "installed:{providers:{},pkgs:{}},upgradable:{}"),
        (anchor, PARSE_PLAN + anchor),
        ("E('h2',{},_('Software')),", "E('h2',{},_('Software')),E('div',{'id':'apk-plan-status','aria-live':'polite'}),"),
        ("if(pkgname!==pkg.name&&pkgname.match(i18n_filter))",
         "if(pkgname!==pkg.name&&!apkBroken.has(pkgname)&&pkgname.match(i18n_filter))"),
        ("argv,'json').then(function(res){dlg.removeChild(dlg.lastChild);",
         "argv,'json').then(res=>verifyApkUpgrade(res,argv)).then(function(res){dlg.removeChild(dlg.lastChild);"),
        ("if(res.code!==0)\ndlg.appendChild(E('p',_('The <em>",
         "if(res.verified)dlg.appendChild(E('p',{},[_('已核实所选软件包均已升级到目标版本。APK 仍报告此前的异常。')]));"
         "if(res.notice)dlg.appendChild(res.notice);if(res.code!==0&&!res.verified)\ndlg.appendChild(E('p',_('The <em>"),
        ("updateLists();if(res.code!==0)\nrejectFn", "updateLists();if(res.code!==0&&!res.verified)\nrejectFn"),
        ("const pkg=src.pkgs[name];let desc=pkg.description||'';let altsize=null;if(!pkg.size&&packages.available.pkgs[name])\n"
         "altsize=packages.available.pkgs[name].size;if(!desc&&packages.available.pkgs[name])\n"
         "desc=packages.available.pkgs[name].description||'';",
         "const candidate=L.hasSystemFeature('apk')&&currentDisplayMode!=='installed'?packages.upgradable[name]:null;"
         "const pkg=candidate||src.pkgs[name];const fallback=candidate||packages.available.pkgs[name]||{};"
         "let desc=pkg.description||fallback.description||'';const altsize=!pkg.size&&fallback.size;"),
        ("const avail=packages.available.pkgs[name];",
         "const avail=L.hasSystemFeature('apk')?packages.upgradable[name]:packages.available.pkgs[name];"),
        ("!avail||compareVersion(avail.version,pkg.version)<=0",
         "!avail||(!L.hasSystemFeature('apk')&&compareVersion(avail.version,inst.version)<=0)"),
        ("truncateVersion(pkg.version||'-'),truncateVersion(avail.version||'-'))",
         "truncateVersion(inst.version||'-'),truncateVersion(avail.version||'-'))+(avail.tag?' '+('%h'.format(avail.tag)):'')"),
        ("const inst=packages.installed.pkgs[name];ver=",
         "const inst=packages.installed.pkgs[name];const upgrade=L.hasSystemFeature('apk')?!!candidate:"
         "isPkgInstalled(inst)&&inst.version!==pkg.version;ver="),
        ("else if(isPkgInstalled(inst)&&inst.version!==pkg.version)", "else if(upgrade)"),
        ("let placeholder=_('No information available');",
         "let placeholder=apkPlanError&&currentDisplayMode==='updates'?_('无法确认 APK 升级计划'):_('No information available');"),
        ("const pkg=packages.available.pkgs[name];const depcache={};",
         "const pkg=(installcmd==='upgrade'&&packages.upgradable[name])||packages.available.pkgs[name];const depcache={};"),
        ("['list-installed'])]);", "['list-installed']),L.hasSystemFeature('apk')?"
         "fs.exec_direct('/usr/libexec/package-manager-call',['list-upgradable'],'json').catch(()=>null):null]);"),
        ("packages.installed={providers:{},pkgs:{}};", "packages.installed={providers:{},pkgs:{}};packages.upgradable={};"),
        ("parsePackageData(data[2],packages.installed);",
         "parsePackageData(data[2],packages.installed);if(L.hasSystemFeature('apk'))parseApkUpgradable(data[3]);"),
    ]
    for old, new in edits:
        text = replace_once(text, old, new)
    # Both installation and removal have version fields. Only change the installation dialog.
    anchor = "Details for package <em>%h</em>').format(pkg.name),[E('ul',{},[E('li','<strong>%s:</strong> %h'.format(_('Version'),pkg.version"
    text = replace_once(text, anchor, anchor + "+(pkg.tag?' '+pkg.tag:'')")
    return text if text.endswith("\n") else text + "\n"


def patch_root(root):
    files = PatchSet(root)
    outputs = {}
    for rel, mode, transform in ((HELPER, 0o755, patch_helper), (ACL, 0o644, patch_acl), (VIEW, 0o644, patch_view)):
        path = root / rel
        outputs[path] = transform(files.read_text(path))
        files.write(path, outputs[path], mode)
    add_web_repairs(files, root, outputs)
    files.commit()
    print("Verified LuCI APK URL installation, upgrade plan, read ACL and view.")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    patch_root(parser.parse_args().root)
