"""Programs, their calls, the answers to them and how they end, as the JSON they travel as."""

from typing import Any, Final, cast, get_args

from cliquet.execution import (
    Answer,
    Call,
    Ended,
    Failed,
    Finished,
    Kind,
    Limits,
    Namespace,
    Program,
    Raised,
    Returned,
    printed_text,
)

_KINDS: Final[frozenset[str]] = frozenset(get_args(Kind.__value__))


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
