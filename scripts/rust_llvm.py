"""Limit Rust's LLVM build to the x86 backend and one link job."""
from pathlib import Path
import re
import sys


def tune(recipe):
    text = recipe.read_text()
    blocks = list(re.finditer(r"^HOST_CONFIGURE_ARGS[ \t]*:?=(?:[^\n]*\\\n)*[^\n]*", text, re.M))
    if len(blocks) != 1:
        raise ValueError("Expected one Rust HOST_CONFIGURE_ARGS assignment")
    block, = blocks
    args = block.group()
    # Keep target flags last and preserve the recipe layout used by existing checkpoints.
    tail = " \\\n\t$(TARGET_CONFIGURE_ARGS)"
    if not args.endswith(tail):
        raise ValueError("Unexpected Rust host configuration layout")
    for key, value in (("targets", "X86"), ("link-jobs", "1")):
        flag = f"--set=llvm.{key}={value}"
        args, count = re.subn(rf"(?<!\S)--set=llvm\.{key}=\S+", flag, args)
        if count > 1:
            raise ValueError(f"Duplicate Rust LLVM option: {key}")
        if not count:
            args = args.removesuffix(tail) + " " + flag + tail
    if args != block.group():
        recipe.write_text(text[:block.start()] + args + text[block.end():])


if __name__ == "__main__":
    tune(Path(sys.argv[1]))
