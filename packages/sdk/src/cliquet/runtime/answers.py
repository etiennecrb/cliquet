"""What the runtime answers, and the forms its answers take."""

from dataclasses import asdict, dataclass
from datetime import datetime
from typing import Any

from cliquet import claims as cl
from cliquet import transactions as tx
from cliquet.commits import HIDDEN_FIELDS, Entry
from cliquet.errors import SafeError
from cliquet.execution import Failed
from cliquet.limits import MAX_QUERY_ANSWER, size_text
from cliquet.outcomes import Refusal
from cliquet.store import NULL_ID
from cliquet.tools import DATA_VERSION
from cliquet.wire import json_length

# What an action called with the version of data that changed since is refused with: Cliquet's
# fixed words, for every caller. It says nothing of what changed.
CHANGED = (
    "The data changed since you read it, so the call wasn't made. Read it again, decide "
    f"again, and call with the new {DATA_VERSION}."
)


class OldData(SafeError):
    """A query can't run on the data of an earlier time, such as before a migration."""


class TooLarge(Exception):
    """An answer for a caller is past `MAX_QUERY_ANSWER`: that of `query`, or, with `changes`,
    what changed in it. `size` is its length as JSON, which only the app's owner is told."""

    def __init__(self, query: str, size: int, *, changes: bool = False) -> None:
        self.query, self.size, self.changes = query, size, changes
        super().__init__(self.caller_text())

    def caller_text(self) -> str:
        """Cliquet's fixed words, for every caller."""
        what = "What changed in the answer" if self.changes else "The answer"
        later = " or a later time or version" if self.changes else ""
        return (
            f"{what} of {self.query} is more than the {size_text(MAX_QUERY_ANSWER)} of JSON a "
            f"query may answer, so it wasn't sent. Ask again with narrower arguments{later}."
        )

    def owner_text(self) -> str:
        """The fixed words, the answer's size, and how the app's owner can let callers ask
        for less."""
        return (
            f"{self.caller_text()} It was {self.size:,} bytes. If {self.query} reads data "
            "that grows, give it an argument that narrows it, such as a period or a limit."
        )


@dataclass(frozen=True)
class Executed:
    """A program that ran to its end, and what it kept."""

    value: Any
    """Its last expression, as JSON values."""
    commit: str | None
    """The commit that kept its change: None when it changed nothing, or ran read-only."""
    files: list[str]
    """The data files its change changed."""
    calls: list[dict[str, Any]]
    """The action calls that changed the data, in order, as its history entry lists them: each
    `{"action": name, "arguments": {...}}`, its arguments None once they were too long to
    keep. A call that was refused, or changed nothing, isn't listed."""
    version: str
    """The version of the data it left, or read when it kept nothing: `data_version`."""
    runs: int
    """How many times it ran: more when the data moved meanwhile, or the sandbox lost it."""
    transaction: str | None = None
    """The open transaction it ran in, whose branch holds each of its calls' commits: then
    `commit` is None, `files` and `calls` are what it changed there, and `version` the
    transaction's."""
    acted: tuple[str, ...] = ()
    """The functions it called that took effect at once, such as `cliquet.commit_transaction`
    or `cliquet.dismiss`, in order: a program that calls one changes no data of its own."""
    printed: str = ""
    """What its last run printed, as `Finished.printed`."""
    effects: list[dict[str, Any]] | None = None
    """In an app with effects, those it asked for, each with its claim, then those it was
    answered without asking, as `Effects.answer` gives them: None in any other."""
    answered: tuple[str, ...] = ()
    """The keys of `effects` it was answered without asking: asked already."""


@dataclass(frozen=True)
class NotKept:
    """A program stopped by an exception it didn't catch, or by a limit: nothing is kept."""

    failed: Failed
    """The exception's kind and message, its line and the line's text, and the call whose
    answer raised it, if one did."""
    calls: list[dict[str, Any]]
    """The action calls it made that changed its copy of the data, none of them kept, as
    `Executed.calls` lists them."""
    transaction: str | None = None
    """The open transaction it ran in, which is as it was before the program, unless
    `stayed`."""
    stayed: bool = False
    """Its calls stay in its transaction, where another call came between or after them."""
    acted: tuple[str, ...] = ()
    """The functions it called that took effect at once, and stay done, as `Executed.acted`."""


# A run the sandbox lost after what can't be done again: it is never run again, and answers as
# a program that stopped, saying what stays.
LOST = "Lost"
LOST_RUN = Failed(
    LOST, "The sandbox lost the program while it ran, as when it restarts.", None, None
)
# What a program is answered whose app went to another address, or was deleted, while it ran,
# once it did something that stays.
GONE_RUN = Failed(
    LOST, "The app was moved to another address or deleted while the program ran.", None, None
)


def history_entry(entry: Entry) -> dict[str, Any]:
    """A change as `history` answers it, without `HIDDEN_FIELDS`. `claim` is there only for a
    change made under a claim, and `completed` for one that completed keys, so an app that
    declares no kind of claim answers as before claims were."""
    return {
        key: value
        for key, value in asdict(entry).items()
        if key not in HIDDEN_FIELDS and not (key in ("claim", "completed") and value is None)
    }


def kept_calls(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A program's calls as its history entry keeps them: each with its arguments while they
    fit in what an answer shows, as a transaction's are; once one call's don't, no later call
    keeps its own."""
    kept: list[dict[str, Any]] = []
    shown: list[str | None] = []
    for call in calls:
        text = tx.arguments_text(call["arguments"])
        fits = tx.fits(shown, text)
        shown.append(text if fits else None)
        kept.append({"action": call["action"], "arguments": call["arguments"] if fits else None})
    return kept


def data_version(commit: str | None) -> str:
    """The version of the data at `commit`, as a caller is given it: the commit's full id,
    or git's `NULL_ID` before the first. A caller's version is compared with it here, and never
    given to git."""
    return commit or NULL_ID


def claim_answer(record: cl.Record) -> dict[str, Any]:
    """A claim as a program's call answers it: its id, its keys, and `until`, when it ends,
    or when it ended once it did, to the second."""
    until = record.ended_at if record.ended is not None and record.ended_at else record.until
    return {"claim": record.id, "keys": list(record.keys), "until": second(until)}


def second(moment: str) -> str:
    """A time Cliquet keeps, as an answer gives it: to the second."""
    return datetime.fromisoformat(moment).isoformat(timespec="seconds")


def bounded[T](query: str, data: T, *, changes: bool = False) -> T:
    """`data`, an answer of `query` or what changed in it, unless its JSON is past
    `MAX_QUERY_ANSWER`: then raise `TooLarge`."""
    size = json_length(data)
    if size > MAX_QUERY_ANSWER:
        raise TooLarge(query, size, changes=changes)
    return data


def refusal_text(refusal: Refusal) -> str:
    """A refusal as one message: the action's own, then each invariant's problems."""
    parts = [refusal.message] if refusal.message else []
    for name, problems in refusal.invariants.items():
        found = "; ".join(problem.rstrip(".") for problem in problems)
        parts.append(f"Refused by {refusal.descriptions.get(name, name)}: {found}.")
    return " ".join(parts) or "Refused."
