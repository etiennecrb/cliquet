"""The write path: every change to an app's data, checked, then kept or refused.

A write runs on a copy of the data, with the write lock held. The engine runs every invariant
on the result, and the runtime commits it, on HEAD, on a transaction's branch or on a program's,
or refuses it, and nothing is kept.
"""

from collections.abc import Callable, Collection, Mapping
from datetime import datetime
from typing import Any

from cliquet import claim_rules
from cliquet import claims as cl
from cliquet import transactions as tx
from cliquet.context import Caller
from cliquet.errors import AppFailed, Refused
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
from .call_keys import Asking, Claiming, Completing
from .claims import CallerClaims
from .declared import completes_by_argument, effect_key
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
        isn't the caller's own, or ended (see `CallerClaims.refused`). One that completes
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
        claiming = self.claiming(action, arguments, given, given)
        completing = self.completing(action, arguments, given)
        asking = self.asking(action, arguments)
        if asking is not None:
            asking.claim = claim_effects
        uploads = _Uploads({**(inputs or {}), **self.items.files_of(caller, spec, arguments)})

        def run(files: dict[str, bytes], now: datetime) -> Changes | Refusal:
            given = uploads.take()
            return self.app.engine.run_action(
                caller, now, action, arguments, files, inputs=given or None
            )

        outcome: Outcome | None = None
        try:
            outcome = self.write(
                caller,
                action,
                run,
                request_id=request_id,
                transaction=transaction,
                arguments=arguments,
                remark=remark,
                unchanged_since=if_unchanged_since,
                agent=agent,
                claiming=claiming,
                completing=completing,
                asking=asking,
            )
        finally:
            uploads.settle(outcome)
        return outcome

    def claiming(
        self,
        action: str,
        arguments: dict[str, Any],
        passed: frozenset[str],
        given: frozenset[str],
    ) -> Claiming | None:
        """What a call of `action` claims, passing the claims `passed`, of which `given` came
        from earlier programs: None for an action that claims nothing."""
        kinds = self.app.declared.actions[action].get("claims")
        if not kinds:
            return None
        keyed = claim_rules.key_arguments(self.app.declared.actions[action])
        return Claiming(kinds, keyed, arguments, passed, given)

    def asking(
        self,
        action: str,
        arguments: dict[str, Any],
        pending: Collection[str] = (),
        freed: Collection[str] = (),
    ) -> Asking | None:
        """What a call of `action` asks for, in a change where the keys `pending` are asked
        already, and those `freed` were freed: None for an action that isn't an effect."""
        spec = self.app.declared.effects.get(action)
        argument = None if spec is None else effect_key(spec)
        if spec is None or argument is None:
            return None
        keyed = claim_rules.key_arguments(spec)
        return Asking(action, argument, keyed, arguments, set(pending), set(freed))

    def completing(
        self, action: str, arguments: dict[str, Any], passed: frozenset[str]
    ) -> Completing | None:
        """What a call of `action` completes, passing the claims `passed`: None for an action
        that completes nothing."""
        spec = self.app.declared.actions[action]
        claimables = completes_by_argument(spec)
        if not claimables:
            return None
        return Completing(claimables, claim_rules.key_arguments(spec), arguments, passed)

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
        return self.write(
            caller,
            label,
            lambda files, now: self.app.worker().edit(caller, label, files, edit),
        )

    def write(
        self,
        caller: Caller,
        label: str,
        run: Run,
        trailers: dict[str, str] | None = None,
        request_id: str | None = None,
        transaction: str | None = None,
        arguments: dict[str, Any] | None = None,
        remark: str | None = None,
        unchanged_since: str | None = None,
        agent: str | None = None,
        claiming: Claiming | None = None,
        completing: Completing | None = None,
        asking: Asking | None = None,
    ) -> Outcome:
        """Make a change as `caller` under `label`, on HEAD or in their open `transaction`: check
        what they sent with it, then run it under the write lock, commit it or refuse it."""
        trailers = {**(trailers or {}), **sent_trailers(request_id, remark, agent)}
        version = expected_version(unchanged_since)
        with self.app.locked() as now:
            if transaction is None:
                return self.attempts(
                    caller,
                    label,
                    now,
                    run,
                    trailers,
                    request_id,
                    "HEAD",
                    version,
                    claiming,
                    completing,
                    asking,
                )
            record = self.app.transactions.open(caller.id, transaction, now)
            trailers[TRANSACTION] = record.id
            ref = tx.ref(record.id)
            if asking is not None:
                # What the transaction's own calls asked for is asked once it is committed.
                asked, freed = self.effects.asked_in(record)
                asking.pending |= asked
                asking.freed |= freed
            outcome = self.attempts(
                caller,
                label,
                now,
                run,
                trailers,
                request_id,
                ref,
                version,
                claiming,
                completing,
                asking,
            )
            passed = () if completing is None else completing.passed
            self.app.transactions.called(record, outcome, label, arguments or {}, passed)
            return outcome

    def attempts(
        self,
        caller: Caller,
        label: str,
        now: datetime,
        run: Run,
        trailers: dict[str, str],
        request_id: str | None,
        ref: str,
        version: str | None,
        claiming: Claiming | None = None,
        completing: Completing | None = None,
        asking: Asking | None = None,
    ) -> Outcome:
        """Run a write on `ref`, again if someone committed meanwhile. Expects the locks.

        Each attempt reads `ref` once: the request id is looked for in its history, the
        change runs on its data, and with a `version`, only if that is its version. So a
        write that runs again is checked again, against the commit it would then build on.

        With `claiming`, each attempt reads the live claims once, then refuses, before the
        change runs, a call on a key held by a claim it doesn't pass: by the keys its
        arguments make as sent, then, once it ran, as the action validated them.

        With `asking`, a call of an effect whose key, as sent, was asked already answers it
        without running: then, once it ran, as the action validated it (`_attempt`).
        """
        for attempt in range(1, ATTEMPTS + 1):
            try:
                base = self.app.store.head(ref)
                answered = self.answered(caller, label, request_id, version, base)
                if answered is not None:
                    return answered
                key = None if asking is None else asking.sent_key()
                if asking is not None and key is not None and self.effects.is_asked(asking, key):
                    return self.effects.answered(key, ref, now)
                live = None
                if claiming is not None:
                    keys = claiming.keys(claiming.arguments)
                    live = self.app.claims.live(now) if keys or claiming.given else None
                    refused = self.claims.refused(caller, claiming, keys, live or [], now)
                    if refused is not None:
                        return refused
                return self._attempt(
                    caller, label, now, run, trailers, ref, base, claiming, live, completing, asking
                )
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

    def _attempt(
        self,
        caller: Caller,
        label: str,
        now: datetime,
        run: Run,
        trailers: dict[str, str],
        ref: str,
        base: str | None,
        claiming: Claiming | None = None,
        live: list[cl.Record] | None = None,
        completing: Completing | None = None,
        asking: Asking | None = None,
    ) -> Outcome:
        """Run a write on the data of `base`, the commit `ref` points at, and commit it on
        `ref`. Raises `Moved` if `ref` moved meanwhile.

        With `claiming`, the keys the action's validated arguments make are checked against
        the `live` claims, read once for the attempt, before anything is kept: a commit made
        under claims carries their ids. With `completing`, its commit carries the keys it
        completes, which count at once on HEAD: elsewhere, once a program or a transaction
        keeps it. A call that changes nothing has no commit, yet completes its keys all the
        same on HEAD, and in a program kept as one change; in a transaction, it completes
        nothing, as nothing of it is kept.

        With `asking`, a call of an effect whose key, as validated, was asked already answers
        it, and nothing of its run is kept. One that changed no data is refused: no commit
        would carry it. Its commit carries the effect, which is asked at once on HEAD, with a
        claim for the caller: elsewhere, once a program or a transaction keeps it.

        An undo of a change that asked for effects is refused unless each is waiting or was
        reported failed (`Effects.undo_refused`). Its commit frees their keys, at once on HEAD:
        elsewhere, once a program or a transaction keeps it."""
        if ref == "HEAD":
            # It finishes a write cut off after its commit, which leaves HEAD where it is.
            self.app.store.check_clean()
        # A transaction's branch is in git only: the files on disk are HEAD's.
        files = self.app.store.read_declared(base, self.app.declared.files)
        try:
            result = run(files, now)
        except Refused as e:
            return Refusal(message=e.message)
        if isinstance(result, Refusal):
            return result
        relied: dict[str, list[str]] = {}
        unheld: list[str] = []
        if claiming is not None:
            if not claim_rules.validated_values_cover(
                result.keyed, claiming.keyed, claiming.arguments
            ):
                raise AppFailed(f"the engine gave no values for the arguments {label} claims")
            assert result.keyed is not None
            refused = claiming.unkeyed(result.keyed)
            if refused is not None:
                return refused
            keys = claiming.keys(result.keyed)
            if live is None and (keys or claiming.given):
                live = self.app.claims.live(now)
            refused = self.claims.refused(caller, claiming, keys, live or [], now)
            if refused is not None:
                return refused
            relied, unheld = claiming.relied, claiming.unheld
            trailers = with_claims(trailers, list(relied))
        completed: list[str] = []
        if completing is not None:
            if completing.claimables and not claim_rules.validated_values_cover(
                result.keyed, completing.keyed, completing.arguments
            ):
                raise AppFailed(f"the engine gave no values for the arguments {label} completes")
            completed = completing.keys(result.keyed or {})
        asked: list[dict[str, Any]] = []
        if asking is not None:
            if not claim_rules.validated_values_cover(result.keyed, asking.keyed, asking.arguments):
                raise AppFailed(f"the engine gave no value for the argument {label}'s key is of")
            assert result.keyed is not None
            key = asking.key(result.keyed)
            if key is None:
                return Refusal(
                    message=f"{asking.argument} {cl.shown(result.keyed.get(asking.argument))} "
                    f"can't make the key of {label}: a key's value is "
                    f"{claim_rules.KEY_VALUE_TEXT}. Nothing was changed: give it in that form."
                )
            if self.effects.is_asked(asking, key):
                return self.effects.answered(key, ref, now)
            if not result.files:
                return Refusal(message=NO_RECORD.format(name=label))
            # Recorded with its key's argument as validated, as its key is.
            arguments = {**asking.arguments, asking.argument: result.keyed[asking.argument]}
            asked = [{"key": key, "effect": asking.effect, "arguments": arguments}]
            if ref == "HEAD":
                refused = self.effects.ask_refused(
                    caller, asked, now, claim=asking.claim, completed=completed
                )
                if refused is not None:
                    return refused
        if not result.files:
            # Nothing to commit, but the work is done: on HEAD it counts at once, and in a
            # program once its run ends. A transaction keeps nothing of it.
            if ref == "HEAD" and completing is not None:
                self.complete(caller, completed, completing.passed, now, None)
            done = completed if ref == "HEAD" or ref.startswith(PROGRAM_BRANCHES) else []
            return Committed(None, [], result.result, completed=done)
        refused = _too_much_data(files, result.files)
        if refused is not None:
            return refused
        freed = {} if REVERTS not in trailers else self.effects.freed_by(trailers[REVERTS])
        refused = self.effects.undo_refused(freed, now)
        if refused is not None:
            return refused
        # An undo is stored as `revert`, and its trailer makes it read as `REVERT` again.
        stored = UNDO if REVERTS in trailers else label
        lines = {CODE: self.app.code, **trailers}
        message = commit_message(stored, caller, lines, completed, asked, freed)
        commit = self.app.store.commit(base, result.files, message, caller.id, now, ref=ref)
        effects = None
        if ref == "HEAD":
            self.app.outbox.free(freed, now)
            if REVERTS in trailers:
                self.items.reopen(trailers[REVERTS], now)
            # Its effects first, then the keys it completes, as a program keeps them: one it
            # completes too is done. A call on its own, as from a screen, has no agent to
            # perform what it asks: each effect waits, for an agent to claim, but in the test
            # harness.
            if self.app.declared.effects:
                agent, request = trailers.get(AGENT), trailers.get(REQUEST)
                claim = asking is not None and asking.claim
                effects = self.effects.ask(
                    caller, commit, asked, now, agent, request, completed=completed, claim=claim
                )
            if completing is not None:
                self.complete(caller, completed, completing.passed, now, commit)
        return Committed(
            commit,
            list(result.files),
            result.result,
            relied=relied,
            unheld=unheld,
            completed=completed,
            asked=asked,
            freed=freed,
            effects=effects,
        )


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


def commit_message(
    label: str,
    caller: Caller,
    trailers: dict[str, str],
    completed: Collection[str] = (),
    asked: Collection[dict[str, Any]] = (),
    freed: Collection[str] = (),
) -> str:
    """A commit's message: its label, then its trailers, with an `App-Completed` for each key
    it completes, an `App-Effect` for each effect it asks for, and an `App-Effect-Freed` for
    each key it frees."""
    lines = {ACTION: label, CALLER: caller.id}
    if caller.role is not None:
        lines[ROLE] = caller.role
    lines.update(trailers)
    pairs = [
        *lines.items(),
        *((COMPLETED, key) for key in completed),
        *((EFFECT, effect_value(one["key"], one["effect"], one["arguments"])) for one in asked),
        *((EFFECT_FREED, freed_value(key)) for key in freed),
    ]
    body = "\n".join(f"{k}: {trailer_value(v)}" for k, v in pairs)
    return f"{label}\n\n{body}\n"
