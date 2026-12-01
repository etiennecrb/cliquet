"""The server's way to run a program: in its person's own sandbox, through the sandbox service,
which keeps it paused at each call while the server answers it."""

import contextlib
from collections.abc import Callable
from typing import Any

from cliquet.execution import Answer, Call, Ended, Lost, Program
from cliquet.interpreter import answer_json, call_of, ended_of, program_json
from cliquet_server.executor import (
    Executor,
    SandboxClient,
    SandboxError,
    SandboxFault,
    UnknownProgram,
)

# What a program's process may take to answer, beyond the program's own time: the sandbox
# starts it, type-checks the program, and the answer crosses the network.
_PROGRAM_TIMEOUT = 60


class SandboxInterpreter:
    """Runs each program in the sandbox `executor` gives its person, as their own user."""

    def __init__(self, executor: Executor) -> None:
        self.executor = executor

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        """Run `program` in the sandbox of `person`, calling `answer` at each of its calls.
        Raises `Lost` when the sandbox lost it, and `SandboxError` when the sandbox failed."""
        client = self.executor.sandbox(person)
        timeout = program.limits.seconds + _PROGRAM_TIMEOUT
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
            try:
                said = client.answer_program(
                    person, execution, step, answer_json(answered), timeout
                )
            except UnknownProgram:
                raise Lost(f"the sandbox lost program {execution}") from None
            except SandboxError:
                # The program may still wait in the sandbox, holding one of its person's places.
                _stop(client, person, execution)
                raise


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
