"""Update only the known ImmortalWrt msd_lite snapshot, preserving its service files."""
from datetime import date
from pathlib import Path
import re
import sys


PACKAGE = "msd_lite"
REPO = "https://github.com/rozhuk-im/msd_lite"
COMMIT = "4543cb88e138af872b4aa57fcefc218149cde108"
SOURCE = REPO + "/tree/" + COMMIT
REASON = "source-built msd_lite with crash fix 0f24ea61 and liblcb acb0c1fd"
DAY = "2026-11-22"
VERSION = DAY.replace("-", ".") + "~" + COMMIT[:8] + "-r1"
RECORD = f"{PACKAGE} {REPO} {DAY} {COMMIT}"
RECIPE = "feeds/packages/net/msd_lite/Makefile"

OLD = ("2026-07-21", "fa68e131343fb58c67ad77b2d26f2cb7c49a2c95",
       "2bea5dc389328b5f885abc14215134db62f8c26052c859340e1c1f85872af2fb")
# include/download.mk packs the Git checkout with its recursive submodules.
NEW = (DAY, COMMIT, "50ddb492d82158e43573a0baaa9b06c9d5c3303a307aa7648b2ecbe0cb447fe7")
FIELDS = ("PKG_SOURCE_DATE", "PKG_SOURCE_VERSION", "PKG_MIRROR_HASH")


def snapshot(text):
    def field(name):
        lines = re.findall(rf"^[ \t]*{name}[ \t]*[:?+]?=.*$", text, re.M)
        if len(lines) != 1 or not lines[0].startswith(name + ":="):
            raise ValueError("Unexpected msd_lite assignment for " + name)
        return lines[0].split(":=", 1)[1]

    if (field("PKG_NAME") != PACKAGE or field("PKG_SOURCE_PROTO") != "git"
            or field("PKG_SOURCE_URL") != REPO + ".git"):
        raise ValueError("Unexpected msd_lite source")
    values = tuple(map(field, FIELDS))
    day, commit, digest = values
    if values in (OLD, NEW) and field("PKG_RELEASE") == "1":
        # The mirror hash includes the generated version directory and src/liblcb.
        if re.search(r"^[ \t]*PKG_(?:VERSION|SOURCE(?:_SUBDIR|_SUBMODULES)?)[ \t]*[:?+]?=", text, re.M):
            raise ValueError("Unexpected msd_lite source archive override")
        return values
    if (date.fromisoformat(day) > date.fromisoformat(DAY) and commit not in (OLD[1], COMMIT)
            and re.fullmatch("[0-9a-f]{40}", commit) and re.fullmatch("[0-9a-f]{64}", digest)):
        return values
    raise ValueError("Unknown msd_lite snapshot, review upstream before packaging")


def backported(root):
    records = [line for line in (root / ".terry-source-versions").read_text().splitlines()
               if line.startswith(PACKAGE + " ")]
    if records and (records != [RECORD] or snapshot((root / RECIPE).read_text()) != NEW):
        raise ValueError("Unexpected msd_lite source record")
    return bool(records)


def prepare(root):
    recipe = root / RECIPE
    text = recipe.read_text()
    if backported(root) or snapshot(text) != OLD:
        return
    for name, old, new in zip(FIELDS, OLD, NEW):
        text = re.sub(rf"^{name}:={re.escape(old)}$", f"{name}:={new}", text, flags=re.M)
    recipe.write_text(text)
    with (root / ".terry-source-versions").open("a") as versions:
        print(RECORD, file=versions)


if __name__ == "__main__":
    prepare(Path(sys.argv[1]))
