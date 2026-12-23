"""What comes of a change to an app's data, and the engine that runs the app's code.

The runtime, whoever asks it for a change, and every engine share these types: this module loads
no app, and runs nothing.
"""

from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime
from typing import Any, Protocol

from cliquet.context import Caller, Claim, EffectItem, NeedsYou
from cliquet.errors import Problem
from cliquet.inputs import Input


class InvalidArguments(ValueError):
    """The call can't be made as it was asked, such as with arguments that don't match the
    action's or the query's schema."""


class WrongArguments(InvalidArguments):
    """The arguments don't fit the tool's schema: one it doesn't take, one missing, or a value
    of the wrong type."""


@dataclass(frozen=True)
class Refusal:
    """The change was refused, by the action itself (`message`) or by invariants."""

    message: str | None = None
    invariants: dict[str, list[str]] = field(default_factory=dict)
    descriptions: dict[str, str] = field(default_factory=dict)

    def __str__(self) -> str:
        lines = [self.message] if self.message else []
        for name, problems in self.invariants.items():
            lines.append(f"Refused by: {self.descriptions.get(name, name)}")
            lines += [f"  - {p}" for p in problems]
        return "\n".join(lines)


@dataclass(frozen=True)
class Committed:
    """The change was committed. `commit` is None when it changed nothing.

    `result` is what the action returned, as JSON data: None for `-> None`. It isn't
    stored, so a call `replayed` by its request id has no result. A committed transaction
    lists in `commits` every commit it kept, oldest first, one per call, and `commit` is
    the last; for anything else `commits` is empty. `relied` holds the claims the call relied
    on, each with the keys the call named that it holds, and `unheld` the keys it named that
    nobody held. `completed` holds the keys its commit completes.

    In an app with effects, `asked` holds the effects its commit asked for, each `{"key",
    "effect", "arguments"}`, `answered` the keys of those it was answered without running,
    asked already, and `freed` the keys an undo freed, each with the commit that asked for
    it. `effects` is what a change kept on
    HEAD, or a committed transaction, answers of its effects, as `Effects.answer`
    gives each: None in an app without effects.
    """

    commit: str | None
    files: list[str]
    result: Any = None
    replayed: bool = False
    commits: list[str] = field(default_factory=list)
    relied: dict[str, list[str]] = field(default_factory=dict)
    unheld: list[str] = field(default_factory=list)
    completed: list[str] = field(default_factory=list)
    asked: list[dict[str, Any]] = field(default_factory=list)
    answered: list[str] = field(default_factory=list)
    freed: dict[str, str] = field(default_factory=dict)
    effects: list[dict[str, Any]] | None = None


type Outcome = Committed | Refusal


@dataclass(frozen=True)
class Changes:
    """The files a change touched: each file's new content, or None if it was removed.

    `result` is what the action returned, as JSON data: None for `-> None`, and for any
    change that isn't an action's. `keyed` holds, for an action whose arguments make keys, those
    it claims or completes and an effect's key, the value each of them has once validated, by
    its name in the schema, when it is text: the value its keys are made of, which may differ
    from the one the call sent. None for any other.
    """

    files: dict[str, bytes | None]
    result: Any = None
    keyed: dict[str, str] | None = None


@dataclass(frozen=True)
class Checked:
    """What a check of the data found: the invariants' refusal, and the views' problems."""

    refusal: Refusal | None
    views: list[Problem]


class Engine(Protocol):
    """What runs an app's code. `Runtime` works on any engine.

    Every engine reports a failure of the app's code as `AppFailed`; `Refused` and `Denied`
    keep the app's own message. An invariant that raises, or returns something other than a
    list of messages, is such a failure: nothing is committed.
    """

    manifest: dict[str, Any]

    def run_action(
        self,
        caller: Caller,
        now: datetime,
        action: str,
        arguments: dict[str, Any],
        files: dict[str, bytes],
        inputs: Mapping[str, Input] | None = None,
    ) -> Changes | Refusal:
        """Run an action on a working copy of `files`, then every invariant. `inputs` holds
        the file of its file argument, if it takes one and the call gave it."""
        ...

    def apply(
        self,
        caller: Caller,
        label: str,
        files: dict[str, bytes],
        result: dict[str, bytes],
    ) -> Changes | Refusal:
        """Check a change made elsewhere: `files` before, `result` after."""
        ...

    def query_json(
        self,
        caller: Caller,
        now: datetime,
        query: str,
        arguments: dict[str, Any],
        files: dict[str, bytes],
        state: str | None,
        claims: Mapping[str, Claim] | None = None,
        needs_you: NeedsYou | None = None,
        effects: Sequence[EffectItem] | None = None,
        unbuilt: Collection[str] = (),
    ) -> Any:
        """Run a query read-only, and return its result as JSON data. `claims` are the live
        claims it sees as `ctx.claims`, `needs_you` what it sees as `ctx.needs_you`, and
        `effects` what it sees as `ctx.effects`. Reading one of those `unbuilt` names, which
        Cliquet didn't build for it, raises `NotRead`."""
        ...

    def view(
        self,
        caller: Caller,
        now: datetime,
        view: str,
        arguments: dict[str, Any],
        files: dict[str, bytes],
        state: str | None,
        claims: Mapping[str, Claim] | None = None,
        needs_you: NeedsYou | None = None,
        effects: Sequence[EffectItem] | None = None,
        unbuilt: Collection[str] = (),
    ) -> dict[str, Any]:
        """Lay out a view read-only, and return `{"arguments", "body"}`: the arguments that draw
        it again, and its tree, which the runtime checks. `claims`, `needs_you`, `effects` and
        `unbuilt` are as a query's."""
        ...

    def check(self, now: datetime, files: dict[str, bytes]) -> Checked:
        """Run every invariant on `files`, and lay out every view for each of its roles."""
        ...
