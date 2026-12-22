"""The calls of a program's run, each answered as the tool it names answers it.

A program reaches the app's actions and queries, and Cliquet's built-ins. What a call can't do
is an exception the program may catch, with the kind and the words these messages give.
"""

from datetime import datetime
from typing import Any

from cliquet import claims as cl
from cliquet import effects as fx
from cliquet.context import Caller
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
from cliquet.store import REVERTS, GitFailed, StoreError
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
    REVERT_ACTION,
    ROLLBACK_TRANSACTION,
    TAKE_CLAIM,
    TRANSACTION_CALLS,
    access,
    listed,
    reserved,
)
from cliquet.tools import TRANSACTION as TRANSACTION_ARGUMENT
from cliquet.worker import Changes, Committed, InvalidArguments, Refusal

from .answers import OldData, TooLarge, bounded, claim_answer, history_entry
from .call_keys import Asking, Claiming, Completing
from .parts import Parts
from .program_run import DataMoved, FileKey, ProgramRun
from .served import ServedApp
from .writes import Run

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
# The built-in tools a program reaches as functions of the app.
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
# The built-ins on effects, which a program reaches as functions of the app too: a report acts
# at once, outside the program's change.
PROGRAM_EFFECTS = (EFFECT_DONE, EFFECT_FAILED, EFFECTS)
# The built-ins on the inbox, which a program reaches as functions of the app too: an add acts
# at once, outside the program's change.
PROGRAM_INBOX = (INBOX_ADD, INBOX, INBOX_ITEM)
# A transaction's tools, which a program reaches as functions of the app too.
PROGRAM_TRANSACTIONS = (
    BEGIN_TRANSACTION,
    TRANSACTION_CALLS,
    COMMIT_TRANSACTION,
    ROLLBACK_TRANSACTION,
)
# The functions on claims, which a program reaches as functions of the app too: they act at
# once, outside the program's change, and outlive it.
PROGRAM_CLAIMS = (TAKE_CLAIM, RENEW_CLAIM, RELEASE_CLAIM)
# What a call on claims answers in a read-only program, which takes no lock.
READ_ONLY_CLAIMS = (
    "This program runs read_only, so it takes no lock, and {name} wasn't called: claims change "
    "under the app's lock. Run it without read_only."
)
READ_ONLY_DISMISS = (
    f"This program runs read_only, so it takes no lock, and {DISMISS} wasn't called: what needs "
    "you changes under the app's lock. Run it without read_only."
)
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
READ_ONLY_INBOX = (
    f"This program runs read_only, so it takes no lock, and {INBOX_ADD} wasn't called: an item "
    "is kept under the app's lock. Run it without read_only."
)
READ_ONLY_REPORT = (
    "This program runs read_only, so it takes no lock, and {name} wasn't called: an effect's "
    "report is kept under the app's lock. Run it without read_only."
)
IN_ITS_TRANSACTION = (
    "This program runs in transaction {transaction}, so it can't begin, commit or roll back "
    "one, and {name} wasn't called. Call {name} in a program of its own, without "
    f"{TRANSACTION_ARGUMENT}."
)


class ProgramCalls:
    """Answers the calls of one app's programs."""

    def __init__(self, app: ServedApp, parts: Parts) -> None:
        self.app, self.parts = app, parts

    def answer(self, caller: Caller, run: ProgramRun, call: Call) -> Answer:
        """Answer one call of a program's run. Raises `DataMoved` when someone committed since
        the run began, and anything a call can't answer, such as the app failing."""
        name, arguments = call.function, dict(call.arguments)
        if run.ref is not None:
            self.check_base(run)
        own = call.namespace == APP and (
            name in self.app.declared.actions or name in self.app.declared.queries
        )
        built_in = call.namespace == CLIQUET and name in BUILT_IN
        if not own and not built_in:
            return Raised(WRONG_ARGUMENTS, self._no_function(call.namespace, name))
        if call.positional:
            # Values given by position that no one named, as for a function the caller's
            # role may not call: refused, never dropped.
            usable = app_functions(self.app.manifest, caller.role, owner=self.app.is_owner(caller))
            return Raised(WRONG_ARGUMENTS, not_named(call, signatures(usable.namespaces)))
        theirs = [key for key in arguments if reserved(key)]
        if theirs:
            return Raised(WRONG_ARGUMENTS, _program_arguments(name, theirs, built_in))
        try:
            if own and name in self.app.declared.actions:
                return self._action(caller, run, name, arguments)
            if own:
                self.parts.reads.check_query(caller, name)
                state = self._state(caller, run)
                return Returned(self.parts.reads.query_at(caller, name, arguments, state))
            if name in PROGRAM_BUILT_INS:
                return self._built_in(caller, run, name, arguments)
            if name in PROGRAM_TRANSACTIONS:
                return self._transaction(caller, run, name, arguments)
            if name in PROGRAM_CLAIMS and BUILT_IN[name].gets(self.app.access(caller)):
                return self._claim(caller, run, name, arguments)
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
        return Raised(WRONG_ARGUMENTS, self._no_function(call.namespace, name))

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

    def _action(
        self, caller: Caller, run: ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """Run an action on a program's branch, as `call` runs one. Its file argument is the
        reference `ask_for_file` gave, or an inbox item's file, which the run's uploads take.
        It passes the claims the program was given and those it took."""
        spec = self.app.declared.actions[name]
        self.app.authorize(caller, spec["roles"], f"the action {name!r}")
        self.parts.items.check_named(spec, arguments)
        claiming = self.parts.writes.claiming(name, arguments, run.claims.passed, run.claims.given)
        completing = self.parts.writes.completing(name, arguments, run.claims.passed)
        asking = self.parts.writes.asking(name, arguments, run.pending(), run.freed)
        argument = spec.get("file_argument")
        reference = arguments.get(argument) if isinstance(argument, str) else None
        key: FileKey | None = None
        if isinstance(argument, str) and reference is not None:
            if not isinstance(reference, str) or not reference:
                return Raised(WRONG_ARGUMENTS, A_REFERENCE.format(argument=argument))
            key = (name, argument, reference)

        def write(files: dict[str, bytes], now: datetime) -> Changes | Refusal:
            inputs = None if key is None else {key[1]: run.uploads.take(key)}
            return self.app.engine.run_action(caller, now, name, arguments, files, inputs=inputs)

        outcome = self._write(caller, run, name, write, {}, arguments, claiming, completing, asking)
        if isinstance(outcome, Raised):
            return outcome
        if key is not None and outcome.commit is not None:
            run.taken.add(key)
        return Returned(outcome.result)

    def _built_in(
        self, caller: Caller, run: ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """Answer a program's call of a built-in tool, on its branch. What it answers outlives
        the run: the versions `changes_since` answers are kept ones (`_kept_version`), and
        in a run kept as one change, `revert` answers no commit, since the program's own
        commit keeps the undo."""
        if name in PROGRAM_EFFECTS:
            return self._effects(caller, run, name, arguments)
        if name in PROGRAM_INBOX:
            return self._inbox(caller, run, name, arguments)
        tool = BUILT_IN[name]
        problem = tool.problem(access(self.app.manifest, caller.role), arguments, program=True)
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        given = {key: value for key, value in arguments.items() if value is not None}
        if name in (NEEDS_YOU, DISMISS):
            return self._needs_you(caller, run, name, given)
        self.app.authorize(caller, None, "the history")
        state = self._state(caller, run)
        if name == HISTORY:
            limit = given.get("limit", HISTORY_LIMIT)
            entries = self.parts.history.entries(caller, state, limit, given.get("since"))
            return Returned(bounded(name, [history_entry(entry) for entry in entries]))
        if name == CHANGES_SINCE:
            query, since = given["query"], given["since"]
            more = given.get("arguments", {})
            self.parts.history.check_changes(caller, query, more)
            changes = self.parts.history.changes(caller, query, more, since, state)
            # The run's own commits are never kept: a version it would name is its base's.
            for key in ("then", "now"):
                changes[key] = self._kept_version(run, changes[key])
            return Returned(changes)
        try:
            write, trailers, kept = self.parts.history.undo(caller, given["commit"], state)
        except StoreError as error:
            if isinstance(error, GitFailed):
                raise
            return Raised(WRONG_ARGUMENTS, str(error))
        outcome = self._write(caller, run, REVERT_ACTION, write, trailers, kept)
        if isinstance(outcome, Raised):
            return outcome
        # The run's own commits are squashed into one when it ends, and never kept.
        commit = None if run.one_change else outcome.commit
        return Returned({"commit": commit, "files": outcome.files})

    def _needs_you(
        self, caller: Caller, run: ProgramRun, name: str, given: dict[str, Any]
    ) -> Answer:
        """List what needs the caller, or dismiss an item of it. A dismissal acts at once,
        outside the program's change, as beginning a transaction does: a read-only run can't
        make one, a run kept as one change only before it changes data, and then changes
        none. Neither is a function of a caller who doesn't get it."""
        if not BUILT_IN[name].gets(self.app.access(caller)):
            return Raised(WRONG_ARGUMENTS, self._no_function(CLIQUET, name))
        if name == NEEDS_YOU:
            return Returned(
                self.parts.needs_you.listing(caller, limit=given.get("limit", NEEDS_YOU_LIMIT))
            )
        if run.ref is None:
            return Raised(DENIED, READ_ONLY_DISMISS)
        if run.one_change and run.calls:
            return Raised(DENIED, CHANGED_FIRST.format(name=DISMISS))
        found = self.parts.needs_you.dismiss(caller, given["key"])
        if run.one_change:
            # It took effect at once: the run is never run again, and changes no data after it.
            run.act(name)
        return Returned(found)

    def _effects(
        self, caller: Caller, run: ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """List the effects the caller may see, or report one. A report acts at once, outside the
        program's change, as a dismissal does (`_needs_you`). Neither is a function of a caller
        who doesn't get it."""
        tool = BUILT_IN[name]
        usable = self.app.access(caller)
        if not tool.gets(usable):
            return Raised(WRONG_ARGUMENTS, self._no_function(CLIQUET, name))
        problem = tool.problem(usable, arguments, program=True)
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        given = {key: value for key, value in arguments.items() if value is not None}
        if name == EFFECTS:
            limit = given.get("limit", EFFECTS_LIMIT)
            return Returned(self.parts.effects.listing(caller, given.get("status"), limit))
        if run.ref is None:
            return Raised(DENIED, READ_ONLY_REPORT.format(name=name))
        if run.one_change and run.calls:
            return Raised(DENIED, CHANGED_FIRST.format(name=name))
        status = fx.DONE if name == EFFECT_DONE else fx.FAILED
        reported = self.parts.effects.report(
            caller,
            status,
            given.get(CLAIM_ID),
            given.get("key"),
            result=given.get("result"),
            reason=given.get("reason"),
        )
        if run.one_change:
            # It took effect at once: the run is never run again, and changes no data after it.
            run.act(name)
        return Returned(reported)

    def _inbox(
        self, caller: Caller, run: ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """List the inbox's items the caller may handle, read one, or add one. An add acts at
        once, outside the program's change, as a dismissal does (`_needs_you`): a handler's
        change is kept on its own. None is a function of a caller who doesn't get it."""
        tool = BUILT_IN[name]
        usable = self.app.access(caller)
        if not tool.gets(usable):
            return Raised(WRONG_ARGUMENTS, self._no_function(CLIQUET, name))
        problem = tool.problem(usable, arguments, program=True)
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        given = {key: value for key, value in arguments.items() if value is not None}
        if name == INBOX:
            status = given.get("status", INBOX_STATUSES[0])
            limit = given.get("limit", INBOX_LIMIT)
            listed = self.parts.items.listing(
                caller, given.get("kind"), status, given.get("subject"), limit
            )
            return Returned(listed)
        if name == INBOX_ITEM:
            return Returned(self.parts.items.item(caller, given["key"]))
        if run.ref is None:
            return Raised(DENIED, READ_ONLY_INBOX)
        if run.one_change and run.calls:
            return Raised(DENIED, CHANGED_FIRST.format(name=name))
        added = self.parts.arrivals.add_tool(caller, given, run.claims.agent, run.handling)
        if run.one_change:
            # It took effect at once: the run is never run again, and changes no data after it.
            run.act(name)
        return Returned(added)

    def _transaction(
        self, caller: Caller, run: ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """Answer a program's call of a transaction's tool, as the tool answers. Listing a
        transaction's calls only reads. Beginning, committing and rolling one back act at once,
        outside the program's own change, so a run kept as one change may do it only before
        it changes data, and then changes none (`_ProgramRun.acted`)."""
        problem = BUILT_IN[name].problem(
            access(self.app.manifest, caller.role), arguments, program=True
        )
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        if name == TRANSACTION_CALLS:
            return Returned(self.parts.transactions.calls(caller, arguments[TRANSACTION_ARGUMENT]))
        if run.ref is None:
            return Raised(DENIED, READ_ONLY.format(name=name))
        if run.transaction is not None:
            told = IN_ITS_TRANSACTION.format(transaction=run.transaction, name=name)
            return Raised(DENIED, told)
        if run.one_change and run.calls:
            return Raised(DENIED, CHANGED_FIRST.format(name=name))
        try:
            if name == BEGIN_TRANSACTION:
                record = self.parts.transactions.begin_record(caller)
                run.act(name)
                return Returned({"transaction": record.id, DATA_VERSION: record.base})
            transaction = arguments[TRANSACTION_ARGUMENT]
            if name == ROLLBACK_TRANSACTION:
                self.parts.transactions.rollback(caller, transaction)
                run.act(name)
                return Returned(None)
            # A commit refused because the data moved ends the transaction all the same.
            run.act(name)
            outcome = self.parts.transactions.commit(caller, transaction, run.claims.agent)
        except StoreError as error:
            if isinstance(error, GitFailed):
                raise
            return Raised(WRONG_ARGUMENTS, str(error))
        if isinstance(outcome, Refusal):
            return Raised(REFUSED, outcome.message or str(outcome))
        committed: dict[str, Any] = {"commits": outcome.commits, "files": outcome.files}
        if outcome.commit is not None:
            committed[DATA_VERSION] = outcome.commit
        if outcome.effects is not None:
            committed["effects"] = outcome.effects
        return Returned(committed)

    def _write(
        self,
        caller: Caller,
        run: ProgramRun,
        label: str,
        write: Run,
        trailers: dict[str, str],
        arguments: dict[str, Any],
        claiming: Claiming | None = None,
        completing: Completing | None = None,
        asking: Asking | None = None,
    ) -> Committed | Raised:
        """Run a write on a program's branch, holding the write lock only meanwhile, or in its
        transaction, as a call in it is made, and remember it as one of its calls if it changed
        the data. A refusal, or any write in a read-only run, is the exception the program
        gets."""
        if run.ref is None:
            return Raised(DENIED, READ_ONLY.format(name=label))
        if run.one_change and run.acted:
            acted = next((name for name in run.acted if name in _AT_ONCE), None)
            told = ACTED_FIRST if acted is None else DISMISSED_FIRST
            return Raised(DENIED, told.format(name=label, acted=acted))
        if run.transaction is not None:
            lines = {**trailers, **run.trailers}
            outcome = self.parts.writes.write(
                caller,
                label,
                write,
                lines,
                None,
                run.transaction,
                arguments,
                claiming=claiming,
                completing=completing,
                asking=asking,
            )
        else:
            with self.app.locked() as now:
                self.check_base(run)
                outcome = self.parts.writes.attempts(
                    caller,
                    label,
                    now,
                    write,
                    trailers,
                    None,
                    run.ref,
                    None,
                    claiming,
                    completing,
                    asking,
                )
        if isinstance(outcome, Refusal):
            return Raised(REFUSED, outcome.message or str(outcome))
        if outcome.commit is not None:
            run.calls.append({"action": label, "arguments": arguments})
            run.commits.append(outcome.commit)
            run.rely(outcome.relied, outcome.unheld)
            if run.one_change:
                # Asked for, and freed, once the run is kept. An undo of one of its own calls
                # takes back what that call asked for: the run never asks for it.
                run.asked += outcome.asked
                for key, commit in outcome.freed.items():
                    if commit in run.commits:
                        run.asked = [one for one in run.asked if one["key"] != key]
                    else:
                        run.freed[key] = commit
                # An undo of one of its own calls takes back what that call completes, which
                # nothing counted yet; of an earlier change, it reopens its items once kept.
                reverted = trailers.get(REVERTS)
                if reverted is not None and reverted in run.commits[:-1]:
                    run.uncomplete(reverted)
                elif reverted is not None:
                    run.reverted.append(reverted)
        run.answered += [key for key in outcome.answered if key not in run.answered]
        # A call that changed nothing completes its keys too, once the run ends.
        run.complete(outcome.completed, outcome.commit)
        return outcome

    def _claim(
        self, caller: Caller, run: ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """Take, renew or release a claim for a program, at once: claims outlive it. A take
        in a transaction ends with it. A run kept as one change can't release a claim its
        change relies on, as its change would then be kept with none."""
        if run.ref is None:
            return Raised(DENIED, READ_ONLY_CLAIMS.format(name=name))
        problem = BUILT_IN[name].problem(self.app.access(caller), arguments, program=True)
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        minutes, given = arguments.get("minutes"), arguments.get(CLAIM_ID)
        try:
            if name == TAKE_CLAIM:
                keys = arguments["keys"]
                known = run.claims.known(keys)
                record = None if known is None else self.app.claims.settled(known, self.app.now())
                if record is None or record.ended is not None:
                    record = self.parts.claims.take(
                        caller,
                        keys,
                        minutes,
                        token_name=run.claims.agent,
                        request_id=run.claims.request_id,
                        transaction=run.transaction,
                    )
                if isinstance(record, cl.Record):
                    run.claims.add(record)
            elif name == RENEW_CLAIM:
                record = self.parts.claims.renew(caller, given, minutes)
            else:
                record = self.parts.claims.release_named(
                    caller, given, run.relied if run.one_change else ()
                )
                # One the program was given and released is passed no more: its later calls
                # are told of a key it held as of any other free key.
                run.claims.given -= {record.id}
        except cl.ClaimEnded as error:
            return Raised(REFUSED, str(error))
        if isinstance(record, Refusal):
            return Raised(REFUSED, record.message or str(record))
        return Returned(claim_answer(record))

    def check_base(self, run: ProgramRun) -> None:
        """Raise `DataMoved` if someone committed since a program's run began: never for a direct
        run, which reads the data as it is."""
        if not run.direct and self.app.store.head() != run.base:
            raise DataMoved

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

    def _state(self, caller: Caller, run: ProgramRun) -> str | None:
        """The commit a program's run reads: its transaction's last, the data as it is for a
        direct run, its branch's last, or the one it began from."""
        if run.transaction is not None:
            return self.app.state(caller, run.transaction)
        if run.direct:
            return self.app.store.head()
        if run.ref is None:
            return run.base
        return self.app.store.head(run.ref) or run.base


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
