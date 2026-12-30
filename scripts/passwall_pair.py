"""Give only the selected PassWall UI pair its native APK repository tag."""

import argparse
import json
import re
from pathlib import Path

from luci_patch_files import PatchSet


NAMES = ("luci-app-passwall", "luci-i18n-passwall-zh-cn")
INDEX = r"""	(cd $(PACKAGE_DIR_ALL) && $(STAGING_DIR_HOST)/bin/apk mkndx \
			--root $(TOPDIR) \
			--keys-dir $(TOPDIR) \
			--allow-untrusted \
			$(if $(CONFIG_SIGNED_PACKAGES),--sign $(BUILD_KEY_APK_SEC),) \
			--output packages.adb \
			*.apk; \
	)
"""
INSTALL = r"""	$(file >$(TMP_DIR)/apk_install_list,\
	    $(foreach pkg,$(shell cat $(PACKAGE_INSTALL_FILES) 2>/dev/null),$(pkg)$(call GetABISuffix,$(pkg))))
	$(call apk,$(TARGET_DIR)) add --no-cache --initdb --no-scripts --arch $(ARCH_PACKAGES) \
		--repositories-file /dev/null --repository file://$(PACKAGE_DIR_ALL)/packages.adb \
		$(if $(CONFIG_SIGNED_PACKAGES),,--allow-untrusted) \
		$$(cat $(TMP_DIR)/apk_install_list) \
"""


def verify_passwall(packages):
    main, zh = NAMES
    selected = [p for p in packages if p["name"] in NAMES]
    pair = {p["name"]: p for p in selected}
    if not pair:
        return {}
    if len(selected) != 2 or len(pair) != 2 or any(
            p["kind"] != "third-party" or p["arch"] != "noarch" for p in selected):
        raise ValueError("Incomplete or duplicate PassWall release pair")
    version = pair[zh]["version"]
    if not (re.fullmatch(r"[0-9]+\.[0-9]+\.[0-9]+", version)
            and re.fullmatch(re.escape(version) + r"-r[0-9]+", pair[main]["version"])
            and pair[main]["source"].rsplit("/", 1)[0] == pair[zh]["source"].rsplit("/", 1)[0]):
        raise ValueError("PassWall translation and main package must come from the same release")
    return pair


def require_pair(packages):
    pair = verify_passwall(packages)
    if not pair:
        raise ValueError("Missing PassWall pair in selected packages")
    return pair


def install(root):
    """Split the local index for package/install, preserving the upstream signing policy."""
    edits = PatchSet(root)
    pair = require_pair(json.loads(edits.read_bytes(root / ".terry-apk-origins.json"))["packages"])
    files = " ".join(name + "-" + pair[name]["version"] + ".apk" for name in NAMES)
    # If either file occurs in both indexes, apk can record an untagged
    # installation even when the corresponding world entry is tagged.
    ordinary = f"$(filter-out {files},$(notdir $(wildcard $(PACKAGE_DIR_ALL)/*.apk)))"
    indexes = INDEX.replace("*.apk;", ordinary + ";") + INDEX.replace(
        "packages.adb", "passwall.adb").replace("*.apk;", files + ";")
    suffix = "$(call GetABISuffix,$(pkg))"
    tag = "$(if $(filter " + " ".join(NAMES) + ",$(pkg)),@passwall)"
    tagged = INSTALL.replace(suffix, suffix + tag).replace(
        "file://$(PACKAGE_DIR_ALL)/packages.adb",
        "file://$(PACKAGE_DIR_ALL)/packages.adb --repository '@passwall file://$(PACKAGE_DIR_ALL)/passwall.adb'")
    recipe = root / "package/Makefile"
    text = edits.read_text(recipe)
    if "@passwall" in text or "passwall.adb" in text:
        if (text.count(indexes) == text.count(tagged) == 1 and text.count("@passwall") == 2
                and text.count("passwall.adb") == 2 and INDEX not in text and INSTALL not in text):
            return
        raise ValueError("Conflicting PassWall installation recipe")
    if text.count(INDEX) != 1 or text.count(INSTALL) != 1 or text.index(INDEX) > text.index(INSTALL):
        raise ValueError("Unknown APK image installation recipe")
    edits.write(recipe, text.replace(INDEX, indexes).replace(INSTALL, tagged), mode=recipe.stat().st_mode & 0o777)
    edits.commit()


def recovery(root, target):
    """Keep the authenticated upstream index without adding an active repository."""
    share = target / "usr/share/terry-passwall"
    command = Path("usr/sbin/terry-passwall-feed")
    edits = PatchSet(target)
    edits.write(share / "packages.adb", (root / ".terry-passwall-luci.adb").read_bytes(), mode=0o444)
    edits.write(share / "online.list", (root / "files/etc/apk/repositories.d/passwall.list").read_bytes(), mode=0o444)
    edits.write(target / command, (Path(__file__).resolve().parents[1] / "files" / command).read_bytes(), mode=0o755)
    edits.commit()


def check_installed(content, packages, database):
    """Verify the request and apk's actual provider. Never repair just one of them."""
    pair = require_pair(packages)
    entries = [word for word in content.split()
               if re.split(r"[@=<>~]", word.lstrip("!"), maxsplit=1)[0] in pair
               or re.search(r"@passwall(?:[=<>~]|$)", word)]
    if sorted(entries) != sorted(name + "@passwall" for name in NAMES):
        raise ValueError("Unexpected PassWall APK world entries")
    seen = set()
    for stanza in database.split("\n\n"):
        names = re.findall(r"^P:(.*)$", stanza, re.M)
        tags = re.findall(r"^s:(.*)$", stanza, re.M)
        if not any(name in pair for name in names) and "passwall" not in tags:
            continue
        if (len(names) != 1 or names[0] not in pair or names[0] in seen or tags != ["passwall"]
                or re.findall(r"^V:(.*)$", stanza, re.M) != [pair[names[0]]["version"]]):
            raise ValueError("Unexpected PassWall APK installed version or provider")
        seen.add(names[0])
    if seen != pair.keys():
        raise ValueError("Missing installed PassWall release pair")


if __name__ == "__main__":
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("source", type=Path)
    mode = parser.add_mutually_exclusive_group()
    mode.add_argument("--recovery", type=Path, metavar="ROOTFS")
    mode.add_argument("--verify", nargs=2, type=Path, metavar=("WORLD", "INSTALLED"))
    args = parser.parse_args()
    if args.recovery:
        recovery(args.source, args.recovery)
    elif args.verify:
        world, database = args.verify
        receipt = json.loads((args.source / ".terry-apk-origins.json").read_bytes())
        check_installed(world.read_text(), receipt["packages"], database.read_text())
    else:
        install(args.source)
