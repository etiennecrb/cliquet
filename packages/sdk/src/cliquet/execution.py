"""What runs an agent's code against an app's functions, and what that code is given.

An agent sends a short Python program to `app_execute`, or to the builder's `build_app`. An
`Interpreter` runs it in the caller's own sandbox, and pauses at each call of a function it was
given, such as `app.move(...)`. The server answers that call as it answers a tool call, and the
program goes on with the answer. Three parts meet here: the runtime, which keeps what the calls
change; the text of an app's functions, made from its manifest; and the interpreter.
"""

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, Final, Literal, Protocol

type Kind = Literal["AssertionError", "NotImplementedError", "TypeError", "ValueError"]
"""The built-in exceptions a call may raise in the program, which can catch them."""

REFUSED: Final[Kind] = "AssertionError"
"""An app refused an action: its rules, or its code. The program names it `Refused`."""
DENIED: Final[Kind] = "NotImplementedError"
"""The caller's role may not make that call. The program names it `Denied`. Not
`PermissionError`, which the interpreter raises itself when a program opens a file."""
WRONG_ARGUMENTS: Final[Kind] = "TypeError"
"""The call's arguments don't fit its function."""
CANT: Final[Kind] = "ValueError"
"""A builder's function can't do what was asked, such as reading a file the draft hasn't."""

ALIASES: Final[dict[str, Kind]] = {"Refused": REFUSED, "Denied": DENIED}
"""The names every program has for those exceptions, with no import."""


@dataclass(frozen=True)
class Namespace:
    """Functions a program reaches by one name, with no import, such as `app` or `builder`."""

    name: str
    stubs: str | None
    """Python stubs the program is type-checked against before it runs, which name its
    functions. None for functions looked up as they are called, such as those of a draft the
    program may change while it runs: the type check takes the namespace as `Any`."""


@dataclass(frozen=True)
class Limits:
    """What one run of a program may use. Reaching one ends it, uncaught."""

    seconds: float
    """The program's own running time, not the time its calls wait for an answer."""
    memory: int
    """Bytes of memory."""
    calls: int
    """Calls of its namespaces' functions."""


@dataclass(frozen=True)
class Program:
    """An agent's code, with the functions it may call and its limits."""

    code: str
    namespaces: tuple[Namespace, ...]
    limits: Limits


@dataclass(frozen=True)
class Call:
    """A program's call of a namespace's function, which the server answers."""

    namespace: str
    function: str
    arguments: dict[str, Any]
    """Keyword arguments only, as JSON values. A call with positional arguments never
    reaches the server: the program gets a `TypeError` saying to name them."""
    line: int
    """The line of the program that made the call, from 1."""


@dataclass(frozen=True)
class Returned:
    """A call's result, a JSON value."""

    value: Any


@dataclass(frozen=True)
class Raised:
    """A call that failed: the program gets the exception, and may catch it."""

    kind: Kind
    message: str
    """What was wrong and what to do next, as a tool call's error says it."""


type Answer = Returned | Raised


@dataclass(frozen=True)
class Finished:
    """A program that ran to its end."""

    value: Any
    """Its last expression as a JSON value: None when its last statement isn't one. A date is
    its ISO text, a decimal its text, and a tuple or a set a list."""
    printed: str = ""
    """What it printed, cut to `MAX_PRINTED` characters, saying so (`printed_text`)."""


@dataclass(frozen=True)
class Failed:
    """A program stopped by an exception it didn't catch, or by a limit."""

    kind: str
    """The exception's name, as the program saw it, such as `AssertionError` for a refusal
    or `TimeoutError` for its time limit."""
    message: str
    line: int | None
    """Where it stopped, from 1: None when no line is to blame."""
    source: str | None
    """That line's text."""
    call: Call | None = None
    """The call whose answer raised the exception that stopped the program: None when the
    program's own code raised it, or a limit stopped it."""
    printed: str = ""
    """What it printed before it stopped, as `Finished.printed`."""


type Ended = Finished | Failed

MAX_PRINTED: Final = 10_000
"""The first characters of what a program prints that its answer shows. The sandbox keeps no
more, and the server cuts what it is sent to it again."""
CUT_PRINTED: Final = (
    f"\n[Cut here: an answer shows the first {MAX_PRINTED:,} characters a program prints. "
    "Print less.]"
)


def printed_text(text: str) -> str:
    """What a program printed, `text`, as its answer shows it: whole, or its first
    characters and a line that says the rest was cut, `MAX_PRINTED` characters in all."""
    if len(text) <= MAX_PRINTED:
        return text
    return text[: MAX_PRINTED - len(CUT_PRINTED)] + CUT_PRINTED


class Lost(Exception):
    """The sandbox lost a paused program, as when it restarted: nothing it did is kept, so the
    caller may run it again from the start."""


class Interpreter(Protocol):
    """Runs programs, each in its caller's own sandbox."""

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        """Run `program` in the sandbox of `person`, a login, and call `answer` at each call
        of one of its namespaces' functions. A program that reads the clock or asks for a
        random number fails, saying to ask the app instead. If `answer` raises, the program
        is stopped and the exception goes on to the caller of `run`. Raises `Lost` if the
        sandbox lost the program while it waited for an answer."""
        ...
