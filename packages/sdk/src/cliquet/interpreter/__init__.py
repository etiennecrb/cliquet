"""Runs an agent's program with Pydantic's Monty, and carries programs and their calls as JSON.

`monty` runs a program in Monty's own worker process, which it starts, and `type_errors` says
what the type check found wrong before it runs. The sandbox service starts one process per
program, as the program's person's own Unix user, that runs `main` here and speaks lines of JSON
on its standard input and output (`process`, `wire`), and so does `ProcessInterpreter`, for
`cliquet serve`. The server's interpreter speaks the same JSON to the service, over HTTP.

Monty is the SDK's optional extra `interpreter`, installed where the sandbox service runs and
never in an app's environment: `monty` imports it only to run a program.
"""

from .monty import NO_CLOCK, MontyInterpreter, to_json
from .process import ProcessInterpreter, main, serve
from .type_errors import NOTHING_RAN, stubs_of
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

__all__ = [
    "NOTHING_RAN",
    "NO_CLOCK",
    "MontyInterpreter",
    "ProcessInterpreter",
    "answer_json",
    "answer_of",
    "call_json",
    "call_of",
    "ended_json",
    "ended_of",
    "main",
    "program_json",
    "program_of",
    "serve",
    "stubs_of",
    "to_json",
]
