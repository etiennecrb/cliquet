"""One run of a program: the files and the claims its calls take, and what they did."""

from collections.abc import Callable
from dataclasses import dataclass, field
from typing import Any

from cliquet import claims as cl
from cliquet.errors import Refused
from cliquet.inputs import Input, Inputs, Upload
from cliquet.limits import MAX_FILE_ARGUMENT, file_too_big
from cliquet.tools import INBOX_FILE

from .arrivals import Handling
from .call_keys import Marks
from .writes import PROGRAM_BRANCHES


class DataMoved(Exception):
    """Someone committed since a program's run began: it stops, and runs again."""


# What a server that keeps no reference answers a call that names a file: `cliquet serve` and
# the builder's preview, where a test gives an action its file.
NO_FILES = (
    "This server takes no files, so an action's file argument can't be given here. On a "
    "preview, try the action in the app's tests, which give it a file."
)
type FileKey = tuple[str, str, str]
"""A file a program's call takes: the action, its file argument and the reference."""


class ProgramUploads:
    """The files a program's calls take, each taken once, the first time a call needs it,
    then held while the program runs, again and again: so a run again gets the same. Only
    those `kept` are used up at the end; the others are given back."""

    def __init__(
        self,
        files: Inputs | None,
        person: str,
        items: Callable[[str], Upload] | None = None,
    ) -> None:
        self._files, self._person, self._items = files, person, items
        self._held: dict[FileKey, Upload] = {}
        self._given: dict[FileKey, Input] = {}
        self._kept: set[FileKey] = set()

    def take(self, key: FileKey) -> Input:
        """The file of `key`, taken now if it wasn't yet. Raises `Refused` for one that
        can't be had, that is past `MAX_FILE_ARGUMENT`, or on a server that takes no file."""
        if key not in self._given:
            # An inbox item's file, which `items` gives, or an upload.
            if self._items is not None and key[2].startswith(INBOX_FILE):
                upload = self._items(key[2])
            elif self._files is None:
                raise Refused(NO_FILES)
            else:
                upload = self._files.upload(self._person, *key)
            given = upload.take()
            self._held[key], self._given[key] = upload, given
        given = self._given[key]
        if len(given.content) > MAX_FILE_ARGUMENT:
            raise Refused(file_too_big("changed"))
        return given

    def keep(self, keys: set[FileKey]) -> None:
        """Use up the files of `keys` at the end: those of calls whose change was kept."""
        self._kept = set(keys)

    def settle(self) -> None:
        """Use up the files kept, and give back the others."""
        for key, upload in self._held.items():
            if key in self._kept:
                upload.use()
            else:
                upload.release()


class ProgramClaims:
    """The claims a program was `given`, taken in earlier programs, and those it took, which
    outlive it, held while it runs, again and again: each of its calls passes them all, and a
    run again that takes the same keys gets the same claim back. `agent`, the name of its
    caller's token, and `request_id`, its own, are kept with each claim it takes."""

    def __init__(
        self,
        agent: str | None = None,
        request_id: str | None = None,
        given: frozenset[str] = frozenset(),
    ) -> None:
        self.agent, self.request_id, self.given = agent, request_id, given
        self._taken: dict[frozenset[str], str] = {}

    @property
    def passed(self) -> frozenset[str]:
        """The ids of the claims its calls pass: those it was given, and those it took."""
        return self.given | frozenset(self._taken.values())

    def known(self, keys: object) -> str | None:
        """The id of the claim it took on these `keys`, if it took one."""
        if not isinstance(keys, list) or not all(isinstance(key, str) for key in keys):
            return None
        return self._taken.get(frozenset(keys))

    def add(self, record: cl.Record) -> None:
        """Remember a claim it took."""
        self._taken[frozenset(record.keys)] = record.id


@dataclass
class ProgramRun:
    """One run of a program: the commit it began from, `ref`, where its action calls commit
    (None for a read-only run, which writes nothing), and the action calls that changed its
    data, with their commits and the files they took.

    A run on its own branch is kept as one change when it ends. One in a `transaction` makes
    each call on the transaction's branch. A `direct` run reads the data as it is at each
    call: one on HEAD keeps each change at once, as a builder's program on a preview does.
    """

    base: str | None
    ref: str | None
    uploads: ProgramUploads
    claims: ProgramClaims = field(default_factory=ProgramClaims)
    calls: list[dict[str, Any]] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)
    taken: set[FileKey] = field(default_factory=set)
    direct: bool = False
    transaction: str | None = None
    trailers: dict[str, str] = field(default_factory=dict)
    """What each call's commit keeps of the program's remark and agent, in a transaction."""
    acted: list[str] = field(default_factory=list)
    """The functions it called that took effect at once, a transaction's or a dismissal: from
    the first, it reads the data as it is, makes no change and never runs again."""
    relied: dict[str, list[str]] = field(default_factory=dict)
    """The claims its calls that changed data relied on, each with the keys they relied on it
    for: a run kept as one change keeps nothing unless each still holds them."""
    unheld: list[str] = field(default_factory=list)
    """The keys its calls that changed data named that nobody held: a run kept as one change
    keeps nothing once another run holds one."""
    completed: list[str] = field(default_factory=list)
    """The keys its calls complete, once its change is kept, or once it ends if it changed
    nothing."""
    asked: list[dict[str, Any]] = field(default_factory=list)
    """The effects its calls asked for, which a run kept as one change asks for once it is
    kept, each `{"key", "effect", "arguments"}`."""
    answered: list[str] = field(default_factory=list)
    """The keys of the effects its calls were answered without running: asked already."""
    freed: dict[str, str] = field(default_factory=dict)
    """The keys of the effects its undos freed, each with the commit that asked for it, once
    a run kept as one change is kept."""
    handling: Handling | None = None
    """What the inbox is told of the handlers of the items it adds, as `inbox_add` takes it."""
    reverted: list[str] = field(default_factory=list)
    """The commits its undos reversed, whose inbox items a run kept as one change reopens
    once it is kept."""
    completions: list[tuple[str | None, list[str]]] = field(default_factory=list)
    """The keys each of its calls completes, with the commit it made, None for one that
    changed nothing: `completed` is theirs, but those an undo of one of its own calls takes
    back."""

    @property
    def marks(self) -> Marks:
        """What its calls do to keys, once a run kept as one change is kept."""
        return Marks(self.completed, self.asked, self.freed)

    def pending(self) -> set[str]:
        """The keys of the effects it asked for, not kept yet: asked again, it answers them."""
        return {one["key"] for one in self.asked}

    def rely(self, relied: dict[str, list[str]], unheld: list[str]) -> None:
        """Remember the claims a call that changed data relied on, and the keys it named that
        nobody held."""
        for claim, keys in relied.items():
            kept = self.relied.setdefault(claim, [])
            kept += [key for key in keys if key not in kept]
        self.unheld += [key for key in unheld if key not in self.unheld]

    def complete(self, keys: list[str], commit: str | None = None) -> None:
        """Remember the keys a call completes, with the commit it made."""
        self.completions.append((commit, keys))
        self.completed += [key for key in keys if key not in self.completed]

    def uncomplete(self, commit: str) -> None:
        """Forget what the call that made `commit` completes, which an undo of it takes back:
        a key another call kept completes stays completed."""
        self.completions = [one for one in self.completions if one[0] != commit]
        kept = (key for _, keys in self.completions for key in keys)
        self.completed = list(dict.fromkeys(kept))

    def act(self, name: str) -> None:
        """Remember a function that took effect at once: from now on, the run reads the data
        as it is."""
        self.acted.append(name)
        self.direct = True

    @property
    def one_change(self) -> bool:
        """Whether the run is kept as one change when it ends, from its own branch."""
        return self.ref is not None and self.ref.startswith(PROGRAM_BRANCHES)
