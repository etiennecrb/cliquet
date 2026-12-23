"""What needs someone: the keys claims dropped, the effects nobody finished, and the inbox
items left waiting.

`WhatNeedsYou` lists it for a caller of a running app. `count_needs_you` and `role_work` read
the same from an app's files and its manifest alone, so they start nothing.
"""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime, timedelta
from functools import cache, partial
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
from cliquet.outcomes import InvalidArguments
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


class _Drops:
    """What claims dropped by `now`: the items the app keeps, and those of the claims that ended
    but aren't swept yet, as the next sweep keeps them. It writes nothing."""

    def __init__(self, claims: cl.Claims, now: datetime) -> None:
        self._kept = claims.dropped
        # What the next sweep keeps, a key kept already included, and the claimable of each key
        # it only counts, past the most an app keeps.
        self._pending: list[dr.Item] = []
        self._counted: list[str] = []
        total = self._kept.total()
        new: set[str] = set()
        for record in claims.ended_unswept(now):
            since = record.ended_at or record.until
            for key in record.dropped(claims.completes):
                claimable = claim_rules.key_kind(key)
                if claimable is None:
                    continue
                item = dr.Item(key, claimable, record.ended or cl.EXPIRED, since)
                if key in new or self._kept.has(key):
                    self._pending.append(item)
                elif total >= claim_rules.MAX_DROPPED:
                    self._counted.append(claimable)
                else:
                    total += 1
                    new.add(key)
                    self._pending.append(item)
        self._pending_keys = {item.key for item in self._pending}

    def has(self, key: str) -> bool:
        """Whether a claim dropped `key`."""
        return key in self._pending_keys or self._kept.has(key)

    def items(self, shown: set[str]) -> list[dr.Item]:
        """The items of the `shown` claimables, one for each key, with the earlier of its times.
        Those past the most an app keeps have no key, and aren't in it."""
        found = {item.key: item for item in self._kept.items(shown)}
        for item in self._pending:
            kept = found.get(item.key)
            if item.claimable in shown and (kept is None or item.since_time() < kept.since_time()):
                found[item.key] = item
        return list(found.values())

    def not_kept(self, shown: set[str]) -> int:
        """How many items of the `shown` claimables were dropped past the most an app keeps."""
        counts = self._kept.not_kept()
        return sum(counts.get(name, 0) for name in shown) + sum(
            1 for name in self._counted if name in shown
        )

    def count(self, shown: set[str]) -> int:
        """How many items of the `shown` claimables were dropped, with those not kept, opening
        none of them."""
        new = {
            item.key
            for item in self._pending
            if item.claimable in shown and not self._kept.has(item.key)
        }
        return self._kept.count(shown) + len(new) + self.not_kept(shown)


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
        drops = _Drops(self.app.claims, at)
        # Each with since when and its key, which put it in order, and what lists it.
        found: list[tuple[datetime, str, Callable[[], dict[str, Any]]]] = []
        for item in drops.items(shown):
            found.append((item.since_time(), item.key, partial(self._dropped_entry, item)))
        for state, status in self._effects_needing(caller, at):
            since = effect_since(state, status, self.app.claims)
            found.append((since, state.key, partial(self._effect_entry, state, status, since)))
        for waiting in self._items_needing(caller, at, drops):
            found.append((waiting.since, waiting.key, partial(self._item_entry, waiting)))
        found.sort(key=lambda one: one[:2])
        limit = max(1, min(limit, NEEDS_YOU_MOST))
        return {
            "items": [entry() for _, _, entry in found[:limit]],
            "more": max(0, len(found) - limit),
            "not_kept": drops.not_kept(shown),
        }

    def count(self, caller: Caller, now: datetime | None = None) -> int:
        """How many items `listing` has for the caller, with those not kept, opening none of
        them. It takes no lock and writes nothing."""
        self.app.authorize(caller, None, "what needs you")
        at = now or self.app.now()
        drops = _Drops(self.app.claims, at)
        effects = self._effects_needing(caller, at)
        items = self._items_needing(caller, at, drops)
        return drops.count(self._claimables(caller)) + len(effects) + len(items)

    def _items_needing(self, caller: Caller, now: datetime, drops: _Drops) -> list[ib.Item]:
        """The inbox items that need the caller at `now`, of the kinds their role handles, or
        any for the owner (`_needing_items`), but those of `drops`, listed as dropped."""
        if not self.app.declared.item_kinds:
            return []
        kinds = {name: self.app.declared.item_kinds[name] for name in self.items.kinds(caller)}
        return _needing_items(self.app.inbox, kinds, self.app.claims, now, drops)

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
        when, key = self.app.zoned(since), state.key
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
        roles = self._roles(state.effect)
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
        if claim_rules.key_kind(key) in self.app.declared.effects:
            return self._dismiss_effect(key)
        kind = self.items.kind_of(key)
        if kind is not None:
            return self._dismiss_item(key, kind)
        if claim_rules.key_kind(key) not in self.app.declared.completes:
            return False
        with self.app.locked() as now:
            return self._forget_dropped(key, now)

    def _dismiss_effect(self, key: str) -> bool:
        """Hide the effect of `key` until its status changes, and answer whether it was listed."""
        with self.app.locked() as now:
            state = self.app.outbox.load(key)
            if state is None or not needing_effects([state], self.app.claims.holds, now):
                return False
            state.dismissed = True
            self.app.outbox.save(state)
            return True

    def _dismiss_item(self, key: str, kind: Mapping[str, Any]) -> bool:
        """Hide the inbox item of `key`, of `kind`, until it is claimed or its status changes,
        and forget the key a claim dropped of it. Answers whether either was listed."""
        with self.app.locked() as now:
            dropped = self._forget_dropped(key, now)
            # An item listed now, or whose dropped key was, which would be listed again once
            # its wait has passed.
            kinds = {kind["name"]: _at_once(kind) if dropped else kind}
            needing = _needing_items(self.app.inbox, kinds, self.app.claims, now)
            hidden = any(item.key == key for item in needing) and self.app.inbox.dismiss(key)
            return hidden or dropped

    def _forget_dropped(self, key: str, now: datetime) -> bool:
        """Forget the key a claim dropped, under the write lock, and answer whether one had."""
        # A claim that ended but isn't swept would drop it again.
        self.app.claims.sweep(now)
        return self.app.claims.dropped.remove(key, dismissed=True)

    def _roles(self, claimable: str) -> list[str]:
        """The roles that may claim a key of this claimable."""
        return claimable_roles(self.app.declared.claimables, claimable, self.app.manifest["roles"])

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
        when = self.app.zoned(item.since_time())
        how = _DROPPED_HOW.get(item.how, "its claim ended")
        return {
            "source": "claim",
            "key": item.key,
            "roles": self._roles(item.claimable),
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
    drops = _Drops(app.claims, now)
    effects = app.needing_effects(every, roles, now)
    # An inbox item is seen by its kind's roles.
    items = _needing_items(ib.Inbox(git_dir), app.handled(every, roles), app.claims, now, drops)
    return drops.count(app.shown(every, roles)) + len(effects) + len(items)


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
    # Work from its first minute, not past its kind's wait as what needs you lists it.
    kinds = {name: _at_once(kind) for name, kind in app.handled(every, roles).items()}
    items = _needing_items(ib.Inbox(git_dir), kinds, app.claims, now)
    effects = app.needing_effects(every, roles, now)
    dropped = _Drops(app.claims, now).items(app.shown(every, roles))
    keys = {
        *(item.key for item in items),
        *(state.key for state, _ in effects),
        *(item.key for item in dropped),
    }
    return frozenset(keys - cl.by_key(app.claims.live(now)).keys())


def _at_once(kind: Mapping[str, Any]) -> Mapping[str, Any]:
    """A kind of inbox item whose items need someone as soon as they wait."""
    return {**kind, "wait_minutes": 0}


def _needing_items(
    inbox: ib.Inbox,
    kinds: Mapping[str, Mapping[str, Any]],
    claims: cl.Claims,
    now: datetime,
    drops: _Drops | None = None,
) -> list[ib.Item]:
    """The items of `kinds`, by name with their spec, that need someone at `now`: due,
    waiting longer than their kind's wait, held by no live claim, not dismissed, and not
    among `drops`: an item a claim dropped is listed once, as dropped."""
    held = cl.by_key(claims.live(now))
    return [
        item
        for name, kind in kinds.items()
        for item in inbox.waiting([name], now)
        if item.since <= now - timedelta(minutes=kind["wait_minutes"])
        and item.key not in held
        and not item.dismissed
        and not (drops is not None and drops.has(item.key))
    ]
