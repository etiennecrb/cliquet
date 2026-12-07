"""Test an app the way the runtime runs it: working copy, action, invariants, commit.

    world = given(shop, {"products.csv": PRODUCTS}, now=NOW)
    staff = world.connect("staff")
    staff.call(record_sale, sku="TEA-SEN", quantity=1, receipt="R-1").expect_ok()
    assert staff.query(stock)[0].quantity == 9

Tests never read the app's `data/` folder. Each `given` starts a new git
repository holding only the files it is given.

An app that declares kinds of claim can show a second run refused:

    world = given(office, {}, now=NOW, owner="sam")
    run = world.connect("investigator", id="robin", token_id="tok-1")
    claimed = run.take_claim(["request:r-12"])
    claimed.call(record_findings, request="r-12", findings="…").expect_ok()
    with pytest.raises(Refused, match="claimed by another run"):
        run.take_claim(["request:r-12"])
    world.advance(minutes=30)  # the claim expires: another run may take it

An app whose actions complete what is claimed lists what a run dropped, for the roles that can
act on it, until a completion takes it off:

    claimed = run.take_claim(["investigation:r-12"])
    world.advance(minutes=30)  # the run crashed: its claim expires
    assert [item["key"] for item in owner.needs_you()["items"]] == ["investigation:r-12"]

An app with an effect shows what a call asked for, that a repeat sends nothing new, and that an
effect unreported turns ambiguous:

    (effect,) = run.call(tell_customer, decision="d-7", draft="m-12").effects
    again = run.call(tell_customer, decision="d-7", draft="m-12")  # its body doesn't run
    assert again.commit is None and again.effects[0]["claim"] is None
    world.advance(minutes=15)  # the run crashed: its claim ends unreported
    assert run.effects()[0]["status"] == "ambiguous"
    run.effect_done(key=effect["key"], result={"checked": "the sent mail"})

An app with an inbox shows an item added once, applied by its kind's handler, and claimed and
completed by an agent:

    added = collector.inbox_add(TICKET, "helpdesk", "4471", subject="Link expired")
    assert not collector.inbox_add(TICKET, "helpdesk", "4471")["new"]
    claimed = intake.take_claim([added["key"]])
    claimed.call(open_request, ticket=added["key"].partition(":")[2]).expect_ok()
    assert intake.inbox_item(added["key"])["status"] == "done"
"""

import copy
import inspect
import json
import sys
import tempfile
import weakref
from collections.abc import Callable, Mapping
from datetime import UTC, datetime, timedelta
from functools import cached_property
from pathlib import Path
from types import ModuleType
from typing import TYPE_CHECKING, Any, Concatenate, Self, cast
from zoneinfo import ZoneInfo

from pydantic import ValidationError

from cliquet import claims as cl
from cliquet import screens
from cliquet.app import App, InboxKind, Invariant
from cliquet.context import ActionContext, Caller, QueryContext
from cliquet.effects import DONE, FAILED
from cliquet.errors import Denied, Refused, shortened
from cliquet.files import declares
from cliquet.inputs import Given, Upload
from cliquet.manifest import arguments_model, return_adapter
from cliquet.runtime import EVERYONE, Committed, InvalidArguments, Refusal, Runtime
from cliquet.store import scratch_repository
from cliquet.tools import (
    EFFECTS_LIMIT,
    INBOX_FILE,
    INBOX_LIMIT,
    INBOX_STATUSES,
    NEEDS_YOU_LIMIT,
    NEEDS_YOU_MOST,
)

if TYPE_CHECKING:
    from cliquet.screens import Screen

__all__ = [
    "Claimed",
    "Connection",
    "Denied",
    "InvalidArguments",
    "Outcome",
    "Refused",
    "Transaction",
    "World",
    "given",
    "text",
]

TEST_ID = "test"

# Every invariant that refused a change in this process, per app module file.
# The pytest plugin uses it to fail a run where an invariant never refused.
refused: dict[str, set[str]] = {}
seen: dict[str, tuple[str, list[str]]] = {}


class Outcome[R]:
    """What happened to a change: committed or refused, with assertions about it.

    `result` is what the action returned, rebuilt from its JSON as the caller gets it:
    a model instance for `-> Imported`. It is None after a refusal, and for `-> None`.
    """

    def __init__(self, outcome: Committed | Refusal, app: App, rebuild: Callable[[Any], R]) -> None:
        """`rebuild` turns the result's JSON data back into the action's return type."""
        self._outcome = outcome
        self._app = app
        self._rebuild = rebuild

    @cached_property
    def result(self) -> R | None:
        """The action's result as its own type, rebuilt once from its JSON. None if refused."""
        if not isinstance(self._outcome, Committed):
            return None
        return self._rebuild(self._outcome.result)

    @property
    def commit(self) -> str | None:
        return self._outcome.commit if isinstance(self._outcome, Committed) else None

    @property
    def effects(self) -> list[dict[str, Any]]:
        """The effects the change asked for, as a program's answer lists them under
        `"effects"`: each with its `effect`, `key`, `arguments` and `status`, and its `claim`
        and `until` while the caller holds it, to perform it, then report it. A call whose key
        was asked already answers that effect as it is, with no claim. Empty after a refusal,
        inside a transaction until its commit, and in an app with no effect."""
        if not isinstance(self._outcome, Committed):
            return []
        return list(self._outcome.effects or [])

    def expect_ok(self) -> R:
        """Assert the change was committed, and return what the action returned."""
        if isinstance(self._outcome, Refusal):
            raise AssertionError(f"expected the change to be committed, but:\n{self._outcome}")
        return cast(R, self.result)

    def expect_refused(
        self, *, by: Invariant | None = None, message: str | None = None
    ) -> list[str]:
        """Assert the change was refused: by an invariant, or by the action with a message.

        Returns the messages: the invariant's problems with `by`, else every message, so a
        test can check their wording.
        """
        result = self._outcome
        if not isinstance(result, Refusal):
            raise AssertionError("expected the change to be refused, but it was committed")
        if by is not None:
            spec = self._app.find_invariant(by)
            if spec is None:
                raise TypeError(f"{by!r} is not an invariant of {self._app.name}")
            name = getattr(by, "__name__", "")
            if name not in result.invariants:
                raise AssertionError(f"expected a refusal by {spec.description!r}, but:\n{result}")
        if message is not None and result.message != message:
            raise AssertionError(f"expected the refusal {message!r}, but:\n{result}")
        if by is not None:
            return list(result.invariants[getattr(by, "__name__", "")])
        problems = [p for found in result.invariants.values() for p in found]
        return [result.message, *problems] if result.message else problems


class Connection:
    """A caller connected to the app with one role."""

    # The transaction its calls are made in, for a `Transaction`.
    _transaction: str | None = None
    # The version of the data its calls run on only, from `if_unchanged_since`.
    _unchanged: str | None = None
    # The claims its calls pass, as an agent gives a program its `claims`.
    _claims: tuple[str, ...] = ()

    def __init__(self, world: World, caller: Caller) -> None:
        self.world = world
        self.caller = caller

    def call[**P, R](
        self,
        action: Callable[Concatenate[ActionContext, P], R],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> Outcome[R]:
        """Run an action through the runtime. Raises `Denied` if the role may not.

        A file argument takes the file's bytes, a `Path` to a file the test wrote, or an
        inbox item's file, `"inbox:<key>/<file name>"`: the action gets it as it gets a file
        the person uploads. A call passes the connection's claims, from `take_claim` or
        `with_claim`. A kind's handler is called by the inbox alone: `inbox_add` an item."""
        if self.world.app.find_action(action) is None:
            raise TypeError(f"{action!r} is not an action of {self.world.app.name}")
        handled = [kind.name for kind in self.world.app.inbox_kinds if kind.handler is action]
        if handled:
            raise TypeError(
                f"{getattr(action, '__name__', action)} is the handler of the kind "
                f"{handled[0]}: only the inbox calls it, as no caller may. Add an item with "
                "inbox_add, which calls it."
            )
        arguments = _arguments(action, args, kwargs)
        name = getattr(action, "__name__", "")
        (spec,) = [a for a in self.world.runtime.manifest["actions"] if a["name"] == name]
        inputs = _given_file(action, spec.get("file_argument"), arguments)
        outcome = self.world.runtime.call(
            self.caller,
            name,
            arguments,
            transaction=self._transaction,
            if_unchanged_since=self._unchanged,
            inputs=inputs,
            claims=list(self._claims),
            # As an agent's program does: what it asks for is claimed for it.
            claim_effects=True,
        )
        return self.world._record(outcome, _rebuilder(action, spec["output_schema"] is not None))

    def query[**P, R](
        self,
        query: Callable[Concatenate[QueryContext, P], R],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> R:
        """Run a query through the runtime and return its result, rebuilt from its JSON as
        the caller gets it: a model instance for `-> StockLevel`.

        Raises `AssertionError` if the result can't be rebuilt from that JSON, and, as an
        agent is refused it, an error for a result past 1 MB as JSON.
        """
        if self.world.app.find_query(query) is None:
            raise TypeError(f"{query!r} is not a query of {self.world.app.name}")
        arguments = _arguments(query, args, kwargs)
        name = getattr(query, "__name__", "")
        data = self.world.runtime.query_json(self.caller, name, arguments, self._transaction)
        return _rebuilder(query, True)(data)

    def view[**P](
        self,
        view: Callable[Concatenate[QueryContext, P], Screen],
        /,
        *args: P.args,
        **kwargs: P.kwargs,
    ) -> dict[str, Any]:
        """Lay out a view through the runtime, with its arguments, and return the screen as
        the browser gets it.

        Read the text a person sees on it with `text(screen)`. `screen["arguments"]` are the
        arguments that draw it again, and `screen["body"]` its tree, whose `str` holds every
        tool it calls. Raises `Denied` if the role may not open it, and `AppError` if the
        screen breaks a rule for this role, such as a form calling a tool the role may not use.
        """
        if self.world.app.find_view(view) is None:
            raise TypeError(f"{view!r} is not a view of {self.world.app.name}")
        arguments = _arguments(view, args, kwargs)
        name = getattr(view, "__name__", "")
        return self.world.runtime.view(self.caller, name, arguments, self._transaction)

    @property
    def data_version(self) -> str:
        """The `data_version` a program's answer gives this caller now: the version of the
        data it reads, live or in its transaction."""
        return self.world.runtime.version(self.caller, self._transaction)

    def if_unchanged_since(self, version: str) -> Self:
        """This caller, whose calls run only on the data of `version`, as an agent passes it
        as `if_unchanged_since`: on any other, a call is refused without running."""
        unchanged = copy.copy(self)
        unchanged._unchanged = version
        return unchanged

    def begin(self) -> Transaction:
        """Begin a transaction: its calls are kept only once it is committed.

        Raises `InvalidArguments` if this caller already has one open.
        """
        return Transaction(self.world, self.caller, self.world.runtime.begin(self.caller))

    def take_claim(self, keys: list[str], minutes: int | None = None) -> Claimed:
        """Claim every key, such as `request:r-12`, for `minutes`, by default its kind's
        length, as an agent's `cliquet.take_claim` does: all of them, or none. In a transaction,
        the claim ends with it.

        Returns this caller holding the claim: its calls pass it. Raises `Refused` when a key
        is held, saying until when, and naming the holder only to the app's owner; `Denied`
        for a kind the role may not claim; and `InvalidArguments` for keys or minutes of the
        wrong form.
        """
        self._claimable()
        taken = self.world.runtime.take_claim(
            self.caller,
            keys,
            minutes,
            token_name=self.world._token_names.get(self.caller.token_id or ""),
            transaction=self._transaction,
        )
        if not isinstance(taken, cl.Record):
            raise Refused(taken.message or str(taken))
        return self._passing(Claimed(self.world, self.caller, taken))

    def with_claim(self, *claims: str) -> Connection:
        """This caller, whose calls pass the claims of these ids, as an agent gives a program
        the claims it took in earlier ones: each may be taken earlier, maybe since ended, so a
        test can show a run that comes back late refused."""
        self._claimable()
        claimed = self._passing(Connection(self.world, self.caller))
        claimed._claims = claims
        return claimed

    def release_claim(self, key: str) -> None:
        """End the live claim that holds `key`, whoever took it, as the app's owner may for
        a run that is stuck. Raises `Denied` for anyone but the owner, and
        `InvalidArguments` when no live claim holds `key`."""
        self._claimable()
        self.world.runtime.release_claim(self.caller, key=key)

    def needs_you(self, limit: int = NEEDS_YOU_LIMIT) -> dict[str, Any]:
        """What needs this caller, as `cliquet.needs_you(limit)` answers it in a program:
        `items`, each key a run claimed then dropped before it was completed, effect waiting,
        failed or ambiguous, or inbox item waiting past its kind's wait, oldest first, at
        most `limit`, itself at most 100, each with `source`, `key`, `roles`, `since` and
        `what`; `more`, how many more there are; and `not_kept`, how many were dropped past
        the most an app keeps. The owner sees every
        item, and anyone else those of their roles.
        Raises `InvalidArguments` for a limit out of range."""
        self._completing()
        whole = isinstance(limit, int) and not isinstance(limit, bool)
        if not whole or not 1 <= limit <= NEEDS_YOU_MOST:
            raise InvalidArguments(f"limit must be a whole number from 1 to {NEEDS_YOU_MOST}.")
        return self.world.runtime.needs_you(self.caller, limit=limit)

    def dismiss(self, key: str) -> bool:
        """Take the item of `key`, such as `investigation:r-12`, off what needs you, for work
        nothing can complete, as the owner's `cliquet.dismiss(key)` does, with the count of its
        kind's items not kept, and answer whether there was either: an effect's, until its
        status changes, and an inbox item's, until it is claimed or its status changes. Raises
        `Denied` for anyone but the app's owner."""
        self._completing()
        return self.world.runtime.dismiss(self.caller, key)

    def effect_done(
        self, claim: str | None = None, *, key: str | None = None, result: Any = None
    ) -> dict[str, Any]:
        """Report an effect performed, with its `result`, plain JSON, as
        `cliquet.effect_done(claim, key, result)` does: by the `claim` its call gave this
        caller, or once it is ambiguous, by its `key`. It completes the effect, ends its claim,
        and answers it as `effects` lists it. Raises `Refused` for an effect whose status can't
        take the report, `Denied` for one this caller may not see, and `InvalidArguments` for
        a claim that holds no effect, or a result past 10 KB."""
        self._effecting()
        return self.world.runtime.report(self.caller, DONE, claim, key, result=result)

    def effect_failed(
        self, claim: str | None = None, *, key: str | None = None, reason: str
    ) -> dict[str, Any]:
        """Report an effect that failed, with nothing sent, and why, as
        `cliquet.effect_failed(claim, key, reason)` does: it ends its claim, and anyone its
        roles may claim it again with `take_claim`. It answers it, and raises, as
        `effect_done`."""
        self._effecting()
        return self.world.runtime.report(self.caller, FAILED, claim, key, reason=reason)

    def effects(
        self, status: str | None = None, limit: int = EFFECTS_LIMIT
    ) -> list[dict[str, Any]]:
        """The effects this caller may see, newest first, as `cliquet.effects(status, limit)`
        answers them: each with its `effect`, `key`, `arguments`, `status`, `until` while it is
        claimed, `asked` when, and once reported, its `result` or `reason`. With `status`,
        only those in it now, at most `limit`, itself at most 100. The owner sees every one,
        and anyone else those their role may claim."""
        self._effecting()
        return self.world.runtime.effects(self.caller, status, limit)

    def inbox_add(
        self,
        kind: InboxKind | str,
        source: str,
        id: str,
        subject: str = "",
        text: str = "",
        fields: dict[str, Any] | None = None,
        files: Mapping[str, bytes] | None = None,
    ) -> dict[str, Any]:
        """Add an item to the app's inbox, as `cliquet.inbox_add(...)` does, once per kind,
        `source` and `id`, with `files` by name, their bytes at most 2.5 MB in all. It answers
        the item's `key`, its `status`, whether it is `new`, and `handler`: for a new item of
        a kind with a handler, which the inbox ran at once as this caller, whether its change
        was `kept`, its `commit`, or its `refusal`, which stays on the item; else None. A
        repeat answers the item kept, never its content, and runs nothing.

        Raises `Denied` for a kind this caller's role may not add to, and `Refused` past the
        inbox's limits."""
        self._inboxing()
        name = kind.name if isinstance(kind, InboxKind) else kind
        agent = self.world._token_names.get(self.caller.token_id or "")
        return self.world.runtime.inbox_add(
            self.caller, name, source, id, subject, text, fields, files, agent=agent
        )

    def inbox(
        self,
        kind: InboxKind | str | None = None,
        status: str = INBOX_STATUSES[0],
        subject: str | None = None,
        limit: int = INBOX_LIMIT,
    ) -> list[dict[str, Any]]:
        """The items of the kinds this caller handles, as `cliquet.inbox(...)` lists them:
        `waiting` and `claimed` the longest waiting first, `done` the latest first, of `kind`
        and `subject` when given, at most `limit`, itself at most 100. Each has its `key`,
        `kind`, `source`, `id`, `subject`, its `files`' names, `added`, `status` and
        `refusal`. Raises `Denied` for a kind this caller's role doesn't handle."""
        self._inboxing()
        name = kind.name if isinstance(kind, InboxKind) else kind
        return self.world.runtime.inbox_list(self.caller, name, status, subject, limit)

    def inbox_item(self, key: str) -> dict[str, Any]:
        """The item of `key`, whole, as `cliquet.inbox_item(key)` answers it: as `inbox`
        lists it, with its `text`, `fields`, its `files`' names and sizes, and once done,
        `done_at` and its `commit`. Raises `Denied` for an item this caller may not read."""
        self._inboxing()
        return self.world.runtime.inbox_item(self.caller, key)

    def _passing[C: Connection](self, claimed: C) -> C:
        """`claimed`, a connection of this caller, making its calls where this one does: in
        its transaction, on its version of the data."""
        claimed._transaction, claimed._unchanged = self._transaction, self._unchanged
        return claimed

    def _claimable(self) -> None:
        """Raise `TypeError` when the app declares no kind of claim, no effect and no kind
        of item, each of which is one, so has no claims."""
        app = self.world.app
        if not app.claimables and not _has_effect(app) and not app.inbox_kinds:
            raise TypeError(
                f"{app.name} declares no kind of claim, so it has no claims: declare one with "
                "App.claimable, and name it in an action's claims."
            )

    def _effecting(self) -> None:
        """Raise `TypeError` when the app has no effect, so no outbox."""
        if not _has_effect(self.world.app):
            raise TypeError(
                f"{self.world.app.name} has no effect, so nothing to report or list: declare "
                "one with App.effect."
            )

    def _inboxing(self) -> None:
        """Raise `TypeError` when the app declares no kind of item, so has no inbox."""
        if not self.world.app.inbox_kinds:
            raise TypeError(
                f"{self.world.app.name} declares no kind of item, so it has no inbox: declare "
                "one with App.inbox_kind."
            )

    def _completing(self) -> None:
        """Raise `TypeError` when no action of the app completes anything, it has no effect
        and no inbox, so nothing needs anyone."""
        app = self.world.app
        completes = any(action.completes for action in app.actions)
        if not _has_effect(app) and not completes and not app.inbox_kinds:
            raise TypeError(
                f"No action of {self.world.app.name} completes anything, so nothing needs you: "
                "name the kinds an action finishes in its completes."
            )


class Claimed(Connection):
    """A caller holding a claim, from `take_claim`: its calls pass the claim, as a program
    passes the claims it takes, and those given to it."""

    def __init__(self, world: World, caller: Caller, record: cl.Record) -> None:
        super().__init__(world, caller)
        self._claims = (record.id,)
        self._record = record

    @property
    def id(self) -> str:
        """The claim's id, such as `c-…`, as an agent gives it to a later program."""
        return self._record.id

    @property
    def keys(self) -> list[str]:
        """The keys it holds."""
        return list(self._record.keys)

    @property
    def until(self) -> datetime:
        """When it ends unless it is renewed or released first, in the app's zone."""
        return self._record.until_time().astimezone(ZoneInfo(self.world.app.timezone))

    def renew(self, minutes: int | None = None) -> None:
        """Make the claim end `minutes` from now, by default its kind's length, as
        `cliquet.renew_claim` does. Raises `InvalidArguments` once it has ended, saying how, and
        `Refused` when this version of the app no longer declares its kind."""
        renewed = self.world.runtime.renew_claim(self.caller, self.id, minutes)
        if not isinstance(renewed, cl.Record):
            raise Refused(renewed.message or str(renewed))
        self._record = renewed

    def release(self) -> None:
        """End the claim now, as `cliquet.release_claim` does. One that ended stays as it
        ended."""
        self.world.runtime.release_claim(self.caller, self.id)


class Transaction(Connection):
    """A transaction of one caller: `call`, `query` and `view` read and change its data."""

    def __init__(self, world: World, caller: Caller, id: str) -> None:
        super().__init__(world, caller)
        self._transaction = id

    @property
    def id(self) -> str:
        """The transaction's id, as an agent passes it."""
        assert self._transaction is not None
        return self._transaction

    def commit(self) -> Outcome[None]:
        """Keep the transaction's changes, or say why they weren't kept."""
        outcome = self.world.runtime.commit_transaction(self.caller, self.id)
        return self.world._record(outcome, lambda _: None)

    def rollback(self) -> None:
        """Drop the transaction: nothing it changed is kept."""
        self.world.runtime.rollback(self.caller, self.id)


class World:
    """An app running on test data, with a clock that moves only when the test says."""

    def __init__(
        self,
        app: App,
        module: ModuleType,
        files: dict[str, str | bytes],
        now: datetime,
        *,
        owner: str | None = None,
    ) -> None:
        self.app = app
        # Held apart from the world, so that the runtime keeps no reference to it.
        self._clock = clock = [now]
        # The name of each token a caller connected through, by its id.
        self._token_names: dict[str, str] = {}
        self._directory = tempfile.TemporaryDirectory(prefix="cliquet-test-")
        for name in files:
            if not declares(app.files, name):
                raise ValueError(
                    f"{name!r} is not one of {app.name}'s files: {', '.join(app.files)}"
                )
        contents = {n: c.encode() if isinstance(c, str) else c for n, c in files.items()}
        # Dated `now`, so that the history's times agree with the app's clock.
        data = scratch_repository(Path(self._directory.name), contents, when=now)
        module_file = str(Path(module.__file__ or "").resolve())
        # Unless the test names the owner, it reads every error in full and sees every
        # change: each caller is the owner.
        self.runtime: Runtime = Runtime(
            module_file,
            data_dir=data,
            module_name=module.__name__,
            clock=lambda: clock[0],
            owner=EVERYONE if owner is None else owner,
        )
        self._key = module_file
        weakref.finalize(self, self.runtime.close)
        seen[module_file] = (app.name, [d["name"] for d in self.runtime.manifest["invariants"]])
        refused.setdefault(module_file, set())

    @property
    def now(self) -> datetime:
        """The time on the world's clock."""
        return self._clock[0]

    def advance(self, *, days: float = 0, hours: float = 0, minutes: float = 0) -> datetime:
        """Move the clock forward, so that a claim can end on time, an inbox item wait past
        its kind's wait or fall due, and return the new time."""
        step = timedelta(days=days, hours=hours, minutes=minutes)
        if step < timedelta(0):
            raise ValueError("The clock only moves forward: give a positive time.")
        self._clock[0] += step
        return self._clock[0]

    def connect(
        self,
        role: str | None = None,
        /,
        *,
        id: str = TEST_ID,
        token_id: str | None = None,
        token_name: str | None = None,
        limited: bool = False,
    ) -> Connection:
        """Connect as a caller acting with `role`, through the API token `token_id` if given.

        `role` may be left out with one role or none. `token_name` is the token's name, which
        a claim it takes shows as `ctx.claims[key].token_name`. `limited` calls through a
        token limited to the app: an agent with one role, which `ctx.caller.owner` says is
        never the owner, even the owner's own. Otherwise the caller is the owner if `given`
        named them, or named nobody."""
        if token_name is not None and token_id is None:
            raise TypeError("token_name names a token: give its token_id too")
        roles = self.app.roles
        if role is None and len(roles) > 1:
            raise TypeError(
                f"{self.app.name} has several roles: connect with one of {', '.join(roles)}"
            )
        if role is None and roles:
            role = roles[0]
        if role is not None and role not in roles:
            declared = ", ".join(roles) or "none"
            raise ValueError(f"{role!r} is not a role of {self.app.name} (roles: {declared})")
        if token_id is not None and token_name is not None:
            self._token_names[token_id] = token_name
        return Connection(self, self.runtime.caller(id, role, token_id, limited=limited))

    def change(
        self, file: str, *, replace: tuple[str, str] | None = None, append: str | None = None
    ) -> Outcome[None]:
        """Edit a data file directly, bypassing actions, so an invariant can be tested alone.

        The invariants see it as `ctx.action == "app_change"`, a name no action can have."""
        if not declares(self.app.files, file):
            raise ValueError(f"{file!r} is not one of {self.app.name}'s files")

        def edit() -> None:
            path = Path(file)
            path.parent.mkdir(parents=True, exist_ok=True)
            text = path.read_text() if path.exists() else ""
            if replace is not None:
                if replace[0] not in text:
                    raise AssertionError(f"{replace[0]!r} is not in {file}")
                text = text.replace(*replace)
            path.write_text(text + (append or ""))

        changed = self.runtime.change(self.runtime.caller(TEST_ID, None), edit)
        return self._record(changed, lambda _: None)

    def _record[R](self, result: Committed | Refusal, rebuild: Callable[[Any], R]) -> Outcome[R]:
        if isinstance(result, Refusal):
            refused[self._key].update(result.invariants)
        return Outcome(result, self.app, rebuild)


def text(screen: Mapping[str, Any]) -> str:
    """The text a person reads on a screen `Connection.view` returned, such as "2 notes"."""
    return screens.text(screen["body"])


def given(
    app: App,
    files: dict[str, str | bytes],
    *,
    now: datetime | None = None,
    owner: str | None = None,
) -> World:
    """Set up `app` on these files only, with the clock at `now` until `World.advance`.

    `ctx.now` is that instant in the app's time zone. Without `now`, it is the time at the
    start of the test. `owner` is the login of the app's owner: only that caller then reads
    every error in full, sees every change, and is told who holds a claim, and the others
    "another run". Without it, every caller is the owner.
    """
    module = _module_of(app)
    moment = now or datetime.now(UTC)
    if moment.tzinfo is None:
        raise ValueError("now must be timezone-aware, such as datetime(..., tzinfo=ZoneInfo(...))")
    return World(app, module, files, moment, owner=owner)


def _rebuilder[R](fn: Callable[..., R], has_result: bool) -> Callable[[Any], R]:
    """Turns an action's or a query's JSON result back into its return type, as a test
    reads it."""
    if not has_result:  # `-> None`
        return lambda _: cast(R, None)
    adapter = return_adapter(fn)
    name = getattr(fn, "__name__", repr(fn))

    def rebuild(data: Any) -> R:
        text = json.dumps(data)
        try:
            return adapter.validate_json(text)
        except ValidationError as e:
            raise AssertionError(
                f"{name}'s result can't be rebuilt from the JSON an agent gets: "
                f"{shortened(text, 500)}\n{e}"
            ) from None

    return rebuild


def _has_effect(app: App) -> bool:
    """Whether the app declares an effect, each a kind of claim, which lists what needs you."""
    return any(action.effect for action in app.actions)


def _module_of(app: App) -> ModuleType:
    """The module that created the app, not one that only imported it."""
    module = sys.modules.get(app.module_name)
    if module is None or getattr(module, "__file__", None) is None:
        raise ValueError(f"can't find the module {app.module_name!r} that defines {app!r}")
    return module


# What a test's call passes as the reference to the file it gives, as an agent passes one.
_GIVEN = "given-by-the-test"


def _given_file(
    action: Callable[..., Any], argument: str | None, arguments: dict[str, Any]
) -> dict[str, Upload]:
    """The file a test gives an action's file `argument`, by its name in the schema, taken out
    of `arguments` and put back as a reference, as an agent passes it. An inbox item's file,
    `inbox:<key>/<file name>`, stays as it is: the runtime takes it."""
    if argument is None:
        return {}
    fields = arguments_model(action, ActionContext).model_fields
    python = next(
        key
        for key, field in fields.items()
        if argument in (key, field.alias, field.validation_alias)
    )
    value = arguments.pop(python, None)
    if value is None:
        return {}
    if isinstance(value, str) and value.startswith(INBOX_FILE):
        # An inbox item's file, which the runtime takes, as for an agent.
        arguments[argument] = value
        return {}
    if not isinstance(value, bytes | bytearray | Path):
        raise TypeError(
            f"{python} is a file: pass its bytes, or a Path to a file the test wrote, not "
            f"{type(value).__name__} {shortened(repr(value), 60)}. An agent passes a reference "
            "from ask_for_file; a test gives the file itself."
        )
    arguments[argument] = _GIVEN
    return {argument: Given.of(value)}


def _arguments(
    fn: Callable[..., Any], args: tuple[Any, ...], kwargs: dict[str, Any]
) -> dict[str, Any]:
    bound = inspect.signature(fn).bind(None, *args, **kwargs)
    ctx = next(iter(bound.arguments))
    return {k: v for k, v in bound.arguments.items() if k != ctx}
