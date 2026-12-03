"""What app functions receive as `ctx`: who is calling, and the time."""

from collections.abc import Iterable, Mapping
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, Self


@dataclass(frozen=True)
class Caller:
    """Who is calling: a person or an agent (`id`), and the role it acts with.

    `role` is None when the app declares no roles. `token_id` names the API token behind the
    call, the same in every app it reaches, and new when a token is made again. It is not the
    token's secret. It is None on the web, with a sign-in, and for what Cliquet does itself.
    """

    id: str
    role: str | None
    token_id: str | None = None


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
    `source`, `claim` for a key a claim dropped before it was completed, or `effect` for an
    effect waiting, failed or ambiguous, its `key`, such as `investigation:r-12`, the `roles`
    it is for, `since` when, in the app's zone, and `what` to do, one sentence."""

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


@dataclass(frozen=True)
class QueryContext:
    """Given to a query, and to a view. It runs on the current state, read-only.

    `claims` maps each live key of the app's claims to its `Claim`: empty in an app that
    declares no kind of claim. The app decides, by role, what to show of them. `needs_you` holds
    what needs the caller (`NeedsYou`): empty in an app whose actions complete nothing and that
    has no effect. `effects` holds the effects the caller may see (`EffectItem`): the oldest 100
    not done, oldest first, then the latest 100 done, newest first; empty in an app with no
    effect."""

    caller: Caller
    now: datetime
    claims: Mapping[str, Claim] = field(default_factory=dict)
    needs_you: NeedsYou = field(default_factory=NeedsYou)
    effects: tuple[EffectItem, ...] = ()

    def __post_init__(self) -> None:
        _require_aware(self.now)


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
