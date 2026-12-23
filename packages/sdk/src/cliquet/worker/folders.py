"""The folders an app's code runs in: a working copy it changes, and those it only reads."""

import shutil
import tempfile
from collections.abc import Generator, Mapping
from contextlib import contextmanager, suppress
from pathlib import Path

from cliquet.files import INPUTS
from cliquet.inputs import Input
from cliquet.store import write_files


@contextmanager
def inputs_folder(given: Mapping[str, Input]) -> Generator[None]:
    """The files of a call in its working copy, the current folder, in `INPUTS`, read-only:
    removed when the block ends, before anything looks at what the call left."""
    if not given:
        yield
        return
    folder = Path(INPUTS)
    folder.mkdir()
    for one in given.values():
        (folder / one.name).write_bytes(one.content)
    freeze(folder)
    try:
        yield
    finally:
        # The app's code may have changed what is there: whatever is left is removed.
        with suppress(OSError):
            _thaw(folder)
        shutil.rmtree(folder, ignore_errors=True)


def names_in(root: Path) -> list[str]:
    """The name of every file under `root`, relative to it, sorted."""
    return sorted(p.relative_to(root).as_posix() for p in root.rglob("*") if not p.is_dir())


def freeze(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        path.chmod(0o555 if path.is_dir() else 0o444)


def _thaw(root: Path) -> None:
    for path in [root, *root.rglob("*")]:
        path.chmod(0o755 if path.is_dir() else 0o644)


def remove(directory: tempfile.TemporaryDirectory[str]) -> None:
    # As Python exits, it removes each such folder itself, maybe before the worker's end does.
    with suppress(FileNotFoundError):
        _thaw(Path(directory.name))
    directory.cleanup()


@contextmanager
def workspace(files: dict[str, bytes]) -> Generator[Path]:
    directory = tempfile.TemporaryDirectory(prefix="cliquet-work-")
    try:
        root = Path(directory.name)
        write_files(root, files)
        yield root
    finally:
        remove(directory)


@contextmanager
def read_only(root: Path) -> Generator[None]:
    freeze(root)
    try:
        yield
    finally:
        _thaw(root)
