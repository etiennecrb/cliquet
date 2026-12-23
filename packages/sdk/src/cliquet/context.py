"""What app functions receive as `ctx`: who is calling, and the time."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field, fields
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any, Self

from pydantic import AwareDatetime, BaseModel, ConfigDict


@dataclass(frozen=True)
class Caller:
    """Who is calling: a person or an agent (`id`), and the role it acts with.

    `role` is None when the app declares no roles. `token_id` names the API token behind the
    call, the same in every app it reaches, and new when a token is made again. It is not the
    token's secret. It is None on the web, with a sign-in, and for what Cliquet does itself.

    `owner` is whether the caller is the app's owner acting as themselves: signed in on the
    web, through their own assistant, or with a token for all their apps. It is False for
    anyone the app is shared with, and for a token limited to this app, even the owner's: an
    agent that runs on its own with one role is never the owner. An action that only the
    owner may take refuses the others with it.
    """

    id: str
    role: str | None
    token_id: str | None = None
    owner: bool = False


def _require_aware(now: datetime) -> None:
    if now.tzinfo is None or now.utcoffset() is None:
        raise ValueError("ctx.now must be a timezone-aware datetime")


@dataclass(frozen=True)
class ActionContext:
    """Given to an action. It runs in a working copy of the app's files."""

    caller: Caller
    now: datetime

    def __post_init__(self) -> None:
        _require_aware(self.now)


@dataclass(frozen=True)
class Claim:
    """A live claim on a key, such as `request:r-12`, as a query or a view sees it: who took
    it, `by` their login as `ctx.caller.id` gives it, with the token named `token_name`, or
    None without one, until when, in the app's zone, and whether the caller took it, the same
    person with the same token. `mine` is for display only: a claim's id holds it."""

    key: str
    by: str
    token_name: str | None
    until: datetime
    mine: bool


@dataclass(frozen=True)
class NeedsYouItem:
    """An item of what needs the caller, as a query or a view sees it: what it comes from,
    `source`, `claim` for a key a claim dropped before it was completed, `effect` for an
    effect waiting, failed or ambiguous, or `inbox` for an inbox item waiting past its kind's
    wait, its `key`, such as `investigation:r-12`, the `roles` it is for, `since` when, in the
    app's zone, and `what` to do, one sentence, or for an inbox item, its subject."""

    source: str
    key: str
    roles: tuple[str, ...]
    since: datetime
    what: str


class NeedsYou(tuple[NeedsYouItem, ...]):
    """What needs the caller, as a query or a view sees it: its items, oldest first, at most
    100, `more`, how many more there are past them, and `not_kept`, how many were dropped past
    the most an app keeps, and not kept."""

    more: int
    not_kept: int

    def __new__(cls, items: Iterable[NeedsYouItem] = (), more: int = 0, not_kept: int = 0) -> Self:
        listed = super().__new__(cls, items)
        listed.more, listed.not_kept = more, not_kept
        return listed


@dataclass(frozen=True)
class EffectItem:
    """An effect, as a query or a view sees it: the `effect` that asked for it, its `key`, such
    as `tell_customer:d-7`, the `arguments` it was asked with, its `status`, one of waiting,
    claimed, done, failed or ambiguous, `asked` when, `since` when its status began, such as
    when it was reported done, and while it is claimed, `until` when, all in the app's zone,
    and what its report said: a done one's `result`, or a failed one's `reason`."""

    effect: str
    key: str
    arguments: Mapping[str, Any]
    status: str
    asked: datetime
    since: datetime
    until: datetime | None = None
    result: Any = None
    reason: str | None = None


class InboxItem(BaseModel):
    """An item of the app's inbox, as its kind's handler takes it: its `key`, such as
    `ticket:i-41`, its `kind`, the `source` it came from and its `id` there, its `subject`,
    `text` and `fields`, the names of its `files`, and when it was `added`, in the app's zone."""

    model_config = ConfigDict(frozen=True, extra="forbid")

    key: str
    kind: str
    source: str
    id: str
    subject: str
    text: str
    fields: dict[str, Any]
    files: list[str]
    added: AwareDatetime


# What Cliquet shows a query or a view of its own, as attributes of `QueryContext`, sorted. It
# builds each only for a function whose code reads it, as the manifest's `reads` lists them.
SHOWN = ("claims", "effects", "needs_you")


def reads_of(manifest: Mapping[str, Any], entry: Mapping[str, Any]) -> tuple[str, ...]:
    """What a query's or a view's manifest `entry` reads of `SHOWN`: all of them in a manifest
    without `reads_listed`, written before entries listed what they read."""
    if manifest.get("reads_listed") is not True:
        return SHOWN
    return tuple(entry.get("reads", ()))


class NotRead(Exception):
    """A query or a view read an attribute of `ctx` that Cliquet didn't build for it, as its
    code didn't seem to read it. Never an `AttributeError`, which `getattr` with a default
    would hide behind an empty value."""


@dataclass(frozen=True)
class QueryContext:
    """Given to a query, and to a view. It runs on the current state, read-only.

    `claims` maps each live key of the app's claims to its `Claim`: empty in an app that
    declares no kind of claim. The app decides, by role, what to show of them. `needs_you` holds
    what needs the caller (`NeedsYou`): empty in an app whose actions complete nothing and that
    has no effect and no inbox. `effects` holds the effects the caller may see (`EffectItem`): the
    oldest 100 not done, oldest first, then the latest 100 done, newest first; empty in an app
    with no effect.

    Cliquet builds each of them only for a function whose code reads it, or that calls a
    function of the app's module that does. Reading one it didn't build raises `NotRead`."""

    caller: Caller
    now: datetime
    claims: Mapping[str, Claim] = field(default_factory=dict)
    needs_you: NeedsYou = field(default_factory=NeedsYou)
    effects: tuple[EffectItem, ...] = ()
    # Those of `SHOWN` not built, by the function the context is for, such as `query rooms`.
    _unbuilt: frozenset[str] = field(default=frozenset(), repr=False)
    _function: str = field(default="", repr=False, compare=False)

    def __post_init__(self) -> None:
        _require_aware(self.now)

    # The dataclass's own `__repr__` and `__eq__` would read every field, and fail on one not
    # built: these read them as they are.
    def __repr__(self) -> str:
        unbuilt = object.__getattribute__(self, "_unbuilt")
        shown = ", ".join(
            f"{one.name}=<not built>"
            if one.name in unbuilt
            else f"{one.name}={object.__getattribute__(self, one.name)!r}"
            for one in fields(self)
            if one.repr
        )
        return f"QueryContext({shown})"

    def __eq__(self, other: object) -> bool:
        if other.__class__ is not self.__class__:
            return NotImplemented
        return all(
            object.__getattribute__(self, one.name) == object.__getattribute__(other, one.name)
            for one in fields(self)
            if one.compare
        )

    # Hidden from type checkers, which would read any attribute through it, a typo too.
    if not TYPE_CHECKING:

        def __getattribute__(self, name: str) -> Any:
            if name in SHOWN and name in object.__getattribute__(self, "_unbuilt"):
                function = object.__getattribute__(self, "_function")
                raise NotRead(
                    f"the {function} read ctx.{name}, which Cliquet builds only for a function "
                    f"whose code reads it. Read ctx.{name} in the function's own code, or in a "
                    "function of the app's module that it calls."
                )
            return object.__getattribute__(self, name)


@dataclass(frozen=True)
class InvariantContext:
    """Given to an invariant. It runs on the state after a change.

    `before` is a folder holding the app's files as they were before the change.
    `action` names the action that made the change. What Cliquet does itself has a name no
    action can have: `app_revert` for an undo, `app_publish` for a new version's migration,
    `app_check` for a check of the data that changes nothing, where `before` is the data
    itself, and `app_change` for `world.change` in a test.
    """

    caller: Caller
    before: Path
    action: str
