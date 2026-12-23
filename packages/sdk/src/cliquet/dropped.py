"""What an app's claims dropped: each key a claim still held when it ended, that no kept change
completed, of a claimable some action completes.

An item, `.git/app/dropped/<claimable>/<hash of its key>.json`, beside the claims, keeps its key,
its claimable, how its claim ended and when: never who held it. So a listing of a claimable's
folder counts its items without opening one. An item stays until a change that completes its
key is kept, or the app's owner dismisses it. Like claims, items aren't data: they are never
committed, and a publish leaves them alone. Only the runtime writes them, under its write lock.

An app keeps at most `claim_rules.MAX_DROPPED`. One more isn't kept, but counted, by claimable,
in `not_kept.json`, each time it is dropped: the count of a claimable goes back to none only when
the owner, who reads it beside its items, dismisses a key of that claimable, kept or not.
"""

from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from cliquet import claim_rules
from cliquet.records import (
    HASHED,
    hashed,
    read_json,
    read_record,
    read_records,
    record_files,
    write_json,
)

_NOT_KEPT = "not_kept.json"


@dataclass(frozen=True)
class Item:
    """A key a claim dropped: its claimable, how the claim ended, and when."""

    key: str
    claimable: str
    how: str
    since: str

    def since_time(self) -> datetime:
        """When the claim that dropped it ended."""
        return datetime.fromisoformat(self.since)


def claimable_of(key: str) -> str | None:
    """The claimable a key is of, `investigation` for `investigation:r-12`, or None when its
    text can't name one, and so a folder."""
    claimable = key.partition(":")[0]
    return claimable if claim_rules.KIND_NAME.fullmatch(claimable) else None


class Dropped:
    """The dropped items of one repository. `add` and `remove` write, under the runtime's
    lock; the rest only read, and take none."""

    def __init__(self, git_dir: Path) -> None:
        self.folder = git_dir / "app" / "dropped"

    def path(self, key: str) -> Path | None:
        """Where the item of `key` is, whether or not there is one: None for a key no claim
        can hold."""
        claimable = claimable_of(key)
        if claimable is None:
            return None
        return self.folder / claimable / hashed(key)

    def add(self, key: str, how: str, since: datetime) -> None:
        """Keep `key` as dropped, `how` its claim ended and `since` when. A key dropped
        already keeps the earlier of the two; one past `MAX_DROPPED` is only counted."""
        path = self.path(key)
        if path is None:
            return
        kept = read_record(Item, path)
        if kept is not None and kept.since_time() <= since:
            return
        if kept is None and self.total() >= claim_rules.MAX_DROPPED:
            counts = self.not_kept()
            claimable = path.parent.name
            counts[claimable] = counts.get(claimable, 0) + 1
            write_json(self.folder / _NOT_KEPT, counts)
            return
        write_json(path, asdict(Item(key, path.parent.name, how, since.isoformat())))

    def remove(self, key: str, *, dismissed: bool = False) -> bool:
        """Forget the item of `key`, and answer whether there was one. A key the owner
        `dismissed` also takes the count of its claimable's items not kept, whether or not it
        was kept itself, and answers whether either went."""
        path = self.path(key)
        if path is None:
            return False
        try:
            path.unlink()
        except FileNotFoundError:
            removed = False
        else:
            removed = True
        counts = self.not_kept()
        if not dismissed or path.parent.name not in counts:
            return removed
        del counts[path.parent.name]
        write_json(self.folder / _NOT_KEPT, counts)
        return True

    def has(self, key: str) -> bool:
        """Whether `key` is kept as dropped, without opening its item."""
        path = self.path(key)
        return path is not None and path.is_file()

    def items(self, claimables: Collection[str]) -> list[Item]:
        """The items of these claimables, in no order."""
        folders = self._folders(claimables)
        return [item for folder in folders for item in read_records(Item, folder, HASHED)]

    def count(self, claimables: Collection[str]) -> int:
        """How many items these claimables have, without opening one."""
        return sum(len(record_files(folder, HASHED)) for folder in self._folders(claimables))

    def total(self) -> int:
        """How many items the app keeps, of every claimable."""
        if not self.folder.is_dir():
            return 0
        return sum(len(record_files(folder, HASHED)) for folder in self.folder.iterdir())

    def not_kept(self) -> dict[str, int]:
        """By claimable, how many items were dropped and not kept, past `MAX_DROPPED`."""
        counts = read_json(self.folder / _NOT_KEPT) or {}
        return {name: count for name, count in counts.items() if isinstance(count, int)}

    def _folders(self, claimables: Collection[str]) -> list[Path]:
        """Where the items of these claimables are."""
        return [self.folder / name for name in claimables if claim_rules.KIND_NAME.fullmatch(name)]
