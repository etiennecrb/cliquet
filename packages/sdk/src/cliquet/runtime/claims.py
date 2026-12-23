"""How callers take, renew and release claims, and what a claim lets a change do.

The claims themselves, their records and when each ends, are `cliquet.claims`.
"""

from collections.abc import Callable, Collection, Mapping
from datetime import datetime, timedelta
from typing import Any

from cliquet import claim_rules
from cliquet import claims as cl
from cliquet import effects as fx
from cliquet.context import Caller, Claim
from cliquet.errors import Denied
from cliquet.outcomes import InvalidArguments, Refusal
from cliquet.tools import RELEASE_CLAIM
from cliquet.tools import TRANSACTION as TRANSACTION_ARGUMENT
from cliquet.words import listed

from .call_keys import Claiming, Reliance
from .effects import Effects, unclaimable_effect
from .given import sent_trailers
from .items import Items
from .served import ServedApp

# Why a claim calls of an open transaction relied on isn't released.
RELIED_IN_TRANSACTION = (
    "Calls of your open transaction {transaction} relied on claim {claim}, so it wasn't "
    "released: its commit would keep nothing without it. Commit or roll back {transaction} "
    "first, then release it."
)
# Why a program kept as one change can't release a claim its change relies on.
RELIED_FIRST = (
    "This program changed data under claim {claim}, which is kept only when it ends, so "
    "{name} wasn't called: the change would be kept with no claim. Release it in a program of "
    "its own, once this one is kept."
)


class CallerClaims:
    """The claims of one app, as its callers take them and its changes rely on them."""

    def __init__(self, app: ServedApp, effects: Effects, items: Items) -> None:
        self.app, self.effects, self.items = app, effects, items

    def take(
        self,
        caller: Caller,
        keys: object,
        minutes: object = None,
        *,
        token_name: str | None = None,
        request_id: str | None = None,
        transaction: str | None = None,
    ) -> cl.Record | Refusal:
        """Claim every key, each `<kind>:<value>` of a kind the caller's role may claim, for
        `minutes`, by default the kinds' own length: all of them, or none. It reads no data.

        A key another live claim holds refuses, saying until when, and naming the holder only to
        the app's owner. So does a claim past the app's live claims. A program run again with its
        `request_id` gets back the live claim it took on the same keys. With a `transaction`, the
        caller's open one, the claim ends when the transaction does. `token_name` is the name of
        the caller's token, which the owner and `live` show.

        An effect's key is claimed alone, outside any transaction, and only once its effect is
        waiting or failed: one never asked, done or ambiguous is refused (`unclaimable_effect`).
        An inbox item's key is claimed only while its item is due and waiting: one there isn't,
        or not due yet, and one done are refused (`Items.unclaimable`).

        Raises `InvalidArguments` for keys or minutes of the wrong form, and `Denied` for a
        kind the caller's role may not claim.
        """
        self.app.authorize(caller, None, "claims")
        # The request id's form, checked as a write checks it.
        sent_trailers(request_id, None, None)
        wanted = self._keys(caller, keys)
        length = self._length(wanted, minutes)
        effect = self._effect(wanted, transaction)
        with self.app.locked() as now:
            if transaction is not None:
                transaction = self.app.transactions.open(caller.id, transaction, now).id
            state = None if effect is None else self.app.outbox.asked(self.app.store, effect)
            if effect is not None:
                refused = unclaimable_effect(effect, state, self.app.claims.holds, now)
                if refused is not None:
                    return refused
            for key in wanted:
                refused = self.items.unclaimable(key, now)
                if refused is not None:
                    return refused
            record = self.app.claims.take(
                wanted,
                now + length,
                now,
                caller=caller.id,
                token_id=caller.token_id,
                token_name=token_name,
                role=caller.role,
                request_id=request_id,
                transaction=transaction,
                owner=self.app.is_owner(caller),
            )
            if not isinstance(record, cl.Record):
                return record
            # Claimed, an item dismissed from what needs you is no longer.
            for key in filter(self.items.kind_of, wanted):
                self.app.inbox.dismiss(key, False)
            if state is not None and state.claim != record.id:
                # Claimed again: its state names the claim, once the claim is written.
                state.set(fx.CLAIMED, now, claim=record.id, until=record.until)
                self.app.outbox.save(state)
            return record

    def _effect(self, wanted: list[str], transaction: str | None) -> str | None:
        """The effect's key among those wanted, or None. Raises `InvalidArguments` when it isn't
        claimed alone, or in a transaction."""
        effects = self.app.declared.effects
        effect = next((key for key in wanted if claim_rules.key_kind(key) in effects), None)
        if effect is None:
            return None
        if len(wanted) > 1:
            raise InvalidArguments(
                f"{effect} is an effect's key, which is claimed alone: take one claim per effect."
            )
        if transaction is not None:
            # A claim that ends with its transaction would leave the effect ambiguous.
            raise InvalidArguments(
                f"{effect} is an effect's key, whose claim outlives any transaction: claim it "
                f"without {TRANSACTION_ARGUMENT}."
            )
        return effect

    def renew(self, caller: Caller, claim: object, minutes: object = None) -> cl.Record | Refusal:
        """Make a live claim the caller took, with the same token, end `minutes` from now, by
        default its kinds' length: within the kinds' longest as the app declares them now.

        One of a kind this version of the app no longer declares is refused, and ends on time.
        Raises `NoSuchClaim` for anyone else's, `ClaimEnded` for one that ended, and as `take`
        for minutes or kinds the caller may not claim.
        """
        self.app.authorize(caller, None, "claims")
        with self.app.locked() as now:
            record = self.app.claims.open(caller.id, caller.token_id, claim, now)
            dropped = sorted(
                {key.partition(":")[0] for key in record.keys} - set(self.app.declared.claimables)
            )
            if dropped:
                until = cl.clock(record.until_time(), now)
                return Refusal(
                    message=f"Claim {record.id} can't be renewed: this version of the app no "
                    f"longer declares {listed(dropped)}. It ends at {until}."
                )
            length = self._length(self._keys(caller, record.keys), minutes)
            renewed = self.app.claims.renew(record, now + length)
            for key in renewed.keys:
                # An effect keeps when its claim ends, for when the claim is long forgotten.
                state = self.effects.state(key)
                if state is not None and state.claim == renewed.id:
                    state.until = renewed.until
                    self.app.outbox.save(state)
            return renewed

    def release(
        self,
        caller: Caller,
        claim: object = None,
        key: object = None,
        *,
        relied: Collection[str] = (),
    ) -> cl.Record:
        """End a claim now: by its id, one the caller took with the same token, or, for the
        app's owner, anyone's, by its id or by a `key` it holds. One of `relied`, the claims a
        program kept as one change relies on, raises `Denied`: its change would be kept with
        no claim.

        The taker's release ends it `released`, the owner's of someone else's
        `released_by_owner`. A claim that ended already answers as it ended, and changes
        nothing. Raises `NoSuchClaim` for an id the caller can't release, `Denied` for a key
        from anyone but the owner or for a live claim that calls of the caller's open
        transaction relied on, whose commit would then keep nothing, and `InvalidArguments`
        for a key no live claim holds.
        """
        self.app.authorize(caller, None, "claims")
        if (claim is None) == (key is None):
            raise InvalidArguments("Give the claim's id, or for the app's owner a key it holds.")
        owner = self.app.is_owner(caller)
        if key is not None and not owner:
            raise Denied("Only the app's owner may release a claim by its key: give its id.")
        with self.app.locked() as now:
            if key is not None:
                record = self.app.claims.holder(str(key), now)
                if record is None:
                    raise InvalidArguments(f"No live claim holds {cl.shown(key)}.")
            elif owner:
                record = self.app.claims.find(claim, now)
            else:
                record = self.app.claims.mine(caller.id, caller.token_id, claim, now)
            if record.id in relied:
                raise Denied(RELIED_FIRST.format(claim=record.id, name=RELEASE_CLAIM))
            if record.ended is None:
                self._check_unrelied(caller, record, now)
            mine = record.taken_by(caller.id, caller.token_id)
            return self.app.claims.release(
                record, cl.RELEASED if mine else cl.RELEASED_BY_OWNER, now
            )

    def release_named(
        self, caller: Caller, given: object, relied: Collection[str] = ()
    ) -> cl.Record:
        """End a claim named as a program or an app's endpoint names it: by its id, or, for the
        app's owner, by a key it holds, as `release` does, with `relied`."""
        if cl.is_key(given):
            return self.release(caller, key=given, relied=relied)
        return self.release(caller, given, relied=relied)

    def _check_unrelied(self, caller: Caller, claim: cl.Record, now: datetime) -> None:
        """Raise `Denied` if calls of the caller's open transaction relied on `claim`: its
        commit would keep nothing once the claim ended."""
        for record in self.app.transactions.records.every():
            if (
                record.caller == caller.id
                and claim.id in record.relied()
                and self.app.transactions.ended_at(record.id, now) is None
            ):
                raise Denied(RELIED_IN_TRANSACTION.format(claim=claim.id, transaction=record.id))

    def live(self, caller: Caller, now: datetime | None = None) -> dict[str, Claim]:
        """Each live key at `now`, by default the clock's, with who holds it, until when,
        and whether the caller took it, by the same person with the same token: what a
        query's `ctx.claims` holds. It takes no lock and writes nothing."""
        at = now or self.app.now()
        return {
            key: Claim(
                key,
                record.caller,
                record.token_name,
                record.until_time(),
                record.taken_by(caller.id, caller.token_id),
            )
            for key, record in cl.by_key(self.app.claims.live(at)).items()
        }

    def reliance(
        self,
        caller: Caller,
        claiming: Claiming,
        values: Mapping[str, Any],
        live: list[cl.Record],
        now: datetime,
    ) -> Reliance | Refusal:
        """The `live` claims a call relies on, those it passes that hold the keys its claimed
        arguments' `values` make, and the keys nobody holds, which it may work on too. It is
        refused on a key that a claim it doesn't pass holds, naming the holder only to the
        app's owner, and when it is given a claim that isn't the caller's own and live."""
        keys = claiming.keys(values)
        held = cl.by_key(live)
        owner = self.app.is_owner(caller)
        lines = []
        passed = claiming.passed
        for given in sorted(claiming.given):
            mine = next((r for r in live if r.id == given), None)
            if mine is None or not mine.taken_by(caller.id, caller.token_id):
                # Not one it may pass: what it holds refuses the call as anyone's.
                passed = passed - {given}
                ended = None if mine is not None else self.app.claims.settled(given, now)
                if ended is None or not ended.taken_by(caller.id, caller.token_id):
                    lines.append(f"You have no claim {cl.shown(given)}")
                else:
                    lines.append(cl.ended_phrase(ended, now))
        taken = [key for key in keys if key in held and held[key].id not in passed]
        lines += cl.held_lines(taken, held, now, owner)
        if lines:
            then = (
                "work on something else, or call again once it is free"
                if taken
                else "take a new claim, then call again with its id in claims"
            )
            return Refusal(message=f"{', and '.join(lines)}. Nothing was changed: {then}.")
        reliance = Reliance()
        for key in keys:
            if key in held:
                reliance.relied.setdefault(held[key].id, []).append(key)
            else:
                reliance.unheld.append(key)
        return reliance

    def lost(
        self,
        caller: Caller,
        reliance: Reliance,
        allowed: Callable[[cl.Record], bool],
        now: datetime,
    ) -> str | None:
        """Why calls that changed data no longer may keep it: a claim they relied on no longer
        holds the keys they relied on it for, said with how it ended, or a key nobody held when
        they changed it is held now by a claim not `allowed`. Who holds a key is named only to
        the app's owner. None while neither is so. It takes no lock: give it the time of the
        write lock held."""
        relied, unheld = reliance.relied, reliance.unheld
        if not relied and not unheld:
            return None
        live = {record.id: record for record in self.app.claims.live(now)}
        held = cl.by_key(live.values())
        owner = self.app.is_owner(caller)
        taken = [
            key
            for key in unheld
            if key in held and held[key].id not in relied and not allowed(held[key])
        ]
        if taken:
            lines = cl.held_lines(taken, held, now, owner)
            return f"{', and '.join(lines)}, though nobody held it when the call on it was made."
        for claim, keys in relied.items():
            record = live.get(claim)
            if record is not None and set(keys) <= set(record.keys):
                continue
            ended = self.app.claims.settled(claim, now)
            lines = [f"Claim {claim} ended" if ended is None else cl.ended_phrase(ended, now)]
            lines += cl.held_lines(keys, held, now, owner)
            return f"{', and '.join(lines)}."
        return None

    def _keys(self, caller: Caller, keys: object) -> list[str]:
        """The keys a caller asks to claim, once each, in their order. Raises
        `InvalidArguments` for keys of the wrong form or a kind the app lacks, and `Denied` for
        a kind the caller's role may not claim. To anyone but the owner, a kind the app lacks
        is one they may not claim, so a member isn't told which kinds the app has."""
        example = "such as request:r-12"
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            raise InvalidArguments(f"keys must be a list of keys, each <kind>:<value>, {example}.")
        wanted = list(dict.fromkeys(keys))
        if len(wanted) > claim_rules.MAX_KEYS:
            raise InvalidArguments(
                f"A claim holds at most {claim_rules.MAX_KEYS} keys, and these are {len(wanted)}: "
                "claim fewer at once."
            )
        roles = self.app.manifest["roles"]
        yours = [
            name
            for name, kind in self.app.declared.claimables.items()
            if not roles or caller.role in kind["roles"]
        ]
        for key in wanted:
            kind, colon, value = key.partition(":")
            if not colon or not claim_rules.is_key_value(value):
                raise InvalidArguments(
                    f"{cl.shown(key)} is not a key: write <kind>:<value>, {example}, with a "
                    f"value of {claim_rules.KEY_VALUE_TEXT}."
                )
            if kind in yours:
                continue
            if kind not in self.app.declared.claimables and (
                self.app.is_owner(caller) or not roles
            ):
                known = (
                    listed(list(self.app.declared.claimables))
                    if self.app.declared.claimables
                    else "none"
                )
                raise InvalidArguments(f"This app has no kind {cl.shown(kind)} to claim: {known}.")
            raise Denied(
                f"{cl.shown(kind)} is not a kind you may claim: {listed(yours) or 'none'}."
            )
        return wanted

    def _length(self, keys: list[str], minutes: object) -> timedelta:
        """How long a claim on `keys` lasts: `minutes`, or by default the shortest of their
        kinds' lengths, never more than the shortest of their longest. Raises
        `InvalidArguments` for any other minutes."""
        kinds = [self.app.declared.claimables[key.partition(":")[0]] for key in keys]
        longest = min(kind["max_minutes"] for kind in kinds)
        if minutes is None:
            return timedelta(minutes=min(kind["minutes"] for kind in kinds))
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= longest:
            raise InvalidArguments(
                f"minutes must be a whole number from 1 to {longest}, the longest these keys "
                "may be claimed for."
            )
        return timedelta(minutes=minutes)
