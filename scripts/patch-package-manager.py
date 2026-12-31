#!/usr/bin/env python3
"""Patch LuCI's APK upgrade list and URL installs in an assembled rootfs."""

import argparse
import json
import os
from pathlib import Path
import re
import subprocess

from luci_fixes import add_web_repairs
from luci_patch_files import PatchSet


HELPER = "usr/libexec/package-manager-call"
ACL = "usr/share/rpcd/acl.d/luci-app-package-manager.json"
VIEW = "www/luci-static/resources/view/package-manager.js"

# The LuCI manual-install dialog passes the URL as a single argument. Keep
# upstream option parsing, locking and JSON output for all operations.
RUN_PACKAGE = r'''				$cmd $action "$@" </dev/null >/tmp/ipkg.out 2>/tmp/ipkg.err'''
REPAIRS = Path(__file__).resolve().parents[1] / "files/usr/share/terry-luci"
RUN_WITH_URL = (REPAIRS / "apk-url.sh").read_text(encoding="utf-8").rstrip("\n")

# OpenWrt LuCI PR #9020, 0d234e9896efb8aa040dbbdd1c8f34fadafb0611.
# Keep the upstream shell actions and JS functions together. Adapt only the
# surrounding minified stable view; no local ucode solver or metadata query.
PLAN = r"""	list-available-versions)
		if [ "$ipkg_bin" = "apk" ]; then
			# A tagged repository may supply a version other than the default match.
			$ipkg_bin query --fields all --format json --available --all-matches \* 2>/dev/null
		fi
	;;
	list-upgradable)
		if [ $ipkg_bin = "apk" ]; then
			# A failed package script can make a complete simulation exit nonzero.
			# Return the status with the plan. --no-network would hide uncached packages.
			json_init
			plan=$(LC_ALL=C apk --no-progress --simulate upgrade --no-self-upgrade 2>&1)
			json_add_int code $?
			json_add_string stdout "$plan"
			json_dump
		else
			$ipkg_bin list-upgradable
		fi
	;;
"""
PARSE_PLAN = Path(__file__).with_name("package-upgrades.js").read_text(encoding="utf-8") + "\n"


def replace_once(text, old, new):
    """Reject missing or ambiguous upstream anchors, including partial duplicate patches."""
    if text.count(new) == 1 and old not in text.replace(new, ""):
        return text
    if new in text or text.count(old) != 1:
        raise ValueError(f"Unexpected LuCI package-manager input near {old[:65]!r}")
    return text.replace(old, new)


def inspect_helper(text, view):
    # Run precisely the same feature and transaction checks as the on-router
    # APK hook. The two inputs are data, never invoked as shell or JS code.
    result = subprocess.run(["lua5.1", str(REPAIRS / "package-manager.lua"), "--filter",
                             str(REPAIRS / "apk-url.sh")], input=(text + "\0" + view).encode(),
                            capture_output=True)
    if result.returncode:
        reason = result.stderr.decode(errors="replace").partition("\n")[0]
        raise ValueError(reason or "Cannot verify LuCI APK installation command")
    implementation, url, text = result.stdout.decode().split("\n", 2)
    if implementation == "native":
        return text, True, url
    anchors = re.findall(r"(?m)^[ \t]*install\|update\|upgrade\|remove[ \t]*\)\n", text)
    if len(anchors) != 1:
        raise ValueError("Unexpected package-manager install action")
    anchor = anchors[0]
    if re.search(r"(?m)^[ \t]*list-(?:upgradable|available-versions)[ \t]*\)", text.replace(PLAN, "")):
        raise ValueError("Unexpected existing list-upgradable implementation")
    text = replace_once(text, anchor, PLAN + anchor)
    text = replace_once(text, "list-installed|list-available|update", "list-installed|list-available|list-available-versions|list-upgradable|update")
    return text, False, url


def patch_helper(text):
    return inspect_helper(text, "")[0]


def patch_acl(text):
    # Only the two upstream queries need new read permissions.
    def unique_fields(pairs):
        fields = dict(pairs)
        if len(fields) != len(pairs):
            raise ValueError("Ambiguous duplicate package-manager ACL entry")
        return fields

    acl = json.loads(text, object_pairs_hook=unique_fields)
    files = acl["luci-app-package-manager"]["read"]["file"]
    if not isinstance(files, dict) or files.get("/" + HELPER + " list-available") != ["exec"]:
        raise ValueError("Unexpected list-available ACL")
    changed = False
    for action in ("list-available-versions", "list-upgradable"):
        cmd = "/" + HELPER + " " + action
        if cmd in files:
            if files[cmd] != ["exec"]:
                raise ValueError("Unexpected " + action + " ACL")
        else:
            files[cmd] = ["exec"]
            changed = True
    # Preserve all original bytes on repeated assembly and native installations.
    return json.dumps(acl, ensure_ascii=False, indent="\t") + "\n" if changed else text


def patch_view(text):
    # The installed view is minified. Keep upstream updates outside these exact expressions.
    anchor = "function display(pattern)\n"
    if "function parseApkUpgradable(" in text.replace(PARSE_PLAN, ""):
        raise ValueError("Unexpected existing upgrade parser")
    edits = [
        ("installed:{providers:{},pkgs:{}}", "installed:{providers:{},pkgs:{}},upgradable:Object.create(null),broken:new Map()"),
        (anchor, PARSE_PLAN + anchor),
        ("E('h2',{},_('Software')),", "E('h2',{},_('Software')),E('div',{'id':'apk-status','aria-live':'polite'}),"),
        ("if(i18n_filter){for(let pkgname in packages.available.pkgs)",
         "if(i18n_filter){const candidates=installcmd==='upgrade'&&L.hasSystemFeature('apk')?"
         "packages.upgradable:packages.available.pkgs;for(const pkgname in candidates)"),
        ("if(pkgname!==pkg.name&&pkgname.match(i18n_filter))",
         "if(pkgname!==pkg.name&&!packages.broken.has(pkgname)&&pkgname.match(i18n_filter))"),
        ("argv,'json').then(function(res){dlg.removeChild(dlg.lastChild);",
         "argv,'json').then(async function(res){const verified=await verifyApkUpgrade(res,argv).catch(()=>false);dlg.removeChild(dlg.lastChild);"),
        ("if(res.code!==0)\ndlg.appendChild(E('p',_('The <em>",
         "if(verified)dlg.appendChild(E('p',{},_('The selected packages are at the requested versions. "
         "APK still reports the previously broken packages.')));else if(res.code!==0)\ndlg.appendChild(E('p',_('The <em>"),
        ("updateLists();if(res.code!==0)\nrejectFn", "updateLists();if(res.code!==0&&!verified)\nrejectFn"),
        ("const pkg=src.pkgs[name];let desc=pkg.description||'';let altsize=null;if(!pkg.size&&packages.available.pkgs[name])\n"
         "altsize=packages.available.pkgs[name].size;if(!desc&&packages.available.pkgs[name])\n"
         "desc=packages.available.pkgs[name].description||'';",
         "const candidate=L.hasSystemFeature('apk')&&currentDisplayMode!=='installed'?packages.upgradable[name]:null;"
         "const pkg=candidate||src.pkgs[name];const fallback=candidate||packages.available.pkgs[name]||{};"
         "let desc=pkg.description||fallback.description||'';const altsize=!pkg.size&&fallback.size;"),
        ("const avail=packages.available.pkgs[name];",
         "const avail=L.hasSystemFeature('apk')?candidate:packages.available.pkgs[name];"),
        ("!avail||compareVersion(avail.version,pkg.version)<=0",
         "!avail||(!L.hasSystemFeature('apk')&&compareVersion(avail.version,inst.version)<=0)"),
        ("truncateVersion(pkg.version||'-'),truncateVersion(avail.version||'-'))",
         "truncateVersion(inst.version||'-'),truncateVersion(avail.version||'-'))+(candidate?.tag?' '+candidate.tag:'')"),
        ("const inst=packages.installed.pkgs[name];ver=",
         "const inst=packages.installed.pkgs[name];const upgrade=L.hasSystemFeature('apk')?!!candidate:"
         "isPkgInstalled(inst)&&inst.version!==pkg.version;ver="),
        ("else if(isPkgInstalled(inst)&&inst.version!==pkg.version)", "else if(upgrade)"),
        ("ver=truncateVersion(pkg.version||'-');if(!isPkgInstalled(inst))",
         "ver=truncateVersion(pkg.version||'-')+(candidate?.tag?' '+candidate.tag:'');if(!isPkgInstalled(inst))"),
        ("const pkg=packages.available.pkgs[name];const depcache={};",
         "const pkg=(installcmd==='upgrade'&&packages.upgradable[name])||packages.available.pkgs[name];const depcache={};"),
        ("['list-installed'])]);", "['list-installed']),L.hasSystemFeature('apk')?"
         "fs.exec_direct('/usr/libexec/package-manager-call',['list-upgradable'],'json').catch(()=>null):null,"
         "L.hasSystemFeature('apk')?fs.exec_direct('/usr/libexec/package-manager-call',['list-available-versions']).catch(()=>null):null]);"),
        ("packages.installed={providers:{},pkgs:{}};", "packages.installed={providers:{},pkgs:{}};packages.upgradable=Object.create(null);packages.broken=new Map();"),
        ("parsePackageData(data[2],packages.installed);",
         "parsePackageData(data[2],packages.installed);if(L.hasSystemFeature('apk')){"
         "const versions={providers:{},pkgs:{}};if(data[4])parseApkQueryJson(data[4],versions);"
         "updateApkStatus(data[3],versions.providers);}"),
    ]
    for old, new in edits:
        text = replace_once(text, old, new)
    # Older stable views accumulate language codes across refreshes.
    scan = "for(let pkgname in packages.installed.pkgs)\nif(pkgname.indexOf('luci-i18n-base-')===0)"
    text = replace_once(text, scan, "languages.splice(0,languages.length,'en');" + scan)
    # Both installation and removal have version fields. Only change the installation dialog.
    anchor = "Details for package <em>%h</em>').format(pkg.name),[E('ul',{},[E('li','<strong>%s:</strong> %h'.format(_('Version'),pkg.version"
    text = replace_once(text, anchor, anchor + "+(pkg.tag?' '+pkg.tag:'')")
    return text if text.endswith("\n") else text + "\n"


def patch_root(root):
    files = PatchSet(root)
    view = files.read_text(root / VIEW)
    helper, native, url = inspect_helper(files.read_text(root / HELPER), view)
    acl = files.read_text(root / ACL)
    outputs = {root / HELPER: helper, root / ACL: patch_acl(acl),
               root / VIEW: view if native else patch_view(view)}
    for path, text in outputs.items():
        files.write(path, text, 0o755 if path == root / HELPER else 0o644)
    add_web_repairs(files, root, outputs)
    files.commit()
    upgrade = "patched"
    if native:
        upgrade = "native" if outputs[root / ACL] == acl else "mixed"
    print(f"Verified LuCI APK upgrade plan ({upgrade}), URL installation ({url}), read ACL and view.")
    return {"upgrade": upgrade, "url": url}


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("root", type=Path)
    status = patch_root(parser.parse_args().root)
    if os.environ.get("RUNNER_TEMP"):
        report = Path(os.environ["RUNNER_TEMP"]) / "terry-package-manager-fixes.json"
        report.write_text(json.dumps(status) + "\n", encoding="utf-8")
