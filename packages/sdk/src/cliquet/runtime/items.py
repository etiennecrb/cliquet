"""What callers read of the inbox's items, and how a kept change marks them.

The inbox (`cliquet.inbox`) keeps each item. An item is read, claimed and completed by the
roles its kind names, and by the app's owner. How one is added is in `arrivals.py`.
"""

from collections.abc import Callable, Collection, Mapping
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from cliquet import claims as cl
from cliquet import inbox as ib
from cliquet.context import Caller
from cliquet.errors import Denied, Refused
from cliquet.inputs import Input, Upload
from cliquet.tools import (
    CLIQUET,
    INBOX,
    INBOX_FILE,
    INBOX_ITEM,
    INBOX_LIMIT,
    INBOX_MOST,
    INBOX_STATUSES,
    listed,
)
from cliquet.worker import InvalidArguments, Refusal

from .answers import bounded
from .declared import completes_by_argument
from .served import ServedApp

# A file argument naming an inbox item's file that the caller can't have: it reads the same
# for a file there isn't and an item of a kind its role doesn't handle.
NO_ITEM_FILE = (
    f"{{reference}} is no file of an inbox item you may read: write "
    f'"{INBOX_FILE}<key>/<file name>", with a name {CLIQUET}.{INBOX_ITEM}(key=...) lists.'
)


class Items:
    """The inbox's items of one app, as its callers read, name and complete them."""

    def __init__(self, app: ServedApp) -> None:
        self.app = app

    def complete(self, keys: Collection[str], commit: str | None, now: datetime) -> None:
        """Mark done the waiting inbox items of `keys`, of this version's kinds, that a kept
        change completed, as `commit`, under the write lock."""
        for key in filter(self.kind_of, keys):
            self.app.inbox.complete(key, commit, now)

    def reopen(self, reverted: str, now: datetime) -> None:
        """Put back to waiting the inbox items, of this version's kinds, that `reverted`
        completed, once a kept undo reverses it: never one another commit completed, nor one
        done with no change. Under the write lock."""
        entry = self.app.store.entry(reverted)
        for key in filter(self.kind_of, [] if entry is None else entry.completed or []):
            item = self.app.inbox.load(key)
            if item is not None and item.done_commit == reverted:
                self.app.inbox.reopen(key, now)

    def check_named(self, spec: Mapping[str, Any], arguments: Mapping[str, Any]) -> None:
        """Raise `InvalidArguments` for an argument the action of `spec` claims or completes as
        an item of an inbox kind whose value names no item, such as the item's whole key:
        it would claim and complete nothing. An item is named by its key's part after the
        colon, such as `i-41` for `ticket:i-41`."""
        claims = spec.get("claims") or {}
        kinds = {name: [kind] for name, kind in claims.items() if isinstance(kind, str)}
        for name, completed in completes_by_argument(spec).items():
            kinds[name] = [*kinds.get(name, []), *completed]
        for name, named in kinds.items():
            value = arguments.get(name)
            for kind in named:
                if (
                    value is None
                    or kind not in self.app.declared.item_kinds
                    or self.kind_of(f"{kind}:{value}")
                ):
                    continue
                told = f"{name} names an item of {kind} by its key's part after the colon"
                if isinstance(value, str) and ib.parse_key(value) is not None:
                    raise InvalidArguments(f"{told}: pass {value.partition(':')[2]}.")
                raise InvalidArguments(
                    f"{told}, such as i-41 for {kind}:i-41, not {cl.shown(value)}."
                )

    def kind_of(self, key: object) -> dict[str, Any] | None:
        """The kind of item, of this version, whose item `key` names: None for anything else,
        such as a key of a kind a new version removed."""
        parsed = ib.parse_key(key) if isinstance(key, str) else None
        return None if parsed is None else self.app.declared.item_kinds.get(parsed[0])

    def unclaimable(self, key: str, now: datetime) -> Refusal | None:
        """Why the key of an item of this version's inbox can't be claimed at `now`: there is
        no such item, or it isn't due yet, which reads the same, or it is done. None for one
        waiting, and for a key of no inbox kind."""
        if self.kind_of(key) is None:
            if key.partition(":")[0] in self.app.declared.item_kinds:
                told = "is no item of the inbox: an item's key is <kind>:i-<number>"
                return Refusal(message=f"{key} {told}. Nothing was claimed.")
            return None
        item = self.app.inbox.load(key)
        if item is None or not item.is_due(now):
            told = f"is no item of the inbox waiting: see those that are with {CLIQUET}.{INBOX}()"
        elif item.status == ib.DONE:
            told = "is done: it is claimed again only once an undo of what completed it reopens it"
        else:
            return None
        return Refusal(message=f"{key} {told}. Nothing was claimed.")

    def file(self, caller: Caller, reference: str) -> Upload:
        """The file of an inbox item that an action's file argument names as
        `inbox:<key>/<file name>`, for a caller whose role handles the item's kind: placed as
        an upload is, and never used up, since the item keeps it. Taking it raises `Refused`
        with `NO_ITEM_FILE` for a file there isn't, and the same for an item whose kind the
        caller's role doesn't handle, the owner's too, or that isn't due."""

        def take() -> Input:
            key, slash, name = reference.removeprefix(INBOX_FILE).partition("/")
            item = self._readable(caller, key, self.app.now(), owner=False) if slash else None
            path = None if item is None else self.app.inbox.file(item.key, name)
            if path is None:
                raise Refused(NO_ITEM_FILE.format(reference=cl.shown(reference)))
            return Input(name, path.read_bytes())

        return _ItemFile(take)

    def files_of(
        self, caller: Caller, spec: Mapping[str, Any], arguments: Mapping[str, Any]
    ) -> dict[str, Upload]:
        """What a call of the action of `spec` takes for its file argument when it names an inbox
        item's file (`file`), by the argument's name: nothing otherwise."""
        argument = spec.get("file_argument")
        reference = arguments.get(argument) if isinstance(argument, str) else None
        if not isinstance(reference, str) or not reference.startswith(INBOX_FILE):
            return {}
        return {str(argument): self.file(caller, reference)}

    def listing(
        self,
        caller: Caller,
        kind: object = None,
        status: object = INBOX_STATUSES[0],
        subject: object = None,
        limit: object = INBOX_LIMIT,
    ) -> list[dict[str, Any]]:
        """The items of `kind`, or of every kind, that the caller may handle, as `_listed`
        gives them: of the kinds its role handles, or any for the app's owner. Those
        `waiting`, nobody claims, or `claimed`, the longest waiting first, or `done`, the
        latest done first, of the latest each kind's index keeps; with `subject`, only those
        of it. At most `limit`, itself at most `INBOX_MOST`. It takes no lock and writes
        nothing.

        Raises `Denied` for a kind the caller may not handle, the same for one the app lacks,
        `InvalidArguments` for arguments of the wrong form, and `TooLarge` for a list past
        `MAX_QUERY_ANSWER`."""
        self.app.authorize(caller, None, "the inbox")
        if status not in INBOX_STATUSES:
            raise InvalidArguments(f"status must be one of {listed(list(INBOX_STATUSES))}.")
        whole = isinstance(limit, int) and not isinstance(limit, bool)
        if not whole or not 1 <= limit <= INBOX_MOST:
            raise InvalidArguments(f"limit must be a whole number from 1 to {INBOX_MOST}.")
        if subject is not None and not isinstance(subject, str):
            raise InvalidArguments("subject must be a string: an item's subject, exactly.")
        kinds = self.kinds(caller) if kind is None else [self.kind(caller, kind, "roles")["name"]]
        now = self.app.now()
        held = self.held(now)
        if status == ib.DONE:
            found = self.app.inbox.listed(kinds, ib.DONE, subject, limit, now)
        else:
            claimed = status == "claimed"
            found = [
                item
                for item in self.app.inbox.waiting(kinds, now)
                if (item.key in held) == claimed and subject in (None, item.subject)
            ][:limit]
        return bounded(INBOX, [self._listed(item, held) for item in found])

    def current(self, caller: Caller, limit: int) -> tuple[list[dict[str, Any]], int]:
        """The items waiting or claimed that the caller sees on the server's inbox page, the
        newest first, as `_listed` gives them, with `claimed_by`, the login that claims one
        of a kind it handles, and how many past `limit` there are. Of a kind its role handles,
        or any for the app's owner, every item; of a kind it may only add, those it added in
        this role, without who claims them. It takes no lock and writes nothing."""
        self.app.authorize(caller, None, "the inbox")
        handled = set(self.kinds(caller))
        kinds = handled | set(self.kinds(caller, "add"))
        now = self.app.now()
        holders = {
            key: record.caller for record in self.app.claims.live(now) for key in record.keys
        }
        seen = [
            item
            for item in reversed(self.app.inbox.waiting(kinds, now))
            if item.kind in handled
            or (item.by is not None and (item.by.id, item.by.role) == (caller.id, caller.role))
        ]
        listed = [
            {
                **self._listed(item, holders),
                "claimed_by": holders.get(item.key) if item.kind in handled else None,
            }
            for item in seen[:limit]
        ]
        return listed, max(len(seen) - limit, 0)

    def item(self, caller: Caller, key: object) -> dict[str, Any]:
        """The item of `key`, whole, as `_listed` gives it, with its text, its fields, its
        files' names and sizes, and once done, when, and the commit that completed it. Raises
        `Denied` for an item of a kind the caller may not handle, the same for one there
        isn't. It takes no lock and writes nothing."""
        self.app.authorize(caller, None, "the inbox")
        now = self.app.now()
        item = self._readable(caller, key, now)
        if item is None:
            raise Denied(
                f"{cl.shown(key)} is no item of the inbox you may read: see the items you may "
                f"with {CLIQUET}.{INBOX}()."
            )
        return {
            **self._listed(item, self.held(now)),
            "text": item.text,
            "fields": item.fields,
            "files": [dict(one) for one in item.files],
            "done_at": None if item.done_at is None else self.app.zoned(item.done_at),
            "commit": item.done_commit,
        }

    def _readable(
        self, caller: Caller, key: object, now: datetime, *, owner: bool = True
    ) -> ib.Item | None:
        """The item of `key` if the caller may read it: of a kind of this version that its
        role handles, or with `owner`, any for the app's owner, and due. None otherwise."""
        spec = self.kind_of(key)
        if spec is None:
            return None
        if not (owner and self.app.is_owner(caller)) and caller.role not in spec["roles"]:
            return None
        item = self.app.inbox.load(str(key))
        return item if item is not None and item.is_due(now) else None

    def kind(self, caller: Caller, kind: object, word: str) -> dict[str, Any]:
        """The kind of item named `kind`, if the caller's role is among its `word`, `add` or
        `roles`, or it is the app's owner. Raises `Denied` otherwise, the same for a kind the
        app lacks, so a member isn't told which kinds the app has."""
        yours = self.kinds(caller, word)
        if kind in yours:
            return self.app.declared.item_kinds[str(kind)]
        what = "add" if word == "add" else "handle"
        raise Denied(
            f"{cl.shown(kind)} is not a kind of item you may {what}: {listed(yours) or 'none'}."
        )

    def kinds(self, caller: Caller, word: str = "roles") -> list[str]:
        """The kinds of item whose `word`, `add` or `roles`, holds the caller's role: those it
        may add, or handle, by default. Every one for the app's owner."""
        owner = self.app.is_owner(caller)
        return [
            name
            for name, spec in self.app.declared.item_kinds.items()
            if owner or caller.role in spec[word]
        ]

    def held(self, now: datetime) -> set[str]:
        """The keys a live claim holds at `now`."""
        return {key for record in self.app.claims.live(now) for key in record.keys}

    def status(self, key: str, held: Collection[str]) -> str:
        """The status of the item of `key`: waiting, claimed while a live claim of `held`
        holds it, or done."""
        item = self.app.inbox.load(key)
        assert item is not None
        return _status(item, held)

    def _listed(self, item: ib.Item, held: Collection[str]) -> dict[str, Any]:
        """An item as `listing` lists it: its key, kind, source and id, its subject, its files'
        names, when it was added, in the app's zone, its status, and why its handler refused it,
        if it did."""
        return {
            "key": item.key,
            "kind": item.kind,
            "source": item.source,
            "id": item.id,
            "subject": item.subject,
            "files": [one["name"] for one in item.files],
            "added": self.app.zoned(item.added),
            "status": _status(item, held),
            "refusal": None if item.refusal is None else item.refusal["message"],
        }


@dataclass(frozen=True)
class _ItemFile:
    """An inbox item's file, as an action's file argument takes it: `read` each time it is
    taken, and never used up, as the item keeps it."""

    read: Callable[[], Input]

    def take(self) -> Input:
        return self.read()

    def use(self) -> None:
        """Nothing to use up: the item keeps its file."""

    def release(self) -> None:
        """Nothing to give back."""


def _status(item: ib.Item, held: Collection[str]) -> str:
    """An item's status: claimed while it waits and a live claim of `held` holds it."""
    return "claimed" if item.status == ib.WAITING and item.key in held else item.status
