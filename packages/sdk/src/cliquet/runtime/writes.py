"""The write path: every change to an app's data, checked, then kept or refused.

A write runs on a copy of the data, with the write lock held. The engine runs every invariant
on the result, and the runtime commits it, on HEAD, on a transaction's branch or on a program's,
or refuses it, and nothing is kept.
"""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass, field, replace
from datetime import datetime
from typing import Any

from cliquet import claim_rules
from cliquet import claims as cl
from cliquet import transactions as tx
from cliquet.context import Caller
from cliquet.errors import Refused
from cliquet.inputs import Input, Upload
from cliquet.limits import MAX_FILE_ARGUMENT, data_problem, file_too_big
from cliquet.store import (
    ACTION,
    AGENT,
    CALLER,
    CLAIM,
    CODE,
    COMPLETED,
    EFFECT,
    EFFECT_FREED,
    REQUEST,
    REVERTS,
    ROLE,
    TRANSACTION,
    UNDO,
    Moved,
    effect_value,
    freed_value,
    trailer_value,
)
from cliquet.tools import CHANGE, REQUEST_ID
from cliquet.worker import Changes, Committed, InvalidArguments, Outcome, Refusal

from .answers import CHANGED, data_version
from .call_keys import CallKeys, Marks, Reliance
from .claims import CallerClaims
from .effects import Effects
from .given import claim_ids, expected_version, sent_trailers
from .items import Items
from .served import ServedApp

# A write's run on a copy of the data, at a time: what an action, an undo or an edit does.
type Run = Callable[[dict[str, bytes], datetime], Changes | Refusal]
# How many times a write is tried when someone else commits at the same moment.
ATTEMPTS = 3
# What a call of an effect whose body changed no data is refused with: no commit could carry
# what it asked for.
NO_RECORD = (
    "{name} is an effect, and changed no data, so nothing was asked: an effect's body records "
    "what it means in the app's data, such as when the customer was told. Nothing was changed."
)
# Where a program's run keeps its calls' commits: one branch per run, named by when it began.
PROGRAM_BRANCHES = "refs/app/programs/"


@dataclass(frozen=True)
class Write:
    """A change to an app's data as its caller asks for it: `run`, then kept under `label`, the
    action's name or that of a change of Cliquet's own, unless something refuses it."""

    caller: Caller
    label: str
    run: Run
    arguments: dict[str, Any] = field(default_factory=dict)
    """The arguments of the call, as sent, which a transaction lists."""
    trailers: dict[str, str] = field(default_factory=dict)
    """What its commit keeps beside who made it: what its caller sent, and what it undoes."""
    request_id: str | None = None
    """The id its caller sent it under: one kept under it already is answered again."""
    version: str | None = None
    """The version of the data it was decided on: it runs on no other."""
    keys: CallKeys = field(default_factory=CallKeys)
    """What it does with the keys its arguments make."""

    @property
    def reverts(self) -> str | None:
        """The commit it undoes, for an undo."""
        return self.trailers.get(REVERTS)


class Writes:
    """Every change to the data of one app."""

    def __init__(
        self, app: ServedApp, claims: CallerClaims, effects: Effects, items: Items
    ) -> None:
        self.app, self.claims, self.effects, self.items = app, claims, effects, items

    def call(
        self,
        caller: Caller,
        action: str,
        arguments: dict[str, Any],
        request_id: str | None = None,
        transaction: str | None = None,
        remark: str | None = None,
        if_unchanged_since: str | None = None,
        agent: str | None = None,
        inputs: Mapping[str, Upload] | None = None,
        claims: list[str] | None = None,
        claim_effects: bool = False,
    ) -> Outcome:
        """Run an action as `caller`, then commit the change or refuse it.

        With a `request_id`, a call already committed under that id returns its commit
        again without running, so a client can retry safely after a timeout. That answer
        is `replayed` and has no result: results aren't stored. With a `transaction`, the
        action runs on that transaction's data, and commits on its branch. A `remark` is
        kept in the commit, for the history, and so is `agent`, the name of the API token
        that made the call: the app's code never sees either. With
        `if_unchanged_since`, the version a query's answer gave (see `query_version`), the
        action runs only on that version of the data: on any other, the call is refused
        with `CHANGED`, without running. A call replayed by its `request_id` isn't checked.

        `inputs` holds the upload of the call's file argument, by the argument's name: it is
        taken once the call is known to run, after those checks, and kept if the write runs
        again. A commit uses it up; a call that keeps nothing, or fails, gives it back. An
        argument naming an inbox item's file, `inbox:<key>/<file name>`, takes that file
        (`item_file`) instead.

        An action that claims arguments is refused, without running, on a key that a claim not
        among `claims`, the ids of those the caller took, holds; and so is one of `claims` that
        isn't the caller's own, or ended (see `CallerClaims.reliance`). One that completes
        arguments completes their keys once its change is kept (`Claims.complete`): a key leaves
        the caller's own claim among `claims`, and is marked on anyone else's. An argument it
        claims or completes as an inbox item names it by its number, such as `i-41`: anything
        else raises `InvalidArguments` (`Items.check_named`).

        An effect a call on its own asks for, as from a screen, waits, with no claim, for an
        agent to claim it with `take_claim`: nobody performs it for the caller. With
        `claim_effects`, as the test harness asks, it is claimed for the caller, as a program
        claims it.
        """
        spec = self.app.declared.actions.get(action)
        if spec is None:
            raise InvalidArguments(f"there is no action {action!r}")
        self.app.authorize(caller, spec["roles"], f"the action {action!r}")
        self.items.check_named(spec, arguments)
        given = claim_ids(claims)
        uploads = _Uploads({**(inputs or {}), **self.items.files_of(caller, spec, arguments)})

        def run(files: dict[str, bytes], now: datetime) -> Changes | Refusal:
            taken = uploads.take()
            return self.app.engine.run_action(
                caller, now, action, arguments, files, inputs=taken or None
            )

        write = Write(
            caller,
            action,
            run,
            arguments,
            sent_trailers(request_id, remark, agent),
            request_id,
            expected_version(if_unchanged_since),
            CallKeys.of(spec, passed=given, given=given, claim_effects=claim_effects),
        )
        outcome: Outcome | None = None
        try:
            outcome = self.make(write, transaction)
        finally:
            uploads.settle(outcome)
        return outcome

    def complete(
        self,
        caller: Caller,
        keys: list[str],
        passed: Collection[str],
        now: datetime,
        commit: str | None,
    ) -> None:
        """Count `keys` completed by a change kept now as `commit`, None for one that changed
        nothing, under the write lock: what ended before is dropped first. A claim among
        `passed` that the caller took lets go of them."""
        if not keys:
            return
        self.app.claims.sweep(now)

        def own(claim: cl.Record) -> bool:
            return claim.id in passed and claim.taken_by(caller.id, caller.token_id)

        self.app.claims.complete(keys, own, now)
        self.effects.complete(keys, now)
        self.items.complete(keys, commit, now)

    def change(self, caller: Caller, edit: Callable[[], None], label: str = CHANGE) -> Outcome:
        """Apply an edit made outside any action, through the invariants. For tests."""

        def run(files: dict[str, bytes], now: datetime) -> Changes | Refusal:
            return self.app.worker().edit(caller, label, files, edit)

        return self.make(Write(caller, label, run))

    def make(self, write: Write, transaction: str | None = None) -> Outcome:
        """Make a write on HEAD, or in its caller's open `transaction`, which lists it: under the
        write lock, run it, then commit it or refuse it."""
        with self.app.locked() as now:
            if transaction is None:
                return self.attempt(write, "HEAD", now)
            record = self.app.transactions.open(write.caller.id, transaction, now)
            # What the transaction's own calls asked for is asked once it is committed.
            keys = write.keys
            if keys.asking is not None:
                keys = keys.within(*self.effects.asked_in(record))
            trailers = {**write.trailers, TRANSACTION: record.id}
            outcome = self.attempt(
                replace(write, keys=keys, trailers=trailers), tx.ref(record.id), now
            )
            self.app.transactions.called(record, outcome, write.label, write.arguments, keys.passed)
            return outcome

    def attempt(self, write: Write, ref: str, now: datetime) -> Outcome:
        """Make a write on `ref`, again if someone committed meanwhile, up to `ATTEMPTS` times.
        Expects the locks.

        Each attempt reads `ref` once: so a write that runs again is checked again, against the
        commit it would then build on.
        """
        for attempt in range(1, ATTEMPTS + 1):
            try:
                return self._attempt(write, ref, now)
            except Moved:
                self.app.outbox.forget()
                # Someone committed outside Cliquet meanwhile. Actions have no other
                # effect than their commit, so running it again on the new state is safe.
                if attempt == ATTEMPTS:
                    raise
        raise AssertionError("unreachable")

    def answered(
        self,
        caller: Caller,
        label: str,
        request_id: str | None,
        version: str | None,
        base: str | None,
    ) -> Outcome | None:
        """What a write on `base` answers without running: the outcome of the request id it
        already made, or `CHANGED` when `base` isn't the version it was decided on."""
        if request_id is not None:
            done = self._already_done(caller, label, request_id, base)
            if done is not None:
                return done
        if version is not None and version != data_version(base):
            return Refusal(message=CHANGED)
        return None

    def _already_done(
        self, caller: Caller, label: str, request_id: str, base: str | None
    ) -> Committed | None:
        """The outcome of a call already committed under this request id, if any, in the
        history of `base`."""
        entry = self.app.store.find_request(request_id, base)
        if entry is None:
            return None
        own = entry.caller == trailer_value(caller.id)
        if entry.action != label or not own:
            # Who used it, and for what, is someone else's history.
            mine = own or self.app.is_owner(caller)
            how = f" by {entry.caller} for {entry.action} ({entry.commit[:7]})" if mine else ""
            raise InvalidArguments(
                f"{REQUEST_ID} {request_id!r} was already used{how}. Use a new id for a new call."
            )
        return Committed(entry.commit, entry.files, replayed=True)

    def _attempt(self, write: Write, ref: str, now: datetime) -> Outcome:
        """Make a write once, on the data of the commit `ref` points at, and commit it on `ref`.
        Raises `Moved` if `ref` moved meanwhile.

        It is answered without running when its request id was kept already, or when it asks for
        an effect asked already, and refused so on data that isn't the version it was decided
        on, or on a key held by a claim it doesn't pass: by the keys its arguments make as sent.
        Once it ran, it is by those they make as its action validated them (`_keep`)."""
        caller, claiming, asking = write.caller, write.keys.claiming, write.keys.asking
        base = self.app.store.head(ref)
        answered = self.answered(caller, write.label, write.request_id, write.version, base)
        if answered is not None:
            return answered
        if asking is not None:
            key = asking.sent_key(write.arguments)
            if key is not None and self.effects.is_asked(asking, key):
                return self.effects.answered(key, ref, now)
        # Read once for the attempt.
        live = [] if claiming is None else self.app.claims.live(now)
        if claiming is not None:
            relied = self.claims.reliance(caller, claiming, write.arguments, live, now)
            if isinstance(relied, Refusal):
                return relied
        if ref == "HEAD":
            # It finishes a write cut off after its commit, which leaves HEAD where it is.
            self.app.store.check_clean()
        # A transaction's branch is in git only: the files on disk are HEAD's.
        files = self.app.store.read_declared(base, self.app.declared.files)
        try:
            result = write.run(files, now)
        except Refused as e:
            return Refusal(message=e.message)
        if isinstance(result, Refusal):
            return result
        return self._keep(write, ref, base, files, result, live, now)

    def _keep(
        self,
        write: Write,
        ref: str,
        base: str | None,
        files: dict[str, bytes],
        result: Changes,
        live: list[cl.Record],
        now: datetime,
    ) -> Outcome:
        """Commit on `ref` what a write that ran on `files`, the data of `base`, changed, unless
        the keys its validated arguments make refuse it.

        A commit made under claims carries their ids, and one that completes keys, asks for
        effects or frees them says so (`Marks`), which counts at once on HEAD: elsewhere, once
        a program or a transaction keeps it. A call that changes nothing has no commit, yet
        completes its keys all the same on HEAD, and in a program kept as one change; in a
        transaction, it completes nothing, as nothing of it is kept.

        An undo of a change that asked for effects is refused unless each is waiting or was
        reported failed (`Effects.undo_refused`)."""
        caller, keys = write.caller, write.keys
        values = keys.values(write.label, write.arguments, result.keyed)
        reliance = Reliance()
        if keys.claiming is not None:
            checked = keys.claiming.unkeyed(values) or self.claims.reliance(
                caller, keys.claiming, values, live, now
            )
            if isinstance(checked, Refusal):
                return checked
            reliance = checked
        completed = [] if keys.completing is None else keys.completing.keys(values)
        marks = self._marks(write, ref, result, values, completed, now)
        if not isinstance(marks, Marks):
            return marks
        if not result.files:
            # Nothing to commit, but the work is done: on HEAD it counts at once, and in a
            # program once its run ends. A transaction keeps nothing of it.
            if ref == "HEAD":
                self.complete(caller, completed, keys.passed, now, None)
            done = completed if ref == "HEAD" or ref.startswith(PROGRAM_BRANCHES) else []
            return Committed(None, [], result.result, completed=done)
        refused = _too_much_data(files, result.files)
        if refused is not None:
            return refused
        if write.reverts is not None:
            marks = replace(marks, freed=self.effects.freed_by(write.reverts))
        refused = self.effects.undo_refused(marks.freed, now)
        if refused is not None:
            return refused
        # An undo is stored as `revert`, and its trailer makes it read as `REVERT` again.
        stored = write.label if write.reverts is None else UNDO
        trailers = with_claims(write.trailers, list(reliance.relied))
        message = commit_message(stored, caller, {CODE: self.app.code, **trailers}, marks)
        commit = self.app.store.commit(base, result.files, message, caller.id, now, ref=ref)
        effects = None
        if ref == "HEAD":
            effects = self.settle(
                caller,
                commit,
                marks,
                now,
                agent=trailers.get(AGENT),
                request_id=trailers.get(REQUEST),
                passed=keys.passed,
                reverted=[] if write.reverts is None else [write.reverts],
                # A call on its own, as from a screen, has no agent to perform what it asks:
                # each effect waits, for an agent to claim, but in the test harness.
                claim=keys.asking is not None and keys.asking.claim,
            )
        return Committed(
            commit,
            list(result.files),
            result.result,
            relied=reliance.relied,
            unheld=reliance.unheld,
            completed=marks.completed,
            asked=marks.asked,
            freed=marks.freed,
            effects=effects,
        )

    def _marks(
        self,
        write: Write,
        ref: str,
        result: Changes,
        values: Mapping[str, Any],
        completed: list[str],
        now: datetime,
    ) -> Marks | Outcome:
        """The marks of a change that completes the keys `completed`, with the effect its call
        asks for, by its validated `values`. One whose key was asked already is answered with it,
        and nothing of its run is kept. One that changed no data is refused, since no commit
        would carry the effect, and so is one that can't be asked on HEAD now."""
        asking = write.keys.asking
        if asking is None:
            return Marks(completed)
        key = asking.key(values)
        if key is None:
            return Refusal(
                message=f"{asking.argument} {cl.shown(values.get(asking.argument))} "
                f"can't make the key of {write.label}: a key's value is "
                f"{claim_rules.KEY_VALUE_TEXT}. Nothing was changed: give it in that form."
            )
        if self.effects.is_asked(asking, key):
            return self.effects.answered(key, ref, now)
        if not result.files:
            return Refusal(message=NO_RECORD.format(name=write.label))
        # Recorded with its key's argument as validated, as its key is.
        arguments = {**write.arguments, asking.argument: values[asking.argument]}
        marks = Marks(completed, [{"key": key, "effect": asking.effect, "arguments": arguments}])
        if ref == "HEAD":
            refused = self.effects.ask_refused(write.caller, marks, now, claim=asking.claim)
            if refused is not None:
                return refused
        return marks

    def settle(
        self,
        caller: Caller,
        commit: str,
        marks: Marks,
        now: datetime,
        *,
        agent: str | None,
        request_id: str | None,
        passed: Collection[str],
        reverted: Collection[str],
        claim: bool = True,
    ) -> list[dict[str, Any]] | None:
        """Count the `marks` of a change kept now on HEAD as `commit`, under the write lock, and
        put back the inbox items that the changes it `reverted` had completed. Answer the
        effects it asked for (`Effects.ask`): None in an app without effects.

        It counts only once the change is kept. A stop before, or right after, leaves its keys
        to drop as never completed: an item someone completes or the owner dismisses, never work
        that looks done when it isn't. Its effects come first, then the keys it completes: one
        it completes too is done. A stop before their state is written leaves them waiting,
        settled from the commit's trailers."""
        self.app.outbox.free(marks.freed, now)
        for one in reverted:
            self.items.reopen(one, now)
        effects = None
        if self.app.declared.effects:
            effects = self.effects.ask(caller, commit, marks, now, agent, request_id, claim=claim)
        self.complete(caller, marks.completed, passed, now, commit)
        return effects


class _Uploads:
    """The files one call takes, each once, the first time the call runs: a write that runs
    again gets the same."""

    def __init__(self, inputs: Mapping[str, Upload]) -> None:
        self._inputs = dict(inputs)
        self._taken: dict[str, Upload] = {}
        self._given: dict[str, Input] | None = None

    def take(self) -> dict[str, Input]:
        """The files, taken now if they weren't yet. Raises `Refused` for one that can't be
        had, or that is past `MAX_FILE_ARGUMENT`."""
        if self._given is None:
            given = {}
            for argument, upload in self._inputs.items():
                given[argument] = upload.take()
                self._taken[argument] = upload
                if len(given[argument].content) > MAX_FILE_ARGUMENT:
                    raise Refused(file_too_big("changed"))
            self._given = given
        return self._given

    def settle(self, outcome: Outcome | None) -> None:
        """Use the files up after a commit, and give them back after anything else."""
        used = isinstance(outcome, Committed) and outcome.commit is not None
        for upload in self._taken.values():
            if used:
                upload.use()
            else:
                upload.release()


def _too_much_data(files: dict[str, bytes], changes: dict[str, bytes | None]) -> Refusal | None:
    """The refusal of `changes` to the app's data `files`, when they would make it larger than
    an app keeps, and larger than it is.

    Only the files the app's declaration matches count. A migration also gets any other file
    left in the repository, but publish refuses a version that leaves one behind.
    """
    before = sum(len(content) for content in files.values())
    after = before + sum(
        (0 if content is None else len(content)) - len(files.get(name, b""))
        for name, content in changes.items()
    )
    sentence = data_problem("This change", before, after)
    if sentence is None:
        return None
    return Refusal(message=f"{sentence} Remove data before adding more.")


def with_claims(trailers: dict[str, str], claims: list[str]) -> dict[str, str]:
    """`trailers` with the `App-Claim` of a change made under `claims`, by their ids, in
    order: unchanged under none."""
    return {**trailers, CLAIM: ", ".join(claims)} if claims else trailers


def commit_message(label: str, caller: Caller, trailers: dict[str, str], marks: Marks) -> str:
    """A commit's message: its label, then its trailers, with an `App-Completed` for each key
    it completes, an `App-Effect` for each effect it asks for, and an `App-Effect-Freed` for
    each key it frees."""
    lines = {ACTION: label, CALLER: caller.id}
    if caller.role is not None:
        lines[ROLE] = caller.role
    lines.update(trailers)
    pairs = [
        *lines.items(),
        *((COMPLETED, key) for key in marks.completed),
        *(
            (EFFECT, effect_value(one["key"], one["effect"], one["arguments"]))
            for one in marks.asked
        ),
        *((EFFECT_FREED, freed_value(key)) for key in marks.freed),
    ]
    body = "\n".join(f"{k}: {trailer_value(v)}" for k, v in pairs)
    return f"{label}\n\n{body}\n"
