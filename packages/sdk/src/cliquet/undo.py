"""Undoing a commit: the data as it is now, less what that commit changed."""

import os
import subprocess
import tempfile
from pathlib import Path

from cliquet.errors import Refused


def undo_files(
    current: dict[str, bytes], before: dict[str, bytes], after: dict[str, bytes], commit: str
) -> dict[str, bytes]:
    """The data with what `commit` changed undone, keeping later changes. Raises `Refused`."""
    result = dict(current)
    short = commit[:7]
    for name in sorted({*before, *after}):
        old, new = before.get(name), after.get(name)
        if old == new:
            continue
        now = result.get(name)
        if now == old:
            continue
        if now == new:
            if old is None:
                del result[name]
            else:
                result[name] = old
            continue
        if now is None or old is None or new is None:
            raise Refused(f"{short} can't be undone: {name} was added or removed, then changed")
        result[name] = _merge(now, new, old, name, short)
    return result


def _merge(current: bytes, base: bytes, target: bytes, name: str, short: str) -> bytes:
    """Three-way merge: apply base -> target onto current, as `git merge-file` does."""
    with tempfile.TemporaryDirectory(prefix="cliquet-merge-") as tmp:
        paths = []
        for label, content in (("current", current), ("base", base), ("target", target)):
            p = os.path.join(tmp, label)
            Path(p).write_bytes(content)
            paths.append(p)
        result = subprocess.run(["git", "merge-file", "-p", *paths], capture_output=True)
    if result.returncode != 0:
        raise Refused(f"{short} can't be undone: {name} changed since in the same places")
    return result.stdout
