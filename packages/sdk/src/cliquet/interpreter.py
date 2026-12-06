"""Runs an agent's program with Pydantic's Monty, and carries programs and their calls as JSON.

`MontyInterpreter` runs a program in Monty's own worker process, which it starts. The sandbox
service starts one process per program, as the program's person's own Unix user, that runs
`main` here and speaks lines of JSON on its standard input and output, and so does
`ProcessInterpreter`, for `cliquet serve`. The server's interpreter speaks the same JSON to the
service, over HTTP.

Monty is the SDK's optional extra `interpreter`, installed where the sandbox service runs and
never in an app's environment: this module imports it only to run a program.
"""

import builtins
import contextlib
import dataclasses
import datetime
import decimal
import json
import math
import re
import subprocess
import sys
import uuid
from collections.abc import Callable, Mapping
from typing import IO, TYPE_CHECKING, Any, Final, cast, get_args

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
    Lost,
    Namespace,
    Program,
    Raised,
    Returned,
    Signature,
    named_call,
    printed_text,
    signatures,
)
from cliquet.limits import size_text

if TYPE_CHECKING:
    import pydantic_monty

NO_CLOCK: Final = (
    "A program has no clock and no randomness, so that it does the same on the same data: ask "
    "the app for the time, or for what you need, with one of its functions."
)
"""What a program that reads the clock or asks for a random number is told."""
NOTHING_RAN: Final = "Nothing ran: fix the program, then send it again."
"""How the refusal of a program its type check refused ends: no call was made."""

# What a program asks the host for when it reads the clock or draws a random number: each
# fails with `NO_CLOCK`. Every other request, such as a file's or the environment's, gets Monty's
# own refusal.
_CLOCK = frozenset({"date.today", "datetime.now", "time.time", "os.urandom"})
_SCRIPT = "program.py"
# Monty's own backstop on each turn, beyond the program's time limit.
_GRACE = 5.0
_KINDS: Final[frozenset[str]] = frozenset(get_args(Kind.__value__))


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
            except _PlainDicts:
                ended = _feed(pool, program, inputs, run, printed, type_check=False)
        # What it printed comes back after its answer, also when it stopped.
        return dataclasses.replace(ended, printed=printed.text())


class _PlainDicts(Exception):
    """The type check refused a program only for plain dicts given where records go."""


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
    `type_check` is set. Raises `_PlainDicts` when the check refused only plain dicts given for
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
            return _not_fitting(error, program.code, stubs_of(program.namespaces), run.known)
        except (monty.MontyRuntimeError, monty.MontySyntaxError) as error:
            return run.failed(error)
        except monty.MontyCrashedError as error:
            if error.timed_out:
                return Failed("TimeoutError", _too_long(limits), None, None)
            return Failed("RuntimeError", f"the program's interpreter stopped: {error}", None, None)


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


class _Namespace:
    """What a program holds as `app` or `builder`: Monty hands each call of a method back."""


def stubs_of(namespaces: tuple[Namespace, ...]) -> str:
    """The stubs a program is type-checked against: each namespace's, a namespace without
    stubs as `Any`, and the names of the exceptions every program has."""
    parts = ["from typing import Any"]
    for space in namespaces:
        parts.append(space.stubs if space.stubs is not None else f"{space.name}: Any")
    parts += [f"{alias} = {kind}" for alias, kind in ALIASES.items()]
    return "\n".join(parts) + "\n"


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
            source = _source_line(self.program.code, line)
        return Failed(kind, message, line, None if source is None else source.strip(), call)


def _source_line(code: str, line: Any) -> str | None:
    """The text of line `line` of the program, from 1, or None when it has no such line."""
    lines = code.splitlines()
    return lines[line - 1] if isinstance(line, int) and 0 < line <= len(lines) else None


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


# What the type checker says of an argument built as plain dicts, such as a list of literal dicts
# held in a variable, where a function of the stubs takes a record: it can't tell those dicts are
# the record. The first names what was expected, the second the record whose key it is.
_PLAIN_DICTS = (
    re.compile(
        r"^Argument to bound method `\w+\.\w+` is incorrect: "
        r"Expected `([^`]*)`, found `[^`]*\bdict\["
    ),
    re.compile(
        r"^Invalid argument to key \"[^\"]*\" with declared type `[^`]*` "
        r"on TypedDict `(\w+)`: value of type `[^`]*\bdict\["
    ),
)
# How the stubs declare a record: as a class, or with TypedDict's call for an awkward key.
_RECORD = re.compile(r"^(?:class (\w+)\(TypedDict|(\w+) = TypedDict\()", re.MULTILINE)


def _records(stubs: str) -> set[str]:
    """The names of the records the stubs declare."""
    return {one for found in _RECORD.findall(stubs) for one in found if one}


def _names_a_record(message: str, records: set[str]) -> bool:
    """Whether a type error says plain dicts were given where one of `records` goes."""
    for pattern in _PLAIN_DICTS:
        if (match := pattern.match(message)) is not None:
            return bool(set(re.findall(r"\w+", match[1])) & records)
    return False


# The type errors about which arguments a call gives, rather than their types: each also gets
# the call to write.
_ARGUMENTS = frozenset(
    {
        "too-many-positional-arguments",
        "parameter-already-assigned",
        "missing-argument",
        "unknown-argument",
    }
)
# How a type error names one of the stubs' methods, and the counts of too many positional
# arguments, `self` among them.
_METHOD = re.compile(r"bound method `(\w+\.\w+)`")
_COUNTS = re.compile(r"expected (\d+), got (\d+)")


def _in_program_words(
    message: str, code: Any, known: Mapping[str, Signature]
) -> tuple[str, str | None]:
    """A type error's message, naming a namespace's function as a program calls it and not
    counting `self`; and, for an error about which arguments a call gives, the call to
    write."""
    found = _METHOD.search(message)
    signature = known.get(found[1]) if found is not None else None
    if found is None or signature is None:
        return message, None
    counts = _COUNTS.search(message)
    if code == "too-many-positional-arguments" and counts is not None:
        expected, got = int(counts[1]) - 1, int(counts[2]) - 1
        message = (
            f"Too many positional arguments to `{signature.shown}`: expected {expected}, got {got}"
        )
    else:
        message = message.replace(found[0], f"`{signature.shown}`")
    return message, signature.call_it_as() if code in _ARGUMENTS else None


def _not_fitting(
    error: pydantic_monty.MontyTypingError,
    code: str,
    stubs: str,
    known: Mapping[str, Signature],
) -> Failed:
    """A program the type check refused, before it made any call: its first error's line,
    and every error but plain dicts given for the stubs' records, which each call checks, in
    the program's words (`_in_program_words`), with the call to write for each function
    called with arguments it doesn't take. Raises `_PlainDicts` when those are all it found:
    the program may then run unchecked."""
    try:
        found = json.loads(error.display())
    except ValueError:
        return Failed("TypeError", str(error), None, None)
    found = [one for one in found if isinstance(one, dict)] if isinstance(found, list) else []
    errors = [one for one in found if one.get("severity", "error") == "error"]
    records = _records(stubs)
    fitting = [
        one
        for one in errors
        if one.get("code") == "invalid-argument-type"
        and _names_a_record(str(one.get("message")), records)
    ]
    if errors and len(fitting) == len(errors):
        raise _PlainDicts
    errors = [one for one in errors if one not in fitting] or found
    if not errors:
        return Failed("TypeError", str(error), None, None)
    said, hints = [], []
    for one in errors:
        row = (one.get("location") or {}).get("row")
        text, hint = _in_program_words(str(one.get("message")), one.get("code"), known)
        said.append(f"line {row}: {text}" if row else text)
        if hint is not None and hint not in hints:
            hints.append(hint)
    first = (errors[0].get("location") or {}).get("row")
    syntax = any(one.get("code") == "invalid-syntax" for one in errors)
    source = _source_line(code, first)
    source = None if source is None else source.strip()
    message = "\n".join([*said, *hints, NOTHING_RAN])
    return Failed("SyntaxError" if syntax else "TypeError", message, first, source)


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


# Programs, their calls and their answers, as JSON.


def program_json(program: Program) -> dict[str, Any]:
    """A program as JSON."""
    limits = program.limits
    return {
        "code": program.code,
        "namespaces": [{"name": n.name, "stubs": n.stubs} for n in program.namespaces],
        "limits": {"seconds": limits.seconds, "memory": limits.memory, "calls": limits.calls},
    }


def program_of(data: Any) -> Program:
    """The program `data` holds as `program_json` writes it. Raises `ValueError`."""
    if not isinstance(data, dict):
        raise ValueError("a program is an object")
    code, namespaces, limits = data.get("code"), data.get("namespaces"), data.get("limits")
    if not isinstance(code, str) or not isinstance(namespaces, list):
        raise ValueError("a program has its code as text and its namespaces as a list")
    spaces = []
    for space in namespaces:
        name = space.get("name") if isinstance(space, dict) else None
        stubs = space.get("stubs") if isinstance(space, dict) else None
        if (
            not isinstance(name, str)
            or not name.isidentifier()
            or not isinstance(stubs, str | None)
        ):
            raise ValueError("each namespace has a name, and its stubs as text or null")
        spaces.append(Namespace(name, stubs))
    if not isinstance(limits, dict):
        raise ValueError("a program has its limits")
    seconds, memory, calls = limits.get("seconds"), limits.get("memory"), limits.get("calls")
    if not (_positive(seconds, int | float) and _positive(memory, int) and _positive(calls, int)):
        raise ValueError("a program's limits are its seconds, its memory and its calls, above 0")
    return Program(code, tuple(spaces), Limits(float(seconds), int(memory), int(calls)))


def _positive(value: Any, kind: Any) -> bool:
    return isinstance(value, kind) and not isinstance(value, bool) and value > 0


def call_json(call: Call) -> dict[str, Any]:
    """A call as JSON."""
    positional = {"positional": list(call.positional)} if call.positional else {}
    return {
        "namespace": call.namespace,
        "function": call.function,
        "arguments": call.arguments,
        "line": call.line,
        **positional,
    }


def call_of(data: Any) -> Call:
    """The call `data` holds as `call_json` writes it. Raises `ValueError`."""
    if not isinstance(data, dict):
        raise ValueError("a call is an object")
    namespace, function = data.get("namespace"), data.get("function")
    arguments, line = data.get("arguments"), data.get("line")
    positional = data.get("positional", [])
    if not (
        isinstance(namespace, str)
        and isinstance(function, str)
        and isinstance(arguments, dict)
        and _positive(line, int)
        and isinstance(positional, list)
    ):
        raise ValueError("a call has its namespace, its function, its arguments and its line")
    return Call(namespace, function, arguments, line, tuple(positional))


def answer_json(answer: Answer) -> dict[str, Any]:
    """A call's answer as JSON."""
    if isinstance(answer, Returned):
        return {"value": answer.value}
    return {"raised": {"kind": answer.kind, "message": answer.message}}


def answer_of(data: Any) -> Answer:
    """The answer `data` holds as `answer_json` writes it. Raises `ValueError`."""
    if isinstance(data, dict) and "value" in data:
        return Returned(data["value"])
    raised = data.get("raised") if isinstance(data, dict) else None
    kind = raised.get("kind") if isinstance(raised, dict) else None
    message = raised.get("message") if isinstance(raised, dict) else None
    if kind not in _KINDS or not isinstance(message, str):
        raise ValueError(
            f"an answer is a value or an exception raised, one of {', '.join(sorted(_KINDS))}"
        )
    return Raised(cast(Kind, kind), message)


def ended_json(ended: Ended) -> dict[str, Any]:
    """How a program ended, as JSON, with what it printed when it printed anything."""
    printed = {"printed": ended.printed} if ended.printed else {}
    if isinstance(ended, Finished):
        return {"finished": {"value": ended.value, **printed}}
    return {
        "failed": {
            "kind": ended.kind,
            "message": ended.message,
            "line": ended.line,
            "source": ended.source,
            "call": None if ended.call is None else call_json(ended.call),
            **printed,
        }
    }


def ended_of(data: Any) -> Ended:
    """How a program ended, as `ended_json` writes it, what it printed cut again. Raises
    `ValueError`."""
    finished = data.get("finished") if isinstance(data, dict) else None
    if isinstance(finished, dict) and "value" in finished:
        return Finished(finished["value"], _printed_of(finished))
    failed = data.get("failed") if isinstance(data, dict) else None
    if not isinstance(failed, dict):
        raise ValueError("a program ended finished or failed")
    kind, message = failed.get("kind"), failed.get("message")
    line, source, call = failed.get("line"), failed.get("source"), failed.get("call")
    if not (
        isinstance(kind, str)
        and isinstance(message, str)
        and (line is None or _positive(line, int))
        and isinstance(source, str | None)
    ):
        raise ValueError("a failed program has its exception's kind, its message and its line")
    called = None if call is None else call_of(call)
    return Failed(kind, message, line, source, called, _printed_of(failed))


def _printed_of(ended: dict[str, Any]) -> str:
    """What an ended program printed, as `ended_json` writes it: none when it says nothing."""
    printed = ended.get("printed", "")
    if not isinstance(printed, str):
        raise ValueError("what a program printed is text")
    return printed_text(printed)


# The process the sandbox service starts for each program.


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
