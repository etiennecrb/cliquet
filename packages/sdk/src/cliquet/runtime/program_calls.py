"""The calls of a program's run, each answered as the tool it names answers it.

A program reaches the app's actions and queries, and Cliquet's built-ins. What a call can't do
is an exception the program may catch, with the kind and the words these messages give.
"""

from collections.abc import Callable, Generator
from contextlib import contextmanager
from dataclasses import replace
from datetime import datetime
from typing import Any

from cliquet import claims as cl
from cliquet import effects as fx
from cliquet.errors import Denied, Refused
from cliquet.execution import (
    DENIED,
    REFUSED,
    WRONG_ARGUMENTS,
    Answer,
    Call,
    Raised,
    Returned,
    not_named,
    signatures,
)
from cliquet.functions import app_functions
from cliquet.outcomes import Changes, Committed, InvalidArguments, Refusal
from cliquet.store import GitFailed, Gone, StoreError
from cliquet.tools import (
    APP,
    ASK_FOR_FILE,
    BEGIN_TRANSACTION,
    BUILT_IN,
    CHANGES_SINCE,
    CLAIM_ID,
    CLAIMS,
    CLIQUET,
    COMMIT_TRANSACTION,
    DATA_VERSION,
    DISMISS,
    EFFECT_DONE,
    EFFECT_FAILED,
    EFFECTS,
    EFFECTS_LIMIT,
    HISTORY,
    HISTORY_LIMIT,
    INBOX,
    INBOX_ADD,
    INBOX_ITEM,
    INBOX_LIMIT,
    INBOX_STATUSES,
    NEEDS_YOU,
    NEEDS_YOU_LIMIT,
    PREFIX,
    RELEASE_CLAIM,
    RENEW_CLAIM,
    REVERT,
    ROLLBACK_TRANSACTION,
    TAKE_CLAIM,
    TRANSACTION_CALLS,
    reserved,
)
from cliquet.tools import TRANSACTION as TRANSACTION_ARGUMENT
from cliquet.words import listed

from .answers import OldData, TooLarge, bounded, claim_answer, history_entry
from .call_keys import CallKeys
from .parts import Parts
from .program_run import DataMoved, FileKey, ProgramRun
from .served import ServedApp
from .writes import Write

# What an action call answers in a read-only program.
READ_ONLY = (
    "This program runs read_only, so it can't change data, and {name} wasn't called. Run it "
    "without read_only to change data."
)
PROGRAM_ARGUMENTS = (
    "{names} can't be given to {name}: Cliquet's arguments apply to the whole program, so "
    f"give them to it, without the {PREFIX} prefix, and call {{name}} without them."
)
# What a built-in takes, by the name a program gave it with before built-ins were on `cliquet`.
_OLD_CLAIM = "app_claim"
_RENAMED = {"app_transaction": TRANSACTION_ARGUMENT, _OLD_CLAIM: CLAIM_ID}
# What a call given a claim of its own is told: claims are given to the whole program.
CLAIMS_TO_THE_PROGRAM = (
    f"{{name}} doesn't take {_OLD_CLAIM}: give the ids of the claims you took in earlier programs "
    f"to the whole program, as the program's {CLAIMS}, and call {{name}} without it."
)
# What a program that asks for a file is told: the person uploads it before the program runs.
ASK_IN_A_PROGRAM = (
    f"{ASK_FOR_FILE} isn't a function of a program, so it wasn't called: the person uploads "
    f"the file before a program can pass it. Call the tool {ASK_FOR_FILE} (ask_for_app_file on "
    "the person's endpoint), then pass the reference it gives once the person says the file is "
    f"in. A server with no upload page refuses {ASK_FOR_FILE} at an app's own address: there "
    "the person sends the file from their own assistant."
)
# What a file argument must be, in a call or a program.
A_REFERENCE = (
    f"{{argument}} must be the reference {ASK_FOR_FILE} gave, a string: never the file's contents."
)
# Those of Cliquet's functions a builder's program reaches on a preview too, where each call is
# a run of its own: all but a transaction's and a claim's.
PROGRAM_BUILT_INS = (
    HISTORY,
    CHANGES_SINCE,
    REVERT,
    NEEDS_YOU,
    DISMISS,
    EFFECT_DONE,
    EFFECT_FAILED,
    EFFECTS,
    INBOX_ADD,
    INBOX,
    INBOX_ITEM,
)


def _no_lock(why: str) -> str:
    """What a read-only program is told by a function that changes something of Cliquet's own,
    and `why` it needs the lock."""
    return (
        "This program runs read_only, so it takes no lock, and {name} wasn't called: "
        f"{why} under the app's lock. Run it without read_only."
    )


READ_ONLY_CLAIMS = _no_lock("claims change")
READ_ONLY_DISMISS = _no_lock("what needs you changes")
READ_ONLY_INBOX = _no_lock("an item is kept")
READ_ONLY_REPORT = _no_lock("an effect's report is kept")
# Why a program can't mix a change of its own, kept when it ends, with what acts at once.
CHANGED_FIRST = (
    "This program changed data, which is kept only when it ends, so {name} wasn't called: it "
    "takes effect at once. Call {name} in a program of its own."
)
ACTED_FIRST = (
    "This program began, committed or rolled back a transaction, which took effect at once, so "
    "it can't change data too, and {name} wasn't called. Make the change in a program of its "
    f"own, with {TRANSACTION_ARGUMENT} to make it in the transaction."
)
DISMISSED_FIRST = (
    f"This program called {CLIQUET}.{{acted}}, which took effect at once, so it can't change "
    "data too, and {name} wasn't called. Make the change in a program of its own."
)
# The functions that act at once whose program is told `DISMISSED_FIRST`.
_AT_ONCE = (DISMISS, EFFECT_DONE, EFFECT_FAILED, INBOX_ADD)
IN_ITS_TRANSACTION = (
    "This program runs in transaction {transaction}, so it can't begin, commit or roll back "
    "one, and {name} wasn't called. Call {name} in a program of its own, without "
    f"{TRANSACTION_ARGUMENT}."
)


class ProgramCalls:
    """Answers the calls of one app's programs."""

    def __init__(self, app: ServedApp, parts: Parts) -> None:
        self.app, self.parts = app, parts
        # What answers each of Cliquet's functions, given the run, the function's name and its
        # arguments as sent: the value the program gets, or an exception `answer` tells it.
        self._built_ins: dict[str, Callable[[ProgramRun, str, dict[str, Any]], Any]] = {
            HISTORY: self._history,
            CHANGES_SINCE: self._changes_since,
            REVERT: self._revert,
            NEEDS_YOU: self._needs_you,
            DISMISS: self._dismiss,
            EFFECTS: self._effects,
            EFFECT_DONE: self._report,
            EFFECT_FAILED: self._report,
            INBOX: self._inbox,
            INBOX_ITEM: self._inbox_item,
            INBOX_ADD: self._inbox_add,
            TRANSACTION_CALLS: self._transaction_calls,
            BEGIN_TRANSACTION: self._begin,
            COMMIT_TRANSACTION: self._commit,
            ROLLBACK_TRANSACTION: self._rollback,
            TAKE_CLAIM: self._take_claim,
            RENEW_CLAIM: self._renew_claim,
            RELEASE_CLAIM: self._release_claim,
        }

    def answer(self, run: ProgramRun, call: Call) -> Answer:
        """Answer one call of a program's run. Raises `DataMoved` when someone committed since
        the run began, and anything a call can't answer, such as the app failing."""
        if run.ref is not None:
            self.check_base(run)
        try:
            return Returned(self._value(run, call))
        except Refused as error:
            return Raised(REFUSED, error.message)
        except Denied as error:
            return Raised(DENIED, str(error))
        except (InvalidArguments, OldData) as error:
            return Raised(WRONG_ARGUMENTS, str(error))
        except TooLarge as error:
            # The caller asked for too much: the same kind as wrong arguments, since narrower
            # ones are the way out. Its size is told only to the owner, so never here.
            return Raised(WRONG_ARGUMENTS, error.caller_text())

    def check_base(self, run: ProgramRun) -> None:
        """Raise `DataMoved` if someone committed since a program's run began: never for a direct
        run, which reads the data as it is."""
        if not run.direct and self.app.store.head() != run.base:
            raise DataMoved

    def _value(self, run: ProgramRun, call: Call) -> Any:
        """What a call answers."""
        name, arguments = call.function, dict(call.arguments)
        actions, queries = self.app.declared.actions, self.app.declared.queries
        own = call.namespace == APP and (name in actions or name in queries)
        built_in = call.namespace == CLIQUET and name in BUILT_IN
        if not own and not built_in:
            raise InvalidArguments(self._no_function(call.namespace, name))
        if call.positional:
            # Values given by position that no one named, as for a function the caller's
            # role may not call: refused, never dropped.
            owner = self.app.is_owner(run.caller)
            usable = app_functions(self.app.manifest, run.caller.role, owner=owner)
            raise InvalidArguments(not_named(call, signatures(usable.namespaces)))
        theirs = [key for key in arguments if reserved(key)]
        if theirs:
            raise InvalidArguments(_program_arguments(name, theirs, built_in))
        if built_in:
            if name not in self._built_ins:
                raise InvalidArguments(self._no_function(CLIQUET, name))
            return self._built_ins[name](run, name, arguments)
        if name in actions:
            return self._action(run, name, arguments)
        self.parts.reads.check_query(run.caller, name)
        return self.parts.reads.query_at(run.caller, name, arguments, self._state(run))

    def _no_function(self, namespace: str, name: str) -> str:
        """What a program's call of a function it doesn't have is told: where it is, when it
        is on the other namespace or had an older name, or to look at the app's functions."""
        if name.removeprefix(PREFIX) == ASK_FOR_FILE:
            return ASK_IN_A_PROGRAM
        if namespace not in (APP, CLIQUET):
            return (
                f"There is no {namespace}: call the app's functions on {APP}, and Cliquet's "
                f"built-ins on {CLIQUET}."
            )
        unprefixed = name.removeprefix(PREFIX)
        if namespace == APP and unprefixed in BUILT_IN:
            return (
                f"There is no function {APP}.{name}: Cliquet's built-ins are called on "
                f"{CLIQUET}, without a prefix, as {CLIQUET}.{unprefixed}(...)."
            )
        if namespace == CLIQUET and name in (
            *self.app.declared.actions,
            *self.app.declared.queries,
        ):
            return (
                f"There is no function {CLIQUET}.{name}: the app's own functions are called on "
                f"{APP}, as {APP}.{name}(...)."
            )
        return f"There is no function {namespace}.{name}: see describe_app."

    # What a function checks before it does anything. Each does so in its own order.

    def _check_gets(self, run: ProgramRun, name: str) -> None:
        """Raise `InvalidArguments` when Cliquet's function `name` isn't one of the caller's, as
        for one that doesn't exist."""
        if not BUILT_IN[name].gets(self.app.access(run.caller)):
            raise InvalidArguments(self._no_function(CLIQUET, name))

    def _given(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The arguments a call gave Cliquet's function `name`, but those left out as None.
        Raises `InvalidArguments` saying what is wrong with them."""
        access = self.app.access(run.caller)
        problem = BUILT_IN[name].problem(access, arguments, program=True)
        if problem is not None:
            raise InvalidArguments(problem)
        return {key: value for key, value in arguments.items() if value is not None}

    def _check_at_once(self, run: ProgramRun, name: str, read_only: str) -> None:
        """Raise `Denied` unless the run may call a function that takes effect at once, outside
        the program's change: a read-only one never may, as `read_only` tells it, nor one that
        changed data, which is kept only when it ends. Once called, the run remembers it
        (`ProgramRun.act`)."""
        if run.ref is None:
            raise Denied(read_only.format(name=name))
        if run.one_change and run.calls:
            raise Denied(CHANGED_FIRST.format(name=name))

    # The app's actions, and what changes its data.

    def _action(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Run an action on a program's branch, as `call` runs one. Its file argument is the
        reference `ask_for_file` gave, or an inbox item's file, which the run's uploads take.
        It passes the claims the program was given and those it took."""
        caller, spec = run.caller, self.app.declared.actions[name]
        self.app.authorize(caller, spec["roles"], f"the action {name!r}")
        self.parts.items.check_named(spec, arguments)
        key = _file_key(spec, arguments)

        def act(files: dict[str, bytes], now: datetime) -> Changes | Refusal:
            inputs = None if key is None else {key[1]: run.uploads.take(key)}
            return self.app.engine.run_action(caller, now, name, arguments, files, inputs=inputs)

        keys = CallKeys.of(spec, passed=run.claims.passed, given=run.claims.given)
        keys = keys.within(run.pending(), run.freed)
        outcome = self._write(run, Write(caller, name, act, arguments, keys=keys))
        if key is not None and outcome.commit is not None:
            run.taken.add(key)
        return outcome.result

    def _write(self, run: ProgramRun, write: Write) -> Committed:
        """Make a write on a program's branch, holding the write lock only meanwhile, or in its
        transaction, as a call in it is made, and remember it. Raises `Refused` when it is
        refused, and `Denied` for any write in a read-only run, or after what took effect at
        once."""
        if run.ref is None:
            raise Denied(READ_ONLY.format(name=write.label))
        if run.one_change and run.acted:
            acted = next((name for name in run.acted if name in _AT_ONCE), None)
            told = ACTED_FIRST if acted is None else DISMISSED_FIRST
            raise Denied(told.format(name=write.label, acted=acted))
        if run.transaction is not None:
            trailers = {**write.trailers, **run.trailers}
            outcome = self.parts.writes.make(replace(write, trailers=trailers), run.transaction)
        else:
            with self.app.locked() as now:
                self.check_base(run)
                outcome = self.parts.writes.attempt(write, run.ref, now)
        if isinstance(outcome, Refusal):
            raise _refused(outcome)
        run.made(write, outcome)
        return outcome

    # Cliquet's functions on the history. What they answer outlives the run.

    def _history(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """The changes the caller may see, those of this run included."""
        given = self._given(run, name, arguments)
        self.app.authorize(run.caller, None, "the history")
        limit = given.get("limit", HISTORY_LIMIT)
        entries = self.parts.history.entries(
            run.caller, self._state(run), limit, given.get("since")
        )
        return bounded(name, [history_entry(entry) for entry in entries])

    def _changes_since(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """What changed in a query's answer, between versions that outlive the run."""
        given = self._given(run, name, arguments)
        self.app.authorize(run.caller, None, "the history")
        state = self._state(run)
        query, more = given["query"], given.get("arguments", {})
        self.parts.history.check_changes(run.caller, query, more)
        changes = self.parts.history.changes(run.caller, query, more, given["since"], state)
        for key in ("then", "now"):
            changes[key] = self._kept_version(run, changes[key])
        return changes

    def _revert(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Undo one of the caller's changes, or a call of this run."""
        given = self._given(run, name, arguments)
        self.app.authorize(run.caller, None, "the history")
        state = self._state(run)
        with _wrong_for_the_store():
            undo = self.parts.history.undo(run.caller, given["commit"], state)
        outcome = self._write(run, undo)
        # The commits of a run kept as one change are squashed into one when it ends, and never
        # kept: the program's own commit keeps the undo.
        commit = None if run.one_change else outcome.commit
        return {"commit": commit, "files": outcome.files}

    def _state(self, run: ProgramRun) -> str | None:
        """The commit a program's run reads: its transaction's last, the data as it is for a
        direct run, its branch's last, or the one it began from."""
        if run.transaction is not None:
            return self.app.state(run.caller, run.transaction)
        if run.direct:
            return self.app.store.head()
        if run.ref is None:
            return run.base
        return self.app.store.head(run.ref) or run.base

    def _kept_version(self, run: ProgramRun, commit: str | None) -> str | None:
        """A commit a program's run read, as a version that outlives it: `commit` itself when
        the data it began from holds it, else the version it began from, from which nothing
        the run changed is missed. A direct run's commits are kept as they are made, and a
        transaction's as long as it is."""
        if run.direct or commit is None or commit == run.base:
            return commit
        if run.base is not None and self.app.store.is_ancestor(commit, run.base):
            return commit
        return run.base

    # Cliquet's functions on what waits for someone: a dismissal, a report and an add take
    # effect at once.

    def _needs_you(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """What needs the caller."""
        given = self._given(run, name, arguments)
        self._check_gets(run, name)
        limit = given.get("limit", NEEDS_YOU_LIMIT)
        return self.parts.needs_you.listing(run.caller, limit=limit)

    def _dismiss(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Dismiss an item of what needs the caller."""
        given = self._given(run, name, arguments)
        self._check_gets(run, name)
        self._check_at_once(run, name, READ_ONLY_DISMISS)
        found = self.parts.needs_you.dismiss(run.caller, given["key"])
        run.act(name)
        return found

    def _effects(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """The effects the caller may see."""
        self._check_gets(run, name)
        given = self._given(run, name, arguments)
        limit = given.get("limit", EFFECTS_LIMIT)
        return self.parts.effects.listing(run.caller, given.get("status"), limit)

    def _report(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Report an effect done, or failed."""
        self._check_gets(run, name)
        given = self._given(run, name, arguments)
        self._check_at_once(run, name, READ_ONLY_REPORT)
        reported = self.parts.effects.report(
            run.caller,
            fx.DONE if name == EFFECT_DONE else fx.FAILED,
            given.get(CLAIM_ID),
            given.get("key"),
            result=given.get("result"),
            reason=given.get("reason"),
        )
        run.act(name)
        return reported

    def _inbox(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """The inbox's items the caller may handle."""
        self._check_gets(run, name)
        given = self._given(run, name, arguments)
        return self.parts.items.listing(
            run.caller,
            given.get("kind"),
            given.get("status", INBOX_STATUSES[0]),
            given.get("subject"),
            given.get("limit", INBOX_LIMIT),
        )

    def _inbox_item(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """One item of the inbox, whole."""
        self._check_gets(run, name)
        return self.parts.items.item(run.caller, self._given(run, name, arguments)["key"])

    def _inbox_add(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Add an item to the inbox, whose handler's change is kept on its own."""
        self._check_gets(run, name)
        given = self._given(run, name, arguments)
        self._check_at_once(run, name, READ_ONLY_INBOX)
        added = self.parts.arrivals.add_tool(run.caller, given, run.claims.agent, run.handling)
        run.act(name)
        return added

    # A transaction's functions, as its tools: all but listing its calls take effect at once.

    def _transaction_calls(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """The calls of the caller's open transaction."""
        given = self._given(run, name, arguments)
        return self.parts.transactions.calls(run.caller, given[TRANSACTION_ARGUMENT])

    def _begin(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Begin a transaction."""
        self._transaction_given(run, name, arguments)
        with _wrong_for_the_store():
            record = self.parts.transactions.begin_record(run.caller)
        run.act(name)
        return {"transaction": record.id, DATA_VERSION: record.base}

    def _commit(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Commit the caller's open transaction."""
        transaction = self._transaction_given(run, name, arguments)[TRANSACTION_ARGUMENT]
        with _wrong_for_the_store():
            outcome = self.parts.transactions.commit(run.caller, transaction, run.claims.agent)
        if isinstance(outcome, Refusal):
            # One refused because the data moved ends the transaction all the same.
            if self.app.transactions.ended_at(transaction, self.app.now()) is not None:
                run.act(name)
            raise _refused(outcome)
        run.act(name)
        committed: dict[str, Any] = {"commits": outcome.commits, "files": outcome.files}
        if outcome.commit is not None:
            committed[DATA_VERSION] = outcome.commit
        if outcome.effects is not None:
            committed["effects"] = outcome.effects
        return committed

    def _rollback(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> None:
        """Roll back the caller's open transaction."""
        given = self._transaction_given(run, name, arguments)
        with _wrong_for_the_store():
            self.parts.transactions.rollback(run.caller, given[TRANSACTION_ARGUMENT])
        run.act(name)

    def _transaction_given(
        self, run: ProgramRun, name: str, arguments: dict[str, Any]
    ) -> dict[str, Any]:
        """The arguments of a call that begins, commits or rolls back a transaction, once the
        run may make it: one in a transaction never may."""
        given = self._given(run, name, arguments)
        self._check_at_once(run, name, READ_ONLY)
        if run.transaction is not None:
            raise Denied(IN_ITS_TRANSACTION.format(transaction=run.transaction, name=name))
        return given

    # Cliquet's functions on claims, which outlive the program: they take effect at once, and
    # a run that changed data may still call them.

    def _take_claim(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Take a claim: one taken in a transaction ends with it. A run again that takes the
        same keys gets the same one."""
        given = self._claim_given(run, name, arguments)
        known = run.claims.known(given["keys"])
        with _ended_is_refused():
            record = None if known is None else self.app.claims.settled(known, self.app.now())
            if record is None or record.ended is not None:
                record = self.parts.claims.take(
                    run.caller,
                    given["keys"],
                    given.get("minutes"),
                    token_name=run.claims.agent,
                    request_id=run.claims.request_id,
                    transaction=run.transaction,
                )
        if isinstance(record, Refusal):
            raise _refused(record)
        run.claims.add(record)
        return claim_answer(record)

    def _renew_claim(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Make a claim last longer."""
        given = self._claim_given(run, name, arguments)
        with _ended_is_refused():
            record = self.parts.claims.renew(run.caller, given[CLAIM_ID], given.get("minutes"))
        if isinstance(record, Refusal):
            raise _refused(record)
        return claim_answer(record)

    def _release_claim(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> Any:
        """Release a claim. A run kept as one change can't release one its change relies on, as
        its change would then be kept with none."""
        given = self._claim_given(run, name, arguments)
        relied = run.relied if run.one_change else ()
        with _ended_is_refused():
            record = self.parts.claims.release_named(run.caller, given[CLAIM_ID], relied)
        # One the program was given and released is passed no more: its later calls are told of
        # a key it held as of any other free key.
        run.claims.given -= {record.id}
        return claim_answer(record)

    def _claim_given(self, run: ProgramRun, name: str, arguments: dict[str, Any]) -> dict[str, Any]:
        """The arguments of a call on claims, once the run may make it."""
        self._check_gets(run, name)
        if run.ref is None:
            raise Denied(READ_ONLY_CLAIMS.format(name=name))
        return self._given(run, name, arguments)


def _file_key(spec: dict[str, Any], arguments: dict[str, Any]) -> FileKey | None:
    """The file a call of the action of `spec` takes: None for one that takes none. Raises
    `InvalidArguments` for a file argument that isn't a reference."""
    argument = spec.get("file_argument")
    if not isinstance(argument, str) or arguments.get(argument) is None:
        return None
    reference = arguments[argument]
    if not isinstance(reference, str) or not reference:
        raise InvalidArguments(A_REFERENCE.format(argument=argument))
    return spec["name"], argument, reference


def _refused(refusal: Refusal) -> Refused:
    """A refusal as the exception a program gets."""
    return Refused(refusal.message or str(refusal))


@contextmanager
def _wrong_for_the_store() -> Generator[None]:
    """What the store says of a commit or a transaction it can't use is about the arguments. A
    git command that failed isn't, nor an app that went, and stops the program."""
    try:
        yield
    except GitFailed, Gone:
        raise
    except StoreError as error:
        raise InvalidArguments(str(error)) from error


@contextmanager
def _ended_is_refused() -> Generator[None]:
    """A call on a claim that ended is refused: nothing is wrong with its arguments."""
    try:
        yield
    except cl.ClaimEnded as error:
        raise Refused(str(error)) from error


def _program_arguments(name: str, given: list[str], built_in: bool) -> str:
    """Why a program's call of `name` can't take Cliquet's arguments `given`: a built-in that
    takes one of them by its own name says so, and so does an action given a claim."""
    if not built_in and _OLD_CLAIM in given:
        return CLAIMS_TO_THE_PROGRAM.format(name=name)
    if built_in:
        takes = BUILT_IN[name].required
        renamed = [(old, new) for old, new in _RENAMED.items() if old in given and new in takes]
        if renamed:
            old, new = renamed[0]
            return f"{CLIQUET}.{name} takes {new}, not {old}: call {CLIQUET}.{name}({new}=...)."
    return PROGRAM_ARGUMENTS.format(names=listed(given), name=name)
