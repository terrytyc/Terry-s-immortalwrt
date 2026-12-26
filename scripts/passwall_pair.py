"""Install a target-only apk-tools hook for paired PassWall updates."""

import re
import shutil
import sys
from pathlib import Path


ANCHOR = "$(eval $(call BuildPackage,apk-mbedtls))"
HOOK = """define Terry/PassWallPair
	python3 "$(CURDIR)/passwall_pair.py" "$(PKG_BUILD_DIR)/src/commit.c"
endef
Hooks/Prepare/Post += Terry/PassWallPair

"""
HEADER = "passwall-pair.h"
SOLVE = "\tr = apk_solver_solve(db, solver_flags, world, &changeset);"
GUARDED = """	if (pw_solve_pair(db, solver_flags, world, &changeset))
		r = 0;
	else
		r = apk_solver_solve(db, solver_flags, world, &changeset);"""


def verify_passwall(packages):
    main, zh = "luci-app-passwall", "luci-i18n-passwall-zh-cn"
    selected = [p for p in packages if p["name"] in (main, zh)]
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


def pin_world(content, packages):
    pair = verify_passwall(packages)
    if not pair:
        raise ValueError("Missing PassWall pair in selected packages")
    for name, row in pair.items():
        entry = name + "=" + row["version"]
        pattern = rf"^{re.escape(name)}(?:[@=<>~].*)?$"
        if re.findall(pattern, content, re.M) not in ([name], [entry]):
            raise ValueError("Unexpected PassWall APK world entry for " + name)
        content = re.sub(pattern, entry, content, flags=re.M)
    return content


def install(recipe, feeds):
    index = feeds.read_text().partition("\n")[0]
    if not re.fullmatch(r"https://master\.dl\.sourceforge\.net/project/openwrt-passwall-build/"
                        r"releases/packages-[0-9]+\.[0-9]+/x86_64/passwall_luci/packages\.adb", index):
        raise ValueError("Unexpected signed PassWall LuCI index")
    makefile = recipe / "Makefile"
    text = makefile.read_text()
    if text.count(ANCHOR) != 1 or ("Terry/PassWallPair" in text and text.count(HOOK) != 1):
        raise ValueError("Unknown apk-tools target recipe")
    if HOOK not in text:
        makefile.write_text(text.replace(ANCHOR, HOOK + ANCHOR))
    shutil.copyfile(__file__, recipe / "passwall_pair.py")
    header = Path(__file__).with_name(HEADER).read_text()
    (recipe / HEADER).write_text(header.replace("@PASSWALL_INDEX@", index))


def patch(source):
    entry = "\nint apk_solver_commit_changeset(struct apk_database *db,"
    before = "\tif (run_commit_hooks(db, PRE_COMMIT_HOOK) == -2)"
    precache = "\tif (pw_precache(db, changeset, world) < 0) return -1;\n\n"
    include = f'\n#include "{HEADER}"\n'
    code = source.read_text()
    if (any(code.count(token) != 1 for token in (entry, before, SOLVE))
            or not code.index(entry) < code.index(before) < code.index(SOLVE)):
        raise ValueError("Unknown apk-tools commit implementation")
    if include not in code and "pw_solve_pair" not in code:
        code = code.replace(entry, include + entry).replace(before, precache + before).replace(SOLVE, GUARDED)
    if any(code.count(token) != 1 for token in (include + entry, precache + before, GUARDED)):
        raise ValueError("Unexpected PassWall solver hook")
    shutil.copyfile(Path(__file__).with_name(HEADER), source.with_name(HEADER))
    source.write_text(code)


if __name__ == "__main__":
    if sys.argv[1] == "--install":
        install(Path(sys.argv[2]), Path(sys.argv[3]))
    else:
        patch(Path(sys.argv[1]))
