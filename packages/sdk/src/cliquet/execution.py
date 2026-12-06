"""What runs an agent's code against an app's functions, and what that code is given.

An agent sends a short Python program to `execute`, or to the builder's `build_app`. An
`Interpreter` runs it in the caller's own sandbox, and pauses at each call of a function it was
given, such as `app.move(...)`. The server answers that call as it answers a tool call, and the
program goes on with the answer. Three parts meet here: the runtime, which keeps what the calls
change; the text of an app's functions, made from its manifest; and the interpreter.
"""

import ast
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, replace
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
    """Its arguments by name, as JSON values. The interpreter names those given by position
    from the namespace's stubs (`named_call`), and refuses a call they don't fit with a
    `TypeError` saying the call to write."""
    line: int
    """The line of the program that made the call, from 1."""
    positional: tuple[Any, ...] = ()
    """Values given by position, as JSON values, that the interpreter couldn't name: only on
    a namespace without stubs, whose host names them with `named_call` before it answers."""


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


@dataclass(frozen=True)
class Signature:
    """What one of a namespace's functions takes, as its stubs declare it."""

    shown: str
    """How a program calls it: `builder.write_file`."""
    parameters: tuple[str, ...]
    """What a call may give by position, in that order, which is the order declared."""
    keywords: tuple[str, ...]
    """What a call gives by name only, after `*`, in their order."""
    required: tuple[str, ...]
    """Those a call must give, in their order: of a record, its required keys."""
    record: bool
    """Whether it takes its arguments as one dict, `**{"from": ...}`, as one is named like a
    Python keyword: then by name only."""

    def call_it_as(self) -> str:
        """The sentence that says what it takes, in order, and the call to write."""
        if self.record:
            keys = ", ".join([*(f'"{name}": ...' for name in self.required), "..."])
            return (
                f"{self.shown} takes its arguments as one dict, as one is named like a Python "
                f"keyword: call it as {self.shown}(**{{{keys}}})."
            )
        shown = [
            name if name in self.required else f"{name}=..."
            for name in (*self.parameters, *self.keywords)
        ]
        takes = ", ".join(keyword_only(shown, len(self.parameters))) or "no arguments"
        given = ", ".join(f"{name}=..." for name in self.required)
        return f"{self.shown} takes {takes}: call it as {self.shown}({given})."


def by_position(required: Sequence[bool]) -> int:
    """How many of a function's parameters, `required` saying of each in their declared
    order whether a call must give it, a call may give by position: those before the first
    required one that follows an optional one. From there, stubs take them by name only, so
    that a value given by position always fills the parameter the order shows."""
    optional = False
    for index, needed in enumerate(required):
        if needed and optional:
            return index
        optional = optional or not needed
    return len(required)


def keyword_only(parameters: Sequence[str], count: int) -> list[str]:
    """`parameters`, as a signature writes them, with `*` after the first `count`, those a
    call may give by position, when any follow."""
    return [*parameters[:count], *(["*"] if count < len(parameters) else []), *parameters[count:]]


def signatures(namespaces: tuple[Namespace, ...]) -> dict[str, Signature]:
    """Each function the namespaces' stubs declare, by how a program calls it,
    `builder.write_file`, and by its class's name, `_Builder.write_file`, as a type error
    names it. A namespace without stubs has none."""
    bodies = {space.name: ast.parse(space.stubs).body for space in namespaces if space.stubs}
    records = dict(
        record for body in bodies.values() for one in body if (record := _record(one)) is not None
    )
    found: dict[str, Signature] = {}
    for name, body in bodies.items():
        classes = {one.name: one for one in body if isinstance(one, ast.ClassDef)}
        for one in body:
            if not (
                isinstance(one, ast.AnnAssign)
                and isinstance(one.target, ast.Name)
                and one.target.id == name
                and isinstance(one.annotation, ast.Name)
                and one.annotation.id in classes
            ):
                continue
            kind = classes[one.annotation.id]
            for method in kind.body:
                if isinstance(method, ast.FunctionDef):
                    signature = _signature(f"{name}.{method.name}", method.args, records)
                    found[signature.shown] = found[f"{kind.name}.{method.name}"] = signature
    return found


def _record(statement: ast.stmt) -> tuple[str, tuple[str, ...]] | None:
    """A record the stubs declare with TypedDict's call, as one whose key is named like a
    Python keyword is, with its required keys: else None."""
    match statement:
        case ast.Assign(
            targets=[ast.Name(id=name)],
            value=ast.Call(
                func=ast.Name(id="TypedDict"), args=[_, ast.Dict(keys=keys, values=types)]
            ),
        ):
            return name, tuple(
                key.value
                for key, kind in zip(keys, types, strict=True)
                if isinstance(key, ast.Constant)
                and isinstance(key.value, str)
                and not (
                    isinstance(kind, ast.Subscript) and ast.unparse(kind.value) == "NotRequired"
                )
            )
    return None


def _signature(shown: str, given: ast.arguments, records: dict[str, tuple[str, ...]]) -> Signature:
    """A method's signature from its stubs' arguments, `self` left out: those it takes by
    position or by name, then by name only, or one record, `**kwargs: Unpack[Record]`."""
    if given.kwarg is not None:
        unpacked = given.kwarg.annotation
        record = unpacked.slice if isinstance(unpacked, ast.Subscript) else None
        required = records.get(record.id, ()) if isinstance(record, ast.Name) else ()
        return Signature(shown, (), (), required, record=True)
    positional = given.args[1:]
    needed = len(positional) - len(given.defaults)
    names = tuple(one.arg for one in positional)
    keywords = tuple(one.arg for one in given.kwonlyargs)
    required = names[:needed] + tuple(
        one.arg
        for one, default in zip(given.kwonlyargs, given.kw_defaults, strict=True)
        if default is None
    )
    return Signature(shown, names, keywords, required, record=False)


def named_call(call: Call, known: Mapping[str, Signature]) -> Call:
    """`call` with the values it gave by position named, in the order its function's
    signature lists them, when `known` has it: else as it is. Raises `TypeError` saying the
    call to write when they don't fit: more than it takes, or one also given by name."""
    signature = known.get(f"{call.namespace}.{call.function}")
    if not call.positional or signature is None:
        return call
    values, shown = call.positional, signature.shown
    most = len(signature.parameters)
    if len(values) > most:
        takes = f"at most {most}" if most else "none"
        raise TypeError(
            f"{shown} takes {takes} by position, and got {len(values)}. " + signature.call_it_as()
        )
    given = dict(zip(signature.parameters, values, strict=False))
    twice = [name for name in given if name in call.arguments]
    if twice:
        raise TypeError(
            f"{shown} got {', '.join(twice)} both by position and by name. "
            + signature.call_it_as()
        )
    return replace(call, arguments={**given, **call.arguments}, positional=())


def not_named(call: Call, known: Mapping[str, Signature]) -> str:
    """What a call is told whose values given by position reached its host unnamed, as from
    an interpreter that couldn't name them: it wasn't made, and the call to write."""
    shown = f"{call.namespace}.{call.function}"
    signature = known.get(shown)
    how = f"Call {shown} with each argument named."
    return f"{shown} got values by position that couldn't be named, so it wasn't called. " + (
        how if signature is None else signature.call_it_as()
    )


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
