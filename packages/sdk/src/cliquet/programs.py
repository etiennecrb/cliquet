"""The tool that runs an agent's program over an app's functions, `app_execute`: what it
takes, what it says of itself, a program's limits, and what it answers.

An app's endpoint lists it, and the person's endpoint relays its own `execute` to it, so both
say the same and answer the same.
"""

from dataclasses import dataclass
from typing import Any, Final

from cliquet.execution import ALIASES, Limits
from cliquet.functions import NAME
from cliquet.interpreter import NOTHING_RAN
from cliquet.limits import MAX_QUERY_ANSWER, size_text
from cliquet.runtime import Committed, Executed, NotKept
from cliquet.tools import (
    DATA_VERSION,
    REMARK,
    REMARK_SCHEMA,
    REQUEST_ID,
    REQUEST_ID_SCHEMA,
    REVERT,
    UNCHANGED,
    UNCHANGED_SCHEMA,
)
from cliquet.worker import json_length

CODE: Final = "code"
READ_ONLY: Final = "read_only"

LIMITS: Final = Limits(seconds=60.0, memory=512 << 20, calls=1000)
"""What one run of a program may use: a minute of its own time, not counting its calls', 512
MB, and a thousand calls. The memory is well under the sandbox's `MEMORY_LIMIT` on the
process's address space, which Monty's worker inherits: so a program that grows meets
Monty's limit, which says so in Cliquet's words, before the system's, which crashes it."""

CODE_SCHEMA: Final[dict[str, Any]] = {
    "type": "string",
    "minLength": 1,
    "description": (
        f"The program: Python that calls the app's functions as `{NAME}.<name>(...)`, with "
        "keyword arguments. Its last expression is its answer."
    ),
}
READ_ONLY_SCHEMA: Final[dict[str, Any]] = {
    "type": "boolean",
    "default": False,
    "description": (
        "Only read: the program runs on the current data, takes no lock, keeps nothing, and "
        "calling an action raises Denied."
    ),
}

ABOUT: Final = (
    f"A program calls the app's functions as `{NAME}.<name>(...)`: one call handles a whole "
    "job, such as moving a week of bookings and catching each refusal, and only its answer "
    "comes back. Its last expression is its answer, as JSON, at most "
    f"{size_text(MAX_QUERY_ANSWER)}: return counts and short lists, not the data. Each action "
    "it calls is checked against the app's rules as it runs. When it ends, what its actions "
    f"changed is kept as one change, which one {REVERT} undoes; an exception it doesn't "
    "catch keeps nothing. If someone changes the data while it runs, it runs again from the "
    "start on the new data, so it must do the same on the same data. Python as Pydantic's "
    "Monty runs it: functions, classes, comprehensions and try/except, with the standard "
    "modules it has, such as json, re, math, datetime, decimal and collections. It has no "
    "files, network, environment, clock or randomness: ask the app for the date. Limits: "
    f"{LIMITS.seconds:g} seconds of its own time, {size_text(LIMITS.memory)} of memory, "
    f"{LIMITS.calls:,} calls, and {size_text(MAX_QUERY_ANSWER)} for each call's answer. If the "
    f"call times out or the connection drops, it may still have been kept: call "
    f"`{NAME}.app_history()` in a program, or send it again with the same `{REQUEST_ID}`, "
    "before you run it again."
)
"""What every agent is told of programs, before an app's functions."""


def description(functions: str) -> str:
    """What `app_execute` says of itself, with the app's `functions` for the caller's role."""
    return f"Run a short Python program over this app's functions. {ABOUT}\n\n{functions}"


def input_schema(writes: bool) -> dict[str, Any]:
    """What `app_execute` takes: the program, `read_only`, and Cliquet's arguments for a
    change, for a role that `writes`."""
    properties: dict[str, Any] = {CODE: CODE_SCHEMA, READ_ONLY: READ_ONLY_SCHEMA}
    if writes:
        properties |= {
            REQUEST_ID: REQUEST_ID_SCHEMA,
            REMARK: REMARK_SCHEMA,
            UNCHANGED: UNCHANGED_SCHEMA,
        }
    return {"type": "object", "properties": properties, "required": [CODE]}


@dataclass(frozen=True)
class Answered:
    """What a program answers: `data`, its value, the version of the data it left or read and
    the commit it kept, then Cliquet's words on it, `text`. No `data` is an error, which
    `text` says."""

    data: dict[str, Any] | None
    text: str


def answer(outcome: Executed | NotKept | Committed, read_only: bool) -> Answered:
    """What a program that ran, or was replayed, answers."""
    if isinstance(outcome, NotKept):
        return Answered(None, not_kept(outcome))
    if isinstance(outcome, Committed):
        text = (
            f"This {REQUEST_ID} was already kept as commit {outcome.commit}, changing "
            f"{_files(outcome.files)}, so the program didn't run again. Its answer was given "
            "the first time only."
        )
        replayed = {"result": None, DATA_VERSION: outcome.commit, "commit": outcome.commit}
        return Answered({**replayed, "replayed": True}, text)
    data = {"result": outcome.value, DATA_VERSION: outcome.version, "commit": outcome.commit}
    if outcome.commit is not None:
        calls = len(outcome.calls)
        text = (
            f"Kept as one change, commit {outcome.commit}, changing {_files(outcome.files)}, "
            f"by {calls} action call{'s' if calls != 1 else ''}. {REVERT} with that commit "
            "undoes it all."
        )
    elif read_only:
        text = f"Read the data at {DATA_VERSION} {outcome.version}, read_only: nothing was kept."
    else:
        text = "The program changed nothing, so nothing was kept."
    if outcome.runs > 1:
        text += f" It ran {outcome.runs} times, as the data changed while it ran."
    if json_length(outcome.value) <= MAX_QUERY_ANSWER:
        return Answered(data, text)
    too_large = (
        f"The program's answer is more than the {size_text(MAX_QUERY_ANSWER)} of JSON it may "
        "be, so it wasn't sent: return less, such as counts or the first few items."
    )
    if outcome.commit is None:
        return Answered(None, f"{too_large} Nothing was kept.")
    return Answered({**data, "result": None}, f"{text} {too_large}")


def not_kept(outcome: NotKept) -> str:
    """Why a program kept nothing: what raised, at which line, and the call that raised it."""
    failed = outcome.failed
    if failed.message.endswith(NOTHING_RAN):
        return f"The program was refused before it ran, with {failed.kind}:\n{failed.message}"
    kind = failed.kind
    if failed.call is not None:
        # Raised by the call's answer: by the name the program has for it, if it has one.
        kind = next((alias for alias, one in ALIASES.items() if one == kind), kind)
    parts = [f"The program stopped with {kind}: {failed.message.rstrip()}"]
    if failed.line is not None:
        source = f": {failed.source.strip()}" if failed.source else ""
        parts.append(f"At line {failed.line}{source}")
    if failed.call is not None:
        call = failed.call
        parts.append(f"Raised by {call.namespace}.{call.function}, called at line {call.line}")
    kept = "Nothing was kept"
    if outcome.calls:
        made = len(outcome.calls)
        kept += f", not even the {made} action call{'s' if made != 1 else ''} it made before"
    parts.append(f"{kept}: fix the program, then send it again")
    return "\n".join(part if part.endswith((".", ":")) else f"{part}." for part in parts)


def _files(files: list[str]) -> str:
    return ", ".join(files) or "nothing"
