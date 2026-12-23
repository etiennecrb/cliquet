"""The processes the sandbox keeps between two requests: a version's warm worker, and a person's
programs."""

import importlib.metadata
import itertools
import json
import queue
import resource
import signal
import subprocess
import sys
import threading
import time
from collections import defaultdict
from concurrent.futures import Future
from contextlib import suppress
from dataclasses import dataclass, field
from functools import cache
from pathlib import Path
from typing import Any

from cliquet.limited import CAN_LIMIT_MEMORY
from cliquet.limits import MAX_ANSWER, MAX_DATA, MAX_VALUES, size_text, too_many_values
from cliquet.tools import CLIQUET, TRANSACTION_CALLS
from cliquet.wire import error_json

from .processes import (
    DIRECT,
    FILE_SIZE_LIMIT,
    MEMORY_LIMIT,
    PRINTS_KEPT,
    Refusal,
    Started,
    Starter,
    Tail,
)

_IDS = itertools.count(1)

CPU_SECONDS = 60
"""CPU time of one call to a worker."""

PROGRAM_IDLE_SECONDS = 900
"""How long a program may wait for the answer to one of its calls: longer than any step, a
build's ten minutes included. It is then stopped, and its next answer finds it gone."""
PROGRAM_SLOTS = 3
"""What a program counts as among an owner's processes: its own, Monty's worker that runs it,
and room for one worker it calls, which starts even when only programs fill the place."""
PROGRAM_GRACE = 30
"""What a program's process may take to answer, beyond the program's own time: to start,
type-check the program, and stop."""

_TOO_LARGE = b"\0 the answer was too large"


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
                unwanted = start.unwanted
            if unwanted:
                self._stop(warm)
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
                return error_json("failed", "the program's process stopped without a word")
            return said
        running.said = said
        return said

    def stop_program(self, key: Path) -> bool:
        """Stop the program under `key`, and say whether one was there. One whose process is
        being made is stopped as soon as it is: the server gives up a start whose answer it
        lost, and the program would keep its place."""
        with self._lock:
            warm, start = self._workers.get(key), self._programs_starting.get(key)
            if warm is None and start is not None:
                start.unwanted = True
                return True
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
                    return error_json("failed", _too_large(payload.get("op"), answer_line))
                try:
                    answer = json.loads(answer_line)
                except ValueError, RecursionError:
                    self._stop(warm)
                    return error_json("failed", "the worker stopped")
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
        return error_json("failed", f"the call took more than {timeout:g} seconds")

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
            return error_json(
                "failed",
                f"it stopped before the program ended, {how} If it ran in a transaction, the "
                "calls it made there stay in it: list them with "
                f"`{CLIQUET}.{TRANSACTION_CALLS}(transaction=...)` before you send it again. "
                f"Its last prints: {prints}",
            )
        if code == -signal.SIGXCPU:
            return error_json(
                "failed",
                f"the call used more than {self.cpu_seconds} seconds of CPU, and was stopped",
            )
        if code is not None and code < 0:
            return error_json(
                "failed",
                f"the worker died of {_signal_name(code)} during the call, often because it "
                f"used too much memory: {_memory_told()}. Its last prints: {prints}",
            )
        return error_json(
            "failed",
            f"the worker stopped during the call, with code {code}. Its last prints: {prints}",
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
            return error_json(
                "failed",
                f"the call used too much memory: {_memory_told()}. Work on less data at once.",
            )
        if "[Errno 27]" in message:
            return error_json(
                "failed", f"the call wrote a file larger than {FILE_SIZE_LIMIT >> 20} MB, the limit"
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
    """A program being started: whose it is, what its process will have `said` first, or why it
    couldn't start, which the same start sent again waits for, and whether it was stopped before
    it had a process."""

    owner: str | None
    said: Future[dict[str, Any]] = field(default_factory=Future)
    unwanted: bool = False


def _signal_name(code: int) -> str:
    """The name of the signal a process died of, from its exit code: minus the signal."""
    return signal.Signals(-code).name if -code in signal.valid_signals() else str(-code)


def _memory_told() -> str:
    """What an owner is told of a worker's memory, which this platform may not limit."""
    if not CAN_LIMIT_MEMORY:
        return "this platform sets no memory limit for a worker"
    return f"a worker may use {MEMORY_LIMIT >> 30} GB"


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
