"""The sandbox: keeps versions of apps and runs their workers.

The server talks to this service over HTTP. It keeps app code and built environments under
one root, never app data: every call brings the files it needs. Each version gets one warm
worker process, started when first used. A person's program, an agent's code over an app's
functions, runs in a process of its own, with `cliquet.interpreter`, kept until it ends: it
pauses at each call, which the server answers.

App code runs as this service's own user, unless the service is given a launcher. Then every
owner has a Unix user of their own, and each process that runs their code is started through
the launcher, as that user and in namespaces of its own: `cliquet.launcher` says what that
wall holds. The service then reads and writes no file an owner's code can write.
"""

import base64
import binascii
import compileall
import hashlib
import hmac
import importlib.metadata
import itertools
import json
import logging
import math
import os
import queue
import re
import resource
import secrets
import select
import shutil
import signal
import stat
import subprocess
import sys
import tempfile
import threading
import time
import zlib
from collections import defaultdict
from collections.abc import AsyncGenerator, Awaitable, Callable, Iterable
from concurrent.futures import Future
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass, field, replace
from functools import cache, partial
from pathlib import Path
from typing import Any

import anyio
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

import cliquet
from cliquet import limited, scaffold
from cliquet.files import LOCK, MIGRATION, VERSION_KINDS, data_name_problem, kind_of, versioned
from cliquet.interpreter import answer_of, program_of
from cliquet.launcher import APP_LANG, APP_PATH, ROOT_PATH, owner_id_problem
from cliquet.limited import CAN_LIMIT_MEMORY, limit
from cliquet.limits import (
    MAX_ANSWER,
    MAX_BODY,
    MAX_DATA,
    MAX_FILE_ARGUMENT,
    MAX_VALUES,
    TEST_OUTPUT,
    read_body,
    size_text,
    too_many_values,
)
from cliquet.manifest import sdk_source_problem
from cliquet.scaffold import ScaffoldError, set_sdk_source
from cliquet.screenshot import THEMES, find_browser, no_sandbox_asked
from cliquet.store import StoreError, write_atomically
from cliquet.tools import CLIQUET, TRANSACTION_CALLS
from cliquet.wheels import (
    MAX_WHEEL,
    UV_SECONDS,
    sandbox_platform,
    sha256_problem,
    wheel_name_problem,
)

_log = logging.getLogger("cliquet.sandbox")
_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_VERSION = re.compile(r"^[0-9a-f]{16}$")
_IDS = itertools.count(1)

# The limits on each process that runs app code. Its answer's is `MAX_ANSWER`, in `cliquet.limits`.
MEMORY_LIMIT = 1 << 30
"""Address space of a worker or `cliquet test`: 1 GB, where the platform can lower one.
Chromium gets none."""
CPU_SECONDS = 60
"""CPU time of one call to a worker."""
TEST_SECONDS = 300
"""Time, and CPU time, of `cliquet test`."""
FILE_SIZE_LIMIT = 64 << 20
"""Size of one file written: 64 MB, more than any data file the call is given."""
PROGRAM_IDLE_SECONDS = 900
"""How long a program may wait for the answer to one of its calls: longer than any step, a
build's ten minutes included. It is then stopped, and its next answer finds it gone."""
PROGRAM_SLOTS = 3
"""What a program counts as among an owner's processes: its own, Monty's worker that runs it,
and room for one worker it calls, which starts even when only programs fill the place."""
PROGRAM_GRACE = 30
"""What a program's process may take to answer, beyond the program's own time: to start,
type-check the program, and stop."""
PRINTS_KEPT = 64 << 10
"""The last 64 KB of what a worker prints are kept."""
_TOO_LARGE = b"\0 the answer was too large"
# Runs `cliquet.cli` in the app's own Python without uv: the version was built already.
_IN_APP = (
    "import os, sys; os.environ['CLIQUET_IN_APP_ENV'] = '1'; "
    "from cliquet.cli import main; sys.exit(main(sys.argv[1:]))"
)


def version_id(files: dict[str, bytes]) -> str:
    """The id of a version: a hash of its code, 16 hex characters."""
    digest = hashlib.sha256()
    for name in sorted(name for name in files if versioned(name)):
        content = files[name]
        digest.update(name.encode())
        digest.update(b"\0")
        digest.update(str(len(content)).encode())
        digest.update(b"\0")
        digest.update(content)
    return digest.hexdigest()[:16]


def bundle_of(folder: Path) -> dict[str, bytes]:
    """The files of the app in `folder` that make a version, by path."""
    root = Path(folder)
    # A version's files are at the top of the folder or in `tests/`: never deeper, or in data.
    found = [path for top in (root, root / "tests") if top.is_dir() for path in top.iterdir()]
    names = (path.relative_to(root).as_posix() for path in found if path.is_file())
    return {
        name: (root / name).read_bytes() for name in sorted(names) if kind_of(name) in VERSION_KINDS
    }


class WorkerPool:
    """Warm worker processes, one per version, started when first used, and one process per
    program a person runs, which lives until the program ends.

    An owner has at most `limit` processes and the sandbox `total`, which bound the memory
    they hold: one more stops the least recently used workers, the owner's own when the owner
    has its limit, else the sandbox's. A worker stopped that way, or for its idle time, is
    stopped in the background, once its call is done: behind a launcher a stop takes a while,
    which no other call waits for.

    A program is never stopped to make room, as it may wait on the very worker started. So it
    counts as `PROGRAM_SLOTS`, from before its process starts: its own process, Monty's worker,
    and room for one worker it calls. A program that would leave no such room is refused; a
    worker starts even when only programs fill the place, which their reserved room then holds.
    """

    def __init__(
        self,
        limit: int = 6,
        idle_seconds: float = 600,
        timeout: float = 30,
        *,
        cpu_seconds: int = CPU_SECONDS,
        total: int = 40,
        program_idle_seconds: float = PROGRAM_IDLE_SECONDS,
    ) -> None:
        self.limit = limit
        self.total = total
        self.idle_seconds = idle_seconds
        self.program_idle_seconds = program_idle_seconds
        self.timeout = timeout
        self.cpu_seconds = cpu_seconds
        self._workers: dict[Path, _Warm] = {}
        # One lock per version, held by the call that starts its worker. Never dropped: a call
        # that still waited for it would start a worker beside the next call's.
        self._starting: defaultdict[Path, threading.Lock] = defaultdict(threading.Lock)
        # The programs being started, each until its process has answered.
        self._programs_starting: dict[Path, _ProgramStart] = {}
        self._lock = threading.Lock()

    def request(
        self,
        folder: Path,
        payload: dict[str, Any],
        python: str,
        starter: Starter | None = None,
    ) -> dict[str, Any]:
        """Ask the worker of `folder` one request, starting it if needed, in the environment of
        `python` and with `starter`."""
        folder = Path(folder).resolve()
        self._expire()
        warm = self._worker(folder, python, starter or DIRECT)
        answer = self._ask(warm, payload)
        if answer is None:
            # Such as one that died since its last call: another is asked, once.
            self._stop(warm)
            warm = self._worker(folder, python, starter or DIRECT)
            answer = self._ask(warm, payload)
        return self._stopped(warm) if answer is None else answer

    def start_program(
        self, key: Path, starter: Starter, program: dict[str, Any], seconds: float
    ) -> dict[str, Any]:
        """Start the program, kept under `key`, in a process of its own started by `starter`,
        and answer what its process said first: its first call, or how it ended. A program
        that ended is forgotten. Under the key of one that is starting, or that runs, it starts
        nothing and answers what that one said, as the server sends a start again when it lost
        the first answer. Raises `Refusal` when its owner, or the sandbox, runs as many
        processes as it may and none is a worker to stop."""
        self._expire()
        with self._lock:
            before, warm = self._programs_starting.get(key), self._workers.get(key)
            if before is None and warm is not None and warm.program is not None:
                return warm.program.said
            if before is None:
                victims = self._make_room(starter.owner, program=True)
                if victims is None:
                    raise Refusal(
                        429,
                        "this sandbox runs as many programs at once as it may: wait for one to "
                        "end, then run this one again.",
                    )
                start = self._programs_starting[key] = _ProgramStart(starter.owner)
        if before is not None:
            return before.said.result()
        try:
            for victim in victims:
                _retire(victim)
            warm = _start_program(key, starter, seconds)
            with self._lock:
                self._workers[key] = warm
            start.said.set_result(self._said(warm, {"op": "start", "program": program}))
        except BaseException as error:
            start.said.set_exception(error)
        finally:
            with self._lock:
                del self._programs_starting[key]
        return start.said.result()

    def answer_program(self, key: Path, step: int, answer: dict[str, Any]) -> dict[str, Any] | None:
        """Hand the program under `key` the answer to its call number `step`, and answer what
        it said next. None when no program waits under `key`. The answer to the call before is
        answered again, as the server sends the same answer again when it lost the first; any
        other step is refused with `Refusal`."""
        self._expire()
        with self._lock:
            warm = self._workers.get(key)
        running = None if warm is None else warm.program
        if warm is None or running is None or not running.said:
            return None
        with running.lock:
            waits_on = running.said["step"]
            if step == waits_on - 1:
                return running.said
            if step != waits_on:
                raise Refusal(
                    409,
                    f"the program waits for the answer to its call {waits_on}, not {step}: "
                    "send that one",
                )
            return self._said(warm, {"op": "answer", "answer": answer})

    def _said(self, warm: _Warm, request: dict[str, Any]) -> dict[str, Any]:
        """What a program's process said to `request`. A program that ended, or whose process
        failed, is forgotten."""
        running = warm.program
        assert running is not None
        said = self._ask(warm, request)
        if said is None:
            # It stopped before it could be asked: said as one that stopped while asked.
            return self._stopped(warm)
        step = said.get("step")
        if "call" not in said or not isinstance(step, int):
            self._stop(warm)
            if "ended" not in said and "error" not in said:
                return _failed("the program's process stopped without a word")
            return said
        running.said = said
        return said

    def stop_program(self, key: Path) -> bool:
        """Stop the program under `key`, and say whether one was there."""
        with self._lock:
            warm = self._workers.get(key)
            if warm is None or warm.program is None:
                return False
            del self._workers[key]
        warm.started.stop()
        return True

    def running(self) -> bool:
        """Whether a live worker is held: one past its idle time counts as stopped."""
        now = time.monotonic()
        with self._lock:
            held = list(self._workers.values())
        return any(not self._gone_unused(warm, now) and warm.started.alive() for warm in held)

    def stop(self, folder: Path) -> None:
        """Stop the worker of `folder`, if it has one."""
        folder = Path(folder).resolve()
        with self._lock:
            warm = self._workers.pop(folder, None)
        if warm is not None:
            warm.started.stop()

    def stop_under(self, folder: Path) -> None:
        """Stop the worker of every version kept under `folder`: an app's, or an owner's."""
        folder = Path(folder).resolve()
        with self._lock:
            found = [warm for path, warm in self._workers.items() if folder in path.parents]
            for warm in found:
                del self._workers[warm.folder]
        for warm in found:
            warm.started.stop()

    def close(self) -> None:
        """Stop every worker."""
        with self._lock:
            workers = list(self._workers.values())
            self._workers.clear()
        for warm in workers:
            warm.started.stop()

    # The warm workers

    def _worker(self, folder: Path, python: str, starter: Starter) -> _Warm:
        while True:
            retired = None
            with self._lock:
                warm = self._workers.get(folder)
                if warm is not None and (warm.python != python or not warm.started.alive()):
                    # The version was built again, and its calls go to the new environment now,
                    # or its worker died since its last call: stopped all the same, for what it
                    # started and its folder.
                    retired = self._workers.pop(folder)
                    warm = None
                if warm is None:
                    gate = self._starting[folder]
            if retired is not None:
                _retire(retired)
            if warm is not None:
                return warm
            # Started outside the pool's lock, which every call takes: one version's start,
            # slow when its environment has to be built, holds up only that version's calls.
            with gate:
                with self._lock:
                    if folder in self._workers:
                        continue  # another call started it while this one waited
                new = _start(folder, python, starter, self.cpu_seconds)
                with self._lock:
                    # A worker a program calls starts even when only programs fill the place:
                    # each keeps room for one.
                    victims = self._make_room(starter.owner) or []
                    self._workers[folder] = new
            for victim in victims:
                _retire(victim)
            return new

    def _make_room(self, owner: str | None, program: bool = False) -> list[_Warm] | None:
        """Let go of the least recently used workers until one more worker of `owner`'s, or
        one more `program`, fits in the owner's limit and the sandbox's total, and return them,
        to be stopped: as many as there are when workers alone can't make the room. For a
        program, None, letting go of none, when the programs already there, or starting, leave
        no room. Holds the pool's lock."""
        slots = PROGRAM_SLOTS if program else 1
        # Whose each program is. One that is starting is among the workers once it has a process.
        programs = [warm.owner for warm in self._workers.values() if warm.program is not None]
        programs += [
            start.owner
            for key, start in self._programs_starting.items()
            if key not in self._workers
        ]
        scopes = ((lambda whose: whose == owner, self.limit), (lambda whose: True, self.total))
        if program:
            for belongs, cap in scopes:
                if PROGRAM_SLOTS * sum(map(belongs, programs)) + slots > cap:
                    return None
        victims = []
        for belongs, cap in scopes:
            workers = [w for w in self._workers.values() if w.program is None and belongs(w.owner)]
            used = PROGRAM_SLOTS * sum(map(belongs, programs)) + len(workers) + slots
            for victim in sorted(workers, key=lambda worker: worker.used):
                if used <= cap:
                    break
                del self._workers[victim.folder]
                victims.append(victim)
                used -= 1
        return victims

    def _ask(self, warm: _Warm, payload: dict[str, Any]) -> dict[str, Any] | None:
        """One request to a warm worker; None means that it stopped before it had read it all."""
        with warm.lock:
            warm.used = time.monotonic()
            if not warm.started.alive():
                return None
            request_id = next(_IDS)
            line = (json.dumps({**payload, "id": request_id}) + "\n").encode()
            timeout = self.timeout if warm.program is None else warm.program.timeout
            deadline = time.monotonic() + timeout
            try:
                sent = warm.started.send(line, deadline)
            except OSError:
                # One that can't load its app says why, then ends without reading.
                with suppress(queue.Empty, ValueError, RecursionError):
                    said = json.loads(warm.lines.get(timeout=5) or b"null")
                    if _is_load_error(said):
                        return said
                return None
            if not sent:
                return self._out_of_time(warm, timeout)
            while True:
                try:
                    answer_line = warm.lines.get(timeout=max(deadline - time.monotonic(), 0))
                except queue.Empty:
                    return self._out_of_time(warm, timeout)
                if answer_line is None:
                    return self._stopped(warm)
                if answer_line is _TOO_LARGE or too_many_values(answer_line):
                    self._stop(warm)
                    return _failed(_too_large(payload.get("op"), answer_line))
                try:
                    answer = json.loads(answer_line)
                except ValueError, RecursionError:
                    self._stop(warm)
                    return _failed("the worker stopped")
                if not isinstance(answer, dict):
                    continue
                if answer.get("id") == request_id:
                    answer.pop("id", None)
                    return self._explained(warm, answer)
                if _is_load_error(answer):
                    return answer

    def _out_of_time(self, warm: _Warm, timeout: float) -> dict[str, Any]:
        """Stop a worker that didn't answer in time, and say so."""
        self._stop(warm)
        return _failed(f"the call took more than {timeout:g} seconds")

    def _stopped(self, warm: _Warm) -> dict[str, Any]:
        """What to say when a worker stopped during a call. The call isn't tried again.

        It had the request, so it may have done part of it, and it would likely stop again.
        """
        code = warm.started.code(5)
        self._stop(warm)
        prints = warm.prints.tail()
        if warm.program is not None:
            # Said after "the program's process failed: ", as a route about a program says it.
            how = f"with code {code}."
            if code is not None and code < 0:
                how = (
                    f"as it died of {_signal_name(code)}, often because it used too much memory: "
                    f"{_memory_told()}. Make it work on less data at once."
                )
            return _failed(
                f"it stopped before the program ended, {how} If it ran in a transaction, the "
                "calls it made there stay in it: list them with "
                f"`{CLIQUET}.{TRANSACTION_CALLS}(transaction=...)` before you send it again. "
                f"Its last prints: {prints}"
            )
        if code == -signal.SIGXCPU:
            return _failed(
                f"the call used more than {self.cpu_seconds} seconds of CPU, and was stopped"
            )
        if code is not None and code < 0:
            return _failed(
                f"the worker died of {_signal_name(code)} during the call, often because it "
                f"used too much memory: {_memory_told()}. Its last prints: {prints}"
            )
        return _failed(
            f"the worker stopped during the call, with code {code}. Its last prints: {prints}"
        )

    def _explained(self, warm: _Warm, answer: dict[str, Any]) -> dict[str, Any]:
        """Say in plain words when a call failed on one of the limits."""
        error = answer.get("error")
        if not isinstance(error, dict) or error.get("kind") != "failed":
            return answer
        message = str(error.get("message", ""))
        if error.get("type") == "MemoryError":
            # The worker may be left in a bad state: the next call starts a new one.
            self._stop(warm)
            return _failed(
                f"the call used too much memory: {_memory_told()}. Work on less data at once."
            )
        if "[Errno 27]" in message:
            return _failed(
                f"the call wrote a file larger than {FILE_SIZE_LIMIT >> 20} MB, the limit"
            )
        return answer

    def _stop(self, warm: _Warm) -> None:
        with self._lock:
            if self._workers.get(warm.folder) is warm:
                del self._workers[warm.folder]
        warm.started.stop()

    def _gone_unused(self, warm: _Warm, now: float) -> bool:
        """Whether a worker has gone unused for longer than its idle time, or a program has
        waited for longer than its own."""
        idle = self.idle_seconds if warm.program is None else self.program_idle_seconds
        return now - warm.used > idle

    def _expire(self) -> None:
        now = time.monotonic()
        with self._lock:
            idle = [
                warm
                for warm in self._workers.values()
                if self._gone_unused(warm, now) and not warm.lock.locked()
            ]
            for warm in idle:
                del self._workers[warm.folder]
        for warm in idle:
            _retire(warm)


class Tail:
    """The last bytes of a process's output, never more than `size`, read as they come in a
    thread of its own. The thread closes the output, and nothing else does: closed from another
    one, it would lose what isn't read yet, or wait for all that hold the other end."""

    def __init__(self, stream: Any, size: int) -> None:
        self.size = size
        self._data = bytearray()
        self._lock = threading.Lock()
        self._reader = threading.Thread(target=self._read, args=(stream,), daemon=True)
        self._reader.start()

    def _read(self, stream: Any) -> None:
        with stream:
            while chunk := stream.read1(1 << 16):
                with self._lock:
                    self._data += chunk
                    if len(self._data) > self.size:
                        del self._data[: len(self._data) - self.size]

    def kept(self) -> bytes:
        """The bytes kept so far."""
        with self._lock:
            return bytes(self._data)

    def at_end(self) -> bytes:
        """The bytes kept of a process that stopped, once the rest is read. When one that got
        away holds the output open, its end is waited for 5 seconds at most."""
        self._reader.join(timeout=5)
        return self.kept()

    def tail(self, characters: int = 2000) -> str:
        """The last characters of a process that stopped, as text."""
        return self.at_end().decode(errors="replace")[-characters:]


@dataclass
class _Warm:
    folder: Path
    python: str
    owner: str | None
    started: Started
    lines: queue.Queue[bytes | None]
    prints: Tail
    lock: threading.Lock
    used: float
    # What a program's process holds besides; None for a version's worker.
    program: _Running | None = None


@dataclass
class _Running:
    """A program's process: how long it may take to answer, in place of the pool's time, and
    the call it waits on, as it `said` it, should the server send the answer to the call before
    again."""

    timeout: float
    said: dict[str, Any] = field(default_factory=dict)
    lock: threading.Lock = field(default_factory=threading.Lock)


@dataclass
class _ProgramStart:
    """A program being started: whose it is, and what its process will have `said` first, or
    why it couldn't start, which the same start sent again waits for."""

    owner: str | None
    said: Future[dict[str, Any]] = field(default_factory=Future)


def sandbox_environment(tmp: Path) -> dict[str, str]:
    """The whole environment of a process that runs app code: nothing of the sandbox's."""
    return {"PATH": APP_PATH, "HOME": str(Path.home()), "LANG": APP_LANG, "TMPDIR": str(tmp)}


def _signal_name(code: int) -> str:
    """The name of the signal a process died of, from its exit code: minus the signal."""
    return signal.Signals(-code).name if -code in signal.valid_signals() else str(-code)


def _memory_told() -> str:
    """What an owner is told of a worker's memory, which this platform may not limit."""
    if not CAN_LIMIT_MEMORY:
        return "this platform sets no memory limit for a worker"
    return f"a worker may use {MEMORY_LIMIT >> 30} GB"


def _scratch() -> Path:
    """A new temporary folder for one process, under the system's, so that its path stays short.

    Chromium makes a socket in it, and a socket's path must stay under about 100 characters.
    """
    return Path(tempfile.mkdtemp(prefix="cliquet-run-"))


# Starting app code. Every process that runs app code is started here, and nowhere else: a
# warm worker, which also imports the app for a build, the tests, and a preview with its browser.


class Started:
    """One start of app code: the process the sandbox started, and all that it started."""

    def __init__(self, process: subprocess.Popen[bytes], tmp: Path | None = None) -> None:
        self.process = process
        self._tmp = tmp
        self._stopping = threading.Lock()
        # Held to write to the process and to close its input: once closed, the number of its
        # descriptor may be another process's.
        self._input = threading.Lock()

    def alive(self) -> bool:
        """Whether the process still runs."""
        return _alive(self.process)

    def code(self, timeout: float) -> int | None:
        """Wait until the process exits, and return its code: minus the signal it died of, or
        None when it still runs after `timeout` seconds."""
        return _wait_unreaped(self.process, timeout)

    def send(self, data: bytes, deadline: float) -> bool:
        """Write `data` to the process's standard input, and say whether the process took all
        of it before `deadline`. Raises OSError when it reads no more."""
        stdin = self.process.stdin
        assert stdin is not None
        with self._input:
            if stdin.closed:
                raise BrokenPipeError
            os.set_blocking(stdin.fileno(), False)
            room = select.poll()
            room.register(stdin, select.POLLOUT)
            left = memoryview(data)
            while left:
                remaining = deadline - time.monotonic()
                if remaining <= 0 or not room.poll(remaining * 1000):
                    return False
                left = left[os.write(stdin.fileno(), left) :]
        return True

    def close_input(self) -> None:
        """Close the process's standard input, if it has one: nothing more comes on it."""
        if self.process.stdin is not None:
            with self._input, suppress(OSError):
                self.process.stdin.close()

    def stop(self) -> None:
        """Stop the process and all that it started, and remove its temporary folder. A process
        started without the launcher may leave some behind: those that left its group."""
        # One stop at a time: the second finds the process reaped, and signals no other that
        # was given its id.
        with self._stopping:
            self._end()
            self.close_input()
            if self._tmp is not None:
                shutil.rmtree(self._tmp, ignore_errors=True)

    def _end(self) -> None:
        _terminate(self.process)


class Starter:
    """How a process that runs app code is started: with which limits, as whom, and where."""

    owner: str | None = None
    """Whose app code it starts, when it starts one owner's only: their warm workers are
    counted together."""
    runs_apart: bool
    """Whether app code runs as another user than this process's. The sandbox then writes all
    that app code reads, its bytecode included, and Chromium gets no sandbox of its own."""

    def start(
        self,
        command: list[str],
        *,
        memory: int | None,
        cpu: int | None,
        cwd: Path | None = None,
        stdin: int = subprocess.DEVNULL,
        merged: bool = False,
    ) -> Started:
        """Start `command`, with at most `memory` bytes of address space and `cpu` seconds of
        CPU, None for no limit, an empty environment and a temporary folder of its own. Its
        outputs are pipes, one for both when `merged`."""
        raise NotImplementedError


class Direct(Starter):
    """Starts app code as the sandbox's own user, in its own process group, with only the
    limits around it: the sandbox itself is then the boundary between owners."""

    runs_apart = False

    def start(
        self,
        command: list[str],
        *,
        memory: int | None,
        cpu: int | None,
        cwd: Path | None = None,
        stdin: int = subprocess.DEVNULL,
        merged: bool = False,
    ) -> Started:
        """Start `command` as this process's user, in a new session."""
        tmp = _scratch()
        try:
            process = subprocess.Popen(
                command,
                cwd=cwd,
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT if merged else subprocess.PIPE,
                env=sandbox_environment(tmp),
                preexec_fn=partial(limit, memory, cpu, FILE_SIZE_LIMIT),
                start_new_session=True,
            )
        except BaseException:
            shutil.rmtree(tmp, ignore_errors=True)
            raise
        return Started(process, tmp)


DIRECT = Direct()

STOP_SECONDS = 10
"""How long the launcher has to end a start once it is told to."""
# All the launcher is started with: nothing of the sandbox's own environment, its token least.
LAUNCHER_ENVIRONMENT = {"PATH": ROOT_PATH}


class _Entered(Started):
    """A start made through the launcher: a root-owned process this one can't kill, and
    behind it a PID namespace that holds everything the start runs."""

    def code(self, timeout: float) -> int | None:
        """Wait until the start is over, and return its code: minus the signal it died of, or
        None when it still runs after `timeout` seconds."""
        code = _wait_unreaped(self.process, timeout)
        # The launcher is a shell, which says 128 plus its number of a process a signal killed.
        return 128 - code if code is not None and code > 128 else code

    def _end(self) -> None:
        """Stop the start, and all it runs, whatever they are doing: the launcher takes the
        signal, relayed by `sudo`, and kills the first process of the start's PID namespace,
        with which the kernel kills every other. It then removes the start's scratch folder."""
        process = self.process
        if _alive(process):
            with suppress(ProcessLookupError):
                try:
                    os.kill(process.pid, signal.SIGTERM)
                except PermissionError:
                    _log.error(
                        "unexpected: the sandbox may not signal the launcher's process %s",
                        process.pid,
                    )
        if _wait_unreaped(process, STOP_SECONDS) is None:
            _log.error(
                "unexpected: the launcher's process %s was told to stop %s seconds ago, and "
                "still runs",
                process.pid,
                STOP_SECONDS,
            )
            # Reaped whenever it ends: never killed, which would leave what it started.
            threading.Thread(target=process.wait, daemon=True).start()
        else:
            process.wait()


class Launched(Starter):
    """Starts one owner's app code as that owner's own Unix user, in network, mount, PID and
    IPC namespaces of its own, through the root-owned launcher of `cliquet.launcher`."""

    runs_apart = True

    def __init__(
        self, launcher: list[str], owner_id: str, lock: threading.Lock | None = None
    ) -> None:
        problem = owner_id_problem(owner_id)
        if problem is not None:
            raise ValueError(problem)
        self.owner = owner_id
        self._entered = [*launcher, "enter", owner_id]
        # Held by each start as it begins, and by the owner's removal, which sets `removed`:
        # the launcher's `enter` would make their user and folder again.
        self._lock = lock or threading.Lock()
        self.removed = False

    def start(
        self,
        command: list[str],
        *,
        memory: int | None,
        cpu: int | None,
        cwd: Path | None = None,
        stdin: int = subprocess.DEVNULL,
        merged: bool = False,
    ) -> Started:
        """Start `command`, whose first word is a Python, as the owner's user."""
        # The owner's process sets its own limits, as the owner's user, then runs the command.
        limits = ["-" if number is None else str(number) for number in (memory, cpu)]
        folder = "-" if cwd is None else str(cwd)
        limiting = [command[0], "-I", "-S", limited.__file__, *limits, str(FILE_SIZE_LIMIT)]
        with self._lock:
            if self.removed:
                raise Refusal(
                    409,
                    f"owner {self.owner} was removed from this sandbox while the request "
                    "waited, and nothing was started. Make the call again if the owner is "
                    "still meant to be here.",
                )
            process = subprocess.Popen(
                [*self._entered, *limiting, folder, "--", *command],
                cwd="/",
                stdin=stdin,
                stdout=subprocess.PIPE,
                stderr=subprocess.STDOUT if merged else subprocess.PIPE,
                env=LAUNCHER_ENVIRONMENT,
                # A session of its own: `sudo` relays a signal only from outside its process
                # group.
                start_new_session=True,
            )
        return _Entered(process)


def _start(folder: Path, python: str, starter: Starter, cpu_seconds: int) -> _Warm:
    command = [python, "-m", "cliquet.worker", str(folder)]
    # The worker allows itself `cpu_seconds` of CPU before each call, from the limit it starts
    # with. Without prlimit (macOS), a warm worker gets none: its time limit is all it has there.
    limits_cpu = hasattr(resource, "prlimit")
    if limits_cpu:
        command.append(str(cpu_seconds))
    started = starter.start(
        command,
        memory=MEMORY_LIMIT,
        cpu=CPU_SECONDS if limits_cpu else None,
        stdin=subprocess.PIPE,
    )
    return _held(folder, python, starter, started)


def _held(
    key: Path, python: str, starter: Starter, started: Started, program: _Running | None = None
) -> _Warm:
    """A process just started, as the pool holds it: its answers read line by line, and the
    last of what it prints kept."""
    process = started.process
    lines: queue.Queue[bytes | None] = queue.Queue()
    assert process.stdout is not None and process.stderr is not None
    threading.Thread(target=_read_lines, args=(process.stdout, lines), daemon=True).start()
    prints = Tail(process.stderr, PRINTS_KEPT)
    used = time.monotonic()
    return _Warm(
        key, python, starter.owner, started, lines, prints, threading.Lock(), used, program
    )


# Runs `cliquet.interpreter` in a process of a person's user, which has none of the sandbox's
# environment: it is given the sandbox's own import path, then Monty's own program.
_IN_INTERPRETER = (
    "import json, sys; sys.path[:0] = json.loads(sys.argv[1]); "
    "from cliquet.interpreter import main; sys.exit(main(sys.argv[2:]))"
)


@cache
def monty_binary() -> str | None:
    """Monty's own program, as `pydantic-monty-runtime` installed it beside this Python's
    libraries, or None when it isn't installed."""
    try:
        found = importlib.metadata.distribution("pydantic-monty-runtime")
    except importlib.metadata.PackageNotFoundError:
        return None
    for path in found.files or []:
        if path.name in ("monty", "monty.exe"):
            return str(Path(str(found.locate_file(path))).resolve())
    return None


def _start_program(key: Path, starter: Starter, seconds: float) -> _Warm:
    """Start the process of one program, which waits for it on its standard input."""
    binary = monty_binary()
    if binary is None:
        raise Refusal(
            500,
            "this sandbox can't run programs: install the SDK with its interpreter extra, "
            "cliquet-sdk[interpreter], in the sandbox's environment",
        )
    paths = [path for path in sys.path if path and Path(path).is_absolute()]
    command = [sys.executable, "-I", "-c", _IN_INTERPRETER, json.dumps(paths), binary]
    # No CPU limit: this process only carries each call and its answer, however many there
    # are, and Monty bounds the program's own time. The pool's time for each answer and the
    # program's idle time bound the rest.
    started = starter.start(command, memory=MEMORY_LIMIT, cpu=None, stdin=subprocess.PIPE)
    return _held(key, sys.executable, starter, started, _Running(seconds + PROGRAM_GRACE))


def _too_large(op: Any, line: bytes) -> str:
    """What to say of an answer to `op` that holds more than it may, in bytes or in values."""
    if op == "migrate":
        # A migration can't be split as a call can, but a version may migrate part of the data
        # and leave the rest to the next one.
        return (
            "the migration's answer was too large: one answer carries back at most "
            f"{size_text(MAX_DATA)} of changed data, and an app keeps no more. If the app holds "
            "more, migrate part of the files in this version, and the rest in the next one"
        )
    most = size_text(MAX_ANSWER) if line is _TOO_LARGE else f"{MAX_VALUES:,} values"
    message = f"the answer was too large: more than {most}."
    if op in ("call", "apply"):
        return (
            f"{message} Return less or split the call, and if a data file is the cause, bring it "
            f"under {size_text(MAX_DATA)} in one change or remove it."
        )
    return f"{message} Return less, or split the call."


def _is_load_error(said: Any) -> bool:
    """Whether this is what a worker that can't load its app says before it reads a request."""
    return isinstance(said, dict) and said.get("id") is None and "error" in said


def _retire(warm: _Warm) -> None:
    """Stop a worker the pool let go of, in the background, once the call it is answering, if
    any, is done."""

    def stop() -> None:
        with warm.lock:
            warm.started.stop()

    threading.Thread(target=stop, daemon=True).start()


def _read_lines(stream: Any, lines: queue.Queue[bytes | None]) -> None:
    """Hand on each line of a worker's answers, and stop at one larger than the limit, or that
    comes while another still waits: a worker is asked one thing at a time and answers it with
    one line, so nobody asked for this one, nor may the next ones fill the memory. Closes
    `stream` at its end, as nothing else does."""
    buffer = bytearray()
    with stream:
        while chunk := stream.read1(1 << 16):
            unread = len(buffer)  # no line ends before it
            buffer += chunk
            while (end := buffer.find(b"\n", unread)) >= 0:
                if end > MAX_ANSWER or not lines.empty():
                    lines.put(_TOO_LARGE)
                    return
                lines.put(bytes(buffer[: end + 1]))
                del buffer[: end + 1]
                unread = 0
            if len(buffer) > MAX_ANSWER:
                lines.put(_TOO_LARGE)
                return
    lines.put(None)


def _wait_unreaped(process: subprocess.Popen[Any], timeout: float) -> int | None:
    """Wait until the process exits, without reaping it, and return its code, or None.

    Until it is reaped, its id can't go to another process, so its group can still be killed
    safely. Where `waitid` isn't there, this reaps, as `Popen.wait` does.
    """
    if process.returncode is not None:
        return process.returncode
    if not hasattr(os, "waitid"):
        try:
            return process.wait(timeout=timeout)
        except subprocess.TimeoutExpired:
            return None
    deadline = time.monotonic() + timeout
    while True:
        try:
            found = os.waitid(os.P_PID, process.pid, os.WEXITED | os.WNOHANG | os.WNOWAIT)
        except ChildProcessError:
            return process.returncode
        if found is not None:
            killed = found.si_code in (os.CLD_KILLED, os.CLD_DUMPED)
            return -found.si_status if killed else found.si_status
        if time.monotonic() >= deadline:
            return None
        time.sleep(0.02)


def _alive(process: subprocess.Popen[Any]) -> bool:
    """Whether the process still runs. Unlike `Popen.poll`, this doesn't reap it."""
    return _wait_unreaped(process, 0) is None


def _terminate(process: subprocess.Popen[Any]) -> None:
    """Stop a process started in its own session, and every process of its group.

    The leader is reaped last, so that its id, the group's, can't be reused before the group
    is killed.
    """
    if process.returncode is None:
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGTERM)
        _wait_unreaped(process, 5)
        # The group outlives its leader while a child of it runs: kill what is left.
        with suppress(ProcessLookupError, PermissionError):
            os.killpg(process.pid, signal.SIGKILL)
    process.wait()


def run_limited(
    command: list[str],
    cwd: Path,
    timeout: float,
    memory: int | None,
    keep: int,
    merged: bool = False,
    starter: Starter = DIRECT,
    given: bytes | None = None,
) -> tuple[int | None, bytes, bytes]:
    """Run app code to the end, with the limits and an empty environment, and `given` on its
    standard input.

    Keep the last `keep` bytes of each output, read as it comes. None as the code means the time
    ran out, and every process it started was killed.
    """
    started = starter.start(
        command,
        memory=memory,
        cpu=math.ceil(timeout),
        cwd=cwd,
        stdin=subprocess.DEVNULL if given is None else subprocess.PIPE,
        merged=merged,
    )
    out = Tail(started.process.stdout, keep)
    err = None if merged else Tail(started.process.stderr, keep)
    deadline = time.monotonic() + timeout
    try:
        if given is not None:
            with suppress(OSError):  # the process may end before it reads it all
                started.send(given, deadline)
            started.close_input()
        code = started.code(max(deadline - time.monotonic(), 0))
    finally:
        started.stop()
    return code, out.at_end(), b"" if err is None else err.at_end()


# The sandbox


OWNER_ID_HEADER = "x-sandbox-owner-id"
"""The header that carries the numeric ID of the owner a request names. A sandbox that starts
app code through the launcher needs it on every such request; another ignores it."""
SHARD_HEADER = "x-sandbox-shard"
"""The header that names the shard a request is meant for. A sandbox told its shard refuses a
request for another."""


@dataclass(frozen=True)
class Owner:
    """An owner as a request names them: where their versions are kept, how their app code is
    started, and, behind a launcher, the login their folder was made for."""

    folder: Path
    starter: Starter
    made_for: str | None = None


class Refusal(Exception):
    """A request the sandbox refuses, with the status and the error it answers."""

    def __init__(self, status: int, error: str) -> None:
        super().__init__(error)
        self.status = status
        self.error = error


class Owners:
    """The owners of a sandbox that starts app code through the launcher: each has a Unix
    user and a folder of their own, both named by the owner's ID, which the launcher makes."""

    def __init__(self, launcher: list[str], built_for: str) -> None:
        self.launcher = launcher
        self.built_for = built_for
        self._open: dict[str, Owner] = {}
        self._locks: dict[str, threading.Lock] = {}
        self._lock = threading.Lock()

    def _lock_for(self, owner_id: str) -> threading.Lock:
        with self._lock:
            return self._locks.setdefault(owner_id, threading.Lock())

    def _ask(self, verb: str, owner_id: str) -> str:
        """Run one of the launcher's verbs for an owner, and return what it printed."""
        try:
            done = subprocess.run(
                [*self.launcher, verb, owner_id],
                stdin=subprocess.DEVNULL,
                capture_output=True,
                text=True,
                env=LAUNCHER_ENVIRONMENT,
                timeout=300,
            )
        except (OSError, subprocess.TimeoutExpired) as error:
            raise Refusal(500, self._broken(verb, owner_id, str(error))) from error
        if done.returncode != 0:
            raise Refusal(500, self._broken(verb, owner_id, done.stderr.strip()[-500:]))
        return done.stdout.strip()

    def _broken(self, verb: str, owner_id: str, said: str) -> str:
        return (
            f"the launcher failed to {verb} owner {owner_id}: {said or 'it said nothing'}. "
            "Check on the sandbox's machine that the launcher is installed, that its setup "
            "ran, and that the sandbox's user may run it with sudo."
        )

    def known(self, owner_id: str | None, login: str) -> Owner | None:
        """The owner a request names, if this process opened them already, else None: `of`
        opens them. Refused as `of` refuses."""
        owner_id = _checked_id(owner_id)
        owner = self._open.get(owner_id)
        if owner is not None:
            _refuse_if_not_theirs(owner_id, owner, login)
        return owner

    def of(self, owner_id: str | None, login: str) -> Owner:
        """The owner a request names by `owner_id` and `login`, made on their first request.

        Refused when the ID is missing or isn't one, or when the ID's folder was made for
        another login: the server then has two owners mixed up, and one's code would run on
        the other's data.
        """
        owner_id = _checked_id(owner_id)
        with self._lock_for(owner_id):
            owner = self._open.get(owner_id)
            if owner is None:
                owner = self._opened(owner_id)
                if owner.made_for is None:
                    write_atomically(owner.folder / _MADE_FOR, f"{login}\n".encode())
                    owner = replace(owner, made_for=login)
                # The first request of this process for the owner: as at the sandbox's start.
                forget_builds(owner.folder.glob("*/*/.ready.json"), self.built_for)
                self._open[owner_id] = owner
        _refuse_if_not_theirs(owner_id, owner, login)
        return owner

    def remove(self, owner_id: str | None, login: str, pool: WorkerPool) -> None:
        """Stop what owner `owner_id` runs, and remove their versions, their scratch folders
        and their user."""
        owner_id = _checked_id(owner_id)
        with self._lock_for(owner_id):
            owner = self._open.get(owner_id) or self._opened(owner_id)
            _refuse_if_not_theirs(owner_id, owner, login)
            # A request that comes now finds them closed, and waits for this lock to open them.
            self._open.pop(owner_id, None)
            # One that found them open starts nothing: their starter waits for this lock too.
            assert isinstance(owner.starter, Launched)
            owner.starter.removed = True
            pool.stop_under(owner.folder)
            self._ask("remove", owner_id)

    def _opened(self, owner_id: str) -> Owner:
        """Owner `owner_id` as the launcher opens them: their user and folder made if need be,
        and the login the folder was made for, if any."""
        folder = Path(self._ask("open", owner_id))
        starter = Launched(self.launcher, owner_id, self._lock_for(owner_id))
        return Owner(folder, starter, _made_for(folder))


def _checked_id(owner_id: str | None) -> str:
    """The owner's ID a request to a sandbox with a launcher carries, refused when it is
    missing or isn't one."""
    problem = owner_id_problem(owner_id or "")
    if owner_id is None or problem is not None:
        raise Refusal(
            400,
            "this sandbox runs each owner's apps as a user of their own, so every request that "
            f"names an owner needs the owner's numeric ID in the {OWNER_ID_HEADER} header: "
            f"{problem}.",
        )
    return owner_id


# In an owner's folder, kept by ID: the login the folder was made for.
_MADE_FOR = ".owner"


def _made_for(folder: Path) -> str | None:
    try:
        return (folder / _MADE_FOR).read_text().strip() or None
    except OSError:
        return None


def _refuse_if_not_theirs(owner_id: str, owner: Owner, login: str) -> None:
    """Refuse a request for `login` that names `owner_id`, whose folder was made for another
    login."""
    if owner.made_for not in (None, login):
        raise Refusal(
            409,
            f"this sandbox made owner {owner_id}'s folder for the login {owner.made_for}, not "
            f"{login}, and did nothing. An ID names one person for good: send each owner's own "
            f"ID, or remove owner {owner_id} from this sandbox first if the login is theirs now.",
        )


# The work a route about one version does, in a thread: with what starts its owner's app code, the
# version's folder and the request's body, it gives the answer and its status.
type _VersionWork = Callable[[Starter, Path, dict[str, Any]], tuple[dict[str, Any], int]]


def create_sandbox(
    root: Path,
    token: str | None = None,
    sdk_path: Path | None = None,
    pool: WorkerPool | None = None,
    *,
    launcher: list[str] | None = None,
    shard: str | None = None,
) -> Starlette:
    """The sandbox as an ASGI app, keeping everything under `root`.

    With `launcher`, the command that runs the launcher of `cliquet.launcher`, each owner's
    app code runs as the owner's own Unix user, and their versions are kept in the folder the
    launcher makes for their ID, and a person's programs run as their own user too. Without
    it, app code runs as this process's user, and the versions are kept under `root`, by
    login. With `shard`, a request must name that shard.
    """
    root = Path(root).resolve()
    if sdk_path is None:
        sdk_path = scaffold.sdk_folder()
    if pool is None:
        pool = WorkerPool()
    built_for = sdk_id(sdk_path)
    owners = None if launcher is None else Owners(launcher, built_for)
    if owners is None:
        forget_builds((root / "apps").glob("*/*/*/.ready.json"), built_for)
    elif sdk_path is not None:
        # An owner's worker can't write the SDK's bytecode beside its code: it is written now.
        code = sdk_path / "src"
        compileall.compile_dir(code if code.is_dir() else sdk_path, quiet=2)
    building = Building(sdk_path, built_for, pool, WheelStore(root / "wheels"))
    service = _Service(root, pool, owners, building, shard)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await anyio.to_thread.run_sync(pool.close)

    app = Starlette(
        routes=service.routes(),
        middleware=[
            *([Middleware(_Token, token=token)] if token else []),
            *([Middleware(_Shard, shard=shard)] if shard is not None else []),
            gzipped_answers(),
        ],
        exception_handlers={Refusal: _refused},
        lifespan=lifespan,
    )
    app.state.pool = pool
    return app


class _Service:
    """What the sandbox's routes share, and one method per route."""

    def __init__(
        self,
        root: Path,
        pool: WorkerPool,
        owners: Owners | None,
        building: Building,
        shard: str | None,
    ) -> None:
        self.root = root
        self.pool = pool
        self.owners = owners
        self.building = building
        self.shard = shard
        self.python, self.platform = sandbox_platform()
        # Two previews run at once, each with its browser: the others wait for their turn.
        self._turns = threading.Semaphore(2)
        # Threads of their own, apart from the 40 that serve every other route: a preview keeps
        # its thread for long, its wait for a turn included, and health answers whatever else is
        # asked.
        self._previewing, self._checking = anyio.CapacityLimiter(40), anyio.CapacityLimiter(1)
        self._locks: dict[Path, threading.Lock] = {}
        self._locks_lock = threading.Lock()

    def routes(self) -> list[Route]:
        """Every route of the sandbox."""
        version = "/apps/{login}/{app}/versions/{version}"
        put = self._on_version(partial(put_version, self.building, self._lock_for))
        run = self._on_version(partial(run_call, self.pool))
        pictures = self._on_version(partial(take_pictures, self._turns), self._previewing)
        script = self._on_version(partial(run_script, self._turns), self._previewing)
        execution = "/people/{login}/executions/{execution}"
        return [
            Route("/health", self.health),
            Route("/wheels/{name}", self.put_wheel, methods=["PUT"]),
            Route(version, put, methods=["PUT"]),
            Route(f"{version}/run", run, methods=["POST"]),
            Route(f"{version}/test", self._on_version(run_tests), methods=["POST"]),
            Route(f"{version}/pictures", pictures, methods=["POST"]),
            Route(f"{version}/script", script, methods=["POST"]),
            Route("/apps/{login}/{app}", self.delete_app, methods=["DELETE"]),
            Route("/owners/{login}", self.delete_owner, methods=["DELETE"]),
            Route("/people/{login}/executions", self.start_program, methods=["POST"]),
            Route(execution, self.answer_program, methods=["POST"]),
            Route(execution, self.stop_program, methods=["DELETE"]),
        ]

    async def health(self, request: Request) -> _Answer:
        """Say that the sandbox is there, with which SDK and platform, and if a worker is."""
        answer = {
            "ok": True,
            "sdk": cliquet.__version__,
            "python": self.python,
            "platform": self.platform,
            "worker": await anyio.to_thread.run_sync(self.pool.running, limiter=self._checking),
        }
        if self.shard is not None:
            answer["shard"] = self.shard
        if self.owners is not None:
            answer["launcher"] = True
        return _Answer(answer)

    async def put_wheel(self, request: Request) -> _Answer:
        """Keep a wheel that versions need, once it is checked against its hash."""
        name = request.path_params["name"]
        digest = request.query_params.get("sha256", "")
        problem = wheel_name_problem(name) or sha256_problem(digest)
        if problem is not None:
            return _Answer({"error": problem}, status_code=422)
        size = request.headers.get("content-length", "")
        if not size.isdigit() or int(size) > MAX_WHEEL:
            return _Answer(
                {"error": f"a wheel is at most {MAX_WHEEL >> 20} MB, with its length"},
                status_code=422,
            )
        content = await read_body(request, MAX_WHEEL)
        error = await anyio.to_thread.run_sync(
            partial(self.building.wheels.put, name, digest, content)
        )
        if error is not None:
            return _Answer({"error": error}, status_code=422)
        return _Answer({})

    async def delete_app(self, request: Request) -> _Answer:
        """Remove an app: its workers and all its versions."""
        login, app_name, _ = _route(request)
        if not _known(login, app_name):
            raise Refusal(404, "not found")
        owner = await self._owner_of(request)
        await anyio.to_thread.run_sync(_delete, self.pool, owner.folder / app_name)
        return _Answer({})

    async def delete_owner(self, request: Request) -> _Answer:
        """Remove an owner, with all that the sandbox keeps of them."""
        login = request.path_params["login"]
        if not _NAME.fullmatch(login):
            raise Refusal(404, "not found")
        if self.owners is None:
            await anyio.to_thread.run_sync(_delete, self.pool, self.root / "apps" / login)
        else:
            owner_id = request.headers.get(OWNER_ID_HEADER)
            await anyio.to_thread.run_sync(self.owners.remove, owner_id, login, self.pool)
        return _Answer({})

    async def start_program(self, request: Request) -> _Answer:
        """Start a person's program, and answer its first call, or how it ended."""
        owner = await self._person_of(request)
        body = await _body(request) or {}
        sent = body.get("program")
        try:
            seconds = program_of(sent).limits.seconds
        except ValueError as error:
            raise Refusal(422, f"not a program: {error}") from None
        # Under an id that the server made, a start is safe to send again.
        execution = body.get("id", secrets.token_hex(16))
        if not isinstance(execution, str) or not _PROGRAM_ID.fullmatch(execution):
            raise Refusal(422, "a program's id is 32 hexadecimal digits, in lower case")
        key = _program_key(owner, execution)
        said = await anyio.to_thread.run_sync(
            self.pool.start_program, key, owner.starter, sent, seconds
        )
        return _program_said(execution, said)

    async def answer_program(self, request: Request) -> _Answer:
        """Hand a program the answer to its call, and answer what it says next."""
        owner = await self._person_of(request)
        key = _program_key(owner, request.path_params["execution"])
        body = await _body(request) or {}
        step = body.get("step")
        try:
            answer_of(body.get("answer"))
        except ValueError as error:
            raise Refusal(422, f"not an answer: {error}") from None
        if not isinstance(step, int) or isinstance(step, bool):
            raise Refusal(422, "an answer names the step it answers, a number")
        said = await anyio.to_thread.run_sync(self.pool.answer_program, key, step, body["answer"])
        if said is None:
            raise Refusal(404, _UNKNOWN_PROGRAM)
        return _program_said(key.name, said)

    async def stop_program(self, request: Request) -> _Answer:
        """Stop a program."""
        owner = await self._person_of(request)
        key = _program_key(owner, request.path_params["execution"])
        if not await anyio.to_thread.run_sync(self.pool.stop_program, key):
            raise Refusal(404, _UNKNOWN_PROGRAM)
        return _Answer({})

    # What the routes share

    async def _owner_of(self, request: Request) -> Owner:
        """Whose app the request is about: in a thread only when the launcher must open them."""
        login = request.path_params["login"]
        if self.owners is None:
            return Owner(self.root / "apps" / login, DIRECT)
        owner_id = request.headers.get(OWNER_ID_HEADER)
        known = self.owners.known(owner_id, login)
        return known or await anyio.to_thread.run_sync(self.owners.of, owner_id, login)

    async def _person_of(self, request: Request) -> Owner:
        """The person a request about programs names: an owner, as the sandbox keeps them."""
        if not _NAME.fullmatch(request.path_params["login"]):
            raise Refusal(404, "not found")
        return await self._owner_of(request)

    def _on_version(
        self, work: _VersionWork, threads: anyio.CapacityLimiter | None = None
    ) -> Callable[[Request], Awaitable[_Answer]]:
        """The handler of a route about one version of an app: `work` does it, in a thread, of
        `threads` if given."""

        async def handle(request: Request) -> _Answer:
            login, app_name, version = _route(request)
            if not _known(login, app_name) or not _VERSION.fullmatch(version):
                raise Refusal(404, "not found")
            owner = await self._owner_of(request)
            body = await _body(request)
            if body is None:
                raise Refusal(422, "not JSON")
            folder = owner.folder / app_name / version
            answer, status = await anyio.to_thread.run_sync(
                work, owner.starter, folder, body, limiter=threads
            )
            return _Answer(answer, status_code=status)

        return handle

    def _lock_for(self, folder: Path) -> threading.Lock:
        with self._locks_lock:
            return self._locks.setdefault(folder, threading.Lock())


async def _refused(request: Request, refusal: Exception) -> _Answer:
    assert isinstance(refusal, Refusal)
    return _Answer({"error": refusal.error}, status_code=refusal.status)


class _Shard:
    """Refuse a request meant for another shard: the server then has this sandbox's address
    for owners it placed elsewhere. `/health` answers all the same, and names the shard."""

    def __init__(self, app: ASGIApp, shard: str) -> None:
        self.app = app
        self.shard = shard

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == "/health":
            await self.app(scope, receive, send)
            return
        named = dict(scope["headers"]).get(SHARD_HEADER.encode(), b"").decode(errors="replace")
        if hmac.compare_digest(named.encode(), self.shard.encode()):
            await self.app(scope, receive, send)
            return
        said = f"names shard {named}" if named else f"names no shard in the {SHARD_HEADER} header"
        error = (
            f"this sandbox is shard {self.shard}, and the request {said}: nothing was done. "
            "Send each owner's requests to the sandbox of the shard the owner was given."
        )
        await _Answer({"error": error}, status_code=421)(scope, receive, send)


class _Token:
    """Refuse a request that doesn't carry the sandbox's token, on every route."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or hmac.compare_digest(
            dict(scope["headers"]).get(b"x-sandbox-token", b""), self.token
        ):
            await self.app(scope, receive, send)
            return
        response = _Answer({"error": "wrong or missing token"}, status_code=401)
        await response(scope, receive, send)


class _Answer(JSONResponse):
    """An answer in JSON. It may hold an app's own words, and in them a character that UTF-8
    can't write, such as one of a file name in another encoding: it becomes `?`."""

    def render(self, content: Any) -> bytes:
        """The answer's bytes."""
        text = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return text.encode("utf-8", "replace")


def _route(request: Request) -> tuple[str, str, str]:
    return (
        request.path_params["login"],
        request.path_params["app"],
        request.path_params.get("version", ""),
    )


def _known(login: str, app_name: str) -> bool:
    return bool(_NAME.fullmatch(login) and _NAME.fullmatch(app_name))


# The answers already compressed, or streamed as events, that gzip would only slow down.
NOT_GZIPPED = (
    "text/event-stream",
    "application/zip",
    "application/gzip",
    "image/png",
    "image/jpeg",
    "image/webp",
    "font/woff2",
)


def gzipped_answers() -> Middleware:
    """Compress each answer with gzip for a client that accepts it, but those `NOT_GZIPPED`."""
    return Middleware(GZipMiddleware, minimum_size=500, exclude_content_types=NOT_GZIPPED)


# A request's body: a version's files or an app's data in base64, plus a call's arguments and the
# file an action takes, in base64 too. Gzipped, it unpacks to no more.
_MAX_REQUEST = MAX_ANSWER + MAX_BODY + -(-MAX_FILE_ARGUMENT // 3) * 4


async def _body(request: Request) -> dict[str, Any] | None:
    """The request's JSON object, or None. One over `_MAX_REQUEST`, sent or unpacked, is
    refused with a 413."""
    raw = await read_body(request, _MAX_REQUEST)
    try:
        if request.headers.get("content-encoding") == "gzip":
            unpacking = zlib.decompressobj(wbits=31)
            raw = unpacking.decompress(raw, _MAX_REQUEST + 1)
            if len(raw) > _MAX_REQUEST:
                raise HTTPException(413, f"a request unpacks to at most {size_text(_MAX_REQUEST)}")
        body = json.loads(raw)
    except json.JSONDecodeError, UnicodeDecodeError, zlib.error:
        return None
    return body if isinstance(body, dict) else None


# Putting a version


class WheelStore:
    """The wheels the server sent, by file name, each checked against its hash once."""

    def __init__(self, folder: Path) -> None:
        self.folder = folder
        self._checked: dict[str, str] = {}
        self._lock = threading.Lock()

    def has(self, name: str, digest: str) -> bool:
        """Whether the wheel is here, with that hash."""
        path = self.folder / name
        if not path.is_file():
            return False
        with self._lock:
            if self._checked.get(name) == digest:
                return True
        found = hashlib.sha256(path.read_bytes()).hexdigest()
        with self._lock:
            self._checked[name] = found
        return found == digest

    def put(self, name: str, digest: str, content: bytes) -> str | None:
        """Keep a wheel if it matches its hash. Returns why not, or None."""
        if hashlib.sha256(content).hexdigest() != digest:
            return f"{name} doesn't match its hash: it was not kept"
        write_atomically(self.folder / name, content)
        with self._lock:
            self._checked[name] = digest
        return None


def _wanted(body: dict[str, Any]) -> tuple[list[tuple[str, str]] | None, str | None]:
    """The wheels a version needs, as (name, sha256), or why the list is wrong."""
    listed = body.get("wheels")
    if not isinstance(listed, list):
        return None, "there is no wheels list: the server sends the wheels a version needs"
    wanted = []
    for item in listed:
        if not isinstance(item, dict):
            return None, 'each wheel is {"name": ..., "sha256": ...}'
        name, digest = str(item.get("name", "")), str(item.get("sha256", ""))
        problem = wheel_name_problem(name) or sha256_problem(digest)
        if problem is not None:
            return None, problem
        wanted.append((name, digest))
    return wanted, None


@dataclass(frozen=True)
class Building:
    """What every build of a version takes: the SDK and its hash, the pool whose worker reads
    the manifest, and the wheels the server sent."""

    sdk: Path | None
    built_for: str
    pool: WorkerPool
    wheels: WheelStore


def put_version(
    building: Building,
    lock_for: Callable[[Path], threading.Lock],
    starter: Starter,
    folder: Path,
    body: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Build a version from its files and the wheels it needs, unless it was, and answer its
    manifest and its lock."""
    version = folder.name
    with lock_for(folder):
        files = body.get("files")
        if not isinstance(files, dict):
            return {"error": "there is no files mapping"}, 422
        bundle: dict[str, bytes] = {}
        for name, text in files.items():
            if not isinstance(name, str) or kind_of(name) not in VERSION_KINDS:
                return {"error": f"not a file of a version: {name}"}, 422
            bundle[name] = unbase64(name, text)
        if "app.py" not in bundle:
            return {"error": "there is no app.py"}, 422
        found = version_id(bundle)
        if found != version:
            return {"error": f"these files are version {found}, not {version}"}, 422
        return _build(building, starter, folder, bundle, body)


def unbase64(name: str, text: Any) -> bytes:
    """A file's content, which every request carries in base64."""
    try:
        return base64.b64decode(text, validate=True)
    except binascii.Error, ValueError, TypeError:
        raise Refusal(422, f"{name} is not base64") from None


def _build(
    building: Building,
    starter: Starter,
    folder: Path,
    bundle: dict[str, bytes],
    body: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    sdk, wheels, pool = building.sdk, building.wheels, building.pool
    # An owner's own user reads the version, and can't write it: the sandbox writes all of it,
    # the bytecode a worker would otherwise leave beside the code included.
    shared = starter.runs_apart
    # The owner's folder, whose mode is the launcher's to set: what is below it is shared.
    shared_under = folder.parents[1] if shared else None
    folder.mkdir(parents=True, exist_ok=True)
    # A worker reads migrate.py afresh for each migration, so it is no part of the build.
    _replace(folder / MIGRATION, bundle.get(MIGRATION), shared_under)
    ready = folder / ".ready.json"
    wanted, problem = _wanted(body)
    built_from = None if wanted is None else _built_from(bundle, wanted)
    known = _ready(folder)
    # Without a wheels list, a version already built answers from its build, as it can.
    if known is not None and built_from in (None, known.get("built_from")):
        return {"manifest": known["manifest"], "lock": _lock_text(folder)}, 200
    if wanted is None or built_from is None:
        return {"error": problem}, 422
    # Built by an older sandbox, from another lock, or its Python is gone: build it again,
    # beside the build that serves meanwhile, which goes only once the new one works.
    if sdk is None:
        # Without a local SDK, uv would look for it on a package index.
        return {
            "error": "this sandbox has no SDK folder to install apps against: set CLIQUET_SDK_PATH"
        }, 500
    try:
        source = set_sdk_source(bundle["app.py"].decode(), sdk)
    except ScaffoldError as e:
        return {"error": str(e)}, 422
    problem = sdk_source_problem(source, sdk)
    if problem is not None:
        return {"error": problem}, 422
    # The same code as the build that serves, so these leave it as it was.
    for name, content in {**bundle, "app.py": source.encode()}.items():
        if name not in (MIGRATION, LOCK):
            _replace(folder / name, content, shared_under)
    missing = [name for name, digest in wanted if not wheels.has(name, digest)]
    if missing:
        return {"missing": missing}, 409
    env = folder / f".venv-{built_from[:16]}"
    serving = None if known is None else Path(known["python"]).parents[1]
    for old in [*folder.glob(".venv-*"), folder / ".venv"]:
        if old not in (env, serving):
            shutil.rmtree(old, ignore_errors=True)
    python, problem = _environment(env, sdk, wheels.folder, [name for name, _ in wanted], shared)
    if python is None:
        return {"error": problem}, 422
    if shared:
        _compile(python, "-l", str(folder), str(folder / "tests"))
    answer = pool.request(folder, {"op": "manifest"}, python=python, starter=starter)
    if "error" in answer:
        error = answer["error"]
        pool.stop(folder)
        if error["kind"] == "app_error":
            problems = [f"{p['where']}: {p['message']}" for p in error["problems"]]
            return {"problems": problems}, 422
        return {"error": error["message"]}, 422
    built = {
        "manifest": answer["result"],
        "python": python,
        "sdk": building.built_for,
        "built_from": built_from,
    }
    # A lock left from an earlier put must not be answered as this build's.
    _replace(folder / LOCK, bundle.get(LOCK))
    write_atomically(ready, (json.dumps(built) + "\n").encode())
    return {"manifest": answer["result"], "lock": _lock_text(folder)}, 200


def _built_from(bundle: dict[str, bytes], wanted: list[tuple[str, str]]) -> str:
    """A hash of the lock and the wheels a version was put with: what its environment holds.

    The version id hashes the code only, and the server may lock the same code again.
    """
    digest = hashlib.sha256()
    lock = bundle.get(LOCK, b"")
    digest.update(f"{len(lock)}\0".encode() + lock)
    for name, sha256 in sorted(wanted):
        digest.update(f"{name}\0{sha256}\0".encode())
    return digest.hexdigest()


def _replace(path: Path, content: bytes | None, shared_under: Path | None = None) -> None:
    """Write `path` whole, so a reader never sees half of it, or remove it when None. With
    `shared_under`, the owner's folder, another user than the sandbox's reads it, and the
    folders on the way to it below that one, which keeps its own mode."""
    if content is None:
        path.unlink(missing_ok=True)
    elif not path.is_file() or path.read_bytes() != content:
        write_atomically(path, content)
    if shared_under is not None and content is not None:
        path.chmod(0o644)
        # The app, the version and its tests, never the owner's folder, which only their
        # group may read.
        for below in path.relative_to(shared_under).parents[:-1]:
            (shared_under / below).chmod(0o755)


def _compile(python: str, *where: str, seconds: int = 60) -> None:
    """Write the bytecode of the code `where` names, compileall's arguments, with a version's
    own Python, which only reads it: nothing here runs it. Without its site either, so that
    no `.pth` file of the version's libraries runs as the sandbox's user. A file that doesn't
    compile is left to the worker, which says why."""
    with suppress(OSError, subprocess.TimeoutExpired):
        subprocess.run(
            [python, "-I", "-S", "-m", "compileall", "-q", *where],
            stdin=subprocess.DEVNULL,
            capture_output=True,
            timeout=seconds,
            env=LAUNCHER_ENVIRONMENT,
            preexec_fn=partial(limit, MEMORY_LIMIT, seconds, FILE_SIZE_LIMIT),
        )


def _environment(
    env: Path, sdk: Path, wheels: Path, names: list[str], compiled: bool = False
) -> tuple[str | None, str | None]:
    """Make a version's environment in `env` from the wheels the server sent, offline, with its
    libraries' bytecode when `compiled`.

    Returns its Python, or why it can't be made. Nothing here reaches a package index.
    """
    shutil.rmtree(env, ignore_errors=True)
    command = ["uv", "venv", "--quiet", "--offline", "--python", sys.executable, str(env)]
    problem = _uv_problem(command, "make the app's environment")
    if problem is not None:
        return None, problem
    python = env / "bin" / "python"
    command = ["uv", "pip", "install", "--quiet", "--offline", "--no-index", "--no-deps"]
    command += ["--find-links", str(wheels), "--python", str(python)]
    command += [str(wheels / name) for name in names]
    command += ["--editable", str(sdk)]
    problem = _uv_problem(command, "install the app's libraries")
    if problem is not None:
        return None, problem
    if compiled:
        # Not with uv's --compile-bytecode, which runs this Python with its site, and so the
        # `.pth` files of the libraries, as the sandbox's user.
        _compile(str(python), str(env), seconds=300)
        # Read by the owner's own user, which must find nothing there to write: uv leaves a
        # lock file that every user may write.
        for path in env.rglob("*"):
            mode = path.lstat().st_mode
            if mode & 0o022 and not stat.S_ISLNK(mode):
                path.chmod(stat.S_IMODE(mode) & ~0o022)
    return str(python), None


def _uv_problem(command: list[str], what: str) -> str | None:
    """Run uv to do `what`, and say why it couldn't, or None."""
    try:
        done = subprocess.run(command, capture_output=True, text=True, timeout=UV_SECONDS)
    except subprocess.TimeoutExpired:
        return f"uv can't {what}: it took more than {UV_SECONDS} seconds"
    return None if done.returncode == 0 else f"uv can't {what}: {done.stderr.strip()}"


def sdk_id(sdk: Path | None) -> str:
    """A hash of the SDK's code: what a version's environment and manifest were made with."""
    return "" if sdk is None else scaffold.sdk_code_hash(sdk)


def forget_builds(builds: Iterable[Path], built_for: str) -> None:
    """Forget the versions built with another SDK, each by its `.ready.json` in `builds`, so
    the server puts them again.

    The SDK changes in place: a version built with the old one has the old SDK's
    dependencies, and the manifest the old SDK read.
    """
    for ready in builds:
        try:
            found = json.loads(ready.read_text())
        except OSError, ValueError:
            found = None
        if not isinstance(found, dict) or found.get("sdk") != built_for:
            ready.unlink(missing_ok=True)


def _ready(folder: Path) -> dict[str, Any] | None:
    """What `.ready.json` says of a built version: its manifest and Python, or None."""
    try:
        ready = json.loads((folder / ".ready.json").read_text())
    except OSError, ValueError:
        return None
    if not isinstance(ready, dict) or not isinstance(ready.get("python"), str):
        return None
    return ready if Path(ready["python"]).is_file() else None


def built_version(folder: Path) -> dict[str, Any]:
    """What `.ready.json` says of a version, refused as unknown when it isn't built here."""
    ready = _ready(folder)
    if ready is None:
        raise Refusal(404, "unknown version")
    return ready


def _lock_text(folder: Path) -> str:
    path = folder / LOCK
    return base64.b64encode(path.read_bytes()).decode() if path.is_file() else ""


def run_call(
    pool: WorkerPool, starter: Starter, folder: Path, body: dict[str, Any]
) -> tuple[dict[str, Any], int]:
    """Ask a version's warm worker one thing, and answer what it says."""
    python = built_version(folder)["python"]
    return pool.request(folder, body, python=python, starter=starter), 200


def run_tests(starter: Starter, folder: Path, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Run a version's own tests, and answer whether they pass, with the end of their output."""
    python = built_version(folder)["python"]
    command = [python, "-c", _IN_APP, "test", str(folder), "-q", "--color=no"]
    only = body.get("only")
    if only is not None:
        command += ["-k", str(only)]
    # Four bytes per character at most: the last characters are all kept.
    code, output, _ = run_limited(
        command, folder, TEST_SECONDS, MEMORY_LIMIT, TEST_OUTPUT * 4, True, starter
    )
    if code is None:
        return {
            "passed": False,
            "output": "The tests took more than five minutes and were stopped.",
        }, 200
    text = output.decode(errors="replace")[-TEST_OUTPUT:]
    return {"passed": code == 0, "output": text}, 200


def _check_data(files: Any) -> None:
    """Refuse the `files` of a preview unless they are data files, in base64, by name."""
    if not isinstance(files, dict):
        raise Refusal(422, "there is no files mapping")
    for name, text in files.items():
        problem = data_name_problem(name) if isinstance(name, str) else "it isn't a string"
        if problem is not None:
            raise Refusal(422, f"not a data file: {problem}")
        unbase64(name, text)


def _preview_arguments(folder: Path, body: dict[str, Any]) -> list[str]:
    """What `cliquet preview` is told for pictures and for a script alike: the version, and the
    theme and the role a request asks for."""
    theme, role = body.get("theme", "light"), body.get("role")
    if theme not in THEMES:
        raise Refusal(422, 'theme must be "light" or "dark"')
    arguments = [str(folder), "--piped", "--theme", theme]
    return arguments if role is None else [*arguments, "--role", str(role)]


# What a preview answers on its pipe: the pictures it took, in base64, and no more than the
# sandbox answers in turn.
_PREVIEW_ANSWER = MAX_ANSWER + (1 << 20)


def _run_preview(
    python: str,
    arguments: list[str],
    cwd: Path,
    timeout: int,
    given: dict[str, Any] | None = None,
    starter: Starter = DIRECT,
) -> tuple[int | None, str, str]:
    """Run `cliquet preview` on app code, and return its code, what it answered and what it
    printed. The data and the script go to it on its pipe and the pictures come back on its
    pipe: the sandbox opens no file the app's code could name, write or replace.

    An answer larger than `_PREVIEW_ANSWER` is refused, with a 500: the server reads it as the
    sandbox's failure, not as a problem in the app's code."""
    # The sandbox finds the browser, with its own CLIQUET_CHROME and PLAYWRIGHT_BROWSERS_PATH:
    # the preview runs app code, which starts with nothing of the sandbox's environment.
    try:
        browser = find_browser()
    except StoreError as e:
        return 1, "", str(e)
    if browser is not None:
        arguments = [*arguments, "--browser", browser]
    # Chrome can take no picture in a container with Docker's own seccomp profile. Nor as an
    # owner's own user, which gets no user namespace for Chrome to build its sandbox from: the
    # page it draws is the owner's own code, which runs there without one already.
    if no_sandbox_asked() or starter.runs_apart:
        arguments = [*arguments, "--browser-no-sandbox"]
    command = [python, "-c", _IN_APP, "preview", *arguments]
    # Chromium reserves far more address space than it uses: the Sprite's limit covers it.
    sent = json.dumps(given or {}).encode()
    # One byte more than an answer may hold is kept, to know when it held more.
    code, stdout, stderr = run_limited(
        command, cwd, timeout, None, _PREVIEW_ANSWER + 1, False, starter, sent
    )
    if code is None:
        return None, "", f"the preview took more than {timeout} seconds and was stopped."
    if len(stdout) > _PREVIEW_ANSWER or too_many_values(stdout):
        raise Refusal(
            500,
            f"the pictures were too large: more than {size_text(_PREVIEW_ANSWER)} in all, so "
            "none was kept. Take pictures of fewer views at once, or of a shorter view.",
        )
    return code, stdout.decode(errors="replace"), stderr[-PRINTS_KEPT:].decode(errors="replace")


def _preview_answer(stdout: str) -> dict[str, Any]:
    """The JSON object a preview answered on its pipe, empty when it answered none."""
    try:
        answer = json.loads(stdout)
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}


def take_pictures(
    semaphore: threading.Semaphore,
    starter: Starter,
    folder: Path,
    body: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Take a picture of each view of a version, or of the views asked for, on the data given."""
    python = built_version(folder)["python"]
    _check_data(body.get("files"))
    views = body.get("views")
    if views is not None and not isinstance(views, list):
        return {"error": "views must be a list or null"}, 422
    arguments = _preview_arguments(folder, body)
    for view in views or []:
        arguments += ["--view", str(view)]
    with semaphore:
        code, stdout, stderr = _run_preview(
            python, arguments, folder, 180, {"files": body["files"]}, starter
        )
        taken = _preview_answer(stdout)
        if code != 0:
            answer: dict[str, Any] = {"error": stderr[-2000:]}
            if taken.get("failed"):
                answer["capture_failed"] = True  # the view drew, but its picture failed
            return answer, 422
        found = [
            {
                "view": one.get("view"),
                "width": one.get("width"),
                "height": one.get("height"),
                "png": one.get("png"),
            }
            for one in taken.get("pictures") or []
            if isinstance(one, dict) and isinstance(one.get("png"), str)
        ]
        return {"pictures": found}, 200


def run_script(
    semaphore: threading.Semaphore,
    starter: Starter,
    folder: Path,
    body: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Run a script's steps on one view of a version, on the data given, and answer the calls it
    made and a picture of the view at the end."""
    python = built_version(folder)["python"]
    _check_data(body.get("files"))
    view = body.get("view")
    if not isinstance(view, str):
        return {"error": "there is no view"}, 422
    steps = body.get("steps")
    if not isinstance(steps, list):
        return {"error": "steps must be a list"}, 422
    arguments = _preview_arguments(folder, body)
    script = {"view": view, "width": body.get("width", 768), "steps": steps}
    given = {"files": body["files"], "script": script}
    with semaphore:
        code, stdout, stderr = _run_preview(python, arguments, folder, 120, given, starter)
        if code != 0:
            return {"error": stderr[-2000:]}, 422
        result = _preview_answer(stdout)
        if not isinstance(result.get("png"), str):
            return {"error": "the preview wrote no result"}, 422
        return {
            "png": result["png"],
            "calls": result.get("calls", []),
            "error": result.get("error"),
            "height": result.get("height"),
        }, 200


def _delete(pool: WorkerPool, folder: Path) -> None:
    """Stop the workers of the versions under `folder`, an app's or an owner's, and remove
    it."""
    pool.stop_under(folder)
    shutil.rmtree(folder, ignore_errors=True)


# Programs: each is kept in the pool under its person's folder, by an id of its own, and the
# folder is never made.
_PROGRAMS = ".programs"
_PROGRAM_ID = re.compile(r"^[0-9a-f]{32}$")
_UNKNOWN_PROGRAM = "unknown program"


def _program_key(owner: Owner, execution: str) -> Path:
    """Where a person's program is kept in the pool, refused as unknown when its id isn't one."""
    if not _PROGRAM_ID.fullmatch(execution):
        raise Refusal(404, _UNKNOWN_PROGRAM)
    return owner.folder / _PROGRAMS / execution


def _program_said(execution: str, said: dict[str, Any]) -> _Answer:
    """What a route about a program answers, from what its process said: its next call, how
    it ended, or, with a 500, why its process failed."""
    if "call" in said:
        return _Answer({"id": execution, "call": said["call"], "step": said["step"]})
    if "ended" in said:
        return _Answer({"id": execution, "ended": said["ended"]})
    error = said.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    return _Answer(
        {"error": f"the program's process failed: {message or 'it said nothing'}"}, status_code=500
    )


def _failed(message: str) -> dict[str, Any]:
    return {"error": {"kind": "failed", "message": message}}
