"""Programs: an agent's code over the app's functions, kept as one change, or nothing.

A program runs on a branch of its own, `refs/app/programs/<run>`, and what it changed is
squashed into one commit on HEAD when it ends. One given a transaction makes its calls there.
"""

import re
import secrets
import threading
from datetime import UTC, datetime, timedelta
from functools import partial
from pathlib import Path
from typing import Any

from cliquet import transactions as tx
from cliquet.context import Caller
from cliquet.execution import Answer, Call, Ended, Failed, Finished, Interpreter, Lost, Program
from cliquet.inputs import Inputs
from cliquet.store import CALLS, CODE, Moved, calls_value
from cliquet.tools import CLIQUET, EXECUTE_ACTION, REQUEST_ID, TRANSACTION_CALLS
from cliquet.tools import TRANSACTION as TRANSACTION_ARGUMENT
from cliquet.worker import InvalidArguments, Outcome, Refusal

from .answers import CHANGED, LOST_RUN, Executed, NotKept, data_version, kept_calls
from .arrivals import Handling
from .given import claim_ids, expected_version, sent_trailers
from .parts import Parts
from .program_calls import ProgramCalls
from .program_run import DataMoved, ProgramClaims, ProgramRun, ProgramUploads
from .served import ServedApp
from .writes import ATTEMPTS, PROGRAM_BRANCHES, commit_message, with_claims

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
_BRANCH = re.compile(re.escape(PROGRAM_BRANCHES) + r"p-([0-9]{1,12})-[0-9a-f]{16}")
# How long a program's branch is kept after it began and after its last commit, unless its run
# is live in this process: past it, the run that left it is taken as stopped.
_IDLE = timedelta(hours=1)
# The branches of the runs live in this process, by their repository's git folder.
_LIVE: set[tuple[Path, str]] = set()
_LIVE_LOCK = threading.Lock()


class Programs:
    """Runs the programs of one app's callers, and keeps what each changed."""

    def __init__(self, app: ServedApp, parts: Parts) -> None:
        self.app, self.parts = app, parts
        self.calls = ProgramCalls(app, parts)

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
        transaction, isn't run again: it is `NotKept`, with `LOST_RUN`. With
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
        passes them, and `claims`, the ids of claims the caller took in earlier programs, each
        of which must be the caller's own and live when a call relies on the claims it passes.
        A run again that takes the same keys gets the same claim back. A run
        kept as one change keeps nothing, and is refused, unless every claim its calls relied
        on still holds their keys when it ends, and no claim it didn't take holds a key they
        changed that nobody held.

        `handling` is told of the handlers of the items it adds, as `inbox_add` tells it.
        """
        self.app.authorize(caller, None, "programs")
        trailers = sent_trailers(request_id, remark, agent)
        version = expected_version(if_unchanged_since)
        uploads = ProgramUploads(
            files, caller.id, lambda found: self.parts.items.file(caller, found)
        )
        taken = ProgramClaims(agent, request_id, claim_ids(claims))
        try:
            if transaction is not None:
                if request_id is not None:
                    raise InvalidArguments(NO_REQUEST_IN_TRANSACTION)
                return self._in_transaction(
                    caller,
                    program,
                    interpreter,
                    person,
                    transaction,
                    read_only,
                    trailers,
                    version,
                    uploads,
                    taken,
                    handling,
                )
            return self._alone(
                caller,
                program,
                interpreter,
                person,
                read_only,
                request_id,
                trailers,
                version,
                uploads,
                taken,
                handling,
            )
        finally:
            uploads.settle()

    def _alone(
        self,
        caller: Caller,
        program: Program,
        interpreter: Interpreter,
        person: str,
        read_only: bool,
        request_id: str | None,
        trailers: dict[str, str],
        version: str | None,
        uploads: ProgramUploads,
        claims: ProgramClaims,
        handling: Handling | None,
    ) -> Executed | NotKept | Outcome:
        """Run a program on a branch of its own, and keep its change as one commit: see
        `execute`."""
        if not read_only:
            self._sweep()
        lost: Lost | None = None
        for runs in range(1, ATTEMPTS + 1):
            base = self.app.store.head()
            known = None if read_only else request_id
            answered = self.parts.writes.answered(caller, EXECUTE_ACTION, known, version, base)
            if answered is not None:
                return answered
            branch = None if read_only else self._branch(base)
            run = ProgramRun(base, branch, uploads, claims, handling=handling)
            try:
                ended = interpreter.run(person, program, partial(self.calls.answer, caller, run))
                acted = tuple(run.acted)
                if isinstance(ended, Failed):
                    return NotKept(ended, run.calls, acted=acted)
                if read_only:
                    version = data_version(base)
                    return Executed(
                        ended.value,
                        None,
                        [],
                        [],
                        version,
                        runs,
                        printed=ended.printed,
                        **self._effects(run),
                    )
                done = self._keep(caller, run, ended, trailers, runs)
                if isinstance(done, Executed) and done.commit is not None:
                    uploads.keep(run.taken)
                return done
            except Lost as error:
                if run.acted:
                    # What it did at once can't be done again, nor be undone.
                    return NotKept(LOST_RUN, run.calls, acted=tuple(run.acted))
                lost = error
            except DataMoved, Moved:
                lost = None
            finally:
                if branch is not None:
                    self._end_branch(branch)
        if lost is not None:
            raise lost
        return Refusal(message=CHANGED if version is not None else KEPT_CHANGING)

    def _in_transaction(
        self,
        caller: Caller,
        program: Program,
        interpreter: Interpreter,
        person: str,
        transaction: str,
        read_only: bool,
        trailers: dict[str, str],
        version: str | None,
        uploads: ProgramUploads,
        claims: ProgramClaims,
        handling: Handling | None,
    ) -> Executed | NotKept | Outcome:
        """Run a program in the caller's open transaction: each action call commits on the
        transaction's branch, as a tool call in it does, with the program's remark and agent,
        and the program is neither kept as one commit nor run again.

        It reads the transaction's data, and with `version`, runs only on that version of it.
        When it stops before its end, its calls are taken out of the transaction, which is as
        it was before it, unless another call came between or after them: then they stay.
        """
        self.app.authorize(caller, self.app.writer_roles(), "transactions")
        start = self.app.transactions.read_tip(caller.id, transaction, self.app.now())
        if version is not None and version != data_version(start):
            return Refusal(message=CHANGED)
        branch = None if read_only else tx.ref(transaction)
        run = ProgramRun(
            start,
            branch,
            uploads,
            claims,
            direct=True,
            transaction=transaction,
            trailers=trailers,
            handling=handling,
        )
        ended: Ended | None = None
        stayed = False
        try:
            ended = interpreter.run(person, program, partial(self.calls.answer, caller, run))
        except Lost:
            # Never run again: it answers as one that stopped, with what its transaction holds.
            ended = LOST_RUN
        finally:
            if not isinstance(ended, Finished) and run.commits:
                with self.app.locked() as now:
                    dropped = self.app.transactions.drop_calls(
                        caller.id, transaction, start, run.commits, now
                    )
                stayed = not dropped
            if isinstance(ended, Finished) or stayed:
                uploads.keep(run.taken)
        if isinstance(ended, Failed):
            return NotKept(ended, run.calls, transaction, stayed)
        assert ended is not None
        tip = run.commits[-1] if run.commits else start
        files = self.app.store.changed(start, tip) if run.commits else []
        calls = kept_calls(run.calls)
        version = data_version(tip)
        return Executed(
            ended.value,
            None,
            files,
            calls,
            version,
            1,
            transaction,
            printed=ended.printed,
            **self._effects(run),
        )

    def answer(self, caller: Caller, call: Call) -> Answer:
        """Answer one call of a program whose every change is kept at once, as a write of its
        own, as a builder's program on a preview: its run is never one change, and never runs
        again. A refusal, a call the role may not make and wrong arguments are the `Raised`
        the program gets; anything else, such as the app's code failing, raises. It takes no
        file: a preview has none. Each call is a run of its own, so a call passes no claim:
        not even one an earlier call took."""
        run = ProgramRun(None, "HEAD", ProgramUploads(None, caller.id), direct=True)
        return self.calls.answer(caller, run, call)

    def _keep(
        self,
        caller: Caller,
        run: ProgramRun,
        ended: Finished,
        trailers: dict[str, str],
        runs: int,
    ) -> Executed | Refusal:
        """Keep a finished run's change as one commit on the commit it began from, under the
        claims its calls relied on. Raises `DataMoved` if someone committed since, and is
        refused, keeping nothing, when a claim no longer holds the keys they relied on it for, or
        a claim the program didn't take holds a key they changed that nobody held. A run that
        acted at once changed nothing of its own: it leaves the data as it is now.

        The keys its calls complete count once it is kept, and so do those of a run that changed
        nothing, as long as it would not be refused: its work is done all the same. That run
        raises `DataMoved` too, when it completes keys and someone committed since."""
        value, printed = ended.value, ended.printed
        acted = tuple(run.acted)
        # Only this run moves its branch: its last commit is read once, without the lock.
        tip = None if run.ref is None else self.app.store.head(run.ref)
        files = [] if tip is None else self.app.store.changed(run.base, tip)
        if tip is None or not files:
            if run.completed:
                with self.app.locked() as now:
                    # Never on a stale run: one whose data moved runs again, as any other.
                    self.calls.check_base(run)
                    if self._lost(caller, run, now) is None:
                        self.parts.writes.complete(
                            caller, run.completed, run.claims.passed, now, None
                        )
            at = self.app.store.head() if acted else run.base
            version = data_version(at)
            effects = self._effects(run)
            return Executed(
                value, None, [], [], version, runs, acted=acted, printed=printed, **effects
            )
        calls = kept_calls(run.calls)
        with self.app.locked() as now:
            self.calls.check_base(run)
            lost = self._lost(caller, run, now)
            if lost is not None:
                return Refusal(
                    message=f"{lost} Nothing the program changed was kept: take a claim again, "
                    "then run it again."
                )
            refused = self.parts.effects.ask_refused(
                caller, run.asked, now, freed=run.freed, completed=run.completed
            ) or self.parts.effects.undo_refused(run.freed, now)
            if refused is not None:
                return refused
            self.app.store.check_clean()
            trailers = with_claims(trailers, list(run.relied))
            lines = {CODE: self.app.code, **trailers, CALLS: calls_value(calls)}
            message = commit_message(
                EXECUTE_ACTION, caller, lines, run.completed, run.asked, run.freed
            )
            commit = self.app.store.squash(run.base, tip, message, caller.id, now)
            self.app.store.advance(commit, run.base)
            self.app.outbox.free(run.freed, now)
            for reverted in run.reverted:
                self.parts.items.reopen(reverted, now)
            # Only once its change is kept. A stop before, or right after, leaves the keys to
            # drop as never completed: an item someone completes or the owner dismisses, never
            # work that looks done when it isn't.
            # First its effects, each claimed, then its state written: a stop before leaves
            # them waiting, settled from the commit's trailers. One it completes too is done.
            asked = self.parts.effects.ask(
                caller,
                commit,
                run.asked,
                now,
                run.claims.agent,
                run.claims.request_id,
                completed=run.completed,
            )
            self.parts.writes.complete(caller, run.completed, run.claims.passed, now, commit)
        effects = self._effects(run, asked)
        return Executed(value, commit, files, calls, commit, runs, printed=printed, **effects)

    def _effects(
        self, run: ProgramRun, asked: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """What a program's answer lists of its effects, as `Executed` takes them: `effects`,
        those it asked for, as `Effects.ask` answered them, then those it was answered without
        asking, whose keys are `answered`. No `effects` in an app without effects."""
        if not self.app.declared.effects:
            return {"effects": None}
        pending = run.pending()
        answered = [key for key in run.answered if key not in pending]
        listed = self.parts.effects.of_keys(answered, self.app.now())
        return {
            "effects": [*(asked or []), *listed],
            "answered": tuple(one["key"] for one in listed),
        }

    def _lost(self, caller: Caller, run: ProgramRun, now: datetime) -> str | None:
        """Why a program's run may no longer keep what it did (`CallerClaims.lost`), under the
        claims it passed: None while it may."""
        if not run.relied and not run.unheld:
            return None
        return self.parts.claims.lost(
            caller, run.relied, run.unheld, lambda claim: claim.id in run.claims.passed, now=now
        )

    def _branch(self, base: str | None) -> str:
        """Make a branch for a program's run from `base`, and mark it live in this process.
        With no data yet, the branch is made by its first commit."""
        name = f"{PROGRAM_BRANCHES}p-{int(self.app.now().timestamp())}-{secrets.token_hex(8)}"
        # Made before it is marked live: a sweep meanwhile spares it, named as begun now.
        if base is not None:
            self.app.store.branch(name, base)
        with _LIVE_LOCK:
            _LIVE.add((self.app.store.git_dir, name))
        return name

    def _end_branch(self, name: str) -> None:
        """Drop a program's branch: what it kept, its run kept on HEAD."""
        try:
            self.app.store.drop(name)
        finally:
            with _LIVE_LOCK:
                _LIVE.discard((self.app.store.git_dir, name))

    def _sweep(self) -> None:
        """Drop the branches left by runs that stopped without dropping theirs, as when the
        process stopped: those not live in this process, and idle for `_IDLE`."""
        now = self.app.now()
        with _LIVE_LOCK:
            live = {name for git_dir, name in _LIVE if git_dir == self.app.store.git_dir}
        for name, tip in self.app.store.tips(PROGRAM_BRANCHES).items():
            found = _BRANCH.fullmatch(name)
            began = datetime.fromtimestamp(int(found[1]), UTC) if found else tip.time
            if name not in live and max(began, tip.time) + _IDLE <= now:
                self.app.store.drop(name)
