"""The tool that runs an agent's program over an app's functions, `execute`: what it
takes, what it says of itself, a program's limits, and what it answers.

An app's endpoint lists it, and the person's endpoint relays its own `execute` to it, so both
say the same and answer the same.
"""

from collections.abc import Collection
from dataclasses import dataclass
from typing import Any, Final

from cliquet.execution import ALIASES, MAX_PRINTED, Limits
from cliquet.functions import NAME
from cliquet.interpreter import NOTHING_RAN
from cliquet.limits import MAX_QUERY_ANSWER, size_text
from cliquet.runtime import LOST, Committed, Executed, NotKept
from cliquet.tools import (
    CLAIMS,
    CLAIMS_SCHEMA,
    CLIQUET,
    DATA_VERSION,
    EFFECT_DONE,
    EFFECT_FAILED,
    HISTORY,
    REMARK,
    REMARK_SCHEMA,
    REQUEST_ID,
    REQUEST_ID_SCHEMA,
    REVERT,
    TAKE_CLAIM,
    TRANSACTION,
    TRANSACTION_CALLS,
    TRANSACTION_SCHEMA,
    UNCHANGED,
    UNCHANGED_SCHEMA,
)
from cliquet.wire import json_length
from cliquet.words import listed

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
        f"The program: Python that calls the app's functions as `{NAME}.<name>(...)`, and "
        f"Cliquet's built-ins as `{CLIQUET}.<name>(...)`, with arguments by name, or by "
        "position in the order their signatures list them. Its last expression is its answer."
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

TRANSACTION_SCHEMA_FOR_PROGRAMS: Final[dict[str, Any]] = {
    **TRANSACTION_SCHEMA,
    "description": (
        f"Optional. The id {CLIQUET}.begin_transaction() gave: each of the program's calls is "
        "made in that transaction, for a person to review, and kept only once it is committed. "
        "The program then reads the transaction's data, and isn't run again."
    ),
}

ABOUT: Final = (
    f"A program calls the app's functions as `{NAME}.<name>(...)`, and Cliquet's built-ins, the "
    f"same in every app, as `{CLIQUET}.<name>(...)`: one call handles a whole "
    "job, such as moving a week of bookings and catching each refusal, and only its answer "
    "comes back. Its last expression is its answer, as JSON, at most "
    f"{size_text(MAX_QUERY_ANSWER)}: return counts and short lists, not the data. What it "
    f"prints comes back after it, up to {MAX_PRINTED:,} characters, also when it fails. Each "
    "action it calls is checked against the app's rules as it runs. When it ends, what its "
    f"actions changed is kept as one change, which one `{CLIQUET}.{REVERT}(...)` undoes; an "
    "exception it doesn't catch keeps nothing. If someone changes the data while it runs, it "
    "runs again from the start on the new data, so it must do the same on the same data. "
    "Python as "
    "Pydantic's Monty runs it: functions, classes, comprehensions and try/except, with the "
    "standard modules it has, such as json, re, math, datetime, decimal and collections. It "
    "has no files, network, environment, clock or randomness: ask the app for the date. "
    f"Limits: {LIMITS.seconds:g} seconds of its own time, {size_text(LIMITS.memory)} of "
    f"memory, {LIMITS.calls:,} calls, and {size_text(MAX_QUERY_ANSWER)} for each call's "
    "answer. If the call times out or the connection drops, it may still have been kept: call "
    f"`{CLIQUET}.{HISTORY}()` in a program, or send it again with the same `{REQUEST_ID}`, "
    "before you run it again."
)
"""What every agent is told of programs, before an app's functions."""


def description(functions: str) -> str:
    """What `execute` says of itself, with the app's `functions` for the caller's role."""
    return f"Run a short Python program over this app's functions. {ABOUT}\n\n{functions}"


def input_schema(writes: bool, claims: bool = False) -> dict[str, Any]:
    """What `execute` takes: the program, `read_only`, and Cliquet's arguments for a
    change, with the transaction to make it in, for a role that `writes`, and the claims
    taken earlier, for one that `claims`."""
    properties: dict[str, Any] = {CODE: CODE_SCHEMA, READ_ONLY: READ_ONLY_SCHEMA}
    if writes:
        properties |= {
            REQUEST_ID: REQUEST_ID_SCHEMA,
            REMARK: REMARK_SCHEMA,
            UNCHANGED: UNCHANGED_SCHEMA,
            TRANSACTION: TRANSACTION_SCHEMA_FOR_PROGRAMS,
        }
    if writes and claims:
        properties[CLAIMS] = CLAIMS_SCHEMA
    return {"type": "object", "properties": properties, "required": [CODE]}


@dataclass(frozen=True)
class Answered:
    """What a program answers: `data`, its value, the version of the data it left or read and
    the commit it kept, then Cliquet's words on it, `text`, and what it printed, `printed`.
    No `data` is an error, which `text` says."""

    data: dict[str, Any] | None
    text: str
    printed: str = ""

    def texts(self) -> list[str]:
        """Its text blocks after its data: Cliquet's words, then what it printed, if any."""
        return [self.text, *([printed_block(self.printed)] if self.printed else [])]


def printed_block(printed: str) -> str:
    """The text block that shows what a program printed, after its answer."""
    return f"Printed:\n{printed}"


def answer(
    outcome: Executed | NotKept | Committed,
    read_only: bool,
    claims: list[dict[str, Any]] | None = None,
    effects: list[dict[str, Any]] | None = None,
) -> Answered:
    """What a program that ran, or was replayed, answers. A replayed one in an app that
    declares kinds of claim gives back the `claims` it took, live or ended, and in an app with
    effects, the `effects` it asked for, as they are now."""
    if isinstance(outcome, NotKept):
        return Answered(None, not_kept(outcome), outcome.failed.printed)
    if isinstance(outcome, Committed):
        text = (
            f"This {REQUEST_ID} was already kept as commit {outcome.commit}, changing "
            f"{_files(outcome.files)}, so the program didn't run again. Its answer was given "
            "the first time only."
        )
        replayed = {"result": None, DATA_VERSION: outcome.commit, "commit": outcome.commit}
        if claims is not None:
            replayed["claims"] = claims
            text += " `claims` lists the claims it took, each with how it ended, if it did."
        if effects is not None:
            replayed["effects"] = effects
            text += effects_text(effects)
        return Answered({**replayed, "replayed": True}, text)
    data = {"result": outcome.value, DATA_VERSION: outcome.version, "commit": outcome.commit}
    calls = len(outcome.calls)
    if outcome.transaction is not None:
        text = _in_transaction(outcome, read_only)
    elif outcome.commit is not None:
        text = (
            f"Kept as one change, commit {outcome.commit}, changing {_files(outcome.files)}, "
            f"by {_calls(calls)}. In a program, `{CLIQUET}.{REVERT}(commit=...)` with that commit "
            "undoes it all."
        )
    elif outcome.acted:
        text = (
            f"{_acted(outcome.acted)} took effect as the program ran. It changed no data of its "
            f"own, and left the data at {DATA_VERSION} {outcome.version}."
        )
    elif read_only:
        text = f"Read the data at {DATA_VERSION} {outcome.version}, read_only: nothing was kept."
    else:
        text = "The program changed nothing, so nothing was kept."
    if outcome.runs > 1:
        text += f" It ran {outcome.runs} times, as the data changed while it ran."
        if outcome.printed:
            text += " What it printed is its last run's."
    if outcome.effects is not None:
        data["effects"] = outcome.effects
        text += effects_text(outcome.effects, outcome.answered)
    printed = outcome.printed
    if json_length(outcome.value) <= MAX_QUERY_ANSWER:
        return Answered(data, text, printed)
    too_large = (
        f"The program's answer is more than the {size_text(MAX_QUERY_ANSWER)} of JSON it may "
        "be, so it wasn't sent: return less, such as counts or the first few items."
    )
    if outcome.commit is None and outcome.transaction is None and not outcome.acted:
        return Answered(None, f"{too_large} Nothing was kept.", printed)
    return Answered({**data, "result": None}, f"{text} {too_large}", printed)


def effects_text(effects: list[dict[str, Any]], answered: Collection[str] = ()) -> str:
    """What an answer says of the effects it lists, with a space before: perform each one
    claimed for you, then report it; leave those another run holds; one asked now that waits
    is for an agent to claim. Those of `answered` were asked for already, and not again."""
    mine = [one["key"] for one in effects if one["claim"] is not None]
    held = [one["key"] for one in effects if one["claim"] is None and one["status"] == "claimed"]
    waiting = [
        one["key"]
        for one in effects
        if one["key"] not in answered and one["claim"] is None and one["status"] == "waiting"
    ]
    told = {*mine, *held, *waiting}
    others = [one for one in effects if one["key"] not in told]
    text = ""
    if mine:
        text += (
            f" `effects` lists {listed(mine)}, claimed for you: perform each, then report it "
            f"with `{CLIQUET}.{EFFECT_DONE}(claim=..., result=...)`, or "
            f"`{CLIQUET}.{EFFECT_FAILED}(claim=..., reason=...)` if nothing went out, before "
            "its `until`."
        )
    if held:
        text += (
            f" {listed(held)} {_were(held)} asked for already, and another run holds the claim: "
            "don't perform it."
        )
    if waiting:
        text += (
            f" {listed(waiting)} {_were(waiting)} asked for, and nobody holds a claim on it: an "
            f"agent claims it with `{CLIQUET}.{TAKE_CLAIM}(keys=[...])`, performs it, then "
            "reports it."
        )
    again = [one for one in others if one["key"] in answered]
    if again:
        text += (
            f" {listed([one['key'] for one in again])} {_were(again)} asked for already, so "
            "nothing was asked again: `effects` says what became of each."
        )
    for one in others:
        if one["key"] not in answered:
            text += f" {one['key']} is {one['status']}."
    return text


def _were(items: Collection[Any]) -> str:
    return "were" if len(items) > 1 else "was"


def not_kept(outcome: NotKept) -> str:
    """Why a program kept nothing: what raised, at which line, and the call that raised it."""
    failed = outcome.failed
    if failed.message.endswith(NOTHING_RAN):
        return f"The program was refused before it ran, with {failed.kind}:\n{failed.message}"
    kind = failed.kind
    if failed.call is not None:
        # Raised by the call's answer: by the name the program has for it, if it has one.
        kind = next((alias for alias, one in ALIASES.items() if one == kind), kind)
    # A lost program wasn't at fault: its message says what happened, as a person reads it.
    lost = failed.kind == LOST
    stopped = "" if lost else f"The program stopped with {kind}: "
    parts = [f"{stopped}{failed.message.rstrip()}"]
    if failed.line is not None:
        source = f": {failed.source.strip()}" if failed.source else ""
        parts.append(f"At line {failed.line}{source}")
    if failed.call is not None:
        call = failed.call
        parts.append(f"Raised by {call.namespace}.{call.function}, called at line {call.line}")
    made = len(outcome.calls)
    # It is sent again as it is, once what stays is known.
    again = "send it again" if lost else "fix the program, then send it again"
    if outcome.transaction is not None and outcome.stayed:
        stay = "stays" if made == 1 else "stay"
        then = "before you send it again" if lost else "then fix the program"
        parts.append(
            f"The {_calls(made)} it made {stay} in transaction {outcome.transaction}, where "
            "another call came meanwhile: see them with "
            f"`{CLIQUET}.{TRANSACTION_CALLS}(...)` {then}"
        )
    elif outcome.transaction is not None:
        without = f", without the {_calls(made)} it made" if made else ""
        parts.append(
            f"Nothing was kept: transaction {outcome.transaction} is as it was before the "
            f"program{without}. {again.capitalize()}"
        )
    elif outcome.acted:
        parts.append(
            f"{_acted(outcome.acted)} took effect as it ran, and stays. Nothing else was kept: "
            f"{'see what took effect before you send it again' if lost else again}"
        )
    else:
        kept = "Nothing was kept"
        if made:
            kept += f", not even the {_calls(made)} it made before"
        parts.append(f"{kept}: {again}")
    return "\n".join(part if part.endswith((".", ":")) else f"{part}." for part in parts)


def _in_transaction(outcome: Executed, read_only: bool) -> str:
    """What a program that ran in a transaction did there."""
    where = f"transaction {outcome.transaction}"
    if read_only:
        return f"Read the data of {where} at {DATA_VERSION} {outcome.version}, read_only."
    if not outcome.calls:
        return f"The program changed nothing in {where}."
    return (
        f"Made {_calls(len(outcome.calls))} in {where}, changing {_files(outcome.files)}: "
        f"they are kept only once the transaction is committed, and "
        f"`{CLIQUET}.{TRANSACTION_CALLS}(...)` lists "
        f"them. It left the transaction's data at {DATA_VERSION} {outcome.version}."
    )


def _acted(acted: tuple[str, ...]) -> str:
    """The functions a program called that took effect at once, each once."""
    return listed(list(dict.fromkeys(acted)))


def _calls(count: int) -> str:
    return f"{count} action call{'s' if count != 1 else ''}"


def _files(files: list[str]) -> str:
    return ", ".join(files) or "nothing"
