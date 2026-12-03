"""An app's outbox: each effect its actions asked for, once per key, such as
`tell_customer:d-7`, and what became of it.

Git's history is what was asked: the commit that asked for an effect carries an `App-Effect`
trailer, and an undo that freed its key an `App-Effect-Freed` one. The state of each, its
claim, its status and its report, is a file of its own, `.git/app/effects/<effect>/<sha256 of
its key>.json`, beside the claims, outside the app's data and its history. Like claims, states
are never committed, and a publish leaves them alone. Only the runtime writes them, under its
write lock. A read writes nothing.

A kept change writes its commit, then the claim on each effect it asked for, then the effect's
state, then answers. So an effect whose state is missing was never told to anyone: it is
settled from its trailer as waiting (`Outbox.settle`, `Outbox.asked`). A state is kept for
good, as a request id is.

A state says waiting, claimed, done, failed or freed. Ambiguous is computed when read: an
effect still marked claimed whose claim has ended without a report (`status`).
"""

import hashlib
import json
from collections.abc import Callable, Mapping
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
    """The effects of one repository. `save`, `settle` and `asked` write, under the runtime's
    lock; `load` and `every` only read."""

    def __init__(self, git_dir: Path) -> None:
        self.folder = git_dir / "app" / "effects"

    def path(self, key: str) -> Path | None:
        """Where the state of `key` is, whether or not there is one: None for a key no effect
        can have."""
        effect = effect_of(key)
        if effect is None:
            return None
        return self.folder / effect / f"{hashlib.sha256(key.encode()).hexdigest()}.json"

    def load(self, key: str) -> State | None:
        """The state of `key`, or None when there is none."""
        path = self.path(key)
        return None if path is None else _read(path)

    def save(self, state: State) -> None:
        """Write a state in one step, so a crash leaves the old one or the new one."""
        path = self.path(state.key)
        if path is None:
            raise ValueError(f"{state.key!r} can't be an effect's key")
        write_atomically(path, json.dumps(asdict(state), ensure_ascii=False).encode())

    def every(self) -> list[State]:
        """Every state, of every effect, in no order."""
        if not self.folder.is_dir():
            return []
        paths = (
            path for folder in self.folder.iterdir() if folder.is_dir() for path in folder.iterdir()
        )
        found = (_read(path) for path in paths if path.suffix == ".json")
        return [state for state in found if state is not None]

    def asked(self, store: GitStore, key: str) -> State | None:
        """The state of `key` if it was asked and not freed since, settled from the history of
        HEAD when its state is missing or says freed: a write cut off after its commit wrote
        none. None when it may be asked."""
        state = self.load(key)
        if state is not None and state.status != FREED:
            return state
        for entry in store.log(grep=key_mention(key)):
            if key in (entry.freed or []):
                return None
            asked = next((one for one in entry.effects or [] if one["key"] == key), None)
            if asked is not None:
                return self._settled(entry, asked)
        return None

    def settle(self, store: GitStore) -> None:
        """Settle every effect from the history of HEAD: one whose last trailer asked for it,
        and whose state is missing or older, is waiting; one an undo freed since is freed."""
        last: dict[str, tuple[Entry, dict[str, Any] | None]] = {}
        freed: dict[str, str] = {}
        for entry in reversed(store.log(grep=EFFECT)):
            for asked in entry.effects or []:
                last[asked["key"]] = (entry, asked)
            for key in entry.freed or []:
                if key in last and last[key][1] is not None:
                    freed[key] = last[key][0].commit
                last[key] = (entry, None)
        for key, (entry, asked) in last.items():
            state = self.load(key)
            if asked is not None:
                if state is None or state.commit != entry.commit:
                    self._settled(entry, asked)
            elif state is not None and state.status != FREED and state.commit == freed.get(key):
                state.set(FREED, datetime.fromisoformat(entry.time))
                self.save(state)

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


def _read(path: Path) -> State | None:
    """The state in `path`, or None when there is none there."""
    if path.is_symlink() or not path.is_file():
        return None
    try:
        text = path.read_text()
    except FileNotFoundError:
        return None
    return State(**json.loads(text))
