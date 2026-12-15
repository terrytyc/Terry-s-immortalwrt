"""Backport ucode 1294001 after the distribution's patches, for the target only."""
from pathlib import Path
import re
import shutil
import sys


COMMIT = "1294001ec6cbeea038b15d3a023efd7a6293e81d"
MODULE = "ucode-mod-uloop"
MARKER = "terry-uloop-task"
REASON = "source-built uloop.task callback fix " + COMMIT
HOOK = f"""define Terry/UloopTask
	python3 "$(CURDIR)/ucode_uloop.py" "$(PKG_BUILD_DIR)/lib/uloop.c" "$(STAGING_DIR)/pkginfo/{MARKER}"
endef
Hooks/Prepare/Post += Terry/UloopTask

"""
ANCHOR = "$(eval $(call BuildPackage,libucode))"
OLD = """cbs = ucv_array_new(NULL);
	ucv_array_set(cbs, 0, ucv_get(output_cb));
	ucv_array_set(cbs, 1, ucv_get(input_cb));
	ucv_resource_value_set(task->cb.obj, 1, ucv_get(cbs));"""
FIXED = OLD.replace("ucv_get(cbs)", "cbs")
PATCHED = FIXED + f" /* backport {COMMIT} */"


def install(recipe):
    makefile = recipe / "Makefile"
    text = makefile.read_text()
    if text.count(ANCHOR) != 1:
        raise ValueError("Unknown ucode recipe, review the target prepare hook")
    if HOOK not in text:
        if "Terry/UloopTask" in text:
            raise ValueError("Conflicting ucode prepare hook")
        makefile.write_text(text.replace(ANCHOR, HOOK + ANCHOR))
    shutil.copyfile(__file__, recipe / "ucode_uloop.py")


def repair(source, marker):
    # Only the callback *array* transfers ownership. Both callbacks still need ucv_get().
    text = source.read_text()
    functions = re.findall(r"^uc_uloop_task\([^\n]*\)\n\{\n.*?^\}", text, re.M | re.S)
    if len(functions) != 1:
        raise ValueError("Unexpected uc_uloop_task definition")
    body = functions[0]
    # A newer implementation adds a failure path below the successful return.
    forms = [form for form in (OLD, FIXED, PATCHED) if form + "\n\n\tok_return(task->cb.obj);" in body]
    if (len(forms) != 1 or body.count(OLD) + body.count(FIXED) != 1
            or re.search(r"ucv_put\s*\(\s*cbs\b", body)):
        raise ValueError("Unknown uloop task ownership, review upstream before packaging")
    if forms[0] == OLD:
        source.write_text(text.replace(body, body.replace(OLD, PATCHED), 1))
    state = "upstream" if forms[0] == FIXED else COMMIT
    # pkginfo is retained even when package build directories are pruned.
    marker.parent.mkdir(parents=True, exist_ok=True)
    marker.write_text(state + "\n")
    print(f"{MODULE} task callback ownership: {state}")


def backported(root):
    markers = list(root.glob("staging_dir/target-*/pkginfo/" + MARKER))
    if len(markers) != 1:
        raise ValueError("Missing or ambiguous ucode task repair receipt")
    state = markers[0].read_text().strip()
    if state not in (COMMIT, "upstream"):
        raise ValueError("Invalid ucode task repair receipt")
    return state == COMMIT


if __name__ == "__main__":
    if sys.argv[1] == "--install":
        install(Path(sys.argv[2]))
    else:
        repair(Path(sys.argv[1]), Path(sys.argv[2]))
