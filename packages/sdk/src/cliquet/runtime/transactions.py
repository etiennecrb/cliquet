"""How callers begin, commit and roll back transactions, and what a kept one does.

A transaction's branch and its record are `cliquet.transactions`.
"""

import json
from dataclasses import asdict, replace
from datetime import datetime
from typing import Any

from cliquet import claims as cl
from cliquet import transactions as tx
from cliquet.context import Caller
from cliquet.worker import Committed, Outcome, Refusal

from .claims import CallerClaims
from .effects import Effects, branch_effects
from .items import Items
from .served import ServedApp


class CallerTransactions:
    """The transactions of one app, as its callers open and end them."""

    def __init__(
        self, app: ServedApp, claims: CallerClaims, effects: Effects, items: Items
    ) -> None:
        self.app, self.claims, self.effects, self.items = app, claims, effects, items

    def begin(self, caller: Caller) -> str:
        """Begin a transaction from the current data, and return its id.

        Raises `InvalidArguments` if the caller already has one open in this app.
        """
        return self.begin_record(caller).id

    def begin_record(self, caller: Caller) -> tx.Record:
        """Begin a transaction as `begin` does, and return its record: its id, and `base`,
        the version of the data to ask `changes_since` what it changes since."""
        self.app.authorize(caller, self.app.writer_roles(), "transactions")
        with self.app.locked() as now:
            return self.app.transactions.begin(caller.id, now)

    def commit(self, caller: Caller, transaction: str, agent: str | None = None) -> Outcome:
        """Keep a transaction's commits, if nobody changed the data since it began, and every
        claim its calls relied on still holds their keys.

        Otherwise it ends, nothing is kept, and the refusal lists its calls. A committed
        one lists every commit it kept, and counts completed the keys its calls complete,
        before the claims taken in it end. A transaction already ended answers as when it
        ended, `replayed`: it counts them then only if they never were, as after a stop
        between its commit and its claims, and never twice.

        In an app with effects, those its calls asked for are asked once it is committed,
        each claimed for the caller, with `agent`, the name of their token, and listed in its
        answer; a replay lists them as they are now. One asked by another change meanwhile,
        or no room for their claims, refuses it, keeping nothing, and leaves it open.
        """
        self.app.authorize(caller, self.app.writer_roles(), "transactions")
        with self.app.locked() as now:
            if self.app.declared.completes:
                # Its claims still hold until it ends: what ended before is dropped first.
                self.app.claims.sweep(now)
            refused = self._refused(caller, transaction, now)
            if refused is not None:
                return refused

            def lost(record: tx.Record) -> str | None:
                # A claim taken in the transaction is its own, and ends with it.
                def own(claim: cl.Record) -> bool:
                    return claim.transaction == record.id

                relied, unheld = record.relied(), record.unheld()
                if not relied and not unheld:
                    return None
                return self.claims.lost(caller, relied, unheld, own, now=now)

            outcome = self.app.transactions.commit(caller.id, transaction, now, lost)
            # Its effects first, so one its calls complete too is done, and never claimed.
            if self.app.declared.effects and isinstance(outcome, Committed):
                effects = self._ask_effects(caller, transaction, outcome, now, agent)
                outcome = replace(outcome, effects=effects)
            completes = self.app.declared.completes or self.app.declared.item_kinds
            if completes and isinstance(outcome, Committed) and outcome.commit is not None:
                self.complete(caller, transaction, outcome.commit, now)
            # Its claims end with it.
            self.app.claims.sweep(now)
            return outcome

    def _refused(self, caller: Caller, transaction: str, now: datetime) -> Refusal | None:
        """The refusal of the caller's open transaction, whose calls asked for effects that can't
        be asked now (`Effects.ask_refused`): None when it may be committed, and for one that
        isn't open, which answers as it ended. Only in an app with effects."""
        if not self.app.declared.effects:
            return None
        record = self.app.transactions.records.load(transaction)
        if record is None or record.caller != caller.id or record.ended is not None:
            return None
        if self.app.transactions.ended_at(record.id, now) is not None:
            return None
        entries = self.app.store.log(since=record.base, ref=tx.ref(record.id))
        asked, freed = branch_effects(entries)
        effects = [one for _, one in asked]
        completed = {key for entry in entries for key in entry.completed or []}
        return self.effects.ask_refused(
            caller, effects, now, freed=freed, completed=completed
        ) or self.effects.undo_refused(freed, now)

    def _ask_effects(
        self,
        caller: Caller,
        transaction: str,
        outcome: Committed,
        now: datetime,
        agent: str | None,
    ) -> list[dict[str, Any]]:
        """Ask for the effects a transaction committed now asked for, each from the commit of
        the call that asked for it, and answer them: as they are now, for one committed
        before, with the claim of each the caller took."""
        record = self.app.transactions.records.load(transaction)
        if record is None or outcome.commit is None:
            return []
        entries = self.app.store.log(since=record.base, ref=outcome.commit)
        asked, freed = branch_effects(entries)
        if not outcome.replayed:
            self.app.outbox.free(freed, now)
            completed = {key for entry in entries for key in entry.completed or []}
            return [
                answer
                for commit, one in asked
                for answer in self.effects.ask(
                    caller, commit, [one], now, agent, completed=completed
                )
            ]
        found = []
        for commit, one in asked:
            state = self.app.outbox.asked(self.app.store, one["key"])
            if state is not None and state.commit == commit:
                found.append(self.effects.replayed(caller, state, now))
        return found

    def complete(self, caller: Caller, transaction: str, commit: str, now: datetime) -> None:
        """Count completed the keys a committed transaction's calls complete, read from their
        commits, while the claims taken in it still hold, once: its record says when it was.
        The claims taken in it, and those its calls relied on or passed, are its caller's
        own."""
        record = self.app.transactions.records.load(transaction)
        if record is None or record.counted:
            return
        entries = self.app.store.log(since=record.base, ref=commit)
        keys = list(dict.fromkeys(key for entry in entries for key in entry.completed or []))
        ours = set(record.relied()) | record.passed()
        # Its items, call by call, oldest first: each done with the commit that completed it.
        for entry in reversed(entries):
            if entry.reverts is not None:
                self.items.reopen(entry.reverts, now)
            self.items.complete(entry.completed or [], entry.commit, now)

        def own(claim: cl.Record) -> bool:
            mine = claim.transaction == record.id or claim.id in ours
            return mine and claim.taken_by(caller.id, caller.token_id)

        self.app.claims.complete(keys, own, now)
        self.effects.complete(keys, now)
        record.counted = True
        self.app.transactions.records.save(record)

    def rollback(self, caller: Caller, transaction: str) -> None:
        """Drop a transaction: nothing it did is kept."""
        self.app.authorize(caller, self.app.writer_roles(), "transactions")
        with self.app.locked() as now:
            self.app.transactions.rollback(caller.id, transaction, now)
            self.app.claims.sweep(now)

    def calls(self, caller: Caller, transaction: str) -> dict[str, Any]:
        """The calls of the caller's open transaction, oldest first: each one's action, its
        commit, its arguments (None when they were too long to keep), and the files it changed
        with how many lines it added and removed. Never a line of the data.

        It takes no lock and writes nothing. Anyone else's transaction is `NoSuchTransaction`,
        and one that ended `TransactionEnded`.
        """
        self.app.authorize(caller, self.app.writer_roles(), "transactions")
        record = self.app.transactions.calls(caller.id, transaction, self.app.now())
        counts = self.app.store.counts([call["commit"] for call in record.calls])
        calls = []
        for call in record.calls:
            kept = call.get("arguments")
            changed = counts[call["commit"]]
            calls.append(
                {
                    "action": call["action"],
                    "commit": call["commit"],
                    "arguments": None if kept is None else json.loads(kept),
                    "files": [asdict(one) for one in changed],
                }
            )
        return {"transaction": record.id, "began": record.began, "calls": calls}

    def check(self, caller: Caller, transaction: str) -> None:
        """Check that `transaction` is the caller's and open, as a read in it does.

        For a call that reads nothing, such as a view shown to a client that can't draw it.
        """
        self.app.state(caller, transaction)

    def end(self, published: str | None = None) -> None:
        """End every open transaction, as a new version of the app does. The server calls it
        when it serves a version it has just published.

        With `published`, the commit that made the version live, it ends only those begun
        before it: the server calls it so each time it starts the app, in case the end at the
        publish failed.
        """
        with self.app.locked() as now:
            self.app.transactions.end_new_version(now, every=published is None, published=published)
            self.app.claims.sweep(now)
