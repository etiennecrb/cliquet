"""The processes that run app code: how one is started, limited and stopped.

Every process that runs app code is started here, and nowhere else: a warm worker, which also
imports the app for a build, the tests, and a preview with its browser. A `Starter` says as whom:
`Direct` as the sandbox's own user, `Launched` as the owner's, behind the launcher's wall. What it
started is a `Started`, which stops the process and all that the process started.
"""

import logging
import math
import os
import select
import shutil
import signal
import subprocess
import tempfile
import threading
import time
from contextlib import suppress
from functools import partial
from pathlib import Path
from typing import Any

from cliquet import limited
from cliquet.launcher import APP_LANG, APP_PATH, ROOT_PATH, owner_id_problem
from cliquet.limited import limit

_log = logging.getLogger("cliquet.sandbox")

# The limits on each process that runs app code. Its answer's is `MAX_ANSWER`, in `cliquet.limits`.
MEMORY_LIMIT = 1 << 30
"""Address space of a worker or `cliquet test`: 1 GB, where the platform can lower one.
Chromium gets none."""

FILE_SIZE_LIMIT = 64 << 20
"""Size of one file written: 64 MB, more than any data file the call is given."""

PRINTS_KEPT = 64 << 10
"""The last 64 KB of what a worker prints are kept."""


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


def sandbox_environment(tmp: Path) -> dict[str, str]:
    """The whole environment of a process that runs app code: nothing of the sandbox's."""
    return {"PATH": APP_PATH, "HOME": str(Path.home()), "LANG": APP_LANG, "TMPDIR": str(tmp)}


def _scratch() -> Path:
    """A new temporary folder for one process, under the system's, so that its path stays short.

    Chromium makes a socket in it, and a socket's path must stay under about 100 characters.
    """
    return Path(tempfile.mkdtemp(prefix="cliquet-run-"))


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


class Refusal(Exception):
    """A request the sandbox refuses, with the status and the error it answers."""

    def __init__(self, status: int, error: str) -> None:
        super().__init__(error)
        self.status = status
        self.error = error
