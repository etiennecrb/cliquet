"""Runs a program in a worker process of Monty's, and answers each call it pauses at."""

import builtins
import dataclasses
import datetime
import decimal
import math
import uuid
from collections.abc import Callable, Mapping
from typing import TYPE_CHECKING, Any, Final, cast

from cliquet.execution import (
    ALIASES,
    MAX_PRINTED,
    WRONG_ARGUMENTS,
    Answer,
    Call,
    Ended,
    Failed,
    Finished,
    Kind,
    Limits,
    Program,
    Raised,
    Returned,
    named_call,
    printed_text,
    signatures,
)
from cliquet.limits import size_text

from .type_errors import PlainDicts, not_fitting, source_line, stubs_of

if TYPE_CHECKING:
    import pydantic_monty

NO_CLOCK: Final = (
    "A program has no clock and no randomness, so that it does the same on the same data: ask "
    "the app for the time, or for what you need, with one of its functions."
)
"""What a program that reads the clock or asks for a random number is told."""
# What a program asks the host for when it reads the clock or draws a random number: each
# fails with `NO_CLOCK`. Every other request, such as a file's or the environment's, gets Monty's
# own refusal.
_CLOCK = frozenset({"date.today", "datetime.now", "time.time", "os.urandom"})
_SCRIPT = "program.py"
# Monty's own backstop on each turn, beyond the program's time limit.
_GRACE = 5.0


class MontyInterpreter:
    """Runs each program in a worker process of Monty's, which this process starts and
    stops: the sandbox service runs it in a process of the program's person's own user.

    `binary` is Monty's own program, which Monty finds in its environment when it is None.
    """

    def __init__(self, binary: str | None = None) -> None:
        self.binary = binary

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        """Run `program`, calling `answer` at each call of a namespace's function. `person`
        is whoever runs this process: Monty doesn't need it."""
        import pydantic_monty as monty

        limits = program.limits
        # One object per namespace, whose every method call pauses the program: its functions
        # may then change while it runs, as a draft's do.
        objects = {
            space.name: monty.ClassInstance(_Namespace(), id=uuid.uuid4())
            for space in program.namespaces
        }
        run = _Run(program, {wrapped.id: name for name, wrapped in objects.items()}, answer)
        printed = _Printed()
        inputs: dict[str, Any] = {**objects, **{alias: _builtin(k) for alias, k in ALIASES.items()}}
        pool = monty.Monty(
            binary_path=self.binary,
            min_processes=1,
            max_processes=1,
            max_checkouts_per_worker=1,
            request_timeout=limits.seconds + _GRACE,
        )
        with pool:
            try:
                ended = _feed(pool, program, inputs, run, printed, type_check=True)
            except PlainDicts:
                ended = _feed(pool, program, inputs, run, printed, type_check=False)
        # What it printed comes back after its answer, also when it stopped.
        return dataclasses.replace(ended, printed=printed.text())


def _feed(
    pool: pydantic_monty.Monty,
    program: Program,
    inputs: dict[str, Any],
    run: _Run,
    printed: _Printed,
    *,
    type_check: bool,
) -> Ended:
    """Run `program` in a session of `pool`'s, type-checked against its namespaces' stubs when
    `type_check` is set. Raises `PlainDicts` when the check refused only plain dicts given for
    records: the program may then run unchecked, since no call was made and each call checks
    its arguments. That run may act, as a transaction's commit does, before a call refuses
    its arguments, as any program may before a call it makes later fails."""
    import pydantic_monty as monty

    limits = program.limits
    with pool.checkout(
        script_name=_SCRIPT,
        limits={
            "max_feed_duration_secs": limits.seconds,
            "max_memory": limits.memory,
            "max_suspensions": limits.calls,
        },
        type_check=type_check,
        type_check_stubs=stubs_of(program.namespaces) if type_check else None,
        type_check_format="json",
        os_policy={"datetime": "call_host", "random_start": "call_host", "sleep": "zero"},
    ) as session:
        try:
            snapshot = session.feed_start(program.code, inputs=inputs, print_callback=printed)
            return run.drive(snapshot)
        except monty.MontyTypingError as error:
            return not_fitting(error, program.code, stubs_of(program.namespaces), run.known)
        except (monty.MontyRuntimeError, monty.MontySyntaxError) as error:
            return run.failed(error)
        except monty.MontyCrashedError as error:
            if error.timed_out:
                return Failed("TimeoutError", _too_long(limits), None, None)
            return Failed("RuntimeError", f"the program's interpreter stopped: {error}", None, None)


class _Namespace:
    """What a program holds as `app` or `builder`: Monty hands each call of a method back."""


class _Run:
    """One program as it runs: where each call goes, and the last call that raised."""

    def __init__(
        self, program: Program, spaces: dict[uuid.UUID, str], answer: Callable[[Call], Answer]
    ) -> None:
        self.program = program
        self.code = program.code.encode()
        self.spaces = spaces
        self.answer = answer
        # What each function with stubs takes, to name the values a call gives by position.
        self.known = signatures(program.namespaces)
        # The functions a program took as values, such as `move = app.move`, by the name each
        # was handed under.
        self.taken: dict[str, tuple[str, str]] = {}
        # The call whose answer was an exception, while the program hasn't gone on since.
        self.raised: tuple[Call, Raised] | None = None

    def drive(self, snapshot: Any) -> Ended:
        """Answer each pause of the program until it ends."""
        import pydantic_monty as monty

        while not isinstance(snapshot, monty.MontyComplete):
            self.raised = None
            if isinstance(snapshot, monty.FunctionSnapshot):
                snapshot = self.function(snapshot)
            elif isinstance(snapshot, monty.NameLookupSnapshot):
                snapshot = self.lookup(snapshot)
            elif isinstance(snapshot, monty.FutureSnapshot):
                refused = _raised(
                    "RuntimeError", "a program can't wait on tasks: call each function in turn"
                )
                snapshot = snapshot.resume(dict.fromkeys(snapshot.pending_call_ids, refused))
            else:
                raise TypeError(f"Monty paused as Cliquet doesn't know: {snapshot!r}")
        return Finished(to_json(snapshot.output, strict=False))

    def function(self, snapshot: pydantic_monty.FunctionSnapshot) -> Any:
        """Answer a call: the host's, or a namespace's function's, which `answer` answers."""
        name = snapshot.function_name
        if snapshot.is_os_function:
            if name in _CLOCK:
                return snapshot.resume(_raised("RuntimeError", NO_CLOCK))
            return snapshot.resume_not_handled()
        space = self.spaces.get(snapshot.object_id) if snapshot.object_id else None
        target = (space, name) if space is not None else self.taken.get(name)
        if target is None:
            return snapshot.resume(_raised("NameError", f"name {name!r} is not defined"))
        space, function = target
        try:
            arguments = cast(dict[str, Any], to_json(snapshot.kwargs))
            positional = tuple(to_json(snapshot.args))
        except ValueError as error:
            return snapshot.resume(_raised(WRONG_ARGUMENTS, f"{space}.{function}(): {error}"))
        line = self.line(snapshot.position.start)
        try:
            call = named_call(Call(space, function, arguments, line, positional), self.known)
        except TypeError as error:
            return snapshot.resume(_raised(WRONG_ARGUMENTS, str(error)))
        answered = self.answer(call)
        if isinstance(answered, Returned):
            return snapshot.resume({"return_value": answered.value})
        self.raised = (call, answered)
        return snapshot.resume(_raised(answered.kind, answered.message))

    def lookup(self, snapshot: pydantic_monty.NameLookupSnapshot) -> Any:
        """Answer a namespace's attribute taken as a value, such as `move = app.move`, with a
        function that pauses as a method call does. Any other name stays undefined."""
        space = self.spaces.get(snapshot.object_id) if snapshot.object_id else None
        name = snapshot.variable_name
        if space is None or name.startswith("_"):
            return snapshot.resume()
        handed = f"{space}.{name}"
        self.taken[handed] = (space, name)
        return snapshot.resume(value=_handed(handed))

    def line(self, offset: int) -> int:
        """The line, from 1, of a byte offset into the program."""
        return self.code.count(b"\n", 0, offset) + 1

    def failed(
        self, error: pydantic_monty.MontyRuntimeError | pydantic_monty.MontySyntaxError
    ) -> Failed:
        """What stopped the program: an exception it didn't catch, or a limit."""
        raised = error.exception()
        kind = type(raised).__name__
        message = str(raised.args[0]) if len(raised.args) == 1 else str(raised)
        frames = error.traceback()
        line = frames[-1].line if frames else None
        source = frames[-1].source_line if frames else None
        message = _limit_said(kind, message, self.program.limits) or message
        call = None
        if self.raised is not None:
            made, answered = self.raised
            if (kind, message) == (answered.kind, answered.message):
                call = made
        if source is None:
            source = source_line(self.program.code, line)
        return Failed(kind, message, line, None if source is None else source.strip(), call)


def _handed(name: str) -> Callable[..., None]:
    """A function the program may call, which Monty hands back under `name`."""

    def handed(*values: Any, **arguments: Any) -> None:
        raise AssertionError("never called: the program's calls are answered by hand")

    handed.__name__ = handed.__qualname__ = name
    return handed


def _limit_said(kind: str, message: str, limits: Limits) -> str | None:
    """What a limit that stopped a program says, in Cliquet's words, or None."""
    if kind == "TimeoutError" and message.startswith("feed time limit exceeded"):
        return _too_long(limits)
    if kind == "MemoryError" and message.startswith("memory limit exceeded"):
        return (
            f"the program used more than {size_text(limits.memory)} of memory, its limit: work "
            "on less data at once, or ask the app for less."
        )
    if kind == "RuntimeError" and message.startswith("suspension limit"):
        return (
            f"the program made more than {limits.calls} calls, its limit: make fewer, or split "
            "the work into several programs."
        )
    return None


def _too_long(limits: Limits) -> str:
    return (
        f"the program ran for more than {limits.seconds:g} seconds, its limit, not counting "
        "the time its calls took: do less in one program."
    )


def _raised(kind: str, message: str) -> Any:
    """Monty's answer to a call that raises the built-in exception `kind`."""
    return {"exc_type": kind, "message": message}


def _builtin(kind: Kind) -> type[BaseException]:
    """The built-in exception named `kind`."""
    return cast(type[BaseException], getattr(builtins, kind))


class _Printed:
    """What a program prints, as Monty hands it: kept up to `MAX_PRINTED` characters, and a
    character more, to know the rest is cut."""

    def __init__(self) -> None:
        self.parts: list[str] = []
        self.size = 0

    def __call__(self, stream: str, text: str) -> None:
        """Keep `text`, printed on `stream`, as far as there is room: both streams as one."""
        room = MAX_PRINTED + 1 - self.size
        if room > 0:
            self.parts.append(text[:room])
            self.size += min(len(text), room)

    def text(self) -> str:
        """What it printed, as the answer shows it."""
        return printed_text("".join(self.parts))


def to_json(value: Any, strict: bool = True) -> Any:
    """`value` as JSON values: a date is its ISO text, a decimal its text, and a tuple or a
    set a list. Anything else raises `ValueError` when `strict`, and is its `repr` when not."""
    match value:
        case None | bool() | str():
            return value
        case int():
            return int(value)
        case float():
            if math.isfinite(value):
                return value
            if strict:
                raise ValueError(f"{value!r} isn't a number JSON holds")
            return repr(value)
        case datetime.date() | datetime.time():
            return value.isoformat()
        case decimal.Decimal():
            return str(value)
        case Mapping():
            mapping = cast(Mapping[Any, Any], value)
            if strict and not all(isinstance(key, str) for key in mapping):
                raise ValueError("a dict's keys must be strings")
            return {str(key): to_json(item, strict) for key, item in mapping.items()}
        case list() | tuple() | set() | frozenset():
            items = sorted(value, key=repr) if isinstance(value, set | frozenset) else value
            return [to_json(item, strict) for item in items]
        case _:
            if strict:
                raise ValueError(
                    f"a {type(value).__name__} can't be passed: pass text, numbers, booleans, "
                    "None, and lists and dicts of them"
                )
            return repr(value)
