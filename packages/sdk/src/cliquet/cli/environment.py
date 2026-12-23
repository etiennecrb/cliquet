"""An app's own environment, which uv builds from its PEP 723 block, and the command run again
inside it."""

import hashlib
import os
import shutil
import subprocess
from pathlib import Path

from cliquet.files import LOCK
from cliquet.pep723 import (
    lock_source_problem,
    sdk_source_problem,
    uv_environment,
    without_uv_settings,
)
from cliquet.scaffold import sdk_folder, set_sdk_source
from cliquet.store import StoreError, write_atomically

# Set when the command runs again inside the app's own environment.
IN_APP_ENV = "CLIQUET_IN_APP_ENV"


def app_file(app_dir: Path) -> Path:
    """The `app.py` in an app's folder. Raises `StoreError` when it has none."""
    app_py = app_dir.resolve() / "app.py"
    if not app_py.is_file():
        raise StoreError(f"{app_dir} has no app.py")
    return app_py


def enter_app_env(app_dir: Path, argv: list[str]) -> None:
    """Unless already there, replace this process with the same command in the app's env."""
    if os.environ.get(IN_APP_ENV):
        return
    python = app_python(app_file(app_dir))
    os.execve(python, [python, "-m", "cliquet.cli", *argv], {**os.environ, IN_APP_ENV: "1"})


def app_python(app_py: Path) -> str:
    """The Python of the app's environment, built by uv from its PEP 723 block.

    The server keeps `app.py` with no `[tool.uv]`, so a downloaded app names no folder for
    the SDK. uv then builds from a copy that names `sdk_folder()`, as the sandbox does, and
    the app's own files stay as they are.
    """
    source = app_py.read_text()
    sdk = sdk_folder()
    filled = sdk is not None and without_uv_settings(source)
    if filled:
        source = set_sdk_source(source, sdk)
    # What uv reads is checked first: it takes the SDK from a folder, never an index.
    problem = sdk_source_problem(source, sdk)
    lock = app_py.with_name(LOCK)
    if problem is None and lock.is_file():
        problem = lock_source_problem(lock.read_text())
    if problem is not None:
        raise StoreError(problem)
    if shutil.which("uv") is None:
        raise StoreError("cliquet needs uv on the PATH to build the app's environment")
    script = _copy_for_uv(app_py.resolve(), source) if filled else app_py
    env = uv_environment()
    synced = subprocess.run(
        ["uv", "sync", "--quiet", "--script", str(script)], capture_output=True, text=True, env=env
    )
    if synced.returncode != 0:
        raise StoreError(f"uv can't build the app's environment: {synced.stderr.strip()}")
    found = subprocess.run(
        ["uv", "python", "find", "--script", str(script)], capture_output=True, text=True, env=env
    )
    if found.returncode != 0:
        raise StoreError(f"uv can't find the app's Python: {found.stderr.strip()}")
    return found.stdout.strip()


def _copy_for_uv(app_py: Path, source: str) -> Path:
    """Write `source`, and the app's lock if it has one, to this app's folder in the cache.

    uv keeps one environment per script path, so an app always gets the same folder. uv may
    update the copy of the lock; the app's own lock is never written.
    """
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    folder = cache / "cliquet" / "apps" / hashlib.sha256(str(app_py).encode()).hexdigest()[:16]
    write_atomically(folder / "app.py", source.encode())
    lock = app_py.with_name(LOCK)
    if lock.is_file():
        write_atomically(folder / LOCK, lock.read_bytes())
    else:
        (folder / LOCK).unlink(missing_ok=True)
    return folder / "app.py"
