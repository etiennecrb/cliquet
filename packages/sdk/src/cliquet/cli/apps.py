"""The commands that make an app and say whether it is right: `new`, `manifest`, `check` and
`test`."""

import contextlib
import json
import os
import subprocess
import sys
from pathlib import Path
from typing import TYPE_CHECKING

from cliquet.pep723 import (
    uv_environment,
)
from cliquet.scaffold import new_app

from .environment import IN_APP_ENV, app_file, app_python, enter_app_env

if TYPE_CHECKING:
    from cliquet.outcomes import Refusal


def new(target: Path, source: Path | None, name: str | None) -> int:
    """Create an app folder with its own git repository, as a copy of `source` when given."""
    folder = new_app(target, source=source, name=name)
    print(f"Created {folder}, with its own git repository.")
    print(f"Next: cliquet test {target}")
    return 0


def print_manifest(app_dir: Path, argv: list[str]) -> int:
    """Print the app's manifest as JSON."""
    enter_app_env(app_dir, argv)
    from cliquet.manifest import build_manifest

    sys.path.insert(0, str(app_dir.resolve()))
    print(json.dumps(build_manifest(app_file(app_dir)), indent=2))
    return 0


def check(app_dir: Path, argv: list[str]) -> int:
    """Check the definition, then the current data: committed, and passing every invariant."""
    enter_app_env(app_dir, argv)
    from cliquet.limits import data_problem
    from cliquet.runtime import Runtime
    from cliquet.tools import view_problems

    sys.path.insert(0, str(app_dir.resolve()))
    runtime = Runtime(app_file(app_dir))
    try:
        dirty = runtime.store.dirty()
        if dirty:
            # Perhaps a write that `cliquet serve` is at: read again once it is done. Where the
            # lock can't be made, nobody writes.
            with contextlib.suppress(OSError), runtime.store.write_lock():
                dirty = runtime.store.dirty()
        if dirty:
            print(
                f"cliquet: data/ has changes not committed: {', '.join(dirty)}. "
                "Commit or discard them.",
                file=sys.stderr,
            )
            return 1
        files = runtime.store.read_declared(runtime.store.head(), runtime.manifest["files"])
        size = sum(len(content) for content in files.values())
        too_much = data_problem("The current data", 0, size)
        if too_much is not None:
            print(
                f"cliquet: {too_much} The server refuses it: keep less in data/.", file=sys.stderr
            )
            return 1
        refusal = runtime.check()
        if refusal is not None:
            return broken_rules(refusal)
        reserved = view_problems(runtime.manifest)
        if reserved:
            print("cliquet: the app's views take names Cliquet keeps:", file=sys.stderr)
            for problem in reserved:
                print(f"  {problem}", file=sys.stderr)
            return 1
        problems = runtime.check_views()
        if problems:
            print("cliquet: the app's views have problems:", file=sys.stderr)
            for problem in problems:
                print(f"  {problem}", file=sys.stderr)
            return 1
    finally:
        runtime.close()
    print(
        f"{runtime.manifest['name']}: the definition, the current data and the views "
        "pass every check."
    )
    return 0


def run_tests(app_dir: Path, pytest_args: list[str]) -> int:
    """Check the app's definition, then run its tests in its own environment."""
    app_py = app_file(app_dir)
    if os.environ.get(IN_APP_ENV):
        return _run_tests_here(app_dir, pytest_args)
    python = app_python(app_py)
    command = [
        "uv", "run", "--quiet", "--no-project", "--python", python, "--with", "pytest",
        "python", "-m", "cliquet.cli", "test", str(app_dir), *pytest_args,
    ]  # fmt: skip
    env = {**uv_environment(), IN_APP_ENV: "1"}
    return subprocess.run(command, cwd=app_dir, env=env).returncode


def _run_tests_here(app_dir: Path, pytest_args: list[str]) -> int:
    import pytest

    from cliquet import testing
    from cliquet.manifest import build_manifest

    sys.path.insert(0, str(app_dir))
    manifest = build_manifest(app_dir / "app.py")
    # Every invariant must refuse in the tests, even if no test uses the harness.
    key = str((app_dir / "app.py").resolve())
    testing.seen[key] = (manifest["name"], [i["name"] for i in manifest["invariants"]])
    testing.refused.setdefault(key, set())
    args = [
        str(app_dir / "tests"),
        "--rootdir", str(app_dir),
        # Nor anything above it: an example sits inside the server's package.
        "--confcutdir", str(app_dir),
        "-o", "addopts=",  # the app's environment has no xdist or repo test options
        "-p", "cliquet.pytest_plugin",
        "-p", "no:cacheprovider",
        *pytest_args,
    ]  # fmt: skip
    return int(pytest.main(args))


def broken_rules(refusal: Refusal) -> int:
    """Say why the current data breaks the app's rules, and return the command's exit code."""
    print(f"cliquet: the current data breaks the app's rules:\n{refusal}", file=sys.stderr)
    return 1
