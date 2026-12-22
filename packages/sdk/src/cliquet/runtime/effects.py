"""What callers see of the effects their changes ask for, and what becomes of each.

A change kept on HEAD, a committed transaction or a program kept as one change asks for its
effects, each claimed for whoever performs it, then reported. The outbox (`cliquet.effects`)
keeps the state of each.
"""

import json
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime, timedelta
from typing import Any

from cliquet import claim_rules
from cliquet import claims as cl
from cliquet import effects as fx
from cliquet import transactions as tx
from cliquet.context import Caller
from cliquet.errors import Denied, Refused
from cliquet.limits import size_text
from cliquet.store import Entry
from cliquet.tools import (
    CLIQUET,
    EFFECT_DONE,
    EFFECT_FAILED,
    EFFECTS_LIMIT,
    EFFECTS_MOST,
    TAKE_CLAIM,
    listed,
)
from cliquet.worker import Committed, InvalidArguments, Refusal

from .answers import second
from .call_keys import Asking, Marks
from .declared import claimable_roles
from .served import ServedApp

# What a change kept while another asked for one of its effects is refused with.
ASKED_MEANWHILE = (
    "{keys} {were} asked by another change meanwhile, so nothing was kept: run it again, and "
    "it answers {them} as {it_is} now."
)
# What a change whose effects can't be claimed is refused with.
NO_ROOM = (
    f"This app already holds {claim_rules.MAX_LIVE:,} live claims, the most it may, so the "
    "effects this change asks for couldn't be claimed, and nothing was kept. Release the "
    "claims whose work is done, or wait for some to end, then run it again."
)
# What an undo of a change whose effects may have gone out is refused with.
UNDO_ASKED = (
    "This change asked for {effects}: an effect is undone only while it is waiting, or once it "
    "was reported failed, since what went out can't be taken back. Nothing was undone."
)


class Effects:
    """The effects of one app, as its callers see, ask for, report and undo them."""

    def __init__(self, app: ServedApp) -> None:
        self.app = app

    def settle(self) -> None:
        """Settle the outbox from the history: an effect whose commit was kept but whose state
        was never written is waiting (`Outbox.settle`). Only in an app with effects."""
        if self.app.declared.effects:
            with self.app.locked():
                self.app.outbox.settle(self.app.store)

    def answer(self, state: fx.State, now: datetime, claim: str | None = None) -> dict[str, Any]:
        """An effect as a program's answer lists it: its status at `now`, and while it is
        claimed, until when, with `claim`, the id of its claim, only for the program that took
        it: two runs of one routine share a token, never a claim."""
        status = fx.status(state, self.app.claims.holds, now)
        claimed = status == fx.CLAIMED and state.until is not None
        return {
            "effect": state.effect,
            "key": state.key,
            "arguments": state.arguments,
            "status": status,
            "claim": claim if claimed else None,
            "until": second(state.until) if claimed else None,
        }

    def listing(
        self, caller: Caller, status: object = None, limit: object = EFFECTS_LIMIT
    ) -> list[dict[str, Any]]:
        """The effects the caller may see, newest first, as `details` gives them: every one for
        the app's owner, else those of the effects the caller's role may claim. With `status`,
        only those in it now. At most `limit`, itself at most `EFFECTS_MOST`. It takes no lock
        and writes nothing."""
        self.app.authorize(caller, None, "effects")
        if status is not None and status not in fx.STATUSES:
            raise InvalidArguments(f"status must be one of {listed(list(fx.STATUSES))}.")
        whole = isinstance(limit, int) and not isinstance(limit, bool)
        if not whole or not 1 <= limit <= EFFECTS_MOST:
            raise InvalidArguments(f"limit must be a whole number from 1 to {EFFECTS_MOST}.")
        now = self.app.now()
        found = (
            self.details(state, now) for state in sorted(self.visible(caller), key=_newest_first)
        )
        return [one for one in found if status is None or one["status"] == status][:limit]

    def for_view(self, caller: Caller, now: datetime | None = None) -> list[dict[str, Any]]:
        """The effects a query or a view of the caller's sees, as `details` gives them, with
        `since` when their status began, such as when one was reported done: the oldest
        `EFFECTS_MOST` not done, by when asked, oldest first, then the latest `EFFECTS_MOST`
        done, by when done, newest first. It takes no lock, writes nothing and runs no app
        code."""
        at = now or self.app.now()
        states = self.visible(caller)
        done = [state for state in states if state.status == fx.DONE]
        waiting = [state for state in states if state.status != fx.DONE]
        waiting.sort(key=lambda state: (datetime.fromisoformat(state.asked), state.key))
        done.sort(key=lambda state: (datetime.fromisoformat(state.changed), state.key))
        listed = []
        for state in waiting[:EFFECTS_MOST] + done[::-1][:EFFECTS_MOST]:
            one = self.details(state, at)
            one["since"] = _effect_began(state, one["status"], self.app.claims)
            listed.append(one)
        return listed

    def details(self, state: fx.State, now: datetime) -> dict[str, Any]:
        """An effect as `listing` lists it: as `answer` gives it, without its claim, with when it
        was asked, and what its report said: a done one's `result`, or a failed one's
        `reason`."""
        answer = self.answer(state, now)
        del answer["claim"]
        return {
            **answer,
            "asked": second(state.asked),
            "result": state.result if answer["status"] == fx.DONE else None,
            "reason": state.reason if answer["status"] == fx.FAILED else None,
        }

    def report(
        self,
        caller: Caller,
        status: str,
        claim: object = None,
        key: object = None,
        *,
        result: object = None,
        reason: object = None,
    ) -> dict[str, Any]:
        """Report an effect `done`, with its `result`, or `failed`, with its `reason`, and answer
        it as `details` does.

        By `claim`, the live claim the caller took with the same token, which holds it: done
        completes its key, failed lets it be claimed again, and either ends the claim. By
        `key`, only once it is ambiguous, for anyone its effect's roles may claim, or the
        app's owner, who checked what happened. One another change completed while its claim
        held stays done: its holder's report ends the claim, and a done one keeps its result.

        Raises `NoSuchClaim` or `ClaimEnded` for a claim the caller can't report by, `Denied`
        for an effect the caller may not see, `Refused` for one its status can't take the
        report, and `InvalidArguments` for a result past `MAX_RESULT` or a reason that isn't
        one line within `MAX_REASON`."""
        self.app.authorize(caller, None, "effects")
        if (claim is None) == (key is None):
            raise InvalidArguments(
                "Give the claim the effect's change gave you, or once it is ambiguous, its key."
            )
        result, reason = _checked_report(status, result, reason)
        with self.app.locked() as now:
            if claim is not None:
                record, state = self._reported_by_claim(caller, claim, now)
            else:
                record, state = None, self._reported_by_key(caller, key, now)
            if state.status == fx.DONE:
                # Another change completed it while its claim held: done it stays, with the
                # result its holder reports, if any.
                if status == fx.DONE:
                    state.result = result
            else:
                state.set(status, now, result=result, reason=reason)
            # The report first: a stop before the claim ends leaves the effect reported. The
            # claim ends released, keeping its key, so a report again by it is told it ended.
            self.app.outbox.save(state)
            if record is not None:
                self.app.claims.release(record, cl.RELEASED, now)
            return self.details(state, now)

    def _reported_by_claim(
        self, caller: Caller, claim: object, now: datetime
    ) -> tuple[cl.Record, fx.State]:
        """The caller's live claim of this id, and the effect it holds, as a report names
        them, under the write lock."""
        record = self.app.claims.mine(caller.id, caller.token_id, claim, now)
        state = next(filter(None, map(self.state, record.keys)), None)
        if state is None or state.claim != record.id:
            raise InvalidArguments(
                f"Claim {record.id} holds no effect now: report an effect with the claim its "
                f"change, or {CLIQUET}.{TAKE_CLAIM}, gave you."
            )
        # Done by another change while the claim held: its holder still reports, and ends it.
        completed = state.status == fx.DONE and record.ended is None
        if state.status != fx.CLAIMED and not completed:
            raise Refused(f"{state.key} was reported {state.status} already: nothing changed.")
        if record.ended is not None:
            raise cl.ClaimEnded(
                f"{cl.ended_phrase(record, now)}, so {state.key} is ambiguous: check whether "
                f'it was performed, then report it with key="{state.key}".'
            )
        return record, state

    def _reported_by_key(self, caller: Caller, key: object, now: datetime) -> fx.State:
        """The ambiguous effect of this key, as a report names it, under the write lock."""
        if not isinstance(key, str):
            raise InvalidArguments("key must be an effect's key, such as tell_customer:d-7.")
        state = (
            self.app.outbox.asked(self.app.store, key)
            if fx.effect_of(key) in self.app.declared.effects
            else None
        )
        if state is None or not self._sees_state(caller, state):
            raise Denied(f"{cl.shown(key)} is no effect you may report.")
        status = fx.status(state, self.app.claims.holds, now)
        if status == fx.AMBIGUOUS:
            return state
        told = {
            fx.CLAIMED: f"is claimed until {second(state.until or state.changed)}: the run that "
            "holds its claim reports it",
            fx.WAITING: "was never performed: claim it, perform it, then report it with its claim",
            fx.FAILED: "was reported failed: claim it again to perform it",
        }.get(status, f"is {status} already")
        raise Refused(f"{key} {told}. Nothing changed.")

    def state(self, key: str) -> fx.State | None:
        """The state of `key` if it is one of the app's effects' and has one."""
        return self.app.outbox.load(key) if fx.effect_of(key) in self.app.declared.effects else None

    def visible(self, caller: Caller, done: bool = True) -> list[fx.State]:
        """The effects the caller may see: the open ones, and with `done`, the latest
        `RECENT` done of each effect, never every one kept. Those of an effect this version
        no longer has are hidden while it runs, and stay."""
        seen = [effect for effect in self.app.declared.effects if self._sees(caller, effect)]
        states = self.app.outbox.open(seen) + (self.app.outbox.done(seen) if done else [])
        return [state for state in states if state.status != fx.FREED]

    def _sees_state(self, caller: Caller, state: fx.State) -> bool:
        """Whether the caller may see an effect, whose arguments quote the data (`_sees`)."""
        return state.effect in self.app.declared.effects and self._sees(caller, state.effect)

    def _sees(self, caller: Caller, effect: str) -> bool:
        """Whether the caller may see the effects of `effect`: the app's owner sees every one,
        and anyone else those of the effects their role may claim."""
        if self.app.is_owner(caller) or not self.app.manifest["roles"]:
            return True
        return caller.role in claimable_roles(
            self.app.declared.claimables, effect, self.app.manifest["roles"]
        )

    def complete(self, keys: Collection[str], now: datetime) -> None:
        """Mark done the effects of `keys` that a kept change completed, under the write
        lock: whatever their claims, they are never claimed again."""
        for key in keys:
            state = self.state(key)
            if state is not None and state.status not in (fx.DONE, fx.FREED):
                state.set(fx.DONE, now)
                self.app.outbox.save(state)

    def of_request(self, caller: Caller, request_id: str, commit: str) -> list[Any]:
        """The effects the caller's program of this request id asked for, kept as `commit`,
        as they are now: what a replayed answer gives back, with the claim of each the
        program took. It takes no lock and writes nothing."""
        entry = self.app.store.entry(commit)
        now = self.app.now()
        found = []
        for one in [] if entry is None else entry.effects or []:
            state = self.app.outbox.load(one["key"])
            # One undone since is no effect of it any more.
            if state is not None and state.commit == commit and state.status != fx.FREED:
                found.append(self.replayed(caller, state, now, request_id))
        return found

    def replayed(
        self, caller: Caller, state: fx.State, now: datetime, request_id: str | None = None
    ) -> dict[str, Any]:
        """An effect as a replayed answer gives it, as `answer` does, with its claim if the
        caller took it with the same token: with `request_id`, in that program."""
        record = None if state.claim is None else self.app.claims.records.load(state.claim)
        mine = (
            record is not None
            and record.taken_by(caller.id, caller.token_id)
            and (request_id is None or record.request_id == request_id)
        )
        return self.answer(state, now, state.claim if mine else None)

    def is_asked(self, asking: Asking, key: str) -> bool:
        """Whether `key` was asked already: by the change the call is part of, or kept and not
        freed since, by that change or before. It settles a state its write didn't write
        (`Outbox.asked`): hold the lock."""
        if key in asking.pending:
            return True
        return key not in asking.freed and self.app.outbox.asked(self.app.store, key) is not None

    def answered(self, key: str, ref: str, now: datetime) -> Committed:
        """What a call of an effect asked already answers, without running: on HEAD, the
        effect as it is now."""
        state = self.app.outbox.load(key) if ref == "HEAD" else None
        effects = None if ref != "HEAD" else [] if state is None else [self.answer(state, now)]
        return Committed(None, [], None, answered=[key], effects=effects)

    def asked_in(self, record: tx.Record) -> tuple[set[str], set[str]]:
        """The keys of the effects an open transaction's calls asked for, and didn't undo, and
        those its undos freed."""
        entries = self.app.store.log(since=record.base, ref=tx.ref(record.id))
        asked, freed = branch_effects(entries)
        return {one["key"] for _, one in asked}, set(freed)

    def freed_by(self, commit: str) -> dict[str, str]:
        """The keys an undo of `commit` frees, each with `commit`: those of the effects it
        asked for, but for one asked again since by another commit. It settles a state its
        write didn't write (`Outbox.asked`): hold the lock."""
        entry = self.app.store.entry(commit)
        asked = [] if entry is None else entry.effects or []
        found = {one["key"]: self.app.outbox.asked(self.app.store, one["key"]) for one in asked}
        return {
            key: commit for key, state in found.items() if state is None or state.commit == commit
        }

    def undo_refused(self, freed: Mapping[str, str], now: datetime) -> Refusal | None:
        """The refusal of an undo, under the write lock, that would free effects it can't:
        any but one waiting, or reported failed, may have gone out, and can't be taken back.
        `freed` holds each key with the commit that asked for it. None when it may be kept."""
        blocked = []
        for key, commit in freed.items():
            state = self.app.outbox.asked(self.app.store, key)
            status = None if state is None else fx.status(state, self.app.claims.holds, now)
            if state is not None and state.commit == commit and status not in fx.UNDOABLE:
                blocked.append(f"{key}, which is {status}")
        if not blocked:
            return None
        return Refusal(message=UNDO_ASKED.format(effects=listed(blocked)))

    def refused(self, caller: Caller, marks: Marks, now: datetime) -> Refusal | None:
        """The refusal of a program or a transaction about to be kept, under the write lock, whose
        effects can't be asked, or undone, now: None when it may be kept."""
        return self.ask_refused(caller, marks, now) or self.undo_refused(marks.freed, now)

    def ask_refused(
        self, caller: Caller, marks: Marks, now: datetime, *, claim: bool = True
    ) -> Refusal | None:
        """The refusal of a change about to be kept, under the write lock, that asks for
        effects it can't: one another change asked for meanwhile, or, with `claim`, more than
        the app's live claims leave room for, or a key another claim holds, so that each is
        claimed once kept. A key the change frees first may be asked again, and one it
        completes is never claimed. None when it may be kept."""
        keys = [one["key"] for one in marks.asked]
        again = [
            key
            for key in keys
            if key not in marks.freed and self.app.outbox.asked(self.app.store, key) is not None
        ]
        if again:
            many = len(again) > 1
            return Refusal(
                message=ASKED_MEANWHILE.format(
                    keys=listed(again),
                    were="were" if many else "was",
                    them="them" if many else "it",
                    it_is="they are" if many else "it is",
                )
            )
        keys = [key for key in keys if key not in marks.completed]
        if not keys or not claim:
            return None
        live = self.app.claims.live(now)
        if len(live) + len(keys) > claim_rules.MAX_LIVE:
            return Refusal(message=NO_ROOM)
        held = {key: record for record in live for key in record.keys}
        lines = [
            cl.held_text(key, held[key], now, self.app.is_owner(caller)).removesuffix(".")
            for key in keys
            if key in held
        ]
        if lines:
            return Refusal(
                message=f"{', and '.join(lines)}. Nothing was kept: an effect is claimed as it "
                "is asked for, so ask for it once that claim ends."
            )
        return None

    def ask(
        self,
        caller: Caller,
        commit: str,
        marks: Marks,
        now: datetime,
        token_name: str | None = None,
        request_id: str | None = None,
        *,
        claim: bool = True,
    ) -> list[dict[str, Any]]:
        """Ask for the effects a change kept now as `commit`, under the write lock: a claim on
        each key for the caller, for its effect's minutes, then its state. Answer each as
        `answer`, with its claim. A refusal checked before (`ask_refused`) never leaves one
        unclaimed, but if one were, it would be waiting, never asked twice.

        One the change completes too is done at once, with no claim: nobody performs it.
        Without `claim`, as for a call on its own, each is left waiting, for an agent to
        claim."""
        answers = []
        for one in marks.asked:
            key, effect = one["key"], one["effect"]
            state = fx.asked_state(key, effect, one["arguments"], commit, now)
            kind = self.app.declared.claimables.get(effect)
            taken = None
            if key in marks.completed:
                state.set(fx.DONE, now)
            elif kind is not None and claim:
                taken = self.app.claims.take(
                    [key],
                    now + timedelta(minutes=kind["minutes"]),
                    now,
                    caller=caller.id,
                    token_id=caller.token_id,
                    token_name=token_name,
                    role=caller.role,
                    request_id=request_id,
                    transaction=None,
                    owner=self.app.is_owner(caller),
                )
            held = taken.id if isinstance(taken, cl.Record) else None
            if isinstance(taken, cl.Record):
                state.set(fx.CLAIMED, now, claim=taken.id, until=taken.until)
            self.app.outbox.save(state)
            answers.append(self.answer(state, now, held))
        return answers

    def of_keys(self, keys: Collection[str], now: datetime) -> list[dict[str, Any]]:
        """The effects of `keys` as they are now, as a program's answer lists those it was
        answered without asking: with no claim."""
        found = (self.app.outbox.load(key) for key in keys)
        return [
            self.answer(state, now)
            for state in found
            if state is not None and state.status != fx.FREED
        ]


def needing_effects(
    states: Iterable[fx.State], holds: fx.Holds, now: datetime
) -> list[tuple[fx.State, str]]:
    """The effects of `states` that need someone at `now`, each with its status: waiting,
    failed or ambiguous, and not dismissed since."""
    found = ((state, fx.status(state, holds, now)) for state in states)
    return [
        (state, status) for state, status in found if status in fx.NEEDING and not state.dismissed
    ]


def effect_since(state: fx.State, status: str, claims: cl.Claims) -> datetime:
    """When an effect began to need someone: when it was asked, for one waiting, reported,
    for one failed, and for one ambiguous, when its claim ended."""
    if status == fx.WAITING:
        return datetime.fromisoformat(state.asked)
    if status == fx.FAILED:
        return datetime.fromisoformat(state.changed)
    record = None if state.claim is None else claims.records.load(state.claim)
    ended = None if record is None else record.ended_at or record.until
    return datetime.fromisoformat(ended or state.until or state.changed)


def _effect_began(state: fx.State, status: str, claims: cl.Claims) -> str:
    """When an effect's `status` began, to the second: for one that needs someone, as what needs
    you says it (`effect_since`), else when it was claimed or reported done."""
    if status in fx.NEEDING:
        return effect_since(state, status, claims).isoformat(timespec="seconds")
    return second(state.changed)


def branch_effects(
    entries: list[Entry],
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, str]]:
    """The effects a branch's commits, newest first as `GitStore.log` reads them, ask for,
    oldest first, each with the commit that asks for it, and the keys their undos free, each
    with the commit that asked for it. An undo of one of the branch's own commits takes back
    what it asked for: the branch neither asks for it nor frees it."""
    asked: dict[str, tuple[str, dict[str, Any]]] = {}
    freed: dict[str, str] = {}
    for entry in reversed(entries):
        for one in entry.effects or []:
            asked[one["key"]] = (entry.commit, one)
        for key in entry.freed or []:
            if key in asked and asked[key][0] == entry.reverts:
                del asked[key]
            elif entry.reverts is not None:
                freed[key] = entry.reverts
    return list(asked.values()), freed


def _newest_first(state: fx.State) -> tuple[float, str]:
    """How `listing` orders states: the newest asked first, then by key."""
    return (-datetime.fromisoformat(state.asked).timestamp(), state.key)


def _checked_report(status: str, result: object, reason: object) -> tuple[Any, str | None]:
    """A report's result and reason, checked: a done one's result is JSON within
    `MAX_RESULT`, and a failed one's reason one line within `MAX_REASON`. Raises
    `InvalidArguments` otherwise."""
    if status == fx.DONE:
        if reason is not None:
            raise InvalidArguments("A done effect takes a result, not a reason.")
        try:
            size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        except (TypeError, ValueError) as error:
            raise InvalidArguments(
                "result must be plain JSON: objects, lists, text and numbers."
            ) from error
        if size > fx.MAX_RESULT:
            raise InvalidArguments(
                f"result is {size:,} bytes of JSON, past the {size_text(fx.MAX_RESULT)} an effect "
                "keeps: report what identifies what was done, such as a message's id."
            )
        return result, None
    if result is not None:
        raise InvalidArguments("A failed effect takes a reason, not a result.")
    text = reason.strip() if isinstance(reason, str) else ""
    if not text or len(text) > fx.MAX_REASON or not text.isprintable():
        raise InvalidArguments(
            f"reason must be one line of at most {fx.MAX_REASON} characters: why nothing went out."
        )
    return None, text


def unclaimable_effect(
    key: str, state: fx.State | None, holds: fx.Holds, now: datetime
) -> Refusal | None:
    """Why an effect's key can't be claimed, as its `state` says at `now`: never asked, done,
    or ambiguous, which is never claimed again. None for one waiting or failed, and for one
    claimed, whose claim refuses it as held, or gives a program run again its own back."""
    status = None if state is None else fx.status(state, holds, now)
    if status is None or status == fx.FREED:
        told = "was never asked for, so it can't be claimed: a change that asks for it claims it"
    elif status == fx.DONE:
        told = "is done: it is never claimed again"
    elif status == fx.AMBIGUOUS:
        told = (
            "is ambiguous: its claim ended without a report, so it is never claimed again. Check "
            f"whether it was performed, then report it with {CLIQUET}.{EFFECT_DONE}(key=...) or "
            f"{CLIQUET}.{EFFECT_FAILED}(key=...)"
        )
    else:
        return None
    return Refusal(message=f"{key} {told}. Nothing was claimed.")
