"""Stage and validate LuCI rootfs changes before replacing package files."""

from contextlib import ExitStack
import os
from pathlib import Path
import stat
import tempfile


def _snapshot(path):
    try:
        meta = path.lstat()
    except FileNotFoundError:
        return None
    if not stat.S_ISREG(meta.st_mode):
        raise ValueError(f"Expected a regular LuCI file: {path}")
    return path.read_bytes(), stat.S_IMODE(meta.st_mode)


class PatchSet:
    """A batch belongs to one disposable build tree. Paths include the root."""

    def __init__(self, root):
        self.root = Path(root).resolve(strict=True)
        if self.root == self.root.parent or not self.root.is_dir():
            raise ValueError("Expected an assembled rootfs directory")
        self.originals = {}
        self.pending = {}

    def _path(self, path):
        path = Path(path)
        # Intermediate symlinks may alias a directory inside the image. Never
        # follow a symlink at the actual destination or traverse out of the image.
        target = path.parent.resolve() / path.name
        if not target.is_relative_to(self.root) or target == self.root or path.name == "..":
            raise ValueError(f"Path outside the assembled rootfs: {path}")
        if target not in self.originals:
            self.originals[target] = _snapshot(target)
        return target

    def read_bytes(self, path):
        state = self.originals[self._path(path)]
        if state is None:
            raise FileNotFoundError(path)
        return state[0]

    def read_text(self, path):
        return self.read_bytes(path).decode("utf-8").replace("\r\n", "\n").replace("\r", "\n")

    def write(self, path, payload, mode=0o644):
        target = self._path(path)
        if target in self.pending:
            raise ValueError(f"Duplicate LuCI patch destination: {path}")
        data = payload.encode("utf-8") if isinstance(payload, str) else payload
        self.pending[target] = (data, mode)

    def _check(self, path, expected):
        if path.parent.resolve() != path.parent or _snapshot(path) != expected:
            raise RuntimeError(f"File changed during LuCI patching: {path}")

    def commit(self):
        with ExitStack() as stack:
            staged = {}
            for path, (data, mode) in self.pending.items():
                old = self.originals[path]
                if old and data == old[0] and (os.name == "nt" or old[1] == mode):
                    continue
                self._check(path, old)
                path.parent.mkdir(parents=True, exist_ok=True)
                work = Path(stack.enter_context(tempfile.TemporaryDirectory(dir=path.parent)))
                new, backup = work / "new", work / "old"
                new.write_bytes(data)
                new.chmod(mode)
                if old:
                    backup.write_bytes(old[0])
                    backup.chmod(old[1])
                staged[path] = (new, backup)

            # Recheck even unchanged inputs used to generate repair rules.
            for path, old in self.originals.items():
                self._check(path, old)
            installed = []
            try:
                for path, (new, backup) in staged.items():
                    self._check(path, self.originals[path])
                    state = self.pending[path][0], stat.S_IMODE(new.stat().st_mode)
                    os.replace(new, path)
                    installed.append((path, backup, state))
            except BaseException as error:
                failures = []
                for path, backup, state in reversed(installed):
                    try:
                        # Do not discard someone else's edit during rollback.
                        self._check(path, state)
                        if self.originals[path] is None:
                            path.unlink()
                        else:
                            os.replace(backup, path)
                    except (OSError, RuntimeError, ValueError):
                        failures.append(str(path))
                if failures:
                    raise RuntimeError("Incomplete LuCI rollback: " + ", ".join(failures)) from error
                raise
