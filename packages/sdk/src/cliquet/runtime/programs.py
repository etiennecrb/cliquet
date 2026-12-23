"""Programs: an agent's code over the app's functions, kept as one change, or nothing.

A program runs on a branch of its own, `refs/app/programs/<run>`, and what it changed is
squashed into one commit on HEAD when it ends. One given a transaction makes its calls there.
"""

from contextlib import nullcontext
from dataclasses import dataclass
from datetime import datetime
from functools import partial
from typing import Any

from cliquet import transactions as tx
from cliquet.commits import CALLS, CODE, calls_value, change_message
from cliquet.context import Caller
from cliquet.execution import Answer, Call, Ended, Failed, Finished, Interpreter, Lost, Program
from cliquet.inputs import Inputs
from cliquet.outcomes import InvalidArguments, Outcome, Refusal
from cliquet.store import Gone, Moved
from cliquet.tools import CLIQUET, EXECUTE_ACTION, REQUEST_ID, TRANSACTION_CALLS
from cliquet.tools import TRANSACTION as TRANSACTION_ARGUMENT

from .answers import CHANGED, GONE_RUN, LOST_RUN, Executed, NotKept, data_version, kept_calls
from .arrivals import Handling
from .call_keys import Reliance
from .given import claim_ids, expected_version, sent_trailers
from .parts import Parts
from .program_branches import ProgramBranches
from .program_calls import ProgramCalls
from .program_run import DataMoved, ProgramClaims, ProgramRun, ProgramUploads
from .served import ServedApp
from .writes import ATTEMPTS, with_claims

# What a program is refused with after `ATTEMPTS` runs, each stopped by someone's commit.
KEPT_CHANGING = (
    f"The data kept changing while the program ran, so it ran {ATTEMPTS} times and nothing "
    "was kept. Run it again, or later."
)
# Why a program in a transaction has no request id: it isn't one change to find by its id.
NO_REQUEST_IN_TRANSACTION = (
    f"{REQUEST_ID} can't be given with {TRANSACTION_ARGUMENT}: a program in a transaction "
    "makes each call in it, and isn't one change found by its id. Leave it out; to see what a "
    f"program did in the transaction, call {CLIQUET}.{TRANSACTION_CALLS}."
)


@dataclass(frozen=True)
class _Execution:
    """What one `execute` was asked: the same for each run of its program."""

    caller: Caller
    program: Program
    interpreter: Interpreter
    person: str
    """Whose sandbox it runs in."""
    read_only: bool
    request_id: str | None
    trailers: dict[str, str]
    """What its commit keeps of the request id, the remark and the agent."""
    version: str | None
    """The version of the data it was decided on: it runs on no other."""
    uploads: ProgramUploads
    claims: ProgramClaims
    handling: Handling | None


class Programs:
    """Runs the programs of one app's callers, and keeps what each changed."""

    def __init__(self, app: ServedApp, parts: Parts) -> None:
        self.app, self.parts = app, parts
        self.calls = ProgramCalls(app, parts)
        self.branches = ProgramBranches(app)

    def execute(
        self,
        caller: Caller,
        program: Program,
        interpreter: Interpreter,
        *,
        person: str,
        read_only: bool = False,
        request_id: str | None = None,
        remark: str | None = None,
        if_unchanged_since: str | None = None,
        agent: str | None = None,
        transaction: str | None = None,
        files: Inputs | None = None,
        claims: list[str] | None = None,
        handling: Handling | None = None,
    ) -> Executed | NotKept | Outcome:
        """Run an agent's program over the app's functions as `caller`, in the sandbox of
        `person`, and keep what it changes as one commit, or nothing.

        It runs on a branch of its own, from the current commit. Each action call runs as
        `call` runs one, every invariant checked, and commits on that branch, holding the
        write lock only meanwhile; each query, and the history, read that branch. A refusal,
        a call the role may not make and wrong arguments are exceptions the program may
        catch; anything else, such as the app's code failing, goes on to the caller of
        `execute`, and nothing is kept.

        When it ends, its change is kept as one commit on the commit it began from, whose history
        entry lists its calls, so one undo reverses it all. An uncaught exception or a limit
        keeps nothing: the answer is `NotKept`. If someone commits meanwhile, it runs again from
        the start on the new data, up to `ATTEMPTS` runs, then is refused; so it does when the
        sandbox lost it (`Lost`), then raises it. One lost after it acted at once, or lost in a
        transaction, isn't run again: it is `NotKept`, with `LOST_RUN`, as one that acted at
        once is with `GONE_RUN` when its app then goes from its address. With
        `if_unchanged_since`, it runs only on that version, and is refused with `CHANGED` on any
        other, as a write is.

        `read_only` runs it on the current version, with no branch and no lock, and an action
        call raises `Denied`. A `request_id` already kept answers its commit again,
        `replayed`, without running: the program's value isn't stored. `remark` and `agent`
        are kept on the commit, as for a write.

        With a `transaction`, the caller's open one, each call is made in it, as a tool call with
        `transaction` is, for a person to review: see `_in_transaction`. A program that begins,
        commits or rolls back a transaction acts at once, outside its own change: from then on it
        reads the data as it is, changes none, and never runs again.

        A file argument is the reference `ask_for_file` gave, which `files` takes for the
        caller the first time a call takes it, or an inbox item's file (`item_file`). It is
        held while the program runs, again too, and used up only when the change of the call
        that took it is kept; else given back.

        The claims it takes outlive it, with its `request_id` and `agent`. Each of its calls
        passes them, and `claims`, the ids of claims the caller took in earlier programs, each of
        which must be the caller's own and live when a call relies on the claims it passes. A run
        again that takes the same keys gets the same claim back. A run kept as one change keeps
        nothing, and is refused, unless every claim its calls relied on still holds their keys
        when it ends, and no claim it didn't take holds a key they changed that nobody held.

        `handling` is told of the handlers of the items it adds, as `inbox_add` tells it.
        """
        self.app.authorize(caller, None, "programs")
        uploads = ProgramUploads(
            files, caller.id, lambda found: self.parts.items.file(caller, found)
        )
        execution = _Execution(
            caller,
            program,
            interpreter,
            person,
            read_only,
            request_id,
            sent_trailers(request_id, remark, agent),
            expected_version(if_unchanged_since),
            uploads,
            ProgramClaims(agent, request_id, claim_ids(claims)),
            handling,
        )
        try:
            if transaction is not None:
                return self._in_transaction(execution, transaction)
            return self._alone(execution)
        finally:
            uploads.settle()

    def answer(self, caller: Caller, call: Call) -> Answer:
        """Answer one call of a program whose every change is kept at once, as a write of its
        own, as a builder's program on a preview: its run is never one change, and never runs
        again. A refusal, a call the role may not make and wrong arguments are the `Raised`
        the program gets; anything else, such as the app's code failing, raises. It takes no
        file: a preview has none. Each call is a run of its own, so a call passes no claim:
        not even one an earlier call took."""
        run = ProgramRun(caller, None, "HEAD", ProgramUploads(None, caller.id), direct=True)
        return self.calls.answer(run, call)

    def _alone(self, execution: _Execution) -> Executed | NotKept | Outcome:
        """Run a program on a branch of its own, and keep its change as one commit: see
        `execute`."""
        read_only, version = execution.read_only, execution.version
        if not read_only:
            self.branches.sweep()
        lost: Lost | None = None
        for number in range(1, ATTEMPTS + 1):
            base = self.app.store.head()
            known = None if read_only else execution.request_id
            answered = self.parts.writes.answered(
                execution.caller, EXECUTE_ACTION, known, version, base
            )
            if answered is not None:
                return answered
            if not read_only:
                self.app.check_base(base)
            with nullcontext() if read_only else self.branches.opened(base) as branch:
                run = ProgramRun(
                    execution.caller,
                    base,
                    branch,
                    execution.uploads,
                    execution.claims,
                    handling=execution.handling,
                    number=number,
                )
                try:
                    with self.app.until_gone():
                        ended = self._ended(execution, run)
                        if isinstance(ended, Failed):
                            return NotKept(ended, run.calls, acted=tuple(run.acted))
                        if read_only:
                            return self._executed(run, ended, data_version(base))
                        return self._keep(execution, run, ended)
                except Gone:
                    if not run.acted:
                        raise
                    # As for a lost one: what it did at once is told, never done again.
                    return NotKept(GONE_RUN, run.calls, acted=tuple(run.acted))
                except Lost as error:
                    if run.acted:
                        # What it did at once can't be done again, nor be undone.
                        return NotKept(LOST_RUN, run.calls, acted=tuple(run.acted))
                    lost = error
                except DataMoved, Moved:
                    lost = None
        if lost is not None:
            raise lost
        return Refusal(message=CHANGED if version is not None else KEPT_CHANGING)

    def _in_transaction(
        self, execution: _Execution, transaction: str
    ) -> Executed | NotKept | Outcome:
        """Run a program in the caller's open transaction: each action call commits on the
        transaction's branch, as a tool call in it does, with the program's remark and agent,
        and the program is neither kept as one commit nor run again.

        It reads the transaction's data, and given a version, runs only on that version of it.
        When it stops before its end, its calls are taken out of the transaction, which is as
        it was before it, unless another call came between or after them: then they stay.
        """
        if execution.request_id is not None:
            raise InvalidArguments(NO_REQUEST_IN_TRANSACTION)
        caller = execution.caller
        self.app.authorize(caller, self.app.writer_roles(), "transactions")
        start = self.app.transactions.read_tip(caller.id, transaction, self.app.now())
        if execution.version is not None and execution.version != data_version(start):
            return Refusal(message=CHANGED)
        run = ProgramRun(
            caller,
            start,
            None if execution.read_only else tx.ref(transaction),
            execution.uploads,
            execution.claims,
            direct=True,
            transaction=transaction,
            trailers=execution.trailers,
            handling=execution.handling,
        )
        ended: Ended | None = None
        stayed = False
        try:
            ended = self._ended(execution, run)
        except Lost:
            # Never run again: it answers as one that stopped, with what its transaction holds.
            ended = LOST_RUN
        finally:
            if not isinstance(ended, Finished) and run.commits:
                try:
                    with self.app.until_gone(), self.app.locked() as now:
                        stayed = not self.app.transactions.drop_calls(
                            caller.id, transaction, start, run.commits, now
                        )
                except Gone:
                    # They went with the app, in its transaction.
                    stayed = True
            if isinstance(ended, Finished) or stayed:
                execution.uploads.keep(run.taken)
        if isinstance(ended, Failed):
            return NotKept(ended, run.calls, transaction, stayed)
        tip = run.commits[-1] if run.commits else start
        try:
            with self.app.until_gone():
                files = self.app.store.changed(start, tip) if run.commits else []
        except Gone:
            # The app moved since, with the transaction: what each call said it changed.
            files = sorted(run.files)
        calls = kept_calls(run.calls)
        return self._executed(run, ended, data_version(tip), files=files, calls=calls)

    def _ended(self, execution: _Execution, run: ProgramRun) -> Ended:
        """Run the program once, as `run`, and answer how it ended."""
        answer = partial(self.calls.answer, run)
        return execution.interpreter.run(execution.person, execution.program, answer)

    def _keep(self, execution: _Execution, run: ProgramRun, ended: Finished) -> Executed | Refusal:
        """Keep a finished run's change as one commit on the commit it began from, unless it is
        refused (`_refused`). Raises `DataMoved` if someone committed since. The keys its calls
        complete count once it is kept."""
        # Only this run moves its branch: its last commit is read once, without the lock.
        tip = None if run.ref is None else self.app.store.head(run.ref)
        files = [] if tip is None else self.app.store.changed(run.base, tip)
        if tip is None or not files:
            return self._changed_nothing(run, ended)
        caller, calls = run.caller, kept_calls(run.calls)
        with self.app.locked() as now:
            self.calls.check_base(run)
            refused = self._refused(run, now)
            if refused is not None:
                return refused
            self.app.store.check_clean()
            trailers = with_claims(execution.trailers, list(run.relied))
            lines = {CODE: self.app.code, **trailers, CALLS: calls_value(calls)}
            message = change_message(EXECUTE_ACTION, caller, lines, run.marks)
            commit = self.app.store.squash(run.base, tip, message, caller.id, now)
            self.app.store.advance(commit, run.base)
            asked = self.parts.writes.settle(
                caller,
                commit,
                run.marks,
                now,
                agent=run.claims.agent,
                request_id=run.claims.request_id,
                passed=run.claims.passed,
                reverted=run.reverted,
            )
        execution.uploads.keep(run.taken)
        return self._executed(
            run, ended, commit, commit=commit, files=files, calls=calls, asked=asked
        )

    def _changed_nothing(self, run: ProgramRun, ended: Finished) -> Executed:
        """What a finished run that changed no data answers. The keys its calls complete count,
        as long as it would not be refused: its work is done all the same. Raises `DataMoved`
        when it completes keys and someone committed since. One that acted at once leaves the
        data as it is now."""
        if run.completed:
            with self.app.locked() as now:
                # Never on a stale run: one whose data moved runs again, as any other.
                self.calls.check_base(run)
                if self._lost(run, now) is None:
                    passed = run.claims.passed
                    self.parts.writes.complete(run.caller, run.completed, passed, now, None)
        at = self.app.store.head() if run.acted else run.base
        return self._executed(run, ended, data_version(at))

    def _refused(self, run: ProgramRun, now: datetime) -> Refusal | None:
        """Why a run's change can't be kept, under the write lock: a claim no longer holds the
        keys its calls relied on it for, a claim the program didn't take holds a key they
        changed that nobody held, or an effect can't be asked, or undone, now. None when it
        may be."""
        lost = self._lost(run, now)
        if lost is not None:
            return Refusal(
                message=f"{lost} Nothing the program changed was kept: take a claim again, "
                "then run it again."
            )
        return self.parts.effects.refused(run.caller, run.marks, now)

    def _lost(self, run: ProgramRun, now: datetime) -> str | None:
        """Why a program's run may no longer keep what it did (`CallerClaims.lost`), under the
        claims it passed: None while it may."""
        return self.parts.claims.lost(
            run.caller,
            Reliance(run.relied, run.unheld),
            lambda claim: claim.id in run.claims.passed,
            now,
        )

    def _executed(
        self,
        run: ProgramRun,
        ended: Finished,
        version: str,
        *,
        commit: str | None = None,
        files: list[str] | None = None,
        calls: list[dict[str, Any]] | None = None,
        asked: list[dict[str, Any]] | None = None,
    ) -> Executed:
        """What a program that ran to its end answers, with what `run` kept, if anything. In an
        app with effects, it lists those `asked`, as `Effects.ask` answered them, then those it
        was answered without asking."""
        effects: list[dict[str, Any]] | None = None
        answered: list[str] = []
        if self.app.declared.effects:
            pending = run.pending()
            already = [key for key in run.answered if key not in pending]
            listed = self.parts.effects.of_keys(already, self.app.now())
            effects = [*(asked or []), *listed]
            answered = [one["key"] for one in listed]
        return Executed(
            ended.value,
            commit,
            files or [],
            calls or [],
            version,
            run.number,
            run.transaction,
            acted=tuple(run.acted),
            printed=ended.printed,
            effects=effects,
            answered=tuple(answered),
        )
