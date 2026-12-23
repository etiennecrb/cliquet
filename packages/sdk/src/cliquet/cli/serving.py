"""`cliquet serve`: an app over MCP, for one caller, with what runs their programs."""

import contextlib
import getpass
import os
import signal
import subprocess
import sys
from collections.abc import Callable, Generator
from pathlib import Path
from typing import TYPE_CHECKING

from cliquet.store import StoreError

from .apps import broken_rules
from .environment import IN_APP_ENV, app_file, enter_app_env

if TYPE_CHECKING:
    from cliquet.execution import Interpreter

# Set for `cliquet serve` inside the app's environment: the Python it was started from, which
# runs agents' programs with Monty, as the app's environment never holds Monty.
_PROGRAMS_PYTHON = "CLIQUET_PROGRAMS_PYTHON"
# What `cliquet serve` says where Monty isn't installed.
NO_MONTY = (
    "cliquet serve runs agents' programs with Pydantic's Monty, which isn't installed with "
    "this SDK. Install the SDK with its interpreter extra, cliquet-sdk[interpreter]: in "
    "Cliquet's repository, uv sync installs it."
)


def serve(
    app_dir: Path,
    role: str | None,
    caller_id: str | None,
    http: tuple[str, int] | None,
    argv: list[str],
) -> int:
    """Check the app and its data, then serve it over MCP for one caller, who may run
    programs over the app's functions."""
    interpreter = _programs()
    if interpreter is None:
        print(f"cliquet: {NO_MONTY}", file=sys.stderr)
        return 1
    root = _repository_root(app_dir)
    if root != app_dir.resolve():
        where = f"inside the repository at {root}" if root else "not in a git repository"
        raise StoreError(
            f"{app_dir} is {where}. cliquet serve commits to the app's own repository, so "
            f"the app folder must be its root. Make a copy with: cliquet new <dir> --from {app_dir}"
        )
    enter_app_env(app_dir, argv)
    from cliquet.runtime import EVERYONE, Runtime

    sys.path.insert(0, str(app_dir.resolve()))
    # One person serves their own copy of the app: they are its owner.
    runtime = Runtime(app_file(app_dir), owner=EVERYONE)
    caller = runtime.caller(caller_id or _default_id(app_dir), acting_role(runtime.manifest, role))
    with runtime.store.write_lock():
        dirty = runtime.store.repair()
    if dirty:
        raise StoreError(
            f"data/ has changes not made by Cliquet: {', '.join(dirty)}. Commit or discard them."
        )
    refusal = runtime.check()
    if refusal is not None:
        return broken_rules(refusal)
    from cliquet.instructions import read_instructions
    from cliquet.mcp_server import AppServer, serve_http, serve_stdio

    instructions = read_instructions(app_file(app_dir))
    server = AppServer(runtime, caller, instructions, interpreter=interpreter)
    who = f"{caller.id} ({caller.role})" if caller.role else caller.id
    where = f"http://{http[0]}:{http[1]}/mcp" if http else "stdio"
    print(f"{runtime.manifest['name']}: serving as {who} on {where}.", file=sys.stderr)
    with cleaned_up(runtime.close):
        if http:
            serve_http(server, *http)
        else:
            serve_stdio(server)
    return 0


@contextlib.contextmanager
def cleaned_up(clean: Callable[[], None]) -> Generator[None]:
    """Call `clean` once the command is done, or told to stop: SIGTERM would otherwise end it
    at once, and leave its copies of the app's data on the disk. Only for a command whose own
    thread runs none of the app's code, which could hold what `clean` waits for."""

    def stopped(*_: object) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        try:
            clean()
        finally:
            signal.raise_signal(signal.SIGTERM)

    before = signal.signal(signal.SIGTERM, stopped)
    try:
        yield
    finally:
        # Put back first, so that it never cleans up in the middle of itself.
        signal.signal(signal.SIGTERM, before)
        clean()


def _programs() -> Interpreter | None:
    """What runs agents' programs for `cliquet serve`: the Python it was started from, inside
    the app's environment, which never holds Monty, or else Monty in this process. None when
    Monty isn't installed here."""
    from cliquet.interpreter import MontyInterpreter, ProcessInterpreter
    from cliquet.sandbox import monty_binary

    python = os.environ.get(_PROGRAMS_PYTHON)
    if python:
        return ProcessInterpreter(python)
    if monty_binary() is None:
        return None
    if not os.environ.get(IN_APP_ENV):
        # Read again once the command runs in the app's environment.
        os.environ[_PROGRAMS_PYTHON] = sys.executable
    return MontyInterpreter()


def acting_role(manifest: dict[str, object], role: str | None) -> str | None:
    """The role to act with: `role`, by default an app's only one, and None in an app without
    roles. Raises `StoreError` when there is none like it, or several to choose from."""
    roles = manifest["roles"]
    assert isinstance(roles, list)
    if not roles:
        if role is not None:
            raise StoreError(f"this app has no roles, so --role {role} doesn't apply")
        return None
    if role is None:
        if len(roles) > 1:
            raise StoreError(
                f"this app has several roles: choose one with --role ({', '.join(roles)})"
            )
        return roles[0]
    if role not in roles:
        raise StoreError(f"{role!r} is not one of this app's roles ({', '.join(roles)})")
    return role


def _repository_root(folder: Path) -> Path | None:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=folder, capture_output=True, text=True
    )
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def _default_id(app_dir: Path) -> str:
    result = subprocess.run(
        ["git", "config", "user.name"], cwd=app_dir, capture_output=True, text=True
    )
    return result.stdout.strip() or getpass.getuser()
