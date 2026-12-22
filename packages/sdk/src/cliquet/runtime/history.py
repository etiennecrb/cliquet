"""The history of an app's data: its changes, what they changed, and how one is undone."""

import json
from collections import Counter
from datetime import datetime
from typing import Any

from cliquet.context import Caller, NotRead
from cliquet.errors import AppError, AppFailed, Denied, Refused
from cliquet.store import FULL_ID, NULL_ID, REVERTS, Entry, StoreError, trailer_value
from cliquet.tools import (
    CLIQUET,
    DATA_VERSION,
    EXECUTE_ACTION,
    HISTORY,
    REVERT_ACTION,
    access,
    listed,
)
from cliquet.worker import Changes, InvalidArguments, Outcome, Refusal, undo_files

from .answers import OldData, bounded
from .given import parse_time
from .reads import Reads
from .served import ServedApp
from .writes import Run, Writes

# What an undo of an undo that freed effects' keys is refused with.
UNDO_FREED = (
    "This change undid one that asked for {keys}, and freed {them}: undoing it would bring back "
    "what {they} recorded without asking for {them} again, so nothing was undone. Ask for "
    "{them} again by calling the effect."
)


class History:
    """The history of one app, as each caller sees it."""

    def __init__(self, app: ServedApp, reads: Reads, writes: Writes) -> None:
        self.app, self.reads, self.writes = app, reads, writes

    def listing(
        self,
        caller: Caller,
        limit: int = 50,
        since: str | None = None,
        transaction: str | None = None,
    ) -> list[Entry]:
        """The caller's latest changes to the data, newest first: every change for the app's
        owner. With `since`, a time or a version, only those made after the data it names
        (see `_then`), as for `changes_since`. With a `transaction`, the history of its
        branch."""
        self.app.authorize(caller, None, "the history")
        return self.entries(caller, self.app.state(caller, transaction), limit, since)

    def entries(
        self, caller: Caller, head: str | None, limit: int, since: str | None
    ) -> list[Entry]:
        """The caller's changes in `head`'s history, as `listing` lists them."""
        then = None if since is None else self._then(since, head)[0]
        if head is None:
            return []
        return self.app.store.log(since=then, limit=limit, caller=self._whose(caller), ref=head)

    def changes_since(
        self,
        caller: Caller,
        query: str,
        arguments: dict[str, Any],
        since: str,
        transaction: str | None = None,
    ) -> dict[str, Any]:
        """What changed in a query's answer since a time or a version of the data: in the live
        data, or in a `transaction`'s, so that from the version it began from it is what the
        transaction changes.

        `since` names the data then (see `_then`): no data before the first commit. The
        query runs on the data then and now, with the app's current code and the same
        `ctx.now`. For a list,
        `added` holds the items now that weren't there then, and `removed` the items then
        that aren't there now, compared as JSON values; for any other answer, the new value
        and the old one, when they differ; a list and None compare as a list and an empty
        one. Raises `OldData` if the app's code fails (`AppFailed`) or refuses on the data
        then, with its error as the cause, and `TooLarge` if what changed is past
        `MAX_QUERY_ANSWER`: only that is sent, so either answer may be larger. The answer
        names the commits it compared, `then` and `now`, for every caller, as a query's
        version does.
        """
        self.app.authorize(caller, None, "the history")
        self.check_changes(caller, query, arguments)
        return self.changes(caller, query, arguments, since, self.app.state(caller, transaction))

    def check_changes(self, caller: Caller, query: object, arguments: object) -> None:
        """Raise `InvalidArguments` or `Denied` unless `changes_since` may run `query` with
        `arguments` for the caller."""
        if not isinstance(query, str):
            raise InvalidArguments("query must be the name of one of your queries")
        if not isinstance(arguments, dict):
            raise InvalidArguments(f"arguments must be an object: the arguments of {query}")
        yours = list(access(self.app.manifest, caller.role).queries)
        if self.app.is_owner(caller) or not self.app.manifest["roles"]:
            self.reads.check_query(caller, query)
        elif query not in yours:
            # The same answer for a query the app lacks and one the role may not use, so a
            # member isn't told which queries the app has.
            raise Denied(f"{query} is not one of your queries: {', '.join(yours) or 'none'}")

    def changes(
        self,
        caller: Caller,
        query: str,
        arguments: dict[str, Any],
        since: str,
        head: str | None,
    ) -> dict[str, Any]:
        """What changed in a query's answer since `since`, in `head`'s history, as
        `changes_since` says, once `check_changes` let the call through."""
        now = self.app.now()
        # The same claims, what needs the caller and effects on both sides: what changed is
        # the data's.
        seen = self.reads.shown(caller, now, query, "queries")
        then, shown = self._then(since, head)
        current = self.app.store.read_declared(head, self.app.declared.files)
        old = (
            current if then == head else self.app.store.read_declared(then, self.app.declared.files)
        )
        added: list[Any] = []
        removed: list[Any] = []
        if old != current:
            # The old data first, so a failure there throws no work away. No state: the
            # worker keeps one snapshot of the data, which stays the current one.
            try:
                before = self.app.engine.query_json(
                    caller, now, query, arguments, old, None, **seen
                )
            except (AppFailed, AppError, Refused) as error:
                if isinstance(error, AppFailed) and error.kind == NotRead.__name__:
                    raise  # the same on any data
                told = f"{query} can't run on the data of {shown}."
                raise OldData(f"{told} Ask about a later time or version.") from error
            answer = self.app.engine.query_json(
                caller, now, query, arguments, current, head, **seen
            )
            added, removed = _difference(before, answer)
        else:
            # The same data: the same answer. Run once, so bad arguments are still told.
            self.app.engine.query_json(caller, now, query, arguments, current, head, **seen)
        changes = {
            "query": query,
            "since": shown,
            "then": then,
            "now": head,
            "added": added,
            "removed": removed,
        }
        return bounded(query, changes, changes=True)

    def _then(self, since: object, head: str | None) -> tuple[str | None, str]:
        """The commit that holds the data `since` names, in `head`'s history, None for no
        data yet, and `since` as an answer says it: the one rule for what `since` means.

        A version of the data, as a program's `data_version` or the `now` of an earlier
        `changes_since`, names its own commit, which must be in `head`'s history. A time names
        the last commit before the first one dated in its second or later, in the history's
        own order (`GitStore.at`). So nothing that reached the data at or after it is missed,
        and a change made earlier in that second, or after a commit dated later, as when the
        clock went back, is told again. A kept transaction reached the live data when it was
        kept, and in a transaction, its own commits count from their dates.
        """
        if isinstance(since, str) and FULL_ID.fullmatch(since):
            if since == NULL_ID:
                return None, since
            if head is not None and (since == head or self.app.store.is_ancestor(since, head)):
                return since, since
            raise InvalidArguments(
                f"since {since} is no version of this data. Pass a time, or the "
                f"{DATA_VERSION} of an answer from this app."
            )
        when = parse_time(since)
        return (None if head is None else self.app.store.at(when, head)), when.isoformat()

    def revert(
        self,
        caller: Caller,
        commit: str,
        request_id: str | None = None,
        transaction: str | None = None,
        remark: str | None = None,
        agent: str | None = None,
    ) -> Outcome:
        """Undo one change, applied like any other change, through the invariants.

        The caller undoes their own changes, and the app's owner anyone's; either way only
        with a role that may call the change's action. With a `transaction`, the change is
        one of its branch's history, and the undo a call of the transaction.

        A change that asked for effects is undone only while each is waiting or was reported
        failed, and its undo frees their keys, to be asked again: anything else may have gone
        out, and the refusal names it. An undo that freed keys is never undone: the refusal
        names them, to be asked for again.
        """
        self.app.authorize(caller, None, "the history")
        run, trailers, arguments = self.undo(caller, commit, self.app.state(caller, transaction))
        return self.writes.write(
            caller,
            REVERT_ACTION,
            run,
            trailers,
            request_id,
            transaction,
            arguments,
            remark,
            agent=agent,
        )

    def undo(
        self, caller: Caller, commit: str, head: str | None
    ) -> tuple[Run, dict[str, str], dict[str, Any]]:
        """What undoes `commit`, one of `head`'s changes the caller may undo: the write, its
        trailers and the arguments a transaction keeps of it. Raises `Denied` or `StoreError`
        when the caller can't undo it."""
        visible = self._visible(caller, commit, head)
        entry = None if visible is None else visible[1]
        if entry is None:
            if self._whose(caller):
                raise Denied("You can only undo your own changes.")
            hint = f"Call {CLIQUET}.{HISTORY}() for the commits you may undo."
            if visible is None:
                raise StoreError(f"{commit} is not in this app's history. {hint}")
            raise StoreError(f"{commit} didn't change this app's data. {hint}")
        self.app.authorize(
            caller, self.undo_roles(entry), f"undoing {entry.action or 'this change'}"
        )
        parent = self.app.store.parent(entry.commit)
        before = self.app.store.read_declared(parent, self.app.declared.files)
        after = self.app.store.read_declared(entry.commit, self.app.declared.files)

        def run(files: dict[str, bytes], now: datetime) -> Changes | Refusal:
            if entry.freed:
                many = len(entry.freed) > 1
                told = UNDO_FREED.format(
                    keys=listed(entry.freed),
                    them="them" if many else "it",
                    they="they" if many else "it",
                )
                return Refusal(message=told)
            return self.app.engine.apply(
                caller, REVERT_ACTION, files, undo_files(files, before, after, entry.commit)
            )

        return run, {REVERTS: entry.commit}, {"commit": entry.commit}

    def undo_roles(self, entry: Entry) -> list[str] | None:
        """The roles that may undo a change: those that may call its action, and for a kept
        program, every action it called that the app still has. Any role that writes for a
        change of Cliquet's own, or of an action the app no longer has. None for any role."""
        actions = [entry.action or ""]
        if entry.action == EXECUTE_ACTION and entry.calls:
            actions = [str(call.get("action")) for call in entry.calls]
        specs = [
            self.app.declared.actions[name] for name in actions if name in self.app.declared.actions
        ]
        if not specs:
            return self.app.writer_roles()
        limited = [spec["roles"] for spec in specs if spec["roles"] is not None]
        if not limited:
            return None
        return [role for role in self.app.manifest["roles"] if all(role in r for r in limited)]

    def _whose(self, caller: Caller) -> str | None:
        """Whose changes the caller sees: their own, by their id as a commit's trailer
        holds it, or None, every one, for the owner."""
        return None if self.app.is_owner(caller) else trailer_value(caller.id)

    def _visible(
        self, caller: Caller, commit: str, head: str | None
    ) -> tuple[str, Entry | None] | None:
        """The full id of `commit` and its change to the data (None when it made none), if
        `head`'s history holds it and the caller may see it: any commit for the app's owner,
        one of their own changes for anyone else."""
        try:
            full = self.app.store.resolve(commit)
        except StoreError:
            return None
        if head is None or not self.app.store.is_ancestor(full, head):
            return None
        # Resolved once: `entry` reads the commit by its full id.
        entry = self.app.store.entry(full)
        whose = self._whose(caller)
        if whose is not None and (entry is None or entry.caller != whose):
            return None
        return full, entry


def _difference(before: Any, after: Any) -> tuple[list[Any], list[Any]]:
    """What was added and removed between two answers of a query, compared as JSON values.

    For two lists, each item counts once per time it appears, and None beside a list is
    an empty list; otherwise the new value and the old one, when they differ.
    """
    if isinstance(before, list) or isinstance(after, list):
        before, after = ([] if side is None else side for side in (before, after))
    if not (isinstance(before, list) and isinstance(after, list)):
        same = _json(before) == _json(after)
        return ([], []) if same else ([after], [before])
    old = [(_json(item), item) for item in before]
    new = [(_json(item), item) for item in after]
    return _missing(new, old), _missing(old, new)


def _missing(items: list[tuple[str, Any]], other: list[tuple[str, Any]]) -> list[Any]:
    """The items of `items` not in `other`, in their order, as many times as they're more.
    Each comes with its JSON."""
    left = Counter(key for key, _ in other)
    missing = []
    for key, item in items:
        if left[key]:
            left[key] -= 1
        else:
            missing.append(item)
    return missing


def _json(value: Any) -> str:
    return json.dumps(value, sort_keys=True, ensure_ascii=False, separators=(",", ":"))
