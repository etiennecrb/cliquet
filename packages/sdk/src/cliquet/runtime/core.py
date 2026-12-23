"""The runtime of one app: the one object the servers and the tests call.

`Runtime` holds the app it serves (`ServedApp`), and hands each call to the part that does it
(`parts.py`).
"""

from collections.abc import Callable, Collection, Mapping
from datetime import datetime
from pathlib import Path
from typing import Any

from cliquet import claims as cl
from cliquet import effects as fx
from cliquet import inbox as ib
from cliquet import transactions as tx
from cliquet.commits import Entry
from cliquet.context import Caller, Claim
from cliquet.errors import Problem
from cliquet.execution import Answer, Call, Interpreter, Program
from cliquet.inputs import Inputs, Upload
from cliquet.outcomes import Engine, Outcome, Refusal
from cliquet.store import GitStore
from cliquet.tools import CHANGE, EFFECTS_LIMIT, INBOX_LIMIT, INBOX_STATUSES, NEEDS_YOU_LIMIT
from cliquet.worker import Worker

from .answers import Executed, NotKept
from .arrivals import Handling
from .parts import Parts
from .programs import Programs
from .served import Everyone, ServedApp


class Runtime:
    """Serve one app: its folder holds `app.py` and a `data/` folder inside a git repository."""

    def __init__(
        self,
        app: str | Path,
        *,
        data_dir: str | Path | None = None,
        module_name: str = "app",
        clock: Callable[[], datetime] | None = None,
        engine: Engine | None = None,
        owner: str | Everyone | None = None,
        code_at: str | None = None,
    ) -> None:
        """Serve the app in `app`, a folder holding `app.py` or the module file itself.

        Its data is in `data_dir`, by default the `data` folder next to `app.py`. The app's
        code runs in `engine`, by default a `Worker` in this process. `owner` is the caller
        id of the app's owner, who sees every change and every error in full. With none,
        nobody is the owner. `EVERYONE` makes every caller the owner, as `cliquet serve`, a
        preview and the test harness ask for.

        An app that may be published again while it is served, as a server's live app, gives
        `code_at`, the commit whose `app.py` the engine runs: a change then builds only on a
        commit that holds the same, and raises `Replaced` on any other.
        """
        path = Path(app).resolve()
        app_py = path / "app.py" if path.is_dir() else path
        store = GitStore(Path(data_dir) if data_dir is not None else app_py.parent / "data")
        engine = engine if engine is not None else Worker(app_py, module_name)
        self.app = ServedApp(app_py, store, engine, clock=clock, owner=owner, code_at=code_at)
        self._parts = Parts(self.app)
        self._programs = Programs(self.app, self._parts)
        # A transaction begun with another version of app.py ends, as at a publish: so
        # does one of `cliquet serve` started again with new code.
        if self.app.transactions.stale():
            with self.app.locked() as now:
                self.app.transactions.end_new_version(now)
                self.app.claims.sweep(now)
        self._parts.effects.settle()

    # The app it serves, as it is now

    @property
    def app_file(self) -> Path:
        """The app's module file, `app.py`."""
        return self.app.file

    @property
    def owner(self) -> str | Everyone | None:
        """The caller id of the app's owner, if it has one."""
        return self.app.owner

    @property
    def engine(self) -> Engine:
        """What runs the app's code."""
        return self.app.engine

    @property
    def manifest(self) -> dict[str, Any]:
        """The manifest of the version it serves."""
        return self.app.manifest

    @property
    def store(self) -> GitStore:
        """The app's data, in git."""
        return self.app.store

    @property
    def transactions(self) -> tx.Transactions:
        """The app's transactions, their branches and records."""
        return self.app.transactions

    @property
    def claims(self) -> cl.Claims:
        """The app's claims."""
        return self.app.claims

    @property
    def outbox(self) -> fx.Outbox:
        """The state of each effect the app asked for."""
        return self.app.outbox

    @property
    def inbox(self) -> ib.Inbox:
        """The items of the app's inbox."""
        return self.app.inbox

    def new_version(self, engine: Engine) -> None:
        """Serve the version of the app that `engine` runs, on the same data, as the builder's
        preview does when the draft's code changes. Every open transaction ends, as at a
        publish.

        It takes the write lock, so a write that holds it finishes on the old version. One
        waiting for it was checked against the old manifest, and runs on the new engine. A
        query takes no lock: one running meanwhile may mix the two versions, and fail, which
        a preview, where every caller is the owner, can accept. So the old engine isn't
        closed.
        """
        with self.app.locked() as now:
            self.app.serve(engine)
            self.app.transactions.end_new_version(now, every=True)
            self.app.claims.sweep(now)
        self._parts.effects.settle()

    def is_owner(self, caller: Caller) -> bool:
        """Whether the caller is the app's owner: the person whose app it is, never a role."""
        return self.app.is_owner(caller)

    def caller(
        self, id: str, role: str | None, token_id: str | None = None, *, limited: bool = False
    ) -> Caller:
        """The caller `id` acting as `role`, with `owner` as the app's code reads it: the
        owner, unless they call with a token `limited` to the app, which is an agent with one
        role and never the owner."""
        owner = not limited and self.app.is_owner(Caller(id, role))
        return Caller(id, role, token_id, owner)

    def close(self) -> None:
        """Close the engine, which removes what it keeps."""
        close = getattr(self.app.engine, "close", None)
        if close is not None:
            close()

    # Calls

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
        """Run an action as `caller`, then commit the change or refuse it: on HEAD, or in the
        caller's `transaction`. One made already under its `request_id` answers its commit again,
        and one given `if_unchanged_since` runs only on that version of the data."""
        return self._parts.writes.call(
            caller,
            action,
            arguments,
            request_id,
            transaction=transaction,
            remark=remark,
            if_unchanged_since=if_unchanged_since,
            agent=agent,
            inputs=inputs,
            claims=claims,
            claim_effects=claim_effects,
        )

    def query_json(
        self,
        caller: Caller,
        query: str,
        arguments: dict[str, Any],
        transaction: str | None = None,
    ) -> Any:
        """Run a query as `caller`, read-only, and return its result as JSON data."""
        return self._parts.reads.query_json(caller, query, arguments, transaction)

    def query_version(
        self,
        caller: Caller,
        query: str,
        arguments: dict[str, Any],
        transaction: str | None = None,
    ) -> tuple[Any, str]:
        """A query's result, as `query_json` gives it, with the version of the data it read,
        which `call` takes as `if_unchanged_since`."""
        return self._parts.reads.query_version(caller, query, arguments, transaction)

    def version(self, caller: Caller, transaction: str | None = None) -> str:
        """The version of the data a read as `caller` sees now, live or in a `transaction`."""
        return self._parts.reads.version(caller, transaction)

    def view(
        self,
        caller: Caller,
        view: str,
        arguments: dict[str, Any] | None = None,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        """Lay out a view as `caller`, with its `arguments`, and return the screen, checked."""
        return self._parts.reads.view(caller, view, arguments, transaction)

    # Transactions

    def begin(self, caller: Caller) -> str:
        """Begin a transaction from the current data, and return its id."""
        return self._parts.transactions.begin(caller)

    def begin_record(self, caller: Caller) -> tx.Record:
        """Begin a transaction as `begin` does, and return its record."""
        return self._parts.transactions.begin_record(caller)

    def commit_transaction(
        self, caller: Caller, transaction: str, agent: str | None = None
    ) -> Outcome:
        """Keep a transaction's commits, if nobody changed the data since it began, and every
        claim its calls relied on still holds."""
        return self._parts.transactions.commit(caller, transaction, agent)

    def rollback(self, caller: Caller, transaction: str) -> None:
        """Drop a transaction: nothing it did is kept."""
        self._parts.transactions.rollback(caller, transaction)

    def transaction_calls(self, caller: Caller, transaction: str) -> dict[str, Any]:
        """The calls of the caller's open transaction, oldest first, never a line of the data."""
        return self._parts.transactions.calls(caller, transaction)

    def check_transaction(self, caller: Caller, transaction: str) -> None:
        """Check that `transaction` is the caller's and open, as a read in it does."""
        self._parts.transactions.check(caller, transaction)

    def end_transactions(self, published: str | None = None) -> None:
        """End every open transaction, as a new version of the app does, or with `published`, the
        commit that made the version live, only those begun before it."""
        self._parts.transactions.end(published)

    # Claims

    def take_claim(
        self,
        caller: Caller,
        keys: object,
        minutes: object = None,
        *,
        token_name: str | None = None,
        request_id: str | None = None,
        transaction: str | None = None,
    ) -> cl.Record | Refusal:
        """Claim every key for `minutes`, by default the kinds' own length: all of them, or none."""
        return self._parts.claims.take(
            caller,
            keys,
            minutes,
            token_name=token_name,
            request_id=request_id,
            transaction=transaction,
        )

    def renew_claim(
        self, caller: Caller, claim: object, minutes: object = None
    ) -> cl.Record | Refusal:
        """Make a live claim the caller took end `minutes` from now."""
        return self._parts.claims.renew(caller, claim, minutes)

    def release_claim(
        self,
        caller: Caller,
        claim: object = None,
        key: object = None,
        *,
        relied: Collection[str] = (),
    ) -> cl.Record:
        """End a claim now, by its id, or for the app's owner by a `key` it holds."""
        return self._parts.claims.release(caller, claim, key, relied=relied)

    def release(self, caller: Caller, given: object, relied: Collection[str] = ()) -> cl.Record:
        """End a claim named as a program or an app's endpoint names it: by its id, or, for the
        app's owner, by a key it holds."""
        return self._parts.claims.release_named(caller, given, relied)

    def live_claims(self, caller: Caller, now: datetime | None = None) -> dict[str, Claim]:
        """Each live key at `now`, with who holds it, until when, and whether the caller
        took it."""
        return self._parts.claims.live(caller, now)

    def holder(self, key: str, now: datetime) -> cl.Record | None:
        """The live claim that holds `key` at `now`, if one does. It takes no lock."""
        return self.app.claims.holder(key, now)

    def claim_holds(self, claim: object, key: str, now: datetime) -> bool:
        """Whether the claim of this id is live at `now` and holds `key`. It takes no lock."""
        return self.app.claims.holds(claim, key, now)

    def claims_of_request(self, caller: Caller, request_id: str) -> list[cl.Record]:
        """The claims, live or ended, that the caller's program of this request id took,
        oldest first: what a replayed answer gives back. It takes no lock."""
        return self.app.claims.of_request(caller.id, request_id, self.app.now())

    # What needs you

    def needs_you(
        self, caller: Caller, now: datetime | None = None, limit: int = NEEDS_YOU_LIMIT
    ) -> dict[str, Any]:
        """What needs the caller: the keys claims dropped, the effects waiting, failed or
        ambiguous, and the inbox items waiting too long, oldest first, at most `limit`."""
        return self._parts.needs_you.listing(caller, now, limit)

    def needs_you_count(self, caller: Caller, now: datetime | None = None) -> int:
        """How many items `needs_you` has for the caller, with those not kept."""
        return self._parts.needs_you.count(caller, now)

    def dismiss(self, caller: Caller, key: object) -> bool:
        """Forget an item of what needs you, by its key, for the app's owner: answer whether
        it was there."""
        return self._parts.needs_you.dismiss(caller, key)

    # Effects

    def effects(
        self, caller: Caller, status: object = None, limit: object = EFFECTS_LIMIT
    ) -> list[dict[str, Any]]:
        """The effects the caller may see, newest first, or only those in `status` now."""
        return self._parts.effects.listing(caller, status, limit)

    def effects_for_view(self, caller: Caller, now: datetime | None = None) -> list[dict[str, Any]]:
        """The effects a query or a view of the caller's sees: those not done, then the latest
        done."""
        return self._parts.effects.for_view(caller, now)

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
        """Report an effect `done`, with its `result`, or `failed`, with its `reason`: by the
        `claim` that holds it, or once it is ambiguous, by its `key`."""
        return self._parts.effects.report(caller, status, claim, key, result=result, reason=reason)

    def effects_of_request(self, caller: Caller, request_id: str, commit: str) -> list[Any]:
        """The effects the caller's program of this request id asked for, kept as `commit`, as
        they are now: what a replayed answer gives back."""
        return self._parts.effects.of_request(caller, request_id, commit)

    # The inbox

    def inbox_add(
        self,
        caller: Caller,
        kind: object,
        source: object,
        id: object,
        subject: object = "",
        text: object = "",
        fields: object = None,
        files: Mapping[str, bytes] | Callable[[], Mapping[str, bytes]] | None = None,
        *,
        agent: str | None = None,
        capped: bool = True,
        handling: Handling | None = None,
    ) -> dict[str, Any]:
        """Keep an item in the inbox as it arrived, once per kind, `source` and `id`, and apply it
        with its kind's handler, if it has one."""
        return self._parts.arrivals.add(
            caller,
            kind,
            source,
            id,
            subject=subject,
            text=text,
            fields=fields,
            files=files,
            agent=agent,
            capped=capped,
            handling=handling,
        )

    def inbox_add_tool(
        self,
        caller: Caller,
        arguments: Mapping[str, Any],
        agent: str | None,
        handling: Handling | None = None,
    ) -> dict[str, Any]:
        """`inbox_add` with a tool's checked `arguments`, whose files come in base64."""
        return self._parts.arrivals.add_tool(caller, arguments, agent, handling)

    def item_file(self, caller: Caller, reference: str) -> Upload:
        """The file of an inbox item that a file argument names, `inbox:<key>/<file name>`."""
        return self._parts.items.file(caller, reference)

    def inbox_list(
        self,
        caller: Caller,
        kind: object = None,
        status: object = INBOX_STATUSES[0],
        subject: object = None,
        limit: object = INBOX_LIMIT,
    ) -> list[dict[str, Any]]:
        """The inbox's items in `status` that the caller may handle, of one `kind` or of every
        one."""
        return self._parts.items.listing(caller, kind, status, subject, limit=limit)

    def inbox_current(self, caller: Caller, limit: int) -> tuple[list[dict[str, Any]], int]:
        """The items waiting or claimed that the caller sees on the server's inbox page, the
        newest first, and how many past `limit` there are."""
        return self._parts.items.current(caller, limit)

    def inbox_item(self, caller: Caller, key: object) -> dict[str, Any]:
        """The item of `key`, whole, for a caller who may handle it."""
        return self._parts.items.item(caller, key)

    # For checks and tests

    def check_views(self) -> list[Problem]:
        """Lay out every view on the current data, once for each role that may open it."""
        return self._parts.reads.check_views()

    def change(self, caller: Caller, edit: Callable[[], None], label: str = CHANGE) -> Outcome:
        """Apply an edit made outside any action, through the invariants. For tests."""
        return self._parts.writes.change(caller, edit, label)

    def check(self) -> Refusal | None:
        """Run every invariant on the current data. Returns the refusal, if any."""
        return self._parts.reads.check()

    # Programs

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
        """Run an agent's program over the app's functions as `caller`, in the sandbox of `person`,
        and keep what it changes as one commit, or nothing."""
        return self._programs.execute(
            caller,
            program,
            interpreter,
            person=person,
            read_only=read_only,
            request_id=request_id,
            remark=remark,
            if_unchanged_since=if_unchanged_since,
            agent=agent,
            transaction=transaction,
            files=files,
            claims=claims,
            handling=handling,
        )

    def answer(self, caller: Caller, call: Call) -> Answer:
        """Answer one call of a program whose every change is kept at once, as a write of its
        own."""
        return self._programs.answer(caller, call)

    # History

    def history(
        self,
        caller: Caller,
        limit: int = 50,
        since: str | None = None,
        transaction: str | None = None,
    ) -> list[Entry]:
        """The caller's latest changes to the data, newest first: every change for the app's
        owner."""
        return self._parts.history.listing(caller, limit, since, transaction)

    def changes_since(
        self,
        caller: Caller,
        query: str,
        arguments: dict[str, Any],
        since: str,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        """What changed in a query's answer since a time or a version of the data."""
        return self._parts.history.changes_since(
            caller, query, arguments, since, transaction=transaction
        )

    def revert(
        self,
        caller: Caller,
        commit: str,
        request_id: str | None = None,
        transaction: str | None = None,
        remark: str | None = None,
        agent: str | None = None,
    ) -> Outcome:
        """Undo one change, applied like any other change, through the invariants."""
        return self._parts.history.revert(
            caller, commit, request_id, transaction, remark=remark, agent=agent
        )
