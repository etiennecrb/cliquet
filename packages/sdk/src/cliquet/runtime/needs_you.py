"""What needs someone: the keys claims dropped, the effects nobody finished, and the inbox
items left waiting.

`WhatNeedsYou` lists it for a caller of a running app. `count_needs_you` and `role_work` read
the same from an app's files and its manifest alone, so they start nothing.
"""

from collections.abc import Callable, Collection, Iterable, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache
from pathlib import Path
from typing import Any

from cliquet import claim_rules
from cliquet import claims as cl
from cliquet import dropped as dr
from cliquet import effects as fx
from cliquet import inbox as ib
from cliquet import transactions as tx
from cliquet.context import Caller
from cliquet.errors import Denied
from cliquet.store import GitStore
from cliquet.tools import (
    CLIQUET,
    EFFECT_DONE,
    EFFECT_FAILED,
    INBOX,
    NEEDS_YOU_LIMIT,
    NEEDS_YOU_MOST,
    TAKE_CLAIM,
)
from cliquet.worker import InvalidArguments

from .declared import claimable_roles, completed_claimables, effect_key, shown_claimables
from .effects import Effects, effect_since, needing_effects
from .items import Items
from .served import ServedApp

# How much of an inbox item's text what needs you lists, when it has no subject.
NEEDS_YOU_WHAT = 100
# What a dropped item's `what` says of how its claim ended, by how it ended.
_DROPPED_HOW = {
    cl.RELEASED: "its claim was released",
    cl.EXPIRED: "its claim expired",
    cl.TRANSACTION_ENDED: "its claim ended with its transaction",
    cl.RELEASED_BY_OWNER: "the app's owner released its claim",
}


class WhatNeedsYou:
    """What needs the callers of one app."""

    def __init__(self, app: ServedApp, effects: Effects, items: Items) -> None:
        self.app, self.effects, self.items = app, effects, items

    def listing(
        self, caller: Caller, now: datetime | None = None, limit: int = NEEDS_YOU_LIMIT
    ) -> dict[str, Any]:
        """What needs the caller, at `now`, by default the clock's: the keys claims dropped
        before they were completed, of the claimables this version completes, the effects
        waiting, failed or ambiguous (`_effect_entry`), and the inbox items waiting past their
        kind's wait (`_items_needing`), oldest first, at most `limit`, itself at most
        `NEEDS_YOU_MOST`. The owner sees every item, and anyone else those of the claimables,
        effects and kinds of item their role may claim. Each item has its `source`, `key`,
        `roles`, `since` and `what` to do. `more` counts the items past `limit`, and `not_kept`
        those dropped past the most an app keeps.

        It takes no lock and writes nothing: a claim that ended but isn't swept yet counts as
        the next sweep keeps it. It runs no app code."""
        self.app.authorize(caller, None, "what needs you")
        at = now or self.app.now()
        shown = self._claimables(caller)
        pending, counted = _unswept_drops(self.app.claims, at)
        found = _dropped_items(self.app.claims.dropped, shown, pending)
        dropped = ((item.since_time(), item.key, item) for item in found.values())
        effects = (
            (effect_since(state, status, self.app.claims), state.key, (state, status))
            for state, status in self._effects_needing(caller, at)
        )
        # An item a claim dropped is listed once, as dropped.
        waiting = (
            (item.since, item.key, item)
            for item in self._items_needing(caller, at, _dropped(self.app.claims, at))
        )
        items = sorted([*dropped, *effects, *waiting], key=lambda item: item[:2])
        limit = max(1, min(limit, NEEDS_YOU_MOST))
        return {
            "items": [
                self._dropped_entry(item)
                if isinstance(item, dr.Item)
                else self._item_entry(item)
                if isinstance(item, ib.Item)
                else self._effect_entry(*item, since)
                for since, _, item in items[:limit]
            ],
            "more": max(0, len(items) - limit),
            "not_kept": _not_kept(self.app.claims, shown, counted),
        }

    def count(self, caller: Caller, now: datetime | None = None) -> int:
        """How many items `listing` has for the caller, with those not kept, opening none of
        them. It takes no lock and writes nothing."""
        self.app.authorize(caller, None, "what needs you")
        at = now or self.app.now()
        effects = len(self._effects_needing(caller, at))
        items = len(self._items_needing(caller, at, _dropped(self.app.claims, at)))
        return _count(self.app.claims, self._claimables(caller), at) + effects + items

    def _items_needing(
        self, caller: Caller, now: datetime, dropped: Callable[[str], bool]
    ) -> list[ib.Item]:
        """The inbox items that need the caller at `now`, of the kinds their role handles, or
        any for the owner (`_needing_items`), but those `dropped` lists, which a claim
        dropped."""
        if not self.app.declared.item_kinds:
            return []
        kinds = {name: self.app.declared.item_kinds[name] for name in self.items.kinds(caller)}
        return _needing_items(self.app.inbox, kinds, self.app.claims, now, dropped)

    def _item_entry(self, item: ib.Item) -> dict[str, Any]:
        """An inbox item as `listing` lists it: `since` it began to wait, in the app's own zone,
        as a query's `ctx.now`, and `what` it is, its subject, or its text's start."""
        what = item.subject or item.text[:NEEDS_YOU_WHAT] or f"{item.source} {item.id}"
        return {
            "source": INBOX,
            "key": item.key,
            "roles": list(self.app.declared.item_kinds[item.kind]["roles"]),
            "since": self.app.zoned(item.since),
            "what": what,
        }

    def _effects_needing(self, caller: Caller, now: datetime) -> list[tuple[fx.State, str]]:
        """The effects that need the caller at `now`, each with its status, as `listing` lists
        them (`needing_effects`)."""
        if not self.app.declared.effects:
            return []
        return needing_effects(self.effects.visible(caller, done=False), self.app.claims.holds, now)

    def _effect_entry(self, state: fx.State, status: str, since: datetime) -> dict[str, Any]:
        """An effect as `listing` lists it, `since` its status began: its times in the app's own
        zone, as a query's `ctx.now`."""
        when = since.astimezone(self.app.zone).isoformat(timespec="seconds")
        key = state.key
        what = {
            fx.WAITING: f"{key} was asked for at {when}, and nobody performs it: claim it with "
            f"{CLIQUET}.{TAKE_CLAIM}, perform it, then report it, or undo the change that "
            "asked for it.",
            fx.FAILED: f"{key} was reported failed at {when}: {state.reason}. Claim it again "
            f"with {CLIQUET}.{TAKE_CLAIM} to perform it, or undo the change that asked for it.",
            fx.AMBIGUOUS: f"{key}'s claim ended at {when} without a report, so it may have gone "
            f"out: check whether it was performed, then report it with "
            f'{CLIQUET}.{EFFECT_DONE}(key="{key}") or {CLIQUET}.{EFFECT_FAILED}(key="{key}").',
        }[status]
        roles = claimable_roles(
            self.app.declared.claimables, state.effect, self.app.manifest["roles"]
        )
        return {"source": "effect", "key": key, "roles": roles, "since": when, "what": what}

    def dismiss(self, caller: Caller, key: object) -> bool:
        """Forget a dropped item, by its key, for work nothing can complete, and the count of
        its claimable's items dropped and not kept, which the owner read beside it: answer
        whether either was there. Only the app's owner may: anyone else raises `Denied`. An
        item of a claimable this version doesn't complete is hidden, and stays.

        An effect's item is hidden, until its status changes: the effect stays as it is. So is
        an inbox item listed, or whose claim dropped it, waiting and claimed by nobody, past its
        kind's wait or not: until it is claimed or its status changes, and the key a claim
        dropped of it is forgotten."""
        self.app.authorize(caller, None, "what needs you")
        if not self.app.is_owner(caller):
            raise Denied("Only the app's owner may dismiss what needs you.")
        if not isinstance(key, str):
            raise InvalidArguments("key must be the key of an item, such as investigation:r-12.")
        if fx.effect_of(key) in self.app.declared.effects:
            with self.app.locked() as now:
                state = self.app.outbox.load(key)
                if state is None or not needing_effects([state], self.app.claims.holds, now):
                    return False
                state.dismissed = True
                self.app.outbox.save(state)
                return True
        spec = self.items.kind_of(key)
        if spec is not None:
            with self.app.locked() as now:
                self.app.claims.sweep(now)
                dropped = self.app.claims.dropped.remove(key, dismissed=True)
                # An item what needs you lists now, or whose dropped key it listed, which
                # would list it again once its wait has passed.
                kind = {**spec, "wait_minutes": 0} if dropped else spec
                kinds = {spec["name"]: kind}
                listed = _needing_items(
                    self.app.inbox, kinds, self.app.claims, now, lambda _: False
                )
                needing = any(item.key == key for item in listed)
                return (needing and self.app.inbox.dismiss(key)) or dropped
        if dr.claimable_of(key) not in self.app.declared.completes:
            return False
        with self.app.locked() as now:
            # A claim that ended but isn't swept would drop it again.
            self.app.claims.sweep(now)
            return self.app.claims.dropped.remove(key, dismissed=True)

    def _claimables(self, caller: Caller) -> set[str]:
        """The claimables whose dropped items the caller sees (`shown_claimables`)."""
        every = self.app.is_owner(caller) or not self.app.manifest["roles"]
        return shown_claimables(
            self.app.declared.completes,
            self.app.declared.claimables,
            self.app.manifest["roles"],
            every,
            [caller.role],
        )

    def _dropped_entry(self, item: dr.Item) -> dict[str, Any]:
        """A dropped item as `listing` lists it: its times in the app's own zone, as a query's
        `ctx.now`."""
        when = item.since_time().astimezone(self.app.zone).isoformat(timespec="seconds")
        how = _DROPPED_HOW.get(item.how, "its claim ended")
        roles = claimable_roles(
            self.app.declared.claimables, item.claimable, self.app.manifest["roles"]
        )
        return {
            "source": "claim",
            "key": item.key,
            "roles": roles,
            "since": when,
            "what": f"{item.key} was dropped at {when}, when {how}, before it was completed: "
            "claim it again, or complete it.",
        }


@dataclass(frozen=True)
class _AppFiles:
    """What an app's files say of its claims, effects and inbox, as its live version's
    manifest reads them, with no app code: what `count_needs_you` and `role_work` read."""

    manifest: Mapping[str, Any]
    git_dir: Path
    # The actions that are effects, and the inbox's kinds by name, with their spec.
    effects: set[str]
    inbox: dict[str, Mapping[str, Any]]
    # The claimables by name, with their spec, and those whose keys a claim drops when it
    # ends: those some action completes, but an effect's.
    kinds: dict[str, Mapping[str, Any]]
    drops: frozenset[str]
    claims: cl.Claims

    def shown(self, every: bool, roles: Collection[str | None]) -> set[str]:
        """The claimables whose dropped items a caller sees (`shown_claimables`)."""
        return shown_claimables(self.drops, self.kinds, self.manifest["roles"], every, roles)

    def handled(self, every: bool, roles: Collection[str | None]) -> dict[str, Mapping[str, Any]]:
        """The inbox's kinds a caller handles: `every` one, or those one of `roles` does."""
        return {
            name: spec
            for name, spec in self.inbox.items()
            if every or set(roles) & {*spec["roles"]}
        }

    def needing_effects(
        self, every: bool, roles: Collection[str | None], now: datetime
    ) -> list[tuple[fx.State, str]]:
        """The effects a caller sees that need someone at `now` (`needing_effects`)."""
        # An effect is seen by its claimable's roles, as a dropped item.
        seen = shown_claimables(self.effects, self.kinds, self.manifest["roles"], every, roles)
        states = fx.Outbox(self.git_dir).open(seen)
        return needing_effects(states, self.claims.holds, now)


def _app_files(manifest: Mapping[str, Any], data_dir: Path, git_dir: Path) -> _AppFiles | None:
    """What an app's files say of its claims, effects and inbox: those of its repository,
    `git_dir`, beside its data, in `data_dir`, as its live version's `manifest` reads them.
    None for an app whose actions complete nothing, with no effect and no inbox."""
    completes = frozenset(one for spec in manifest["actions"] for one in completed_claimables(spec))
    effects = {spec["name"] for spec in manifest["actions"] if effect_key(spec)}
    inbox = {spec["name"]: spec for spec in manifest.get("inbox", [])}
    if not completes and not effects and not inbox:
        return None

    @cache
    def transactions() -> tx.Transactions:
        # Only a claim taken in a transaction asks when it ended, so the store opens only then.
        return tx.Transactions(GitStore(data_dir), "")

    kinds = {one["name"]: one for one in manifest.get("claimables", [])}
    # An effect's claimable drops nothing: its outbox lists it (`Declared.drops`).
    drops = completes - {name for name, kind in kinds.items() if kind.get("once")}
    claims = cl.Claims(git_dir, lambda one, at: transactions().ended_at(one, at), drops)
    return _AppFiles(manifest, git_dir, effects, inbox, kinds, drops, claims)


def count_needs_you(
    manifest: Mapping[str, Any],
    data_dir: Path,
    git_dir: Path,
    *,
    owner: bool,
    roles: Collection[str],
    now: datetime,
) -> int | None:
    """How many items what needs you has for the app's owner, or for a member holding `roles`,
    as `Runtime.needs_you_count` counts them, from the app's files alone: those of its
    repository, `git_dir`, beside its data, in `data_dir`, as its live version's `manifest`
    reads them. So it runs no app code, and starts nothing. None for an app whose actions
    complete nothing, with no effect and no inbox, which has no such list. It takes no lock and
    writes nothing."""
    app = _app_files(manifest, data_dir, git_dir)
    if app is None:
        return None
    every = owner or not manifest["roles"]
    claims = app.claims
    effects = app.needing_effects(every, roles, now)
    # An inbox item is seen by its kind's roles.
    items = _needing_items(
        ib.Inbox(git_dir), app.handled(every, roles), claims, now, _dropped(claims, now)
    )
    return _count(claims, app.shown(every, roles), now) + len(effects) + len(items)


def role_work(
    manifest: Mapping[str, Any],
    data_dir: Path,
    git_dir: Path,
    *,
    role: str | None,
    now: datetime,
) -> frozenset[str]:
    """The keys of the work a runner of `role` could take at `now`, read from the app's files
    alone as `count_needs_you` reads them: so it runs no app code, takes no lock and writes
    nothing. `role` is None only for an app that declares no roles, whose work is all of it;
    a role the app doesn't declare has none.

    The work is held by no live claim, and not dismissed by the owner: the inbox items
    waiting and due, at once rather than past their kind's wait, of the kinds `role` handles;
    the effects waiting, failed or ambiguous whose claimable `role` may claim; and the keys a
    claim dropped when it ended, neither completed nor dismissed since, of the claimables
    `role` may claim. Those dropped past the most an app keeps have no key, and aren't in it.
    """
    app = _app_files(manifest, data_dir, git_dir)
    if app is None:
        return frozenset()
    every = role is None and not manifest["roles"]
    roles = [role]
    claims = app.claims
    # Work from its first minute, not past its kind's wait as what needs you lists it.
    kinds = {name: {**spec, "wait_minutes": 0} for name, spec in app.handled(every, roles).items()}
    items = _needing_items(ib.Inbox(git_dir), kinds, claims, now, lambda _: False)
    effects = app.needing_effects(every, roles, now)
    pending = _unswept_drops(claims, now)[0]
    dropped = _dropped_items(claims.dropped, app.shown(every, roles), pending)
    held = {key for record in claims.live(now) for key in record.keys}
    keys = {item.key for item in items} | {state.key for state, _ in effects} | set(dropped)
    return frozenset(keys - held)


def _needing_items(
    inbox: ib.Inbox,
    kinds: Mapping[str, Mapping[str, Any]],
    claims: cl.Claims,
    now: datetime,
    dropped: Callable[[str], bool],
) -> list[ib.Item]:
    """The items of `kinds`, by name with their spec, that need someone at `now`: due,
    waiting longer than their kind's wait, held by no live claim, not dismissed, and not
    among those `dropped` lists, which a claim dropped and needs you lists as such."""
    held = {key for record in claims.live(now) for key in record.keys}
    return [
        item
        for name, spec in kinds.items()
        for item in inbox.waiting([name], now)
        if item.since <= now - timedelta(minutes=spec["wait_minutes"])
        and item.key not in held
        and not item.dismissed
        and not dropped(item.key)
    ]


def _dropped(claims: cl.Claims, now: datetime) -> Callable[[str], bool]:
    """Whether a key is among the items claims dropped at `now`, kept or not swept yet."""
    pending = {item.key for item in _unswept_drops(claims, now)[0]}
    return lambda key: key in pending or claims.dropped.has(key)


def _count(claims: cl.Claims, shown: set[str], now: datetime) -> int:
    """How many items of the `shown` claimables need someone at `now`, with those not kept,
    opening none of them."""
    store = claims.dropped
    pending, counted = _unswept_drops(claims, now)
    new = {item.key for item in pending if item.claimable in shown and not store.has(item.key)}
    return store.count(shown) + len(new) + _not_kept(claims, shown, counted)


def _dropped_items(
    store: dr.Dropped, shown: set[str], pending: Iterable[dr.Item]
) -> dict[str, dr.Item]:
    """The items of the `shown` claimables that claims dropped, by key: those `store` keeps,
    and those `pending`, which the next sweep keeps (`_unswept_drops`), each with the earlier
    of its two times. Those past the most an app keeps have no key, and aren't in it."""
    found = {item.key: item for item in store.items(shown)}
    for item in pending:
        kept = found.get(item.key)
        if item.claimable in shown and (kept is None or item.since_time() < kept.since_time()):
            found[item.key] = item
    return found


def _unswept_drops(claims: cl.Claims, now: datetime) -> tuple[list[dr.Item], list[str]]:
    """What the claims that ended by `now` but aren't swept yet drop, as the next sweep keeps
    it: the items it keeps, a key kept already included, and the claimable of each it only
    counts, past the most an app keeps."""
    store = claims.dropped
    total = store.total()
    new: set[str] = set()
    kept: list[dr.Item] = []
    counted: list[str] = []
    for record in claims.ended_unswept(now):
        since = record.ended_at or record.until
        for key in record.dropped(claims.completes):
            claimable = dr.claimable_of(key)
            if claimable is None:
                continue
            item = dr.Item(key, claimable, record.ended or cl.EXPIRED, since)
            if key in new or store.has(key):
                kept.append(item)
            elif total >= claim_rules.MAX_DROPPED:
                counted.append(claimable)
            else:
                total += 1
                new.add(key)
                kept.append(item)
    return kept, counted


def _not_kept(claims: cl.Claims, shown: set[str], counted: list[str]) -> int:
    """How many items of the `shown` claimables were dropped and not kept, with those the
    next sweep only counts."""
    counts = claims.dropped.not_kept()
    return sum(counts.get(name, 0) for name in shown) + sum(1 for name in counted if name in shown)
