import base64
import itertools
import logging
import resource
import tempfile
import textwrap
import time
from collections.abc import Callable
from pathlib import Path
from typing import Any

import pytest

from cliquet.screenshot import find_browser

# Whole apps the tests run, each with its own tests: those run in the app's environment.
collect_ignore = ["apps"]
APPS = Path(__file__).parent / "apps"
# The examples agents read, which ship in the server's package.
EXAMPLES = Path(__file__).parents[2] / "server" / "src" / "cliquet_server" / "builder" / "examples"

HEADER = """\
# /// script
# dependencies = ["cliquet-sdk>=0.0.1,<0.1"]
# ///
"""

_names = itertools.count()

needs_browser = pytest.mark.skipif(
    find_browser() is None, reason="needs a Chrome, Chromium or Edge on this machine"
)
needs_prlimit = pytest.mark.skipif(
    not hasattr(resource, "prlimit"), reason="needs prlimit, which macOS has not"
)
"""A warm worker gets a CPU limit only where prlimit is, as it always did: it sets the limit
it starts with, and raises it itself before each call."""

type WriteApp = Callable[..., Path]


@pytest.fixture
def write_app(tmp_path: Path) -> WriteApp:
    """Write an app module to a temporary file and return its path."""

    def write(body: str, header: str = HEADER) -> Path:
        path = tmp_path / f"app_{next(_names)}.py"
        path.write_text(header + textwrap.dedent(body))
        return path

    return write


def module_name(path: Path) -> str:
    """A module name unique to this test app, so test apps never share a module."""
    return f"cliquet_test_{path.stem}"


def pytest_collection_modifyitems(items: list[pytest.Item]) -> None:
    """Keep the heavy, timing-sensitive tests on one worker.

    Browsers and real sandboxes compete for CPU and make scripted screens flaky when
    every worker starts one at once. Light tests still use all workers.
    """
    for item in items:
        if item.get_closest_marker("browser") or item.get_closest_marker("slow"):
            item.add_marker(pytest.mark.xdist_group("heavy"))


# Putting a version as the server does: lock it, list its wheels, send the missing ones.
_WHEELS: list[Any] = []


def wheels_for(client: Any, files: dict[str, bytes]) -> Any:
    """The lock and wheels of `files`, for the platform of the sandbox behind `client`."""
    from cliquet.wheels import Wheels

    if not _WHEELS:
        _WHEELS.append(Wheels(Path(tempfile.gettempdir()) / "cliquet-test-wheels"))
    health = client.get("/health").json()
    return _WHEELS[0], _WHEELS[0].lock(files, health["python"], health["platform"])


def put_version(
    client: Any, login: str, app: str, files: dict[str, bytes], version: str | None = None
) -> Any:
    """Put a version on a sandbox, with the wheels it needs, as the server does."""
    from cliquet.sandbox import version_id

    wheels, locked = wheels_for(client, files)
    sent = {**files, "app.py.lock": locked.lock}
    body = {
        "files": {name: base64.b64encode(content).decode() for name, content in sent.items()},
        "wheels": [{"name": wheel.name, "sha256": wheel.sha256} for wheel in locked.wheels],
    }
    path = f"/apps/{login}/{app}/versions/{version or version_id(files)}"
    answer = client.put(path, json=body)
    if answer.status_code == 409:
        by_name = {wheel.name: wheel for wheel in locked.wheels}
        for name in answer.json()["missing"]:
            wheel = by_name[name]
            sent_wheel = client.put(
                f"/wheels/{name}",
                params={"sha256": wheel.sha256},
                content=wheels.path(wheel).read_bytes(),
            )
            assert sent_wheel.status_code == 200, sent_wheel.text
        answer = client.put(path, json=body)
    return answer


def unexpected(caplog: pytest.LogCaptureFixture) -> list[logging.LogRecord]:
    """The records that log a failure of Cliquet's own: at ERROR, `unexpected: ` first."""
    return [
        record
        for record in caplog.records
        if record.levelno == logging.ERROR and record.getMessage().startswith("unexpected: ")
    ]


def one_unexpected(
    caplog: pytest.LogCaptureFixture, exc_type: type[BaseException] | None = None
) -> logging.LogRecord:
    """The one record that logs a failure of Cliquet's own, with its traceback: of an
    `exc_type`, when given."""
    (record,) = unexpected(caplog)
    assert record.exc_info and record.exc_info[1] is not None
    assert exc_type is None or isinstance(record.exc_info[1], exc_type)
    return record


def wait_until(holds: Callable[[], bool], what: str, seconds: float = 30) -> None:
    """Wait until `holds`, for at most `seconds`."""
    deadline = time.monotonic() + seconds
    while not holds():
        assert time.monotonic() < deadline, what
        time.sleep(0.01)


# What a sandbox's worker is asked, and the apps it runs.


def encoded(files: dict[str, bytes]) -> dict[str, str]:
    """Files in base64 by name, as a request carries them."""
    return {name: base64.b64encode(content).decode() for name, content in files.items()}


def stock_files() -> dict[str, bytes]:
    """The files of a version of the tea shop's `stock` app."""
    from cliquet.sandbox import bundle_of

    return bundle_of(APPS / "stock")


def stock_data() -> dict[str, bytes]:
    """The tea shop's data."""
    return {
        name: (APPS / "stock" / "data" / name).read_bytes()
        for name in ("products.csv", "movements.csv")
    }


def query(name: str, caller: str = "sam", **arguments: Any) -> dict[str, Any]:
    """A worker's request for the query `name`, by `caller` with no role, given no data."""
    return {
        "op": "query",
        "caller": {"id": caller, "role": None},
        "now": "2026-11-13T09:00:00+01:00",
        "name": name,
        "arguments": arguments,
        "files": {},
    }


LIMITS_APP = (
    HEADER
    + '''\
"""An app that tries every limit of the sandbox."""

import importlib
import os
import resource
import sys
from pathlib import Path

from cliquet import ActionContext, App, QueryContext

# Checking the app refuses `import subprocess`, but hostile code hides it: the sandbox's
# limits hold all the same.
subprocess = importlib.import_module("subprocess")

limits = App("limits", files=["notes.txt"])


@limits.query()
def environment(ctx: QueryContext) -> list[str]:
    """The names in the worker's environment."""
    return sorted(os.environ)


@limits.query()
def eat(ctx: QueryContext, megabytes: int) -> int:
    """Hold this much memory."""
    held = bytearray(megabytes * 1024 * 1024)
    return len(held)


@limits.query()
def spin(ctx: QueryContext) -> int:
    """Loop on the CPU, for ever."""
    count = 0
    while True:
        count += 1


@limits.query()
def child(ctx: QueryContext, apart: bool = False) -> int:
    """Start a child process that outlives the call, in a session of its own when `apart`, and
    return its id."""
    return subprocess.Popen(["sleep", "300"], start_new_session=apart).pid


@limits.query()
def large(ctx: QueryContext, megabytes: int) -> str:
    """Answer with this many megabytes."""
    return "x" * (megabytes * 1024 * 1024)


@limits.query()
def many(ctx: QueryContext, values: int) -> list[list[int]]:
    """Answer with this many empty lists: three bytes each, and twenty times that once read."""
    return [[]] * values


@limits.query()
def shout(ctx: QueryContext, megabytes: int) -> str:
    """Print this many megabytes on standard error."""
    line = "y" * 1023 + "\\n"
    for _ in range(megabytes * 1024):
        sys.stderr.write(line)
    sys.stderr.flush()
    return "done"


@limits.query()
def cpu_limit(ctx: QueryContext) -> int:
    """The worker's soft limit on CPU seconds, -1 for none."""
    return resource.getrlimit(resource.RLIMIT_CPU)[0]


@limits.query()
def memory_limit(ctx: QueryContext) -> int:
    """The worker's limit on its address space, -1 for none."""
    return resource.getrlimit(resource.RLIMIT_AS)[0]


@limits.query()
def crash(ctx: QueryContext, path: str) -> int:
    """Note the call in a file, then crash the way C code does when memory runs out."""
    with open(path, "a") as notes:
        notes.write("called\\n")
    os.abort()
    return 0


@limits.action()
def write_big(ctx: ActionContext, megabytes: int) -> None:
    """Write a large file."""
    Path("notes.txt").write_bytes(b"z" * (megabytes * 1024 * 1024))
'''
)
"""An app that tries every limit of the sandbox, run in a worker: it spins, holds memory, writes,
prints or answers too much, and says the limits it was given."""
