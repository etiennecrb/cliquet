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

import hashlib
import json
import re
from collections.abc import Collection
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path

from cliquet import claim_rules
from cliquet.store import write_atomically

_ITEM = re.compile(r"[0-9a-f]{64}\.json")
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
        name = hashlib.sha256(key.encode()).hexdigest()
        return self.folder / claimable / f"{name}.json"

    def add(self, key: str, how: str, since: datetime) -> None:
        """Keep `key` as dropped, `how` its claim ended and `since` when. A key dropped
        already keeps the earlier of the two; one past `MAX_DROPPED` is only counted."""
        path = self.path(key)
        if path is None:
            return
        kept = _read(path)
        if kept is not None and kept.since_time() <= since:
            return
        if kept is None and self.total() >= claim_rules.MAX_DROPPED:
            counts = self.not_kept()
            claimable = path.parent.name
            counts[claimable] = counts.get(claimable, 0) + 1
            write_atomically(self.folder / _NOT_KEPT, json.dumps(counts).encode())
            return
        item = Item(key, path.parent.name, how, since.isoformat())
        write_atomically(path, json.dumps(asdict(item), ensure_ascii=False).encode())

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
        write_atomically(self.folder / _NOT_KEPT, json.dumps(counts).encode())
        return True

    def has(self, key: str) -> bool:
        """Whether `key` is kept as dropped, without opening its item."""
        path = self.path(key)
        return path is not None and path.is_file()

    def items(self, claimables: Collection[str]) -> list[Item]:
        """The items of these claimables, in no order."""
        found = (_read(path) for name in claimables for path in self._listed(name))
        return [item for item in found if item is not None]

    def count(self, claimables: Collection[str]) -> int:
        """How many items these claimables have, without opening one."""
        return sum(len(self._listed(name)) for name in claimables)

    def total(self) -> int:
        """How many items the app keeps, of every claimable."""
        if not self.folder.is_dir():
            return 0
        return sum(len(_listed(folder)) for folder in self.folder.iterdir() if folder.is_dir())

    def not_kept(self) -> dict[str, int]:
        """By claimable, how many items were dropped and not kept, past `MAX_DROPPED`."""
        try:
            counts = json.loads((self.folder / _NOT_KEPT).read_text())
        except FileNotFoundError:
            return {}
        return {name: count for name, count in counts.items() if isinstance(count, int)}

    def _listed(self, claimable: str) -> list[Path]:
        if not claim_rules.KIND_NAME.fullmatch(claimable):
            return []
        return _listed(self.folder / claimable)


def _listed(folder: Path) -> list[Path]:
    """The items' files in a claimable's folder."""
    if not folder.is_dir():
        return []
    return [path for path in folder.iterdir() if _ITEM.fullmatch(path.name)]


def _read(path: Path) -> Item | None:
    """The item in `path`, or None when there is none there."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_text()
    except FileNotFoundError:
        # Removed by a write since: a read takes no lock.
        return None
    return Item(**json.loads(text))
