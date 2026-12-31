"""Check the package-manager upgrade helper, ACL and batch preflight offline."""

import importlib.util
import json
import os
from pathlib import Path
import shutil
import subprocess
import sys
import tempfile
import unittest
from unittest import mock


SCRIPTS = Path(__file__).resolve().parents[1] / "scripts"
sys.path.insert(0, str(SCRIPTS))
import luci_fixes as fixes
SPEC = importlib.util.spec_from_file_location("package_manager", SCRIPTS / "patch-package-manager.py")
manager = importlib.util.module_from_spec(SPEC)
SPEC.loader.exec_module(manager)

HELPER = """#!/bin/sh
	install|update|upgrade|remove)
			if flock -x 200; then
				pkmcmd="$cmd $action $@"
				$cmd $action "$@" </dev/null >/tmp/ipkg.out 2>/tmp/ipkg.err
				code=$?
				stdout=$(cat /tmp/ipkg.out)
			fi
	;;
list-installed|list-available|update
"""
NATIVE = r"""#!/bin/sh
	list-available-versions)
		if [ "$ipkg_bin" = "apk" ]; then
			$ipkg_bin query --fields all --format json --available --all-matches \* 2>/dev/null
		fi
	;;
	list-upgradable)
		if [ $ipkg_bin = "apk" ]; then
			json_init
			plan=$(LC_ALL=C apk --no-progress --simulate upgrade --no-self-upgrade 2>&1)
			json_add_int code $?
			json_add_string stdout "$plan"
			json_dump
		else
			$ipkg_bin list-upgradable
		fi
	;;
""" + HELPER.replace("list-available|update", "list-available|list-available-versions|list-upgradable|update")
VIEW = """fs.exec_direct('/usr/libexec/package-manager-call', [ 'list-upgradable' ], 'json');
fs.exec_direct('helper', ['list-available-versions']);
function parseApkUpgradable(plan, problems, providers) {
    if (plan.code !== problems.errors) return null;
    const flags = ['broken-script', 'broken-files', 'broken-xattr'];
    delete changes[name];
}
updateApkStatus(data[3], versions.providers);
verifyApkUpgrade(res, argv);
languages.splice(0, languages.length, 'en');
const candidates = installcmd === 'upgrade' && L.hasSystemFeature('apk') ? packages.upgradable : packages.available.pkgs;
packages.broken.has(pkgname);
current.version === packages.upgradable[name].version;
"""
ACL = """{
    "luci-app-package-manager": {
        "read": {"file": {
\t\t\t\t"/usr/libexec/package-manager-call list-available": [ "exec" ],
            "unrelated": ["read"]
        }},
        "write": {"file": {"unrelated": ["write"]}}
    }
}
"""


class PackageManager(unittest.TestCase):
    def test_native_upgrade_protocol_kept_and_url_and_read_acl_filled_independently(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initial = {manager.HELPER: NATIVE, manager.ACL: ACL, manager.VIEW: VIEW,
                       fixes.RULES: '{"display.js":{}}'}
            for rel, text in initial.items():
                path = root / rel
                path.parent.mkdir(parents=True)
                path.write_bytes(text.encode())
            self.assertEqual(manager.patch_root(root), {"upgrade": "mixed", "url": "patched"})
            self.assertEqual((root / manager.HELPER).read_text(),
                             NATIVE.replace(manager.RUN_PACKAGE, manager.RUN_WITH_URL))
            self.assertEqual((root / manager.ACL).read_text(), manager.patch_acl(ACL))
            self.assertEqual((root / manager.VIEW).read_text(), VIEW)
            previous = (root / fixes.RULES).read_bytes()
            self.assertEqual(manager.patch_root(root), {"upgrade": "native", "url": "patched"})
            self.assertEqual(previous, (root / fixes.RULES).read_bytes())

    def test_native_url_with_or_without_native_plan_is_not_duplicated(self):
        url = manager.RUN_WITH_URL.replace("# apk add only", "# Original maintainer\n\t# apk add only")
        for text, view, expected in ((HELPER, "old JS", False), (NATIVE, VIEW, True)):
            patched, native, url_status = manager.inspect_helper(text.replace(manager.RUN_PACKAGE, url), view)
            self.assertEqual(native, expected)
            self.assertEqual(url_status, "native")
            self.assertEqual(patched.count(url), 1)
            self.assertEqual(patched.count(manager.PLAN), int(not expected))

    def test_unknown_combinations_and_unsafe_url_changes_rejected(self):
        for text, view in (
                (NATIVE, VIEW.replace("verifyApkUpgrade(res, argv);", "")),
                (NATIVE, VIEW.replace("languages.splice", "languages.slice")),
                (NATIVE, VIEW.replace("packages.upgradable :", "packages.available.pkgs :")),
                (NATIVE.replace("json_add_int code $?", "json_add_int code 0"), VIEW),
                (NATIVE + "  list-upgradable )\n", VIEW),
                (NATIVE.replace("--no-progress", "--simulate"), VIEW),
                (NATIVE.replace("--simulate", "--no-network"), VIEW),
                (NATIVE.replace("--all-matches", ""), VIEW),
                (NATIVE.replace(manager.RUN_PACKAGE, manager.RUN_WITH_URL.replace("apk verify", "true")), VIEW),
                (NATIVE.replace('if flock -x 200; then', 'if true; then'), VIEW)):
            with self.assertRaises(ValueError):
                manager.inspect_helper(text, view)

    def test_helper_allows_equivalent_indentation_and_option_order(self):
        reformatted = NATIVE.expandtabs(4).replace("list-upgradable)", "list-upgradable )")
        variant = reformatted.replace("--no-progress --simulate", "--simulate --no-progress")
        for text in (reformatted, variant):
            with self.subTest(variant=text == variant):
                changed, native, status = manager.inspect_helper(text, VIEW)
                self.assertTrue(native)
                self.assertEqual(status, "patched")
                self.assertEqual(changed, text.replace(manager.RUN_PACKAGE.expandtabs(4), manager.RUN_WITH_URL))
                self.assertEqual(manager.inspect_helper(changed, VIEW), (changed, True, "patched"))
        legacy = manager.patch_helper(HELPER.expandtabs(4))
        self.assertEqual(manager.patch_helper(legacy), legacy)

    def test_plans_cover_helper_acl_and_frontend_as_one_package(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initial = {manager.HELPER: HELPER, manager.ACL: ACL, manager.VIEW: "stock JS"}
            for rel, text in {**initial, fixes.RULES: '{"display.js":{}}'}.items():
                path = root / rel
                path.parent.mkdir(parents=True)
                path.write_bytes(text.encode())
            # The assembled view itself is exercised by test_package_manager.js.
            with mock.patch.object(manager, "patch_view", return_value="solver JS"):
                manager.patch_root(root)
                prior = (root / fixes.RULES).read_bytes()
                manager.patch_root(root)
            self.assertEqual(prior, (root / fixes.RULES).read_bytes())
            rules = json.loads(prior)
            self.assertEqual(set(rules), set(fixes.WEB_FILES))
            for rel, text in initial.items():
                output = (root / rel).read_bytes().decode()
                self.assertEqual(rules[Path(rel).name]["hashes"], {fixes.digest(text): fixes.digest(output)})

    def test_helper_is_idempotent_and_rejects_existing_implementation(self):
        patched = manager.patch_helper(HELPER)
        self.assertEqual(manager.patch_helper(patched), patched)
        self.assertEqual(patched.count(manager.PLAN), 1)
        self.assertEqual(patched.count(manager.RUN_WITH_URL), 1)
        for text in (HELPER + HELPER, "  list-upgradable )\n" + HELPER, patched + "list-upgradable)\n",
                     HELPER.replace(manager.RUN_PACKAGE, ""), patched + manager.RUN_PACKAGE):
            with self.assertRaises(ValueError):
                manager.patch_helper(text)

    def test_upstream_contract_on_stable_and_native_helpers(self):
        for helper in (manager.patch_helper(HELPER), NATIVE):
            self.assertIn("LC_ALL=C apk --no-progress --simulate upgrade --no-self-upgrade", helper)
            self.assertIn("list-available-versions)", helper)
            self.assertIn("--available --all-matches", helper)
            self.assertNotIn("ucode", helper)
            self.assertTrue(manager.inspect_helper(helper, VIEW)[1])
        for part in ("--no-self-upgrade", "--all-matches", "list-available-versions)"):
            with self.subTest(part=part), self.assertRaises(ValueError):
                manager.inspect_helper(NATIVE.replace(part, ""), VIEW)

    def test_reused_plan_replays_both_fixes_on_stock_apk(self):
        new = manager.patch_helper(HELPER)
        legacy = new.replace(manager.RUN_WITH_URL, manager.RUN_PACKAGE)
        spec = fixes.plan("package-manager-call", HELPER, legacy)
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            helper, rules = root / manager.HELPER, root / fixes.RULES
            for path in (helper, rules):
                path.parent.mkdir(parents=True, exist_ok=True)
            helper.write_bytes(legacy.encode())
            for valid in (True, False):
                if not valid:
                    spec["hashes"] = {"0" * 64: fixes.digest(legacy)}
                rules.write_text(json.dumps({helper.name: spec}))
                files = fixes.PatchSet(root)
                if not valid:
                    with self.assertRaisesRegex(ValueError, "Unverified original"):
                        fixes.add_web_repairs(files, root, {helper: new})
                    continue
                fixes.add_web_repairs(files, root, {helper: new})
                files.commit()
                rebuilt = json.loads(rules.read_bytes())[helper.name]
                self.assertEqual(rebuilt, fixes.plan(helper.name, HELPER, new))
                output = HELPER
                for old, replacement in rebuilt["edits"]:
                    self.assertEqual(output.count(old), 1)
                    output = output.replace(old, replacement)
                self.assertEqual(output, new)

    def test_read_acl_is_unique_and_preserves_equivalent_formats(self):
        patched = manager.patch_acl(ACL)
        expected = json.loads(ACL)
        for action in ("list-available-versions", "list-upgradable"):
            expected["luci-app-package-manager"]["read"]["file"]["/" + manager.HELPER + " " + action] = ["exec"]
        self.assertEqual(json.loads(patched), expected)
        for existing in (patched, json.dumps(expected), json.dumps(expected, indent=2)):
            self.assertEqual(manager.patch_acl(existing), existing)
        key = '"/usr/libexec/package-manager-call list-upgradable"'
        duplicate = patched.replace(key, f'{key}: ["exec"], {key}')
        for ambiguous in (duplicate, patched.replace('"exec"', '"write"'),
                          ACL.replace('"unrelated": ["read"]', f'{key}: ["write"]')):
            with self.assertRaises(ValueError):
                manager.patch_acl(ambiguous)

    def test_acl_repairs_missing_queries_by_structure_and_replays_stock_bytes(self):
        partial = json.loads(ACL)
        fields = partial["luci-app-package-manager"]["read"]["file"]
        fields["/" + manager.HELPER + " list-upgradable"] = ["exec"]
        for stock in (ACL.expandtabs(4), json.dumps(json.loads(ACL)), json.dumps(partial, indent=2)):
            with self.subTest(stock=stock):
                updated = manager.patch_acl(stock)
                self.assertEqual(json.loads(updated), json.loads(manager.patch_acl(ACL)))
                self.assertEqual(manager.patch_acl(updated), updated)
                spec = fixes.plan(Path(manager.ACL).name, stock, updated)
                self.assertEqual(fixes.undo_edits(spec, updated), stock)
                for old, new in spec["edits"]:
                    self.assertEqual(stock.count(old), 1)
                    stock = stock.replace(old, new)
                self.assertEqual(stock, updated)

    def test_unknown_view_leaves_helper_and_acl_untouched(self):
        with tempfile.TemporaryDirectory() as directory:
            root = Path(directory)
            initial = {manager.HELPER: HELPER, manager.ACL: ACL, manager.VIEW: "unknown layout"}
            for rel, text in initial.items():
                path = root / rel
                path.parent.mkdir(parents=True)
                path.write_bytes(text.encode())
            with self.assertRaises(ValueError):
                manager.patch_root(root)
            for rel, text in initial.items():
                self.assertEqual((root / rel).read_bytes(), text.encode())


BUSYBOX = os.environ.get("BUSYBOX", "busybox")


@unittest.skipUnless(shutil.which(BUSYBOX), "requires BusyBox ash")
class UrlInstall(unittest.TestCase):
    # Exercise the actual shell fragment with no network or host package access.
    URL = "https://example.invalid/pkg.apk?name=[1-3]&key=a%2Bb"
    STUBS = r"""
ipkg_bin=$1; action=$2; cmd=$3; failure=$4; shift 4
curl() {
    printf 'curl %s\n' "$*" >>calls
    while [ "$1" != -o ]; do shift; done
    [ "$3" = -- ] && [ "$#" = 4 ] || return 12
    printf apk >"$2"
    [ "$failure" != curl ]
}
apk() {
    printf 'apk %s\n' "$*" >>calls
    if [ "$1" = verify ]; then
        [ -s "$2" ] && [ "$failure" != verify ]
    elif [ "$failure" = add ]; then
        return 17
    else
        echo installed
    fi
}
opkg() { printf 'opkg %s\n' "$*" >>calls; }
"""

    def execute(self, *args, package="apk", action="add", flags="", failure="", status=0):
        command = self.STUBS + manager.RUN_WITH_URL.replace("/tmp/", "./")
        with tempfile.TemporaryDirectory() as cwd:
            result = subprocess.run([BUSYBOX, "ash", "-c", command, "test", package, action,
                                     package + flags, failure, *args], cwd=cwd, capture_output=True)
            self.assertEqual(result.returncode, status, result.stderr)
            root = Path(cwd)
            self.assertFalse(list(root.glob("luci-apk.*")))
            trace = root / "calls"
            return trace.read_text().splitlines() if trace.exists() else []

    def test_url_verifies_before_adding_and_keeps_flags(self):
        download, verify, add = self.execute(self.URL, flags=" --force-overwrite")
        self.assertIn("--globoff", download)
        self.assertIn("--proto-redir =https ", download)
        self.assertTrue(download.endswith(" -- " + self.URL))
        self.assertRegex(verify, r"^apk verify \./luci-apk\.\w{6}/package\.apk$")
        self.assertEqual(add, verify.replace("verify", "--force-overwrite add"))
        self.assertIn("--proto-redir =http,https ", self.execute("http://example.invalid/a.apk")[0])

    def test_errors_stop_the_transaction_and_clean_up(self):
        for error, calls, status in (("curl", 1, 1), ("verify", 2, 1), ("add", 3, 17)):
            with self.subTest(error=error):
                self.assertEqual(len(self.execute(self.URL, failure=error, status=status)), calls)
        self.assertEqual(self.execute("file:///tmp/test.apk", status=1), [])
        self.assertEqual(self.execute(self.URL, "second", status=1), [])

    def test_non_url_actions_unchanged(self):
        self.assertEqual(self.execute("luci", "curl"), ["apk add luci curl"])
        self.assertEqual(self.execute("/tmp/upload.apk"), ["apk add /tmp/upload.apk"])
        self.assertEqual(self.execute("luci", action="upgrade"), ["apk upgrade luci"])
        self.assertEqual(self.execute(action="update"), ["apk update"])
        self.assertEqual(self.execute(self.URL, package="opkg", action="install"),
                         ["opkg install " + self.URL])

    def test_passwall_upgrade_forwards_only_selected_packages(self):
        main, zh = "luci-app-passwall", "luci-i18n-passwall-zh-cn"
        for targets in ((main,), (zh,), (zh, main), ("extra", zh, main)):
            with self.subTest(targets=targets):
                self.assertEqual(self.execute(*targets, action="upgrade", flags=" --force-overwrite"),
                                 ["apk --force-overwrite upgrade " + " ".join(targets)])

    def test_upstream_queries_preserve_summary_stderr_and_status(self):
        stub = r"""
ipkg_bin=apk
apk() {
    if [ "$*" = 'query --fields all --format json --available --all-matches *' ]; then
        echo '[{"name":"extra","version":"2"}]'
        return 0
    fi
    [ "$LC_ALL:$*" = "C:--no-progress --simulate upgrade --no-self-upgrade" ] || return 2
    echo '(1/1) Upgrading extra (1 -> 2)'
    echo '1 error; 1 MiB in 4 packages' >&2
    return 1
}
json_init() { :; }
json_add_int() { echo "$1:$2"; }
json_add_string() { echo "$1:$2"; }
json_dump() { :; }
case "$1" in
"""
        for body in (manager.patch_helper(HELPER), manager.inspect_helper(NATIVE, VIEW)[0]):
            code = stub + body[body.index("\tlist-available-versions)"):body.index("\tinstall|update")] + "esac\n"
            for action, expected in (
                ("list-available-versions", '[{"name":"extra","version":"2"}]\n'),
                ("list-upgradable", "code:1\nstdout:(1/1) Upgrading extra (1 -> 2)\n1 error; 1 MiB in 4 packages\n"),
            ):
                result = subprocess.check_output([BUSYBOX, "ash", "-c", code, "helper", action], text=True)
                self.assertEqual(result, expected)


if __name__ == "__main__":
    unittest.main()
