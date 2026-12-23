"""One program in a process of its own, over lines of JSON: `serve` is that process's side, which
the sandbox service starts too, and `ProcessInterpreter` the side that starts it."""

import contextlib
import json
import subprocess
import sys
from collections.abc import Callable
from typing import IO, Any

from cliquet.execution import (
    Answer,
    Call,
    Ended,
    Lost,
    Program,
)

from .monty import MontyInterpreter
from .wire import (
    answer_json,
    answer_of,
    call_json,
    call_of,
    ended_json,
    ended_of,
    program_json,
    program_of,
)


class ProcessInterpreter:
    """Runs each program in a process of `python`, a Python with Monty, which runs `main`
    here: `cliquet serve` serves an app from the app's own environment, which never holds
    Monty, so it runs programs with the Python it was started from."""

    def __init__(self, python: str) -> None:
        self.python = python

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        """Run `program`, calling `answer` at each call, as `MontyInterpreter.run` does. Raises
        `Lost` when the process stops before the program ends."""
        command = [self.python, "-I", "-c", _IN_PROCESS]
        process = subprocess.Popen(
            command, stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        assert process.stdin is not None and process.stdout is not None
        try:
            request: dict[str, Any] = {"op": "start", "program": program_json(program)}
            while True:
                process.stdin.write(json.dumps(request) + "\n")
                process.stdin.flush()
                said = _said(process.stdout.readline())
                if "ended" in said:
                    return ended_of(said["ended"])
                if "call" not in said:
                    raise RuntimeError(said.get("error", {}).get("message", "Monty failed"))
                request = {"op": "answer", "answer": answer_json(answer(call_of(said["call"])))}
        except BrokenPipeError:
            raise Lost from None
        finally:
            process.kill()
            process.wait()
            for stream in (process.stdin, process.stdout):
                with contextlib.suppress(OSError):
                    stream.close()


def _said(line: str) -> dict[str, Any]:
    """What a `ProcessInterpreter`'s process said on one line: raises `Lost` when it stopped,
    or said anything but one of its JSON objects."""
    try:
        said = json.loads(line)
    except ValueError:
        raise Lost from None
    if not isinstance(said, dict):
        raise Lost
    return said


# What a `ProcessInterpreter`'s process runs: one program, on its standard streams.
_IN_PROCESS = "import sys; from cliquet.interpreter import main; sys.exit(main(sys.argv[1:]))"


class _Gone(Exception):
    """The sandbox service stopped sending: the program stops with nothing more said."""


def serve(given: IO[str], said: IO[str], binary: str | None = None) -> int:
    """Run the one program `given` sends, as the sandbox service's worker: each line is a
    request with its `id`, which each answer line repeats. The first is `{"op": "start",
    "program": ...}`, each later one `{"op": "answer", "answer": ...}`, the answer to the call
    the line before said. Each answer is `{"call": ..., "step": n}`, the program's n-th call,
    or `{"ended": ...}`, then nothing more is read."""
    request: dict[str, Any] | None = {}

    def say(answer: dict[str, Any]) -> None:
        said.write(json.dumps({**answer, "id": (request or {}).get("id")}) + "\n")
        said.flush()

    steps = 0

    def answer(call: Call) -> Answer:
        nonlocal request, steps
        steps += 1
        say({"call": call_json(call), "step": steps})
        request = _request(given)
        if request is None:
            raise _Gone
        return answer_of(request.get("answer"))

    try:
        request = _request(given)
        if request is None:
            return 0
        program = program_of(request.get("program"))
        ended = MontyInterpreter(binary).run("", program, answer)
    except _Gone:
        return 0
    except ValueError as error:
        say({"error": {"kind": "failed", "message": f"the sandbox sent a wrong request: {error}"}})
        return 1
    except Exception as error:  # Monty itself failed: the sandbox says so, and the server.
        say({"error": {"kind": "failed", "message": f"Monty failed: {error}"}})
        return 1
    say({"ended": ended_json(ended)})
    return 0


def _request(given: IO[str]) -> dict[str, Any] | None:
    """The next request, or None once the sandbox service stops sending."""
    line = given.readline()
    if not line:
        return None
    found = json.loads(line)
    if not isinstance(found, dict):
        raise ValueError("a request is an object")
    return found


def main(argv: list[str]) -> int:
    """Serve one program on the standard streams, with Monty's own program `argv[0]` if given."""
    return serve(sys.stdin, sys.stdout, argv[0] if argv else None)
