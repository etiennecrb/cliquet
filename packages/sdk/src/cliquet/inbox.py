"""An app's inbox: each item a collector, a person or Cliquet itself added, once per kind,
source and id, such as a helpdesk's ticket, waiting until an action gives it an outcome.

An item is not the app's data: it is kept beside the claims and the outbox, never committed,
and a publish leaves it alone. Only the runtime writes it, under its write lock. A read writes
nothing. Each kind has a folder of its own, `.git/app/inbox/<kind>/`:

- `waiting/<n>.json`, the record of each item still waiting, `<kind>:i-<n>` its key;
- `closed/<n>.json`, the record of each item with an outcome, its status in the record, so a
  status to come, such as a follow-up cancelled, needs no folder of its own;
- `<status>.json` for each closed status, `done.json` for now, the keys of the latest `RECENT`
  newest first, so a listing of done items opens those, never every item kept;
- `sources/<sha256 of its source and id>.json`, the `n` of the item a source and id added;
- `counter.json`, the last `n` given, so keys count from 1 per kind and are never given twice;
- `files/<n>/<name>`, the files an item came with, which never change.

Items are kept for good. An item with a `due` time is waiting but not yet due: until then the
waiting reads don't see it, and a listing shows it only as scheduled. "Claimed" is computed by
the runtime from the live claims, as an effect's is.

Each write is atomic (`write_atomically`), and each change is a few in an order that a crash
between two of them leaves safe:

- `add` reserves `n` in the counter, then points the source and id at it, then writes the files
  and the record last. An item is the record: a retry that finds the source pointing at an `n`
  with no record finishes the add at that `n`, so a source and id never add two items, and an
  `n` is never given to two.
- A move between `waiting/` and `closed/` writes the new record, then removes the old one. Each
  write raises the record's `revision`, so of two left by a crash the higher one holds.
- A closed status's index gets its key before the record closes, and loses it after the record
  reopens. So an index may list a key whose record says otherwise, and its readers skip it, but
  never misses a key it should list, short of being cut to its latest `RECENT`.
"""

import hashlib
import json
import re
import shutil
from collections.abc import Collection, Iterator, Mapping
from dataclasses import asdict, dataclass, replace
from datetime import datetime
from itertools import islice
from pathlib import Path
from typing import Any

from cliquet import claim_rules
from cliquet.context import Caller
from cliquet.errors import Refused
from cliquet.files import input_name
from cliquet.limits import (
    MAX_INBOX_CONTENT,
    MAX_INBOX_FILE,
    MAX_INBOX_FILES,
    MAX_INBOX_WAITING,
    size_text,
)
from cliquet.store import write_atomically

WAITING = "waiting"
DONE = "done"
SCHEDULED = "scheduled"
"""What a listing calls a waiting item that isn't due yet: never stored."""
CLOSED = (DONE,)
"""The statuses of an item with an outcome, kept in `closed/`."""
LISTED = (WAITING, SCHEDULED, *CLOSED)
"""The statuses a listing takes."""

RECENT = 100
"""How many of a kind's latest items of each closed status its index lists."""

KEY = re.compile(rf"({claim_rules.KIND_NAME.pattern}):i-([1-9][0-9]*)")
"""An item's key, `<kind>:i-<n>`, such as `ticket:i-41`."""

_RECORD = re.compile(r"[1-9][0-9]*\.json")
# The times a record keeps, as ISO text.
_TIMES = ("added", "due", "done_at")


class OverLimit(Refused):
    """An item `Inbox.add` refused, past one of the inbox's limits: the message says which,
    and how to stay within it."""


@dataclass
class Item:
    """One item of the inbox: what arrived, who added it, and its outcome."""

    kind: str
    n: int
    source: str
    id: str
    subject: str
    text: str
    fields: dict[str, Any]
    # Each file's name and size, in bytes, in the order they came.
    files: list[dict[str, Any]]
    added: datetime
    # Who added it, or None for an item Cliquet added itself.
    by: Caller | None
    status: str = WAITING
    # When it falls due, or None for at once.
    due: datetime | None = None
    done_at: datetime | None = None
    # The commit that completed it, or None for a completion that changed nothing.
    done_commit: str | None = None
    # The latest refusal of its kind's handler: `message`, and `at` when.
    refusal: dict[str, str] | None = None
    # Whether the owner dismissed it from what needs you: until it is claimed, or its status
    # changes.
    dismissed: bool = False
    # Raised by each write, so of two records of one item the later holds.
    revision: int = 0

    @property
    def key(self) -> str:
        """Its key, `<kind>:i-<n>`."""
        return f"{self.kind}:i-{self.n}"

    @property
    def since(self) -> datetime:
        """When it began to wait: when it fell due, or when it was added."""
        return self.due or self.added

    def is_due(self, now: datetime) -> bool:
        """Whether it is due at `now`."""
        return self.due is None or self.due <= now

    def plain(self) -> dict[str, Any]:
        """What a handler and a reader get of it, as `InboxItem`: its content, its files'
        names, and when it was added, as ISO text."""
        return {
            "key": self.key,
            "kind": self.kind,
            "source": self.source,
            "id": self.id,
            "subject": self.subject,
            "text": self.text,
            "fields": self.fields,
            "files": [one["name"] for one in self.files],
            "added": self.added.isoformat(),
        }

    def record(self) -> bytes:
        """Its record, as kept."""
        record = {"key": self.key, **asdict(self)}
        record |= {name: _iso(getattr(self, name)) for name in _TIMES}
        return json.dumps(record, ensure_ascii=False).encode()

    @classmethod
    def read(cls, data: bytes) -> Item:
        """An item from its record."""
        record = json.loads(data)
        del record["key"]
        for name in _TIMES:
            if record[name] is not None:
                record[name] = datetime.fromisoformat(record[name])
        if record["by"] is not None:
            record["by"] = Caller(**record["by"])
        return cls(**record)


def parse_key(key: str) -> tuple[str, int] | None:
    """The kind and `n` of an item's key, or None when it can't be one."""
    match = KEY.fullmatch(key)
    return None if match is None else (match[1], int(match[2]))


class Inbox:
    """The inbox of one repository. `add`, `complete`, `reopen`, `dismiss` and `refused`
    write, under the runtime's lock; the rest only read, and take none."""

    def __init__(self, git_dir: Path) -> None:
        self.folder = git_dir / "app" / "inbox"

    def add(
        self,
        kind: str,
        source: str,
        id: str,
        subject: str,
        text: str,
        fields: Mapping[str, Any],
        files: Mapping[str, bytes],
        by: Caller | None,
        now: datetime,
        due: datetime | None = None,
    ) -> tuple[Item, bool]:
        """Keep an item as it arrived, once per source and id, and answer it and whether it is
        new: a repeat answers the item kept, whatever it was sent with, past the limits too.
        Raises `OverLimit` past a limit."""
        folder = self._kind(kind)
        _check_ids(source, id)
        index = folder / "sources" / f"{_source_hash(source, id)}.json"
        n = _source_n(index, source, id)
        if n is not None:
            kept = self._load(kind, n)
            if kept is not None:
                return kept, False
        _check_content(subject, text, fields)
        named = _named(files)
        if self._waiting_count(kind) >= MAX_INBOX_WAITING:
            raise OverLimit(
                f"The {kind} inbox already has {MAX_INBOX_WAITING:,} items waiting, the most a "
                "kind keeps: complete some before adding more."
            )
        if n is None:
            n = _counter(folder) + 1
            write_atomically(folder / "counter.json", str(n).encode())
            entry = {"source": source, "id": id, "n": n}
            write_atomically(index, json.dumps(entry, ensure_ascii=False).encode())
        # A stop before the record may have left files that this add doesn't send.
        shutil.rmtree(folder / "files" / str(n), ignore_errors=True)
        for name, content in named.items():
            write_atomically(folder / "files" / str(n) / name, content)
        sizes = [{"name": name, "size": len(content)} for name, content in named.items()]
        item = Item(kind, n, source, id, subject, text, dict(fields), sizes, now, by, due=due)
        self._save(item)
        return item, True

    def load(self, key: str) -> Item | None:
        """The item of `key`, or None when there is none."""
        parsed = parse_key(key)
        return None if parsed is None else self._load(*parsed)

    def find(self, kind: str, source: str, id: str) -> Item | None:
        """The item of `kind` added from `source` with `id`, or None when there is none.
        Raises `OverLimit` for a source or an id that isn't a key's value, as `add` does."""
        _check_ids(source, id)
        folder = self._kind(kind)
        n = _source_n(folder / "sources" / f"{_source_hash(source, id)}.json", source, id)
        return None if n is None else self._load(kind, n)

    def file(self, key: str, name: str) -> Path | None:
        """Where an item's file is, or None when the item has no file of that name."""
        item = self.load(key)
        if item is None or name not in (one["name"] for one in item.files):
            return None
        path = self.folder / item.kind / "files" / str(item.n) / name
        return path if path.is_file() and not path.is_symlink() else None

    def waiting(self, kinds: Collection[str], now: datetime) -> list[Item]:
        """The items of `kinds` waiting and due at `now`, the longest waiting first."""
        found = [item for item in self._waiting(kinds) if item.is_due(now)]
        return sorted(found, key=_waited)

    def count_waiting(
        self,
        kinds: Collection[str],
        older_than: datetime,
        now: datetime,
        held: Collection[str] = (),
    ) -> int:
        """How many items of `kinds`, due at `now` and not in `held`, have waited since
        `older_than` or before: a kind whose wait is 0 counts an item at once."""
        return sum(
            1
            for item in self._waiting(kinds)
            if item.is_due(now) and item.since <= older_than and item.key not in held
        )

    def listed(
        self,
        kinds: Collection[str],
        status: str,
        subject: str | None,
        limit: int,
        now: datetime,
    ) -> list[Item]:
        """At most `limit` items of `kinds` of this status, of this subject when given: those
        waiting the longest waiting first, those scheduled the soonest due first, and those
        closed the latest first, of the latest `RECENT` of each kind."""
        if status not in LISTED:
            raise ValueError(f"an item's status is one of {', '.join(LISTED)}, not {status!r}")
        if status in CLOSED:
            found = (item for kind in kinds for item in self._closed(kind, status))
            order = sorted(found, key=_latest_closed, reverse=True)
        elif status == WAITING:
            order = self.waiting(kinds, now)
        else:
            later = (item for item in self._waiting(kinds) if not item.is_due(now))
            order = sorted(later, key=_waited)
        chosen = (item for item in order if subject is None or item.subject == subject)
        return list(islice(chosen, limit))

    def complete(self, key: str, commit: str | None, now: datetime) -> bool:
        """Mark a waiting item done, by `commit`, and answer whether it was waiting. A done
        item keeps its first outcome, and an unknown key changes nothing."""
        item = self.load(key)
        if item is None or item.status != WAITING:
            return False
        self._index(item.kind, DONE, add=item.key)
        self._save(replace(item, status=DONE, done_at=now, done_commit=commit, dismissed=False))
        return True

    def reopen(self, key: str, now: datetime) -> bool:
        """Put a closed item back to waiting, as an undo of its outcome does, and answer
        whether it was closed. An unknown key changes nothing."""
        item = self.load(key)
        if item is None or item.status not in CLOSED:
            return False
        self._save(replace(item, status=WAITING, done_at=None, done_commit=None, dismissed=False))
        self._index(item.kind, item.status, remove=item.key)
        return True

    def dismiss(self, key: str, dismissed: bool = True) -> bool:
        """Mark a waiting item dismissed from what needs you, or no longer with `dismissed`
        False, and answer whether that changed it. An unknown key changes nothing."""
        item = self.load(key)
        if item is None or item.status != WAITING or item.dismissed == dismissed:
            return False
        self._save(replace(item, dismissed=dismissed))
        return True

    def refused(self, key: str, message: str, now: datetime) -> bool:
        """Keep the latest refusal of an item's handler on it, and answer whether there is
        such an item."""
        item = self.load(key)
        if item is None:
            return False
        self._save(replace(item, refusal={"message": message, "at": now.isoformat()}))
        return True

    def _kind(self, kind: str) -> Path:
        """A kind's folder."""
        if not claim_rules.KIND_NAME.fullmatch(kind):
            raise ValueError(f"{kind!r} can't be a kind of item")
        return self.folder / kind

    def _paths(self, kind: str, n: int) -> tuple[Path, Path]:
        """Where an item's record is while waiting, and once closed."""
        name = f"{n}.json"
        return self.folder / kind / "waiting" / name, self.folder / kind / "closed" / name

    def _load(self, kind: str, n: int) -> Item | None:
        """An item's record: of a waiting and a closed one, as a stop in a move leaves them,
        the later."""
        found = [item for item in map(_read, self._paths(kind, n)) if item is not None]
        return max(found, key=lambda item: item.revision, default=None)

    def _save(self, item: Item) -> None:
        """Write an item's record on its side, raising its revision, then remove any on the
        other side."""
        item.revision += 1
        waiting, closed = self._paths(item.kind, item.n)
        kept, other = (closed, waiting) if item.status in CLOSED else (waiting, closed)
        write_atomically(kept, item.record())
        other.unlink(missing_ok=True)

    def _waiting(self, kinds: Collection[str]) -> Iterator[Item]:
        """The waiting items of `kinds`, due or not, in no order. One a stop in a move left
        behind a later closed record is not."""
        for kind in kinds:
            for path in _records(self._kind(kind) / "waiting"):
                item = _read(path)
                if item is None or item.kind != kind or item.status != WAITING:
                    continue
                closed = _read(self._paths(kind, item.n)[1])
                if closed is not None and closed.revision > item.revision:
                    continue
                yield item

    def _waiting_count(self, kind: str) -> int:
        """How many items of a kind wait, due or not, without opening one."""
        return len(_records(self.folder / kind / "waiting"))

    def _closed(self, kind: str, status: str) -> list[Item]:
        """The latest `RECENT` items of a kind closed with `status`, as its index lists them."""
        found = (self.load(key) for key in _keys(self._kind(kind) / f"{status}.json"))
        return [item for item in found if item is not None and item.status == status]

    def _index(self, kind: str, status: str, *, add: str = "", remove: str = "") -> None:
        """Put a key at the head of a closed status's index, or take one out of it."""
        path = self._kind(kind) / f"{status}.json"
        listed = [key for key in _keys(path) if key not in (add, remove)]
        keys = [add, *listed] if add else listed
        write_atomically(path, json.dumps(keys[:RECENT], ensure_ascii=False).encode())


def _check_ids(source: str, id: str) -> None:
    """Refuse a source or an id that isn't a key's value."""
    for word, value in (("source", source), ("id", id)):
        if not claim_rules.is_key_value(value):
            raise OverLimit(f"An item's {word} is {claim_rules.KEY_VALUE_TEXT}.")


def _check_content(subject: str, text: str, fields: Mapping[str, Any]) -> None:
    """Refuse fields that aren't a JSON object, or content past `MAX_INBOX_CONTENT`."""
    try:
        if not isinstance(fields, Mapping):
            raise TypeError
        plain = json.dumps(dict(fields), ensure_ascii=False, separators=(",", ":"), allow_nan=False)
    except TypeError, ValueError:
        raise OverLimit(
            "An item's fields are a JSON object: of text, numbers, lists and objects."
        ) from None
    try:
        size = sum(len(part.encode()) for part in (subject, text, plain))
    except UnicodeEncodeError:
        raise OverLimit(
            "An item's subject, text and fields hold a character UTF-8 can't keep, such as a "
            "lone surrogate: remove it."
        ) from None
    if size > MAX_INBOX_CONTENT:
        raise OverLimit(
            f"This item's subject, text and fields are {size:,} bytes, past the "
            f"{MAX_INBOX_CONTENT:,} an item keeps: send the rest as files."
        )


def _named(files: Mapping[str, bytes]) -> dict[str, bytes]:
    """An item's files by the names they are kept with (`input_name`), within the limits."""
    if len(files) > MAX_INBOX_FILES:
        raise OverLimit(
            f"An item keeps at most {MAX_INBOX_FILES} files, and this one has {len(files)}: "
            "add the rest as items of their own, or put them in one archive."
        )
    named: dict[str, bytes] = {}
    for name, content in files.items():
        kept = input_name(name)
        if kept in named:
            raise OverLimit(
                f"Two of this item's files would both be named {kept!r}: give them names that "
                "differ in their letters, digits, '.', '_' or '-'."
            )
        if len(content) > MAX_INBOX_FILE:
            raise OverLimit(
                f"An item's file is at most {size_text(MAX_INBOX_FILE)}, and {kept!r} is "
                f"{len(content):,} bytes: keep it outside, and send a link in the item's text."
            )
        named[kept] = content
    return named


def _source_hash(source: str, id: str) -> str:
    """The name of the index entry of a source and an id."""
    return hashlib.sha256(json.dumps([source, id]).encode()).hexdigest()


def _source_n(index: Path, source: str, id: str) -> int | None:
    """The `n` a source and id were given, or None when they never were."""
    try:
        entry = json.loads(index.read_text())
    except FileNotFoundError:
        return None
    if entry.get("source") != source or entry.get("id") != id:
        return None
    return entry["n"] if isinstance(entry.get("n"), int) else None


def _counter(folder: Path) -> int:
    """The last `n` a kind gave, or 0."""
    try:
        return int((folder / "counter.json").read_text())
    except FileNotFoundError:
        return 0


def _keys(index: Path) -> list[str]:
    """The keys an index lists, newest first."""
    try:
        keys = json.loads(index.read_text())
    except FileNotFoundError:
        return []
    return [key for key in keys if isinstance(key, str)]


def _records(folder: Path) -> list[Path]:
    """The records in a folder of a kind's."""
    if not folder.is_dir():
        return []
    return [path for path in folder.iterdir() if _RECORD.fullmatch(path.name)]


def _read(path: Path) -> Item | None:
    """The item recorded in `path`, or None when there is none there."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        return Item.read(path.read_bytes())
    except FileNotFoundError:
        # Moved by a write since: a read takes no lock.
        return None


def _iso(value: datetime | None) -> str | None:
    """A time as a record keeps it."""
    return None if value is None else value.isoformat()


def _waited(item: Item) -> tuple[datetime, str, int]:
    """How a listing of waiting items orders them: the longest waiting, or the soonest due,
    first."""
    return item.since, item.kind, item.n


def _latest_closed(item: Item) -> tuple[datetime, str, int]:
    """How a listing of closed items orders them: the latest closed first."""
    return item.done_at or item.added, item.kind, item.n
