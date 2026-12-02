"""The server's way to run a program: in its person's own sandbox, through the sandbox service,
which keeps it paused at each call while the server answers it."""

import contextlib
import logging
from collections.abc import Callable, Generator
from typing import Any, Protocol

from cliquet.errors import SafeError
from cliquet.execution import Answer, Call, Ended, Lost, Program
from cliquet.interpreter import answer_json, call_of, ended_of, program_json
from cliquet_server.executor import (
    SandboxClient,
    SandboxError,
    SandboxFault,
    UnknownProgram,
    cut,
)

_log = logging.getLogger(__name__)

# What a program's process may take to answer, beyond the program's own time: the sandbox
# starts it, type-checks the program, and the answer crosses the network.
_PROGRAM_TIMEOUT = 60


class Sandboxes(Protocol):
    """Where each person's sandbox comes from: an `Executor`, or what waits for one."""

    def sandbox(self, owner: str) -> SandboxClient:
        """The client for this person's sandbox, started or woken if needed."""
        ...


class SandboxInterpreter:
    """Runs each program in the sandbox `sandboxes` gives its person, as their own user."""

    def __init__(self, sandboxes: Sandboxes) -> None:
        self.sandboxes = sandboxes

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        """Run `program` in the sandbox of `person`, calling `answer` at each of its calls.
        Raises `Lost` when the sandbox lost it, and what `answer` raises as it is.

        A failure of the sandbox is the person's own: it raises a `SandboxFault` that only
        they read, never kept as an error of the app, whose owner can't mend it."""
        # Its start logged how it failed.
        with _theirs(person, logged=False):
            client = self.sandboxes.sandbox(person)
        timeout = program.limits.seconds + _PROGRAM_TIMEOUT
        with _theirs(person):
            said = client.start_program(person, program_json(program), timeout)
        execution = said.get("id") if isinstance(said, dict) else None
        if not isinstance(execution, str):
            raise SandboxFault("the sandbox started a program without saying its id")
        while True:
            read = _read(said, execution)
            if not isinstance(read, tuple):
                return read
            call, step = read
            try:
                answered = answer(call)
            except BaseException:
                _stop(client, person, execution)
                raise
            with _theirs(person):
                try:
                    said = client.answer_program(
                        person, execution, step, answer_json(answered), timeout
                    )
                except UnknownProgram:
                    raise Lost(f"the sandbox lost program {execution}") from None
                except SandboxError:
                    # It may still wait in the sandbox, holding one of its person's places.
                    _stop(client, person, execution)
                    raise


@contextlib.contextmanager
def _theirs(person: str, *, logged: bool = True) -> Generator[None]:
    """Say a failure of the person's own sandbox in the block to them, in a `SandboxFault`:
    its text comes from what their sandbox said of their own program. One in Cliquet's own
    words goes on as it is. `logged` logs the failure as unexpected."""
    try:
        yield
    except SandboxError as error:
        if isinstance(error, SafeError):
            raise
        if logged:
            _log.exception("unexpected: %s's program failed in their sandbox", person)
        raise SandboxFault(
            f"the sandbox that runs your programs failed: {cut(str(error))}"
        ) from error


def _read(said: Any, execution: str) -> Ended | tuple[Call, int]:
    """What a program said, checked: the call it makes with its step, or how it ended. The
    sandbox may run anything the person's program does, so nothing it says is trusted."""
    if not isinstance(said, dict) or said.get("id") != execution:
        raise SandboxFault("the sandbox answered for another program than the one it runs")
    try:
        if "ended" in said:
            return ended_of(said["ended"])
        step = said.get("step")
        if not isinstance(step, int) or isinstance(step, bool) or step < 1:
            raise ValueError("a call comes with its step")
        return call_of(said.get("call")), step
    except ValueError as error:
        raise SandboxFault(f"the sandbox answered a program's call wrongly: {error}") from None


def _stop(client: SandboxClient, person: str, execution: str) -> None:
    """Stop a program the server gave up on, if the sandbox still has it."""
    with contextlib.suppress(SandboxError):
        client.stop_program(person, execution)
