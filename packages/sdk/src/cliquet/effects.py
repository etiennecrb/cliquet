"""An app's outbox: each effect its actions asked for, once per key, such as
`tell_customer:d-7`, and what became of it.

Git's history is what was asked: the commit that asked for an effect carries an `App-Effect`
trailer, and an undo that freed its key an `App-Effect-Freed` one. The state of each, its
claim, its status and its report, is a file of its own, beside the claims, outside the app's
data and its history: `.git/app/effects/<effect>/open/<sha256 of its key>.json` while it may
still need someone, and `closed/` once it is done or freed. `<effect>/done.json` lists the
keys of the latest `RECENT` done, newest first, rebuilt from `closed/` as the outbox is settled,
so what reads the outbox opens the open states and those, never every state kept. Like
claims, states are never committed, and a publish leaves them alone. Only the runtime writes
them, under its write lock. A read writes nothing.

A kept change writes its commit, then the claim on each effect it asked for, then the effect's
state, then answers. So an effect whose state is missing was never told to anyone: it is
settled from its trailer as waiting (`Outbox.settle`, `Outbox.asked`). A state is kept for
good, as a request id is.

A state says waiting, claimed, done, failed or freed. Ambiguous is computed when read: an
effect still marked claimed whose claim has ended without a report (`status`).
"""

import hashlib
import json
from collections.abc import Callable, Collection, Mapping
from dataclasses import asdict, dataclass
from datetime import datetime
from pathlib import Path
from typing import Any

from cliquet import claim_rules
from cliquet.store import EFFECT, Entry, GitStore, key_mention, write_atomically

WAITING = "waiting"
CLAIMED = "claimed"
DONE = "done"
FAILED = "failed"
AMBIGUOUS = "ambiguous"
# The state of a key an undo freed: it was never asked, as far as asking again goes.
FREED = "freed"
STATUSES = (WAITING, CLAIMED, DONE, FAILED, AMBIGUOUS)
"""The statuses an effect is read with."""
UNDOABLE = (WAITING, FAILED)
"""The statuses of an effect whose change may be undone: nothing of it went out."""
NEEDING = (WAITING, FAILED, AMBIGUOUS)
"""The statuses of an effect that needs someone: what needs you lists it."""

RECENT = 100
"""How many of an effect's latest done keys its index lists."""
# The statuses whose state is closed: it never needs anyone again.
CLOSED = (DONE, FREED)

MAX_RESULT = 10_000
"""The longest a reported result may be, as compact JSON, in bytes."""
MAX_REASON = 500
"""The longest a reported failure's reason may be, in characters."""

# Whether the claim of this id is live at a time and holds a key: `Claims.holds`.
type Holds = Callable[[str, str, datetime], bool]


@dataclass
class State:
    """One effect: what was asked, by which commit, and what became of it."""

    key: str
    effect: str
    arguments: dict[str, Any]
    # The commit that asked for it, in the app's history.
    commit: str
    status: str
    # When it was asked, and when its status last changed.
    asked: str
    changed: str
    # The claim that holds it, or last held it, and when that claim ends.
    claim: str | None = None
    until: str | None = None
    # What a report said: a done effect's result, or a failed one's reason.
    result: Any = None
    reason: str | None = None
    # Whether the app's owner dismissed it from what needs you, until its status changes.
    dismissed: bool = False

    def set(self, status: str, now: datetime, **changes: Any) -> None:
        """Change its status, now, with `changes`: a change of status brings back a dismissed
        effect."""
        for name, value in changes.items():
            setattr(self, name, value)
        self.status, self.changed, self.dismissed = status, now.isoformat(), False


def status(state: State, holds: Holds, now: datetime) -> str:
    """An effect's status at `now`: ambiguous when it is marked claimed but its claim has
    ended, however it ended."""
    if state.status == CLAIMED and (state.claim is None or not holds(state.claim, state.key, now)):
        return AMBIGUOUS
    return state.status


def effect_of(key: str) -> str | None:
    """The effect a key is of, `tell_customer` for `tell_customer:d-7`, or None when its text
    can't name one, and so a folder."""
    effect = key.partition(":")[0]
    return effect if claim_rules.KIND_NAME.fullmatch(effect) else None


class Outbox:
    """The effects of one repository. `save`, `settle`, `asked` and `free` write, under the
    runtime's lock; `load`, `open` and `done` only read, and take none."""

    def __init__(self, git_dir: Path) -> None:
        self.folder = git_dir / "app" / "effects"
        # The keys `asked` found never asked, since `forget`: each is read from the history
        # once per write, however often a write asks.
        self._unasked: set[str] = set()

    def forget(self) -> None:
        """Forget what the history said of keys never asked: a write calls it as it begins,
        since a commit outside Cliquet may have asked for one since."""
        self._unasked.clear()

    def _paths(self, key: str) -> tuple[Path, Path] | None:
        """Where the state of `key` is while open, and once closed: None for a key no effect
        can have."""
        effect = effect_of(key)
        if effect is None:
            return None
        name = f"{hashlib.sha256(key.encode()).hexdigest()}.json"
        return self.folder / effect / "open" / name, self.folder / effect / "closed" / name

    def path(self, key: str) -> Path | None:
        """Where the state of `key` is, open or closed: where it would be written open when
        there is none. None for a key no effect can have."""
        paths = self._paths(key)
        if paths is None:
            return None
        return paths[1] if paths[1].is_file() and not paths[0].is_file() else paths[0]

    def load(self, key: str) -> State | None:
        """The state of `key`, or None when there is none. Of an open and a closed one, as a
        stop between writing one and removing the other leaves them, the latest (`_latest`)."""
        paths = self._paths(key)
        if paths is None:
            return None
        found = [state for state in map(_read, paths) if state is not None]
        return max(found, key=_latest, default=None)

    def save(self, state: State) -> None:
        """Write a state in one step, so a crash leaves the old one or the new one: open or
        closed as its status says, then remove the other. A done one heads its index."""
        paths = self._paths(state.key)
        if paths is None:
            raise ValueError(f"{state.key!r} can't be an effect's key")
        closed = state.status in CLOSED
        kept, other = (paths[1], paths[0]) if closed else paths
        write_atomically(kept, json.dumps(asdict(state), ensure_ascii=False).encode())
        other.unlink(missing_ok=True)
        self._unasked.discard(state.key)
        index = self.folder / state.effect / "done.json"
        listed = _keys(index)
        if state.status == DONE:
            keys = [state.key, *(key for key in listed if key != state.key)]
        elif state.key in listed:
            # No longer done, as an effect asked again after an undo: its slot goes to another.
            keys = [key for key in listed if key != state.key]
        else:
            return
        write_atomically(index, json.dumps(keys[:RECENT], ensure_ascii=False).encode())

    def _index(self, effect: str) -> None:
        """Write the index of an effect anew from its closed states: the latest `RECENT` done.
        A stop between writing a state and its index leaves a done effect out of it."""
        found = [state for state in _every(self.folder / effect / "closed") if state.status == DONE]
        found.sort(key=_latest, reverse=True)
        keys = [state.key for state in found[:RECENT]]
        index = self.folder / effect / "done.json"
        if keys != _keys(index):
            write_atomically(index, json.dumps(keys, ensure_ascii=False).encode())

    def open(self, effects: Collection[str]) -> list[State]:
        """The open states of `effects`: waiting, claimed, failed or ambiguous, in no order.
        One whose key has a later closed state too, as a stop in `save` leaves it, is not."""
        found = []
        for effect in effects:
            for state in _every(self.folder / effect / "open"):
                if state.effect == effect and self.load(state.key) == state:
                    found.append(state)
        return found

    def done(self, effects: Collection[str]) -> list[State]:
        """The latest `RECENT` done states of each of `effects`, as their index lists them."""
        indexes = (self.folder / effect / "done.json" for effect in effects)
        found = (self.load(key) for index in indexes for key in _keys(index))
        return [state for state in found if state is not None and state.status == DONE]

    def asked(self, store: GitStore, key: str) -> State | None:
        """The state of `key` if it was asked and not freed since, settled from the history of
        HEAD when its state is missing or says freed: a write cut off after its commit wrote
        none. None when it may be asked."""
        state = self.load(key)
        if state is not None and state.status != FREED:
            return state
        if key in self._unasked:
            return None
        for entry in store.log(grep=key_mention(key)):
            # In one commit, as a program kept as one change, an undo comes before an ask.
            asked = next((one for one in entry.effects or [] if one["key"] == key), None)
            if asked is not None:
                return self._settled(entry, asked)
            if key in (entry.freed or []):
                break
        self._unasked.add(key)
        return None

    def settle(self, store: GitStore) -> None:
        """Settle every effect from the history of HEAD: one whose last trailer asked for it,
        and whose state is missing or older, is waiting; one an undo freed since is freed."""
        last: dict[str, tuple[Entry, dict[str, Any] | None]] = {}
        freed: dict[str, str] = {}
        for entry in reversed(store.log(grep=EFFECT)):
            # In one commit, an undo comes before an ask.
            for key in entry.freed or []:
                if key in last and last[key][1] is not None:
                    freed[key] = last[key][0].commit
                last[key] = (entry, None)
            for asked in entry.effects or []:
                last[asked["key"]] = (entry, asked)
        for key, (entry, asked) in last.items():
            state = self.load(key)
            if asked is not None:
                if state is None or state.commit != entry.commit:
                    self._settled(entry, asked)
            elif state is not None and state.status != FREED and state.commit == freed.get(key):
                state.set(FREED, datetime.fromisoformat(entry.time))
                self.save(state)
        if self.folder.is_dir():
            for folder in self.folder.iterdir():
                if folder.is_dir() and claim_rules.KIND_NAME.fullmatch(folder.name):
                    self._index(folder.name)

    def free(self, freed: Mapping[str, str], now: datetime) -> None:
        """Mark freed the effects a kept undo freed, each key with the commit that asked for
        it: one asked again since by another commit stays as it is."""
        for key, commit in freed.items():
            state = self.load(key)
            if state is not None and state.commit == commit and state.status != FREED:
                state.set(FREED, now)
                self.save(state)

    def _settled(self, entry: Entry, asked: dict[str, Any]) -> State:
        """Write the state of an effect whose commit was kept but whose state was not: waiting,
        since nobody was told to perform it."""
        state = State(
            key=asked["key"],
            effect=asked["effect"],
            arguments=asked["arguments"],
            commit=entry.commit,
            status=WAITING,
            asked=entry.time,
            changed=entry.time,
        )
        self.save(state)
        return state


def asked_state(
    key: str, effect: str, arguments: dict[str, Any], commit: str, now: datetime
) -> State:
    """The state of an effect a change kept now asked for, before it is claimed."""
    when = now.isoformat()
    return State(key, effect, arguments, commit, WAITING, when, when)


def _keys(index: Path) -> list[str]:
    """The keys an effect's index of its latest done lists, newest first."""
    try:
        keys = json.loads(index.read_text())
    except FileNotFoundError:
        return []
    return [key for key in keys if isinstance(key, str)]


def _latest(state: State) -> tuple[datetime, int]:
    """How late a state is, of an open and a closed one of the same key: the latest changed.
    Of two changed at once, a freed one comes first, since only an ask in the same change as
    its undo follows it at once, and a done one last, since nothing follows it."""
    rank = 0 if state.status == FREED else 2 if state.status == DONE else 1
    return datetime.fromisoformat(state.changed), rank


def _every(folder: Path) -> list[State]:
    """Every state in `folder`, in no order."""
    if not folder.is_dir():
        return []
    found = (_read(path) for path in folder.iterdir() if path.suffix == ".json")
    return [state for state in found if state is not None]


def _read(path: Path) -> State | None:
    """The state in `path`, or None when there is none there."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    return State(**json.loads(text))
