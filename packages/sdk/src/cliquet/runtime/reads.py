"""What callers read: queries and views, laid out on the data of a commit.

A read takes no lock and writes nothing.
"""

from collections.abc import Collection
from datetime import datetime
from typing import Any

from cliquet.context import SHOWN, Caller, Claim, EffectItem, NeedsYou, reads_of
from cliquet.errors import Problem
from cliquet.screens import finish
from cliquet.tools import NEEDS_YOU_MOST
from cliquet.views import in_transaction
from cliquet.worker import InvalidArguments, Refusal, effects_of, needs_you_of

from .answers import bounded, data_version
from .claims import CallerClaims
from .effects import Effects
from .needs_you import WhatNeedsYou
from .served import ServedApp


class Reads:
    """The queries and views of one app, run on its data as it is or as a transaction has it."""

    def __init__(
        self, app: ServedApp, claims: CallerClaims, effects: Effects, needs_you: WhatNeedsYou
    ) -> None:
        self.app, self.claims, self.effects, self.needs_you = app, claims, effects, needs_you

    def query_json(
        self,
        caller: Caller,
        query: str,
        arguments: dict[str, Any],
        transaction: str | None = None,
    ) -> Any:
        """Run a query as `caller` on the current data, or on a transaction's, read-only, and
        return its result as JSON data, by alias, as its output schema describes it. Raises
        `TooLarge` past `MAX_QUERY_ANSWER`."""
        return self.query_version(caller, query, arguments, transaction)[0]

    def query_version(
        self,
        caller: Caller,
        query: str,
        arguments: dict[str, Any],
        transaction: str | None = None,
    ) -> tuple[Any, str]:
        """Run a query as `query_json` does, and return its result with the version of the
        data it read, which `call` takes as `if_unchanged_since`: the id of the commit it read,
        the live one or the transaction's (see `data_version`)."""
        self.check_query(caller, query)
        state = self.app.state(caller, transaction)
        return self.query_at(caller, query, arguments, state), data_version(state)

    def query_at(
        self, caller: Caller, query: str, arguments: dict[str, Any], state: str | None
    ) -> Any:
        """Run a query the caller may use on the data at `state`, as `query_json` does, with
        the live claims."""
        files = self.app.store.read_declared(state, self.app.declared.files)
        now = self.app.now()
        shown = self.shown(caller, now, query, "queries")
        data = self.app.engine.query_json(caller, now, query, arguments, files, state, **shown)
        return bounded(query, data)

    def shown(self, caller: Caller, now: datetime, name: str, kind: str) -> dict[str, Any]:
        """What the query or the view `name`, of `kind` `queries` or `views`, sees of
        Cliquet's own at `now` as the caller, as the engine takes it: `ctx.claims`,
        `ctx.needs_you` and `ctx.effects`, each built only when the function reads it, and
        `unbuilt`, the others."""
        reads = self._reads(name, kind)
        return {
            "claims": self._shown_claims(caller, now) if "claims" in reads else None,
            "needs_you": self._shown_needs_you(caller, now) if "needs_you" in reads else None,
            "effects": self._seen_effects(caller, now) if "effects" in reads else None,
            "unbuilt": tuple(attribute for attribute in SHOWN if attribute not in reads),
        }

    def _reads(self, name: str, kind: str) -> Collection[str]:
        """What the query or the view `name` reads of `SHOWN`, as the manifest lists it."""
        return reads_of(
            self.app.manifest,
            (self.app.declared.queries if kind == "queries" else self.app.declared.views)[name],
        )

    def _shown_claims(self, caller: Caller, now: datetime) -> dict[str, Claim]:
        """The live claims a query or a view of the caller's sees as `ctx.claims`: none in an
        app that declares no kind of claim, which reads none."""
        return self.claims.live(caller, now) if self.app.declared.claimables else {}

    def _shown_needs_you(self, caller: Caller, now: datetime) -> NeedsYou | None:
        """What needs the caller, as a query or a view of theirs sees it as `ctx.needs_you`:
        the oldest `NEEDS_YOU_MOST` items. None in an app whose actions complete nothing, with
        no effect and no inbox, which reads none."""
        if (
            not self.app.declared.completes
            and not self.app.declared.effects
            and not self.app.declared.item_kinds
        ):
            return None
        return needs_you_of(self.needs_you.listing(caller, now, NEEDS_YOU_MOST))

    def _seen_effects(self, caller: Caller, now: datetime) -> tuple[EffectItem, ...] | None:
        """The effects a query or a view of the caller's sees as `ctx.effects`
        (`effects_for_view`). None in an app with no effect, which reads none."""
        if not self.app.declared.effects:
            return None
        return effects_of(self.effects.for_view(caller, now))

    def version(self, caller: Caller, transaction: str | None = None) -> str:
        """The version of the data a read as `caller` sees now, live or in a `transaction`:
        what a program's answer gives as `data_version`."""
        return data_version(self.app.state(caller, transaction))

    def check_query(self, caller: Caller, query: str) -> None:
        """Raise `InvalidArguments` if the app has no such query, and `Denied` if the caller's
        role may not use it."""
        spec = self.app.declared.queries.get(query)
        if spec is None:
            raise InvalidArguments(f"there is no query {query!r}")
        self.app.authorize(caller, spec["roles"], f"the query {query!r}")

    def view(
        self,
        caller: Caller,
        view: str,
        arguments: dict[str, Any] | None = None,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        """Lay out a view as `caller` on the current data, with its `arguments`, and return
        the screen.

        The engine's answer is checked here, wherever the app's code ran: raises `AppError` if
        the screen breaks a rule, such as a form that calls a tool the caller may not use.
        With a `transaction`, the view reads its data, and every call the screen makes carries
        its id, so it stays in the transaction.
        """
        spec = self.app.declared.views.get(view)
        if spec is None:
            raise InvalidArguments(f"there is no view {view!r}")
        self.app.authorize(caller, spec["roles"], f"the view {view!r}")
        state, files = self._data(caller, transaction)
        now = self.app.now()
        shown = self.shown(caller, now, view, "views")
        raw = self.app.engine.view(caller, now, view, dict(arguments or {}), files, state, **shown)
        screen = finish(raw, self.app.manifest, caller.role, view)
        if transaction is None:
            return screen
        return in_transaction(screen, transaction)

    def _data(self, caller: Caller, transaction: str | None) -> tuple[str | None, dict[str, bytes]]:
        """The commit a read sees, and the data files there: HEAD's, or the transaction's."""
        state = self.app.state(caller, transaction)
        return state, self.app.store.read_declared(state, self.app.declared.files)

    def check_views(self) -> list[Problem]:
        """Lay out every view on the current data, once for each role that may open it."""
        files = self.app.store.read_declared(self.app.store.head(), self.app.declared.files)
        return self.app.engine.check(self.app.now(), files).views

    def check(self) -> Refusal | None:
        """Run every invariant on the current data. Returns the refusal, if any."""
        files = self.app.store.read_declared(self.app.store.head(), self.app.declared.files)
        return self.app.engine.check(self.app.now(), files).refusal
