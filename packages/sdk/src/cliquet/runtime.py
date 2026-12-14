"""The runtime: the write path, queries and the history tools for one app.

Every write is a transaction. The change runs on a working copy of the data, every
invariant runs on the result, then the runtime commits it or refuses it. The app's code
runs in an engine: the SDK's `Worker` in this process, or the server's engine
in a sandbox. The runtime relies on the manifest, and otherwise only calls the engine.
"""

import base64
import binascii
import hashlib
import json
import re
import secrets
import threading
import traceback
from collections import Counter
from collections.abc import Callable, Collection, Generator, Iterable, Mapping
from contextlib import contextmanager, suppress
from dataclasses import asdict, dataclass, field, replace
from datetime import UTC, datetime, timedelta, tzinfo
from enum import Enum
from functools import cache, partial
from pathlib import Path
from typing import Any
from zoneinfo import ZoneInfo

from cliquet import claim_rules
from cliquet import claims as cl
from cliquet import dropped as dr
from cliquet import effects as fx
from cliquet import inbox as ib
from cliquet import transactions as tx
from cliquet.context import SHOWN, Caller, Claim, EffectItem, NeedsYou, NotRead, reads_of
from cliquet.errors import (
    AppError,
    AppFailed,
    Denied,
    Problem,
    Refused,
    SafeError,
    described,
    report,
    report_unexpected,
    with_article,
)
from cliquet.execution import (
    DENIED,
    REFUSED,
    WRONG_ARGUMENTS,
    Answer,
    Call,
    Ended,
    Failed,
    Finished,
    Interpreter,
    Lost,
    Program,
    Raised,
    Returned,
    not_named,
    signatures,
)
from cliquet.functions import app_functions
from cliquet.inputs import Input, Inputs, Upload
from cliquet.limits import (
    MAX_FILE_ARGUMENT,
    MAX_INBOX_ADD,
    MAX_QUERY_ANSWER,
    amount_text,
    data_problem,
    file_too_big,
    size_text,
)
from cliquet.screens import finish
from cliquet.store import (
    ACTION,
    AGENT,
    CALLER,
    CALLS,
    CLAIM,
    CODE,
    COMPLETED,
    EFFECT,
    EFFECT_FREED,
    FULL_ID,
    NULL_ID,
    REMARK,
    REQUEST,
    REVERTS,
    ROLE,
    TRANSACTION,
    UNDO,
    Entry,
    GitFailed,
    GitStore,
    Moved,
    StoreError,
    calls_value,
    effect_value,
    freed_value,
    trailer_value,
)
from cliquet.tools import (
    APP,
    ASK_FOR_FILE,
    BEGIN_TRANSACTION,
    BUILT_IN,
    CHANGE,
    CHANGES_SINCE,
    CLAIM_ID,
    CLAIMS,
    CLIQUET,
    COMMIT_TRANSACTION,
    DATA_VERSION,
    DISMISS,
    EFFECT_DONE,
    EFFECT_FAILED,
    EFFECTS,
    EFFECTS_LIMIT,
    EFFECTS_MOST,
    EXECUTE_ACTION,
    HISTORY,
    HISTORY_LIMIT,
    INBOX,
    INBOX_ADD,
    INBOX_FILE,
    INBOX_ITEM,
    INBOX_LIMIT,
    INBOX_MOST,
    INBOX_STATUSES,
    MAX_REMARK,
    NEEDS_YOU,
    NEEDS_YOU_LIMIT,
    NEEDS_YOU_MOST,
    PREFIX,
    RELEASE_CLAIM,
    RENEW_CLAIM,
    REQUEST_ID,
    REVERT,
    REVERT_ACTION,
    ROLLBACK_TRANSACTION,
    TAKE_CLAIM,
    TRANSACTION_CALLS,
    UNCHANGED,
    Access,
    access,
    handlers,
    listed,
    reserved,
)
from cliquet.tools import REMARK as REMARK_ARGUMENT
from cliquet.tools import TRANSACTION as TRANSACTION_ARGUMENT
from cliquet.views import in_transaction
from cliquet.worker import (
    Changes,
    Committed,
    Engine,
    InvalidArguments,
    Outcome,
    Refusal,
    Worker,
    effects_of,
    json_length,
    needs_you_of,
    undo_files,
)

# A write's run on a copy of the data, at a time: what an action, an undo or an edit does.
type _Run = Callable[[dict[str, bytes], datetime], Changes | Refusal]

# How many times a write is tried when someone else commits at the same moment.
_ATTEMPTS = 3
_REQUEST_ID = re.compile(r"[A-Za-z0-9._:/+=-]{1,200}")
# What an action called with the version of data that changed since is refused with: Cliquet's
# fixed words, for every caller. It says nothing of what changed.
CHANGED = (
    "The data changed since you read it, so the call wasn't made. Read it again, decide "
    f"again, and call with the new {DATA_VERSION}."
)


class OldData(SafeError):
    """A query can't run on the data of an earlier time, such as before a migration."""


class Everyone(Enum):
    """The owner of a runtime where every caller is the owner: pass `EVERYONE` as `owner`."""

    EVERYONE = "everyone"


# For a runtime with one person behind it, who owns the app: `cliquet serve`, a preview and
# the test harness. Never for a live app, where the owner's rights would be every member's.
EVERYONE = Everyone.EVERYONE


class TooLarge(Exception):
    """An answer for a caller is past `MAX_QUERY_ANSWER`: that of `query`, or, with `changes`,
    what changed in it. `size` is its length as JSON, which only the app's owner is told."""

    def __init__(self, query: str, size: int, *, changes: bool = False) -> None:
        self.query, self.size, self.changes = query, size, changes
        super().__init__(self.caller_text())

    def caller_text(self) -> str:
        """Cliquet's fixed words, for every caller."""
        what = "What changed in the answer" if self.changes else "The answer"
        later = " or a later time or version" if self.changes else ""
        return (
            f"{what} of {self.query} is more than the {size_text(MAX_QUERY_ANSWER)} of JSON a "
            f"query may answer, so it wasn't sent. Ask again with narrower arguments{later}."
        )

    def owner_text(self) -> str:
        """The fixed words, the answer's size, and how the app's owner can let callers ask
        for less."""
        return (
            f"{self.caller_text()} It was {self.size:,} bytes. If {self.query} reads data "
            "that grows, give it an argument that narrows it, such as a period or a limit."
        )


@dataclass(frozen=True)
class Handling:
    """What a server tells the inbox of the handlers it runs as items are added: `held`, asked
    with the key of a new item of a kind with a handler, says why none may run now, such as the
    month's sandbox time used, and `failed` keeps the error of one that failed for the app's owner,
    with its id and its text and traceback, as a server's `keep_error` does."""

    held: Callable[[str], str | None] | None = None
    failed: Callable[[str, str], object] | None = None


@dataclass(frozen=True)
class Executed:
    """A program that ran to its end, and what it kept."""

    value: Any
    """Its last expression, as JSON values."""
    commit: str | None
    """The commit that kept its change: None when it changed nothing, or ran read-only."""
    files: list[str]
    """The data files its change changed."""
    calls: list[dict[str, Any]]
    """The action calls that changed the data, in order, as its history entry lists them: each
    `{"action": name, "arguments": {...}}`, its arguments None once they were too long to
    keep. A call that was refused, or changed nothing, isn't listed."""
    version: str
    """The version of the data it left, or read when it kept nothing: `data_version`."""
    runs: int
    """How many times it ran: more when the data moved meanwhile, or the sandbox lost it."""
    transaction: str | None = None
    """The open transaction it ran in, whose branch holds each of its calls' commits: then
    `commit` is None, `files` and `calls` are what it changed there, and `version` the
    transaction's."""
    acted: tuple[str, ...] = ()
    """The functions it called that took effect at once, such as `cliquet.commit_transaction`
    or `cliquet.dismiss`, in order: a program that calls one changes no data of its own."""
    printed: str = ""
    """What its last run printed, as `Finished.printed`."""
    effects: list[dict[str, Any]] | None = None
    """In an app with effects, those it asked for, each with its claim, then those it was
    answered without asking, as `Runtime.effect_answer` gives them: None in any other."""
    answered: tuple[str, ...] = ()
    """The keys of `effects` it was answered without asking: asked already."""


@dataclass(frozen=True)
class NotKept:
    """A program stopped by an exception it didn't catch, or by a limit: nothing is kept."""

    failed: Failed
    """The exception's kind and message, its line and the line's text, and the call whose
    answer raised it, if one did."""
    calls: list[dict[str, Any]]
    """The action calls it made that changed its copy of the data, none of them kept, as
    `Executed.calls` lists them."""
    transaction: str | None = None
    """The open transaction it ran in, which is as it was before the program, unless
    `stayed`."""
    stayed: bool = False
    """Its calls stay in its transaction, where another call came between or after them."""
    acted: tuple[str, ...] = ()
    """The functions it called that took effect at once, and stay done, as `Executed.acted`."""


# A run the sandbox lost after what can't be done again: it is never run again, and answers as
# a program that stopped, saying what stays.
LOST = "Lost"
LOST_RUN = Failed(
    LOST, "The sandbox lost the program while it ran, as when it restarts.", None, None
)


class _DataMoved(Exception):
    """Someone committed since a program's run began: it stops, and runs again."""


# What a program is refused with after `_ATTEMPTS` runs, each stopped by someone's commit.
KEPT_CHANGING = (
    f"The data kept changing while the program ran, so it ran {_ATTEMPTS} times and nothing "
    "was kept. Run it again, or later."
)
# Why a claim calls of an open transaction relied on isn't released.
RELIED_IN_TRANSACTION = (
    "Calls of your open transaction {transaction} relied on claim {claim}, so it wasn't "
    "released: its commit would keep nothing without it. Commit or roll back {transaction} "
    "first, then release it."
)
# What an action call answers in a read-only program.
READ_ONLY = (
    "This program runs read_only, so it can't change data, and {name} wasn't called. Run it "
    "without read_only to change data."
)
PROGRAM_ARGUMENTS = (
    "{names} can't be given to {name}: Cliquet's arguments apply to the whole program, so "
    f"give them to it, without the {PREFIX} prefix, and call {{name}} without them."
)
# What a built-in takes, by the name a program gave it with before built-ins were on `cliquet`.
_OLD_CLAIM = "app_claim"
_RENAMED = {"app_transaction": TRANSACTION_ARGUMENT, _OLD_CLAIM: CLAIM_ID}
# What a call given a claim of its own is told: claims are given to the whole program.
CLAIMS_TO_THE_PROGRAM = (
    f"{{name}} doesn't take {_OLD_CLAIM}: give the ids of the claims you took in earlier programs "
    f"to the whole program, as the program's {CLAIMS}, and call {{name}} without it."
)


def _program_arguments(name: str, given: list[str], built_in: bool) -> str:
    """Why a program's call of `name` can't take Cliquet's arguments `given`: a built-in that
    takes one of them by its own name says so, and so does an action given a claim."""
    if not built_in and _OLD_CLAIM in given:
        return CLAIMS_TO_THE_PROGRAM.format(name=name)
    if built_in:
        takes = BUILT_IN[name].required
        renamed = [(old, new) for old, new in _RENAMED.items() if old in given and new in takes]
        if renamed:
            old, new = renamed[0]
            return f"{CLIQUET}.{name} takes {new}, not {old}: call {CLIQUET}.{name}({new}=...)."
    return PROGRAM_ARGUMENTS.format(names=listed(given), name=name)


# What a program that asks for a file is told: the person uploads it before the program runs.
ASK_IN_A_PROGRAM = (
    f"{ASK_FOR_FILE} isn't a function of a program, so it wasn't called: the person uploads "
    f"the file before a program can pass it. Call the tool {ASK_FOR_FILE} (ask_for_app_file on "
    "the person's endpoint), then pass the reference it gives once the person says the file is "
    f"in. A server with no upload page refuses {ASK_FOR_FILE} at an app's own address: there "
    "the person sends the file from their own assistant."
)
# What a server that keeps no reference answers a call that names a file: `cliquet serve` and
# the builder's preview, where a test gives an action its file.
NO_FILES = (
    "This server takes no files, so an action's file argument can't be given here. On a "
    "preview, try the action in the app's tests, which give it a file."
)
# How much of an inbox item's text what needs you lists, when it has no subject.
NEEDS_YOU_WHAT = 100
# A file argument naming an inbox item's file that the caller can't have: it reads the same
# for a file there isn't and an item of a kind its role doesn't handle.
NO_ITEM_FILE = (
    f"{{reference}} is no file of an inbox item you may read: write "
    f'"{INBOX_FILE}<key>/<file name>", with a name {CLIQUET}.{INBOX_ITEM}(key=...) lists.'
)
# What a file argument must be, in a call or a program.
A_REFERENCE = (
    f"{{argument}} must be the reference {ASK_FOR_FILE} gave, a string: never the file's contents."
)
# The built-in tools a program reaches as functions of the app.
PROGRAM_BUILT_INS = (
    HISTORY,
    CHANGES_SINCE,
    REVERT,
    NEEDS_YOU,
    DISMISS,
    EFFECT_DONE,
    EFFECT_FAILED,
    EFFECTS,
    INBOX_ADD,
    INBOX,
    INBOX_ITEM,
)
# The built-ins on effects, which a program reaches as functions of the app too: a report acts
# at once, outside the program's change.
PROGRAM_EFFECTS = (EFFECT_DONE, EFFECT_FAILED, EFFECTS)
# The built-ins on the inbox, which a program reaches as functions of the app too: an add acts
# at once, outside the program's change.
PROGRAM_INBOX = (INBOX_ADD, INBOX, INBOX_ITEM)
# A transaction's tools, which a program reaches as functions of the app too.
PROGRAM_TRANSACTIONS = (
    BEGIN_TRANSACTION,
    TRANSACTION_CALLS,
    COMMIT_TRANSACTION,
    ROLLBACK_TRANSACTION,
)
# The functions on claims, which a program reaches as functions of the app too: they act at
# once, outside the program's change, and outlive it.
PROGRAM_CLAIMS = (TAKE_CLAIM, RENEW_CLAIM, RELEASE_CLAIM)
# What a call on claims answers in a read-only program, which takes no lock.
READ_ONLY_CLAIMS = (
    "This program runs read_only, so it takes no lock, and {name} wasn't called: claims change "
    "under the app's lock. Run it without read_only."
)
READ_ONLY_DISMISS = (
    f"This program runs read_only, so it takes no lock, and {DISMISS} wasn't called: what needs "
    "you changes under the app's lock. Run it without read_only."
)
# What a dropped item's `what` says of how its claim ended, by how it ended.
_DROPPED_HOW = {
    cl.RELEASED: "its claim was released",
    cl.EXPIRED: "its claim expired",
    cl.TRANSACTION_ENDED: "its claim ended with its transaction",
    cl.RELEASED_BY_OWNER: "the app's owner released its claim",
}
# Why a program kept as one change can't release a claim its change relies on.
RELIED_FIRST = (
    "This program changed data under claim {claim}, which is kept only when it ends, so "
    "{name} wasn't called: the change would be kept with no claim. Release it in a program of "
    "its own, once this one is kept."
)
# Why a program can't mix a change of its own, kept when it ends, with what acts at once.
CHANGED_FIRST = (
    "This program changed data, which is kept only when it ends, so {name} wasn't called: it "
    "takes effect at once. Call {name} in a program of its own."
)
ACTED_FIRST = (
    "This program began, committed or rolled back a transaction, which took effect at once, so "
    "it can't change data too, and {name} wasn't called. Make the change in a program of its "
    f"own, with {TRANSACTION_ARGUMENT} to make it in the transaction."
)
DISMISSED_FIRST = (
    f"This program called {CLIQUET}.{{acted}}, which took effect at once, so it can't change "
    "data too, and {name} wasn't called. Make the change in a program of its own."
)
# The functions that act at once whose program is told `DISMISSED_FIRST`.
_AT_ONCE = (DISMISS, EFFECT_DONE, EFFECT_FAILED, INBOX_ADD)
READ_ONLY_INBOX = (
    f"This program runs read_only, so it takes no lock, and {INBOX_ADD} wasn't called: an item "
    "is kept under the app's lock. Run it without read_only."
)
# What an item is refused with past what one `inbox_add` brings.
INBOX_ADD_TOO_BIG = (
    "This item's files are {size:,} bytes in all, past the "
    f"{amount_text(MAX_INBOX_ADD)} one {INBOX_ADD} brings, since a message to Cliquet is at most "
    "4 MB: keep the larger files outside, and send links in the item's text."
)
# What an item is told when its kind's handler failed, as the app's code may fail, and why:
# every reader of the item reads it, so it holds nothing of the app's own text.
HANDLER_FAILED = "{handler} failed on this item: {why}."
READ_ONLY_REPORT = (
    "This program runs read_only, so it takes no lock, and {name} wasn't called: an effect's "
    "report is kept under the app's lock. Run it without read_only."
)
IN_ITS_TRANSACTION = (
    "This program runs in transaction {transaction}, so it can't begin, commit or roll back "
    "one, and {name} wasn't called. Call {name} in a program of its own, without "
    f"{TRANSACTION_ARGUMENT}."
)
# What a call of an effect whose body changed no data is refused with: no commit could carry
# what it asked for.
NO_RECORD = (
    "{name} is an effect, and changed no data, so nothing was asked: an effect's body records "
    "what it means in the app's data, such as when the customer was told. Nothing was changed."
)
# What a change kept while another asked for one of its effects is refused with.
ASKED_MEANWHILE = (
    "{keys} {were} asked by another change meanwhile, so nothing was kept: run it again, and "
    "it answers {them} as {it_is} now."
)
# What a change whose effects can't be claimed is refused with.
NO_ROOM = (
    f"This app already holds {claim_rules.MAX_LIVE:,} live claims, the most it may, so the "
    "effects this change asks for couldn't be claimed, and nothing was kept. Release the "
    "claims whose work is done, or wait for some to end, then run it again."
)
# What an undo of a change whose effects may have gone out is refused with.
UNDO_ASKED = (
    "This change asked for {effects}: an effect is undone only while it is waiting, or once it "
    "was reported failed, since what went out can't be taken back. Nothing was undone."
)
# What an undo of an undo that freed effects' keys is refused with.
UNDO_FREED = (
    "This change undid one that asked for {keys}, and freed {them}: undoing it would bring back "
    "what {they} recorded without asking for {them} again, so nothing was undone. Ask for "
    "{them} again by calling the effect."
)
# Why a program in a transaction has no request id: it isn't one change to find by its id.
NO_REQUEST_IN_TRANSACTION = (
    f"{REQUEST_ID} can't be given with {TRANSACTION_ARGUMENT}: a program in a transaction "
    "makes each call in it, and isn't one change found by its id. Leave it out; to see what a "
    f"program did in the transaction, call {CLIQUET}.{TRANSACTION_CALLS}."
)
# Where a program's run keeps its calls' commits: one branch per run, named by when it began.
_PROGRAMS = "refs/app/programs/"
_PROGRAM_REF = re.compile(re.escape(_PROGRAMS) + r"p-([0-9]{1,12})-[0-9a-f]{16}")
# How long a program's branch is kept after it began and after its last commit, unless its run
# is live in this process: past it, the run that left it is taken as stopped.
_PROGRAM_IDLE = timedelta(hours=1)
# The branches of the runs live in this process, by their repository's git folder.
_LIVE: set[tuple[Path, str]] = set()
_LIVE_LOCK = threading.Lock()


type _FileKey = tuple[str, str, str]
"""A file a program's call takes: the action, its file argument and the reference."""


class _ProgramUploads:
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
        self._held: dict[_FileKey, Upload] = {}
        self._given: dict[_FileKey, Input] = {}
        self._kept: set[_FileKey] = set()

    def take(self, key: _FileKey) -> Input:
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

    def keep(self, keys: set[_FileKey]) -> None:
        """Use up the files of `keys` at the end: those of calls whose change was kept."""
        self._kept = set(keys)

    def settle(self) -> None:
        """Use up the files kept, and give back the others."""
        for key, upload in self._held.items():
            if key in self._kept:
                upload.use()
            else:
                upload.release()


class _ProgramClaims:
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
class _ProgramRun:
    """One run of a program: the commit it began from, `ref`, where its action calls commit
    (None for a read-only run, which writes nothing), and the action calls that changed its
    data, with their commits and the files they took.

    A run on its own branch is kept as one change when it ends. One in a `transaction` makes
    each call on the transaction's branch. A `direct` run reads the data as it is at each
    call: one on HEAD keeps each change at once, as a builder's program on a preview does.
    """

    base: str | None
    ref: str | None
    uploads: _ProgramUploads
    claims: _ProgramClaims = field(default_factory=_ProgramClaims)
    calls: list[dict[str, Any]] = field(default_factory=list)
    commits: list[str] = field(default_factory=list)
    taken: set[_FileKey] = field(default_factory=set)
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
        return self.ref is not None and self.ref.startswith(_PROGRAMS)


@dataclass
class _Claiming:
    """What a call of an action that claims arguments works on, and under which claims: the
    kinds of its claimed arguments, by their names in its schema, its arguments as sent, the
    claims it passes, and of those, the ones `given` from earlier programs, each of which must
    be the caller's own and live.

    Its check fills `relied`: each claim the call relied on, with the keys it holds for it,
    and `unheld`: the keys nobody held.
    """

    kinds: dict[str, str]
    # The arguments whose values make keys, by their names in its schema: those it claims,
    # those it completes and an effect's key, which the engine gives the values of too.
    keyed: list[str]
    arguments: dict[str, Any]
    passed: frozenset[str]
    given: frozenset[str] = frozenset()
    relied: dict[str, list[str]] = field(default_factory=dict)
    unheld: list[str] = field(default_factory=list)

    def keys(self, values: Mapping[str, Any]) -> list[str]:
        """The keys the claimed arguments' `values` make, each `<kind>:<value>`: none for one
        missing, or that isn't text, which the action's own check refuses, nor for one no key
        may end with (`unkeyed`)."""
        return [
            f"{kind}:{values[name]}"
            for name, kind in self.kinds.items()
            if claim_rules.is_key_value(values.get(name))
        ]

    def unkeyed(self, values: Mapping[str, Any]) -> Refusal | None:
        """The refusal of a call whose claimed argument's validated text no key may end with,
        so no claim could ever hold it: None when there is none."""
        wrong = [
            f"{name} {cl.shown(values[name])}"
            for name in self.kinds
            if isinstance(values.get(name), str) and not claim_rules.is_key_value(values[name])
        ]
        if not wrong:
            return None
        return Refusal(
            message=f"{listed(wrong)} can't be claimed as given: a key's value is "
            f"{claim_rules.KEY_VALUE_TEXT}. Nothing was changed: give it in that form."
        )


@dataclass
class _Asking:
    """What a call of an effect asks for: the effect, by its name, the argument its key is
    made of, the arguments whose values the engine gives (`claim_rules.key_arguments`), its
    arguments as sent, and the keys `pending` in the change it is part of, which it answers if
    it asks again, and those `freed` by an undo in that change, which it may ask again."""

    effect: str
    argument: str
    keyed: list[str]
    arguments: dict[str, Any]
    pending: set[str] = field(default_factory=set)
    freed: set[str] = field(default_factory=set)
    # Whether a call on its own, kept on HEAD, claims what it asks for its caller.
    claim: bool = False

    def key(self, values: Mapping[str, Any]) -> str | None:
        """The key the argument's `values` make, `<effect>:<value>`: None for one no key may
        end with."""
        value = values.get(self.argument)
        return f"{self.effect}:{value}" if claim_rules.is_key_value(value) else None

    def sent_key(self) -> str | None:
        """The key the argument's value as sent makes, without the spaces at its ends, which
        no key's value has: what a call is answered by before it runs. Its body runs, then is
        answered as its value was validated, only when a validation changes it otherwise."""
        value = self.arguments.get(self.argument)
        return self.key({self.argument: value.strip() if isinstance(value, str) else value})


@dataclass
class _Completing:
    """What a call of an action that completes arguments completes: the claimables of each of
    its completing arguments, by its name in its schema, the arguments whose values the engine
    gives (`claim_rules.key_arguments`), its arguments as sent, and the claims it passes, from
    which a completed key goes once its change is kept, when the caller took them. A handler's
    call completes the key of the inbox item it applies, its `items`, whatever its arguments."""

    claimables: dict[str, list[str]]
    keyed: list[str]
    arguments: dict[str, Any]
    passed: frozenset[str] = frozenset()
    items: list[str] = field(default_factory=list)

    def keys(self, values: Mapping[str, Any]) -> list[str]:
        """The keys the completing arguments' validated `values` make, each
        `<claimable>:<value>`: none for one left out, or whose value no claim can hold. Then
        its `items`."""
        keys: list[str] = []
        for name, claimables in self.claimables.items():
            value = values.get(name)
            if claim_rules.is_key_value(value):
                keys += [f"{claimable}:{value}" for claimable in claimables]
        return list(dict.fromkeys([*keys, *self.items]))


class Runtime:
    """Serve one app: its folder holds `app.py` and a `data/` folder inside a git repository."""

    def __init__(
        self,
        app: str | Path,
        *,
        data_dir: str | Path | None = None,
        module_name: str = "app",
        clock: Callable[[], datetime] | None = None,
        engine: Engine | None = None,
        owner: str | Everyone | None = None,
    ) -> None:
        """Serve the app in `app`, a folder holding `app.py` or the module file itself.

        Its data is in `data_dir`, by default the `data` folder next to `app.py`. The app's
        code runs in `engine`, by default a `Worker` in this process. `owner` is the caller
        id of the app's owner, who sees every change and every error in full. With none,
        nobody is the owner. `EVERYONE` makes every caller the owner, as `cliquet serve`, a
        preview and the test harness ask for.
        """
        path = Path(app).resolve()
        app_py = path / "app.py" if path.is_dir() else path
        self.app_file = app_py
        self.store = GitStore(Path(data_dir) if data_dir is not None else app_py.parent / "data")
        self._clock = clock or (lambda: datetime.now().astimezone())
        self._write_lock = threading.Lock()
        self.owner = owner
        self._serve(engine if engine is not None else Worker(app_py, module_name))
        # A transaction begun with another version of app.py ends, as at a publish: so
        # does one of `cliquet serve` started again with new code.
        if self.transactions.stale():
            with self._locked() as now:
                self.transactions.end_new_version(now)
                self.claims.sweep(now)
        self._settle_effects()

    def _settle_effects(self) -> None:
        """Settle the outbox from the history: an effect whose commit was kept but whose state
        was never written is waiting (`Outbox.settle`). Only in an app with effects."""
        if self._effects:
            with self._locked():
                self.outbox.settle(self.store)

    def _serve(self, engine: Engine) -> None:
        """Take the version of the app that `engine` runs: its manifest, and `app.py` as it
        is now."""
        self.engine: Engine = engine
        self.manifest = engine.manifest
        # The git blob id of app.py: which rules checked each commit.
        self._app_blob = _blob_id(self.app_file.read_bytes())
        self._files = tuple(self.manifest["files"])
        self._actions = {m["name"]: m for m in self.manifest["actions"]}
        # The kinds of item the app's inbox takes, by name, and their handlers, which the inbox
        # alone calls, so they are none of the callers' actions.
        self._inbox = {m["name"]: m for m in self.manifest.get("inbox", [])}
        named = handlers(self.manifest)
        self._handlers = {name: self._actions.pop(name) for name in named if name in self._actions}
        self._queries = {m["name"]: m for m in self.manifest["queries"]}
        self._views = {m["name"]: m for m in self.manifest["views"]}
        self.transactions = tx.Transactions(self.store, self._app_blob)
        # The kinds of keys the app's agents may claim, by name, as the manifest declares them.
        self._kinds = {m["name"]: m for m in self.manifest.get("claimables", [])}
        # The app's own zone, as a query's `ctx.now` is in.
        zone = self.manifest.get("timezone") or "UTC"
        self._zone: tzinfo = UTC if zone == "UTC" else ZoneInfo(zone)
        # The claimables some action completes, whose keys a claim drops when it ends.
        self._completes = frozenset(
            claimable for spec in self._actions.values() for claimable in _completes(spec)
        )
        # The app's effects, by name: its actions that also ask for something outside.
        self._effects = {name: spec for name, spec in self._actions.items() if _effect_key(spec)}
        # The claimables claimed once, the effects': a key whose claim ended without a report is
        # ambiguous, which the outbox lists, so it is never dropped too.
        once = frozenset(name for name, kind in self._kinds.items() if kind.get("once"))
        # A claim taken in a transaction ends with it.
        self.claims = cl.Claims(
            self.store.git_dir, self.transactions.ended_at, self._completes - once
        )
        self.outbox = fx.Outbox(self.store.git_dir)
        self.inbox = ib.Inbox(self.store.git_dir)

    def new_version(self, engine: Engine) -> None:
        """Serve the version of the app that `engine` runs, on the same data, as the builder's
        preview does when the draft's code changes. Every open transaction ends, as at a
        publish.

        It takes the write lock, so a write that holds it finishes on the old version. One
        waiting for it was checked against the old manifest, and runs on the new engine. A
        query takes no lock: one running meanwhile may mix the two versions, and fail, which
        a preview, where every caller is the owner, can accept. So the old engine isn't
        closed.
        """
        with self._locked() as now:
            self._serve(engine)
            self.transactions.end_new_version(now, every=True)
            self.claims.sweep(now)
        self._settle_effects()

    def is_owner(self, caller: Caller) -> bool:
        """Whether the caller is the app's owner: the person whose app it is, never a role."""
        return self.owner is EVERYONE or caller.id == self.owner

    def caller(
        self, id: str, role: str | None, token_id: str | None = None, *, limited: bool = False
    ) -> Caller:
        """The caller `id` acting as `role`, with `owner` as the app's code reads it: the
        owner, unless they call with a token `limited` to the app, which is an agent with one
        role and never the owner."""
        owner = not limited and self.is_owner(Caller(id, role))
        return Caller(id, role, token_id, owner)

    def close(self) -> None:
        """Close the engine, which removes what it keeps."""
        close = getattr(self.engine, "close", None)
        if close is not None:
            close()

    # Calls

    def call(
        self,
        caller: Caller,
        action: str,
        arguments: dict[str, Any],
        request_id: str | None = None,
        transaction: str | None = None,
        remark: str | None = None,
        if_unchanged_since: str | None = None,
        agent: str | None = None,
        inputs: Mapping[str, Upload] | None = None,
        claims: list[str] | None = None,
        claim_effects: bool = False,
    ) -> Outcome:
        """Run an action as `caller`, then commit the change or refuse it.

        With a `request_id`, a call already committed under that id returns its commit
        again without running, so a client can retry safely after a timeout. That answer
        is `replayed` and has no result: results aren't stored. With a `transaction`, the
        action runs on that transaction's data, and commits on its branch. A `remark` is
        kept in the commit, for the history, and so is `agent`, the name of the API token
        that made the call: the app's code never sees either. With
        `if_unchanged_since`, the version a query's answer gave (see `query_version`), the
        action runs only on that version of the data: on any other, the call is refused
        with `CHANGED`, without running. A call replayed by its `request_id` isn't checked.

        `inputs` holds the upload of the call's file argument, by the argument's name: it is
        taken once the call is known to run, after those checks, and kept if the write runs
        again. A commit uses it up; a call that keeps nothing, or fails, gives it back. An
        argument naming an inbox item's file, `inbox:<key>/<file name>`, takes that file
        (`item_file`) instead.

        An action that claims arguments is refused, without running, on a key that a claim
        not among `claims`, the ids of those the caller took, holds; and so is one of `claims`
        that isn't the caller's own, or ended (see `_check_claims`). One that completes
        arguments completes their keys once its change is kept (`Claims.complete`): a key
        leaves the caller's own claim among `claims`, and is marked on anyone else's. An
        argument it claims or completes as an inbox item names it by its number, such as
        `i-41`: anything else raises `InvalidArguments` (`_check_items`).

        An effect a call on its own asks for, as from a screen, waits, with no claim, for an
        agent to claim it with `take_claim`: nobody performs it for the caller. With
        `claim_effects`, as the test harness asks, it is claimed for the caller, as a program
        claims it.
        """
        spec = self._actions.get(action)
        if spec is None:
            raise InvalidArguments(f"there is no action {action!r}")
        self._authorize(caller, spec["roles"], f"the action {action!r}")
        self._check_items(spec, arguments)
        given = claim_ids(claims)
        claiming = self._claiming(action, arguments, given, given)
        completing = self._completing(action, arguments, given)
        asking = self._asking(action, arguments)
        if asking is not None:
            asking.claim = claim_effects
        uploads = _Uploads({**(inputs or {}), **self._item_files(caller, spec, arguments)})

        def run(files: dict[str, bytes], now: datetime) -> Changes | Refusal:
            given = uploads.take()
            return self.engine.run_action(
                caller, now, action, arguments, files, inputs=given or None
            )

        outcome: Outcome | None = None
        try:
            outcome = self._write(
                caller,
                action,
                run,
                request_id=request_id,
                transaction=transaction,
                arguments=arguments,
                remark=remark,
                unchanged_since=if_unchanged_since,
                agent=agent,
                claiming=claiming,
                completing=completing,
                asking=asking,
            )
        finally:
            uploads.settle(outcome)
        return outcome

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
        self._check_query(caller, query)
        state = self._state(caller, transaction)
        return self._query_at(caller, query, arguments, state), data_version(state)

    def _query_at(
        self, caller: Caller, query: str, arguments: dict[str, Any], state: str | None
    ) -> Any:
        """Run a query the caller may use on the data at `state`, as `query_json` does, with
        the live claims."""
        files = self.store.read_declared(state, self._files)
        now = self._now()
        shown = self._shown(caller, now, query, "queries")
        data = self.engine.query_json(caller, now, query, arguments, files, state, **shown)
        return _bounded(query, data)

    def _shown(self, caller: Caller, now: datetime, name: str, kind: str) -> dict[str, Any]:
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
        return reads_of(self.manifest, (self._queries if kind == "queries" else self._views)[name])

    def _shown_claims(self, caller: Caller, now: datetime) -> dict[str, Claim]:
        """The live claims a query or a view of the caller's sees as `ctx.claims`: none in an
        app that declares no kind of claim, which reads none."""
        return self.live_claims(caller, now) if self._kinds else {}

    def _shown_needs_you(self, caller: Caller, now: datetime) -> NeedsYou | None:
        """What needs the caller, as a query or a view of theirs sees it as `ctx.needs_you`:
        the oldest `NEEDS_YOU_MOST` items. None in an app whose actions complete nothing, with
        no effect and no inbox, which reads none."""
        if not self._completes and not self._effects and not self._inbox:
            return None
        return needs_you_of(self.needs_you(caller, now, NEEDS_YOU_MOST))

    def _seen_effects(self, caller: Caller, now: datetime) -> tuple[EffectItem, ...] | None:
        """The effects a query or a view of the caller's sees as `ctx.effects`
        (`effects_for_view`). None in an app with no effect, which reads none."""
        if not self._effects:
            return None
        return effects_of(self.effects_for_view(caller, now))

    def version(self, caller: Caller, transaction: str | None = None) -> str:
        """The version of the data a read as `caller` sees now, live or in a `transaction`:
        what a program's answer gives as `data_version`."""
        return data_version(self._state(caller, transaction))

    def _check_query(self, caller: Caller, query: str) -> None:
        """Raise `InvalidArguments` if the app has no such query, and `Denied` if the caller's
        role may not use it."""
        spec = self._queries.get(query)
        if spec is None:
            raise InvalidArguments(f"there is no query {query!r}")
        self._authorize(caller, spec["roles"], f"the query {query!r}")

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
        spec = self._views.get(view)
        if spec is None:
            raise InvalidArguments(f"there is no view {view!r}")
        self._authorize(caller, spec["roles"], f"the view {view!r}")
        state, files = self._data(caller, transaction)
        now = self._now()
        shown = self._shown(caller, now, view, "views")
        raw = self.engine.view(caller, now, view, dict(arguments or {}), files, state, **shown)
        screen = finish(raw, self.manifest, caller.role, view)
        if transaction is None:
            return screen
        return in_transaction(screen, transaction)

    def _data(self, caller: Caller, transaction: str | None) -> tuple[str | None, dict[str, bytes]]:
        """The commit a read sees, and the data files there: HEAD's, or the transaction's."""
        state = self._state(caller, transaction)
        return state, self.store.read_declared(state, self._files)

    def _state(self, caller: Caller, transaction: str | None) -> str | None:
        """The commit a read sees: HEAD's, or the tip of the caller's open transaction. None
        when there is no data yet."""
        if transaction is None:
            return self.store.head()
        return self.transactions.read_tip(caller.id, transaction, self._now())

    # Transactions

    def begin(self, caller: Caller) -> str:
        """Begin a transaction from the current data, and return its id.

        Raises `InvalidArguments` if the caller already has one open in this app.
        """
        return self.begin_record(caller).id

    def begin_record(self, caller: Caller) -> tx.Record:
        """Begin a transaction as `begin` does, and return its record: its id, and `base`,
        the version of the data to ask `changes_since` what it changes since."""
        self._authorize(caller, self._writer_roles(), "transactions")
        with self._locked() as now:
            return self.transactions.begin(caller.id, now)

    def commit_transaction(
        self, caller: Caller, transaction: str, agent: str | None = None
    ) -> Outcome:
        """Keep a transaction's commits, if nobody changed the data since it began, and every
        claim its calls relied on still holds their keys.

        Otherwise it ends, nothing is kept, and the refusal lists its calls. A committed
        one lists every commit it kept, and counts completed the keys its calls complete,
        before the claims taken in it end. A transaction already ended answers as when it
        ended, `replayed`: it counts them then only if they never were, as after a stop
        between its commit and its claims, and never twice.

        In an app with effects, those its calls asked for are asked once it is committed,
        each claimed for the caller, with `agent`, the name of their token, and listed in its
        answer; a replay lists them as they are now. One asked by another change meanwhile,
        or no room for their claims, refuses it, keeping nothing, and leaves it open.
        """
        self._authorize(caller, self._writer_roles(), "transactions")
        with self._locked() as now:
            if self._completes:
                # Its claims still hold until it ends: what ended before is dropped first.
                self.claims.sweep(now)
            refused = self._transaction_refused(caller, transaction, now)
            if refused is not None:
                return refused

            def lost(record: tx.Record) -> str | None:
                # A claim taken in the transaction is its own, and ends with it.
                def own(claim: cl.Record) -> bool:
                    return claim.transaction == record.id

                relied, unheld = record.relied(), record.unheld()
                if not relied and not unheld:
                    return None
                return self._claims_lost(caller, relied, unheld, own, now=now)

            outcome = self.transactions.commit(caller.id, transaction, now, lost)
            # Its effects first, so one its calls complete too is done, and never claimed.
            if self._effects and isinstance(outcome, Committed):
                effects = self._transaction_effects(caller, transaction, outcome, now, agent)
                outcome = replace(outcome, effects=effects)
            completes = self._completes or self._inbox
            if completes and isinstance(outcome, Committed) and outcome.commit is not None:
                self._complete_transaction(caller, transaction, outcome.commit, now)
            # Its claims end with it.
            self.claims.sweep(now)
            return outcome

    def _transaction_refused(
        self, caller: Caller, transaction: str, now: datetime
    ) -> Refusal | None:
        """The refusal of the caller's open transaction, whose calls asked for effects that
        can't be asked now (`_effects_refused`): None when it may be committed, and for one
        that isn't open, which answers as it ended. Only in an app with effects."""
        if not self._effects:
            return None
        record = self.transactions.records.load(transaction)
        if record is None or record.caller != caller.id or record.ended is not None:
            return None
        if self.transactions.ended_at(record.id, now) is not None:
            return None
        entries = self.store.log(since=record.base, ref=tx.ref(record.id))
        asked, freed = _branch_effects(entries)
        effects = [one for _, one in asked]
        completed = {key for entry in entries for key in entry.completed or []}
        return self._effects_refused(
            caller, effects, now, freed=freed, completed=completed
        ) or self._undo_refused(freed, now)

    def _transaction_effects(
        self,
        caller: Caller,
        transaction: str,
        outcome: Committed,
        now: datetime,
        agent: str | None,
    ) -> list[dict[str, Any]]:
        """Ask for the effects a transaction committed now asked for, each from the commit of
        the call that asked for it, and answer them: as they are now, for one committed
        before, with the claim of each the caller took."""
        record = self.transactions.records.load(transaction)
        if record is None or outcome.commit is None:
            return []
        entries = self.store.log(since=record.base, ref=outcome.commit)
        asked, freed = _branch_effects(entries)
        if not outcome.replayed:
            self.outbox.free(freed, now)
            completed = {key for entry in entries for key in entry.completed or []}
            return [
                answer
                for commit, one in asked
                for answer in self._ask(caller, commit, [one], now, agent, completed=completed)
            ]
        found = []
        for commit, one in asked:
            state = self.outbox.asked(self.store, one["key"])
            if state is not None and state.commit == commit:
                found.append(self._effect_now(caller, state, now))
        return found

    def _complete_transaction(
        self, caller: Caller, transaction: str, commit: str, now: datetime
    ) -> None:
        """Count completed the keys a committed transaction's calls complete, read from their
        commits, while the claims taken in it still hold, once: its record says when it was.
        The claims taken in it, and those its calls relied on or passed, are its caller's
        own."""
        record = self.transactions.records.load(transaction)
        if record is None or record.counted:
            return
        entries = self.store.log(since=record.base, ref=commit)
        keys = list(dict.fromkeys(key for entry in entries for key in entry.completed or []))
        ours = set(record.relied()) | record.passed()
        # Its items, call by call, oldest first: each done with the commit that completed it.
        for entry in reversed(entries):
            if entry.reverts is not None:
                self._reopen_items(entry.reverts, now)
            self._items_completed(entry.completed or [], entry.commit, now)

        def own(claim: cl.Record) -> bool:
            mine = claim.transaction == record.id or claim.id in ours
            return mine and claim.taken_by(caller.id, caller.token_id)

        self.claims.complete(keys, own, now)
        self._effects_completed(keys, now)
        record.counted = True
        self.transactions.records.save(record)

    def rollback(self, caller: Caller, transaction: str) -> None:
        """Drop a transaction: nothing it did is kept."""
        self._authorize(caller, self._writer_roles(), "transactions")
        with self._locked() as now:
            self.transactions.rollback(caller.id, transaction, now)
            self.claims.sweep(now)

    def transaction_calls(self, caller: Caller, transaction: str) -> dict[str, Any]:
        """The calls of the caller's open transaction, oldest first: each one's action, its
        commit, its arguments (None when they were too long to keep), and the files it changed
        with how many lines it added and removed. Never a line of the data.

        It takes no lock and writes nothing. Anyone else's transaction is `NoSuchTransaction`,
        and one that ended `TransactionEnded`.
        """
        self._authorize(caller, self._writer_roles(), "transactions")
        record = self.transactions.calls(caller.id, transaction, self._now())
        counts = self.store.counts([call["commit"] for call in record.calls])
        calls = []
        for call in record.calls:
            kept = call.get("arguments")
            changed = counts[call["commit"]]
            calls.append(
                {
                    "action": call["action"],
                    "commit": call["commit"],
                    "arguments": None if kept is None else json.loads(kept),
                    "files": [asdict(one) for one in changed],
                }
            )
        return {"transaction": record.id, "began": record.began, "calls": calls}

    def check_transaction(self, caller: Caller, transaction: str) -> None:
        """Check that `transaction` is the caller's and open, as a read in it does.

        For a call that reads nothing, such as a view shown to a client that can't draw it.
        """
        self._state(caller, transaction)

    def end_transactions(self, published: str | None = None) -> None:
        """End every open transaction, as a new version of the app does. The server calls it
        when it serves a version it has just published.

        With `published`, the commit that made the version live, it ends only those begun
        before it: the server calls it so each time it starts the app, in case the end at the
        publish failed.
        """
        with self._locked() as now:
            self.transactions.end_new_version(now, every=published is None, published=published)
            self.claims.sweep(now)

    # Claims

    def take_claim(
        self,
        caller: Caller,
        keys: object,
        minutes: object = None,
        *,
        token_name: str | None = None,
        request_id: str | None = None,
        transaction: str | None = None,
    ) -> cl.Record | Refusal:
        """Claim every key, each `<kind>:<value>` of a kind the caller's role may claim, for
        `minutes`, by default the kinds' own length: all of them, or none. It reads no data.

        A key another live claim holds refuses, saying until when, and naming the holder only
        to the app's owner. So does a claim past the app's live claims. A program run again
        with its `request_id` gets back the live claim it took on the same keys. With a
        `transaction`, the caller's open one, the claim ends when the transaction does.
        `token_name` is the name of the caller's token, which the owner and `live_claims`
        show.

        An effect's key is claimed alone, outside any transaction, and only once its effect is
        waiting or failed: one never asked, done or ambiguous is refused
        (`_unclaimable_effect`). An inbox item's key is claimed only while its item is due and
        waiting: one there isn't, or not due yet, and one done are refused (`_unclaimable_item`).

        Raises `InvalidArguments` for keys or minutes of the wrong form, and `Denied` for a
        kind the caller's role may not claim.
        """
        self._authorize(caller, None, "claims")
        # The request id's form, checked as a write checks it.
        _trailers(request_id, None, None)
        wanted = self._claim_keys(caller, keys)
        length = self._claim_length(wanted, minutes)
        effect = next((key for key in wanted if fx.effect_of(key) in self._effects), None)
        if effect is not None and len(wanted) > 1:
            raise InvalidArguments(
                f"{effect} is an effect's key, which is claimed alone: take one claim per effect."
            )
        if effect is not None and transaction is not None:
            # A claim that ends with its transaction would leave the effect ambiguous.
            raise InvalidArguments(
                f"{effect} is an effect's key, whose claim outlives any transaction: claim it "
                f"without {TRANSACTION_ARGUMENT}."
            )
        with self._locked() as now:
            if transaction is not None:
                transaction = self.transactions.open(caller.id, transaction, now).id
            state = None if effect is None else self.outbox.asked(self.store, effect)
            if effect is not None:
                refused = _unclaimable_effect(effect, state, self.claims.holds, now)
                if refused is not None:
                    return refused
            for key in wanted:
                refused = self._unclaimable_item(key, now)
                if refused is not None:
                    return refused
            record = self.claims.take(
                wanted,
                now + length,
                now,
                caller=caller.id,
                token_id=caller.token_id,
                token_name=token_name,
                role=caller.role,
                request_id=request_id,
                transaction=transaction,
                owner=self.is_owner(caller),
            )
            if isinstance(record, cl.Record):
                # Claimed, an item dismissed from what needs you is no longer.
                for key in filter(self._item_kind, wanted):
                    self.inbox.dismiss(key, False)
            if state is not None and isinstance(record, cl.Record) and state.claim != record.id:
                # Claimed again: its state names the claim, once the claim is written.
                state.set(fx.CLAIMED, now, claim=record.id, until=record.until)
                self.outbox.save(state)
            return record

    def renew_claim(
        self, caller: Caller, claim: object, minutes: object = None
    ) -> cl.Record | Refusal:
        """Make a live claim the caller took, with the same token, end `minutes` from now, by
        default its kinds' length: within the kinds' longest as the app declares them now.

        One of a kind this version of the app no longer declares is refused, and ends on
        time. Raises `NoSuchClaim` for anyone else's, `ClaimEnded` for one that ended, and as
        `take_claim` for minutes or kinds the caller may not claim.
        """
        self._authorize(caller, None, "claims")
        with self._locked() as now:
            record = self.claims.open(caller.id, caller.token_id, claim, now)
            dropped = sorted({key.partition(":")[0] for key in record.keys} - set(self._kinds))
            if dropped:
                until = cl.clock(record.until_time(), now)
                return Refusal(
                    message=f"Claim {record.id} can't be renewed: this version of the app no "
                    f"longer declares {listed(dropped)}. It ends at {until}."
                )
            length = self._claim_length(self._claim_keys(caller, record.keys), minutes)
            renewed = self.claims.renew(record, now + length)
            for key in renewed.keys:
                # An effect keeps when its claim ends, for when the claim is long forgotten.
                state = self._effect_state(key)
                if state is not None and state.claim == renewed.id:
                    state.until = renewed.until
                    self.outbox.save(state)
            return renewed

    def release_claim(
        self,
        caller: Caller,
        claim: object = None,
        key: object = None,
        *,
        relied: Collection[str] = (),
    ) -> cl.Record:
        """End a claim now: by its id, one the caller took with the same token, or, for the
        app's owner, anyone's, by its id or by a `key` it holds. One of `relied`, the claims a
        program kept as one change relies on, raises `Denied`: its change would be kept with
        no claim.

        The taker's release ends it `released`, the owner's of someone else's
        `released_by_owner`. A claim that ended already answers as it ended, and changes
        nothing. Raises `NoSuchClaim` for an id the caller can't release, `Denied` for a key
        from anyone but the owner or for a live claim that calls of the caller's open
        transaction relied on, whose commit would then keep nothing, and `InvalidArguments`
        for a key no live claim holds.
        """
        self._authorize(caller, None, "claims")
        if (claim is None) == (key is None):
            raise InvalidArguments("Give the claim's id, or for the app's owner a key it holds.")
        owner = self.is_owner(caller)
        if key is not None and not owner:
            raise Denied("Only the app's owner may release a claim by its key: give its id.")
        with self._locked() as now:
            if key is not None:
                record = self.claims.holder(str(key), now)
                if record is None:
                    raise InvalidArguments(f"No live claim holds {cl.shown(key)}.")
            elif owner:
                record = self.claims.find(claim, now)
            else:
                record = self.claims.mine(caller.id, caller.token_id, claim, now)
            if record.id in relied:
                raise Denied(RELIED_FIRST.format(claim=record.id, name=RELEASE_CLAIM))
            if record.ended is None:
                self._check_unrelied(caller, record, now)
            mine = record.taken_by(caller.id, caller.token_id)
            return self.claims.release(record, cl.RELEASED if mine else cl.RELEASED_BY_OWNER, now)

    def release(self, caller: Caller, given: object, relied: Collection[str] = ()) -> cl.Record:
        """End a claim named as a program or an app's endpoint names it: by its id, or, for the
        app's owner, by a key it holds, as `release_claim` does, with `relied`."""
        if cl.is_key(given):
            return self.release_claim(caller, key=given, relied=relied)
        return self.release_claim(caller, given, relied=relied)

    def _check_unrelied(self, caller: Caller, claim: cl.Record, now: datetime) -> None:
        """Raise `Denied` if calls of the caller's open transaction relied on `claim`: its
        commit would keep nothing once the claim ended."""
        for record in self.transactions.records.every():
            if (
                record.caller == caller.id
                and claim.id in record.relied()
                and self.transactions.ended_at(record.id, now) is None
            ):
                raise Denied(RELIED_IN_TRANSACTION.format(claim=claim.id, transaction=record.id))

    def live_claims(self, caller: Caller, now: datetime | None = None) -> dict[str, Claim]:
        """Each live key at `now`, by default the clock's, with who holds it, until when,
        and whether the caller took it, by the same person with the same token: what a
        query's `ctx.claims` holds. It takes no lock and writes nothing."""
        at = now or self._now()
        return {
            key: Claim(
                key,
                record.caller,
                record.token_name,
                record.until_time(),
                record.taken_by(caller.id, caller.token_id),
            )
            for record in self.claims.live(at)
            for key in record.keys
        }

    def holder(self, key: str, now: datetime) -> cl.Record | None:
        """The live claim that holds `key` at `now`, if one does. It takes no lock."""
        return self.claims.holder(key, now)

    def claim_holds(self, claim: object, key: str, now: datetime) -> bool:
        """Whether the claim of this id is live at `now` and holds `key`. It takes no lock."""
        return self.claims.holds(claim, key, now)

    def claims_of_request(self, caller: Caller, request_id: str) -> list[cl.Record]:
        """The claims, live or ended, that the caller's program of this request id took,
        oldest first: what a replayed answer gives back. It takes no lock."""
        return self.claims.of_request(caller.id, request_id, self._now())

    def _claiming(
        self,
        action: str,
        arguments: dict[str, Any],
        passed: frozenset[str],
        given: frozenset[str],
    ) -> _Claiming | None:
        """What a call of `action` claims, passing the claims `passed`, of which `given` came
        from earlier programs: None for an action that claims nothing."""
        kinds = self._actions[action].get("claims")
        if not kinds:
            return None
        keyed = claim_rules.key_arguments(self._actions[action])
        return _Claiming(kinds, keyed, arguments, passed, given)

    def _asking(
        self,
        action: str,
        arguments: dict[str, Any],
        pending: Collection[str] = (),
        freed: Collection[str] = (),
    ) -> _Asking | None:
        """What a call of `action` asks for, in a change where the keys `pending` are asked
        already, and those `freed` were freed: None for an action that isn't an effect."""
        spec = self._effects.get(action)
        argument = None if spec is None else _effect_key(spec)
        if spec is None or argument is None:
            return None
        keyed = claim_rules.key_arguments(spec)
        return _Asking(action, argument, keyed, arguments, set(pending), set(freed))

    # What needs you

    def needs_you(
        self, caller: Caller, now: datetime | None = None, limit: int = NEEDS_YOU_LIMIT
    ) -> dict[str, Any]:
        """What needs the caller, at `now`, by default the clock's: the keys claims dropped
        before they were completed, of the claimables this version completes, the effects
        waiting, failed or ambiguous (`_effect_item`), and the inbox items waiting past their
        kind's wait (`_inbox_needing`), oldest first, at most `limit`, itself at most
        `NEEDS_YOU_MOST`. The owner sees every item, and anyone else those of the claimables,
        effects and kinds of item their role may claim. Each item has its `source`, `key`,
        `roles`, `since` and `what` to do. `more` counts the items past `limit`, and
        `not_kept` those dropped past the most an app keeps.

        It takes no lock and writes nothing: a claim that ended but isn't swept yet counts as
        the next sweep keeps it. It runs no app code."""
        self._authorize(caller, None, "what needs you")
        at = now or self._now()
        shown = self._shown_claimables(caller)
        pending, counted = _unswept_drops(self.claims, at)
        found = _dropped_items(self.claims.dropped, shown, pending)
        dropped = ((item.since_time(), item.key, item) for item in found.values())
        effects = (
            (_effect_since(state, status, self.claims), state.key, (state, status))
            for state, status in self._needing_effects(caller, at)
        )
        # An item a claim dropped is listed once, as dropped.
        waiting = (
            (item.since, item.key, item)
            for item in self._inbox_needing(caller, at, _dropped(self.claims, at))
        )
        items = sorted([*dropped, *effects, *waiting], key=lambda item: item[:2])
        limit = max(1, min(limit, NEEDS_YOU_MOST))
        return {
            "items": [
                self._needs_you_item(item)
                if isinstance(item, dr.Item)
                else self._inbox_entry(item)
                if isinstance(item, ib.Item)
                else self._effect_item(*item, since)
                for since, _, item in items[:limit]
            ],
            "more": max(0, len(items) - limit),
            "not_kept": _not_kept(self.claims, shown, counted),
        }

    def needs_you_count(self, caller: Caller, now: datetime | None = None) -> int:
        """How many items `needs_you` has for the caller, with those not kept, opening none of
        them. It takes no lock and writes nothing."""
        self._authorize(caller, None, "what needs you")
        at = now or self._now()
        effects = len(self._needing_effects(caller, at))
        items = len(self._inbox_needing(caller, at, _dropped(self.claims, at)))
        return _count(self.claims, self._shown_claimables(caller), at) + effects + items

    def _inbox_needing(
        self, caller: Caller, now: datetime, dropped: Callable[[str], bool]
    ) -> list[ib.Item]:
        """The inbox items that need the caller at `now`, of the kinds their role handles, or
        any for the owner (`_needing_items`), but those `dropped` lists, which a claim
        dropped."""
        if not self._inbox:
            return []
        kinds = {name: self._inbox[name] for name in self._inbox_kinds(caller)}
        return _needing_items(self.inbox, kinds, self.claims, now, dropped)

    def _inbox_entry(self, item: ib.Item) -> dict[str, Any]:
        """An inbox item as `needs_you` lists it: `since` it began to wait, in the app's own
        zone, as a query's `ctx.now`, and `what` it is, its subject, or its text's start."""
        what = item.subject or item.text[:NEEDS_YOU_WHAT] or f"{item.source} {item.id}"
        return {
            "source": INBOX,
            "key": item.key,
            "roles": list(self._inbox[item.kind]["roles"]),
            "since": self._zoned(item.since),
            "what": what,
        }

    def _needing_effects(self, caller: Caller, now: datetime) -> list[tuple[fx.State, str]]:
        """The effects that need the caller at `now`, each with its status, as `needs_you`
        lists them (`_needing`)."""
        if not self._effects:
            return []
        return _needing(self._shown_effects(caller, done=False), self.claims.holds, now)

    def _effect_item(self, state: fx.State, status: str, since: datetime) -> dict[str, Any]:
        """An effect as `needs_you` lists it, `since` its status began: its times in the app's
        own zone, as a query's `ctx.now`."""
        when = since.astimezone(self._zone).isoformat(timespec="seconds")
        key = state.key
        what = {
            fx.WAITING: f"{key} was asked for at {when}, and nobody performs it: claim it with "
            f"{CLIQUET}.{TAKE_CLAIM}, perform it, then report it, or undo the change that "
            "asked for it.",
            fx.FAILED: f"{key} was reported failed at {when}: {state.reason}. Claim it again "
            f"with {CLIQUET}.{TAKE_CLAIM} to perform it, or undo the change that asked for it.",
            fx.AMBIGUOUS: f"{key}'s claim ended at {when} without a report, so it may have gone "
            f"out: check whether it was performed, then report it with "
            f'{CLIQUET}.{EFFECT_DONE}(key="{key}") or {CLIQUET}.{EFFECT_FAILED}(key="{key}").',
        }[status]
        roles = _claimable_roles(self._kinds, state.effect, self.manifest["roles"])
        return {"source": "effect", "key": key, "roles": roles, "since": when, "what": what}

    def dismiss(self, caller: Caller, key: object) -> bool:
        """Forget a dropped item, by its key, for work nothing can complete, and the count of
        its claimable's items dropped and not kept, which the owner read beside it: answer
        whether either was there. Only the app's owner may: anyone else raises `Denied`. An
        item of a claimable this version doesn't complete is hidden, and stays.

        An effect's item is hidden, until its status changes: the effect stays as it is. So is
        an inbox item listed, or whose claim dropped it, waiting and claimed by nobody, past its
        kind's wait or not: until it is claimed or its status changes, and the key a claim
        dropped of it is forgotten."""
        self._authorize(caller, None, "what needs you")
        if not self.is_owner(caller):
            raise Denied("Only the app's owner may dismiss what needs you.")
        if not isinstance(key, str):
            raise InvalidArguments("key must be the key of an item, such as investigation:r-12.")
        if fx.effect_of(key) in self._effects:
            with self._locked() as now:
                state = self.outbox.load(key)
                if state is None or not _needing([state], self.claims.holds, now):
                    return False
                state.dismissed = True
                self.outbox.save(state)
                return True
        spec = self._item_kind(key)
        if spec is not None:
            with self._locked() as now:
                self.claims.sweep(now)
                dropped = self.claims.dropped.remove(key, dismissed=True)
                # An item what needs you lists now, or whose dropped key it listed, which
                # would list it again once its wait has passed.
                kind = {**spec, "wait_minutes": 0} if dropped else spec
                kinds = {spec["name"]: kind}
                listed = _needing_items(self.inbox, kinds, self.claims, now, lambda _: False)
                needing = any(item.key == key for item in listed)
                return (needing and self.inbox.dismiss(key)) or dropped
        if dr.claimable_of(key) not in self._completes:
            return False
        with self._locked() as now:
            # A claim that ended but isn't swept would drop it again.
            self.claims.sweep(now)
            return self.claims.dropped.remove(key, dismissed=True)

    def _shown_claimables(self, caller: Caller) -> set[str]:
        """The claimables whose dropped items the caller sees (`_shown_claimables`)."""
        every = self.is_owner(caller) or not self.manifest["roles"]
        return _shown_claimables(
            self._completes, self._kinds, self.manifest["roles"], every, [caller.role]
        )

    def _needs_you_item(self, item: dr.Item) -> dict[str, Any]:
        """A dropped item as `needs_you` lists it: its times in the app's own zone, as a
        query's `ctx.now`."""
        when = item.since_time().astimezone(self._zone).isoformat(timespec="seconds")
        how = _DROPPED_HOW.get(item.how, "its claim ended")
        roles = _claimable_roles(self._kinds, item.claimable, self.manifest["roles"])
        return {
            "source": "claim",
            "key": item.key,
            "roles": roles,
            "since": when,
            "what": f"{item.key} was dropped at {when}, when {how}, before it was completed: "
            "claim it again, or complete it.",
        }

    def _completing(
        self, action: str, arguments: dict[str, Any], passed: frozenset[str]
    ) -> _Completing | None:
        """What a call of `action` completes, passing the claims `passed`: None for an action
        that completes nothing."""
        spec = self._actions[action]
        claimables = _completes_by_argument(spec)
        if not claimables:
            return None
        return _Completing(claimables, claim_rules.key_arguments(spec), arguments, passed)

    def _complete(
        self,
        caller: Caller,
        keys: list[str],
        passed: Collection[str],
        now: datetime,
        commit: str | None,
    ) -> None:
        """Count `keys` completed by a change kept now as `commit`, None for one that changed
        nothing, under the write lock: what ended before is dropped first. A claim among
        `passed` that the caller took lets go of them."""
        if not keys:
            return
        self.claims.sweep(now)

        def own(claim: cl.Record) -> bool:
            return claim.id in passed and claim.taken_by(caller.id, caller.token_id)

        self.claims.complete(keys, own, now)
        self._effects_completed(keys, now)
        self._items_completed(keys, commit, now)

    def _items_completed(self, keys: Collection[str], commit: str | None, now: datetime) -> None:
        """Mark done the waiting inbox items of `keys`, of this version's kinds, that a kept
        change completed, as `commit`, under the write lock."""
        for key in filter(self._item_kind, keys):
            self.inbox.complete(key, commit, now)

    def _reopen_items(self, reverted: str, now: datetime) -> None:
        """Put back to waiting the inbox items, of this version's kinds, that `reverted`
        completed, once a kept undo reverses it: never one another commit completed, nor one
        done with no change. Under the write lock."""
        entry = self.store.entry(reverted)
        for key in filter(self._item_kind, [] if entry is None else entry.completed or []):
            item = self.inbox.load(key)
            if item is not None and item.done_commit == reverted:
                self.inbox.reopen(key, now)

    def _check_items(self, spec: Mapping[str, Any], arguments: Mapping[str, Any]) -> None:
        """Raise `InvalidArguments` for an argument the action of `spec` claims or completes as
        an item of an inbox kind whose value names no item, such as the item's whole key:
        it would claim and complete nothing. An item is named by its key's part after the
        colon, such as `i-41` for `ticket:i-41`."""
        claims = spec.get("claims") or {}
        kinds = {name: [kind] for name, kind in claims.items() if isinstance(kind, str)}
        for name, completed in _completes_by_argument(spec).items():
            kinds[name] = [*kinds.get(name, []), *completed]
        for name, named in kinds.items():
            value = arguments.get(name)
            for kind in named:
                if value is None or kind not in self._inbox or self._item_kind(f"{kind}:{value}"):
                    continue
                told = f"{name} names an item of {kind} by its key's part after the colon"
                if isinstance(value, str) and ib.parse_key(value) is not None:
                    raise InvalidArguments(f"{told}: pass {value.partition(':')[2]}.")
                raise InvalidArguments(
                    f"{told}, such as i-41 for {kind}:i-41, not {cl.shown(value)}."
                )

    def _item_kind(self, key: object) -> dict[str, Any] | None:
        """The kind of item, of this version, whose item `key` names: None for anything else,
        such as a key of a kind a new version removed."""
        parsed = ib.parse_key(key) if isinstance(key, str) else None
        return None if parsed is None else self._inbox.get(parsed[0])

    def _unclaimable_item(self, key: str, now: datetime) -> Refusal | None:
        """Why the key of an item of this version's inbox can't be claimed at `now`: there is
        no such item, or it isn't due yet, which reads the same, or it is done. None for one
        waiting, and for a key of no inbox kind."""
        if self._item_kind(key) is None:
            if key.partition(":")[0] in self._inbox:
                told = "is no item of the inbox: an item's key is <kind>:i-<number>"
                return Refusal(message=f"{key} {told}. Nothing was claimed.")
            return None
        item = self.inbox.load(key)
        if item is None or not item.is_due(now):
            told = f"is no item of the inbox waiting: see those that are with {CLIQUET}.{INBOX}()"
        elif item.status == ib.DONE:
            told = "is done: it is claimed again only once an undo of what completed it reopens it"
        else:
            return None
        return Refusal(message=f"{key} {told}. Nothing was claimed.")

    def _check_claims(
        self,
        caller: Caller,
        claiming: _Claiming,
        keys: list[str],
        live: list[cl.Record],
        now: datetime,
    ) -> Refusal | None:
        """Refuse a call on `keys` that a `live` claim the call doesn't pass holds, naming the
        holder only to the app's owner, and one given a claim that isn't the caller's own and
        live. A key nobody holds runs. Otherwise fill `claiming.relied` with the claims that
        hold its keys, and refuse nothing."""
        held = {key: record for record in live for key in record.keys}
        owner = self.is_owner(caller)
        lines = []
        passed = claiming.passed
        for given in sorted(claiming.given):
            mine = next((r for r in live if r.id == given), None)
            if mine is None or not mine.taken_by(caller.id, caller.token_id):
                # Not one it may pass: what it holds refuses the call as anyone's.
                passed = passed - {given}
                ended = None if mine is not None else self.claims.settled(given, now)
                if ended is None or not ended.taken_by(caller.id, caller.token_id):
                    lines.append(f"You have no claim {cl.shown(given)}")
                else:
                    lines.append(cl.ended_phrase(ended, now))
        taken = [key for key in keys if key in held and held[key].id not in passed]
        lines += [cl.held_text(key, held[key], now, owner).removesuffix(".") for key in taken]
        if lines:
            then = (
                "work on something else, or call again once it is free"
                if taken
                else "take a new claim, then call again with its id in claims"
            )
            return Refusal(message=f"{', and '.join(lines)}. Nothing was changed: {then}.")
        claiming.relied, claiming.unheld = {}, []
        for key in keys:
            if key in held:
                claiming.relied.setdefault(held[key].id, []).append(key)
            else:
                claiming.unheld.append(key)
        return None

    def _claims_lost(
        self,
        caller: Caller,
        relied: dict[str, list[str]],
        unheld: list[str],
        allowed: Callable[[cl.Record], bool],
        *,
        now: datetime,
    ) -> str | None:
        """Why calls that changed data no longer may keep it: a claim they relied on no longer
        holds the keys they relied on it for, said with how it ended, or a key of `unheld`,
        which nobody held when they changed it, is held now by a claim not `allowed`. Who
        holds a key is named only to the app's owner. None while neither is so. It takes no
        lock: give it the time of the write lock held."""
        live = {record.id: record for record in self.claims.live(now)}
        held = {key: record for record in live.values() for key in record.keys}
        owner = self.is_owner(caller)
        taken = [
            key
            for key in unheld
            if key in held and held[key].id not in relied and not allowed(held[key])
        ]
        if taken:
            lines = [cl.held_text(key, held[key], now, owner).removesuffix(".") for key in taken]
            return f"{', and '.join(lines)}, though nobody held it when the call on it was made."
        for claim, keys in relied.items():
            record = live.get(claim)
            if record is not None and set(keys) <= set(record.keys):
                continue
            ended = self.claims.settled(claim, now)
            lines = [f"Claim {claim} ended" if ended is None else cl.ended_phrase(ended, now)]
            lines += [
                cl.held_text(key, held[key], now, owner).removesuffix(".")
                for key in keys
                if key in held
            ]
            return f"{', and '.join(lines)}."
        return None

    def _claim_keys(self, caller: Caller, keys: object) -> list[str]:
        """The keys a caller asks to claim, once each, in their order. Raises
        `InvalidArguments` for keys of the wrong form or a kind the app lacks, and `Denied` for
        a kind the caller's role may not claim. To anyone but the owner, a kind the app lacks
        is one they may not claim, so a member isn't told which kinds the app has."""
        example = "such as request:r-12"
        if not isinstance(keys, list) or not keys or not all(isinstance(k, str) for k in keys):
            raise InvalidArguments(f"keys must be a list of keys, each <kind>:<value>, {example}.")
        wanted = list(dict.fromkeys(keys))
        if len(wanted) > claim_rules.MAX_KEYS:
            raise InvalidArguments(
                f"A claim holds at most {claim_rules.MAX_KEYS} keys, and these are {len(wanted)}: "
                "claim fewer at once."
            )
        roles = self.manifest["roles"]
        yours = [
            name for name, kind in self._kinds.items() if not roles or caller.role in kind["roles"]
        ]
        for key in wanted:
            kind, colon, value = key.partition(":")
            if not colon or not claim_rules.is_key_value(value):
                raise InvalidArguments(
                    f"{cl.shown(key)} is not a key: write <kind>:<value>, {example}, with a "
                    f"value of {claim_rules.KEY_VALUE_TEXT}."
                )
            if kind in yours:
                continue
            if kind not in self._kinds and (self.is_owner(caller) or not roles):
                known = listed(list(self._kinds)) if self._kinds else "none"
                raise InvalidArguments(f"This app has no kind {cl.shown(kind)} to claim: {known}.")
            raise Denied(
                f"{cl.shown(kind)} is not a kind you may claim: {listed(yours) or 'none'}."
            )
        return wanted

    def _claim_length(self, keys: list[str], minutes: object) -> timedelta:
        """How long a claim on `keys` lasts: `minutes`, or by default the shortest of their
        kinds' lengths, never more than the shortest of their longest. Raises
        `InvalidArguments` for any other minutes."""
        kinds = [self._kinds[key.partition(":")[0]] for key in keys]
        longest = min(kind["max_minutes"] for kind in kinds)
        if minutes is None:
            return timedelta(minutes=min(kind["minutes"] for kind in kinds))
        if isinstance(minutes, bool) or not isinstance(minutes, int) or not 1 <= minutes <= longest:
            raise InvalidArguments(
                f"minutes must be a whole number from 1 to {longest}, the longest these keys "
                "may be claimed for."
            )
        return timedelta(minutes=minutes)

    # Effects

    def effect_answer(
        self, state: fx.State, now: datetime, claim: str | None = None
    ) -> dict[str, Any]:
        """An effect as a program's answer lists it: its status at `now`, and while it is
        claimed, until when, with `claim`, the id of its claim, only for the program that took
        it: two runs of one routine share a token, never a claim."""
        status = fx.status(state, self.claims.holds, now)
        claimed = status == fx.CLAIMED and state.until is not None
        return {
            "effect": state.effect,
            "key": state.key,
            "arguments": state.arguments,
            "status": status,
            "claim": claim if claimed else None,
            "until": _second(state.until) if claimed else None,
        }

    def effects(
        self, caller: Caller, status: object = None, limit: object = EFFECTS_LIMIT
    ) -> list[dict[str, Any]]:
        """The effects the caller may see, newest first, as `effect_listed` gives them: every
        one for the app's owner, else those of the effects the caller's role may claim. With
        `status`, only those in it now. At most `limit`, itself at most `EFFECTS_MOST`. It
        takes no lock and writes nothing."""
        self._authorize(caller, None, "effects")
        if status is not None and status not in fx.STATUSES:
            raise InvalidArguments(f"status must be one of {listed(list(fx.STATUSES))}.")
        whole = isinstance(limit, int) and not isinstance(limit, bool)
        if not whole or not 1 <= limit <= EFFECTS_MOST:
            raise InvalidArguments(f"limit must be a whole number from 1 to {EFFECTS_MOST}.")
        now = self._now()
        found = (
            self.effect_listed(state, now)
            for state in sorted(self._shown_effects(caller), key=_newest_first)
        )
        return [one for one in found if status is None or one["status"] == status][:limit]

    def effects_for_view(self, caller: Caller, now: datetime | None = None) -> list[dict[str, Any]]:
        """The effects a query or a view of the caller's sees, as `effect_listed` gives them,
        with `since` when their status began, such as when one was reported done: the oldest
        `EFFECTS_MOST` not done, by when asked, oldest first, then the latest `EFFECTS_MOST`
        done, by when done, newest first. It takes no lock, writes nothing and runs no app
        code."""
        at = now or self._now()
        states = self._shown_effects(caller)
        done = [state for state in states if state.status == fx.DONE]
        waiting = [state for state in states if state.status != fx.DONE]
        waiting.sort(key=lambda state: (datetime.fromisoformat(state.asked), state.key))
        done.sort(key=lambda state: (datetime.fromisoformat(state.changed), state.key))
        listed = []
        for state in waiting[:EFFECTS_MOST] + done[::-1][:EFFECTS_MOST]:
            one = self.effect_listed(state, at)
            one["since"] = _effect_began(state, one["status"], self.claims)
            listed.append(one)
        return listed

    def effect_listed(self, state: fx.State, now: datetime) -> dict[str, Any]:
        """An effect as `effects` lists it: as `effect_answer` gives it, without its claim,
        with when it was asked, and what its report said: a done one's `result`, or a failed
        one's `reason`."""
        answer = self.effect_answer(state, now)
        del answer["claim"]
        return {
            **answer,
            "asked": _second(state.asked),
            "result": state.result if answer["status"] == fx.DONE else None,
            "reason": state.reason if answer["status"] == fx.FAILED else None,
        }

    def report(
        self,
        caller: Caller,
        status: str,
        claim: object = None,
        key: object = None,
        *,
        result: object = None,
        reason: object = None,
    ) -> dict[str, Any]:
        """Report an effect `done`, with its `result`, or `failed`, with its `reason`, and
        answer it as `effect_listed` does.

        By `claim`, the live claim the caller took with the same token, which holds it: done
        completes its key, failed lets it be claimed again, and either ends the claim. By
        `key`, only once it is ambiguous, for anyone its effect's roles may claim, or the
        app's owner, who checked what happened. One another change completed while its claim
        held stays done: its holder's report ends the claim, and a done one keeps its result.

        Raises `NoSuchClaim` or `ClaimEnded` for a claim the caller can't report by, `Denied`
        for an effect the caller may not see, `Refused` for one its status can't take the
        report, and `InvalidArguments` for a result past `MAX_RESULT` or a reason that isn't
        one line within `MAX_REASON`."""
        self._authorize(caller, None, "effects")
        if (claim is None) == (key is None):
            raise InvalidArguments(
                "Give the claim the effect's change gave you, or once it is ambiguous, its key."
            )
        result, reason = _report(status, result, reason)
        with self._locked() as now:
            if claim is not None:
                record, state = self._reported_by_claim(caller, claim, now)
            else:
                record, state = None, self._reported_by_key(caller, key, now)
            if state.status == fx.DONE:
                # Another change completed it while its claim held: done it stays, with the
                # result its holder reports, if any.
                if status == fx.DONE:
                    state.result = result
            else:
                state.set(status, now, result=result, reason=reason)
            # The report first: a stop before the claim ends leaves the effect reported. The
            # claim ends released, keeping its key, so a report again by it is told it ended.
            self.outbox.save(state)
            if record is not None:
                self.claims.release(record, cl.RELEASED, now)
            return self.effect_listed(state, now)

    def _reported_by_claim(
        self, caller: Caller, claim: object, now: datetime
    ) -> tuple[cl.Record, fx.State]:
        """The caller's live claim of this id, and the effect it holds, as a report names
        them, under the write lock."""
        record = self.claims.mine(caller.id, caller.token_id, claim, now)
        state = next(filter(None, map(self._effect_state, record.keys)), None)
        if state is None or state.claim != record.id:
            raise InvalidArguments(
                f"Claim {record.id} holds no effect now: report an effect with the claim its "
                f"change, or {CLIQUET}.{TAKE_CLAIM}, gave you."
            )
        # Done by another change while the claim held: its holder still reports, and ends it.
        completed = state.status == fx.DONE and record.ended is None
        if state.status != fx.CLAIMED and not completed:
            raise Refused(f"{state.key} was reported {state.status} already: nothing changed.")
        if record.ended is not None:
            raise cl.ClaimEnded(
                f"{cl.ended_phrase(record, now)}, so {state.key} is ambiguous: check whether "
                f'it was performed, then report it with key="{state.key}".'
            )
        return record, state

    def _reported_by_key(self, caller: Caller, key: object, now: datetime) -> fx.State:
        """The ambiguous effect of this key, as a report names it, under the write lock."""
        if not isinstance(key, str):
            raise InvalidArguments("key must be an effect's key, such as tell_customer:d-7.")
        state = self.outbox.asked(self.store, key) if fx.effect_of(key) in self._effects else None
        if state is None or not self._sees_effect(caller, state):
            raise Denied(f"{cl.shown(key)} is no effect you may report.")
        status = fx.status(state, self.claims.holds, now)
        if status == fx.AMBIGUOUS:
            return state
        told = {
            fx.CLAIMED: f"is claimed until {_second(state.until or state.changed)}: the run that "
            "holds its claim reports it",
            fx.WAITING: "was never performed: claim it, perform it, then report it with its claim",
            fx.FAILED: "was reported failed: claim it again to perform it",
        }.get(status, f"is {status} already")
        raise Refused(f"{key} {told}. Nothing changed.")

    def _effect_state(self, key: str) -> fx.State | None:
        """The state of `key` if it is one of the app's effects' and has one."""
        return self.outbox.load(key) if fx.effect_of(key) in self._effects else None

    def _shown_effects(self, caller: Caller, done: bool = True) -> list[fx.State]:
        """The effects the caller may see: the open ones, and with `done`, the latest
        `RECENT` done of each effect, never every one kept. Those of an effect this version
        no longer has are hidden while it runs, and stay."""
        seen = [effect for effect in self._effects if self._sees(caller, effect)]
        states = self.outbox.open(seen) + (self.outbox.done(seen) if done else [])
        return [state for state in states if state.status != fx.FREED]

    def _sees_effect(self, caller: Caller, state: fx.State) -> bool:
        """Whether the caller may see an effect, whose arguments quote the data (`_sees`)."""
        return state.effect in self._effects and self._sees(caller, state.effect)

    def _sees(self, caller: Caller, effect: str) -> bool:
        """Whether the caller may see the effects of `effect`: the app's owner sees every one,
        and anyone else those of the effects their role may claim."""
        if self.is_owner(caller) or not self.manifest["roles"]:
            return True
        return caller.role in _claimable_roles(self._kinds, effect, self.manifest["roles"])

    def _effects_completed(self, keys: Collection[str], now: datetime) -> None:
        """Mark done the effects of `keys` that a kept change completed, under the write
        lock: whatever their claims, they are never claimed again."""
        for key in keys:
            state = self._effect_state(key)
            if state is not None and state.status not in (fx.DONE, fx.FREED):
                state.set(fx.DONE, now)
                self.outbox.save(state)

    def effects_of_request(self, caller: Caller, request_id: str, commit: str) -> list[Any]:
        """The effects the caller's program of this request id asked for, kept as `commit`,
        as they are now: what a replayed answer gives back, with the claim of each the
        program took. It takes no lock and writes nothing."""
        entry = self.store.entry(commit)
        now = self._now()
        found = []
        for one in [] if entry is None else entry.effects or []:
            state = self.outbox.load(one["key"])
            # One undone since is no effect of it any more.
            if state is not None and state.commit == commit and state.status != fx.FREED:
                found.append(self._effect_now(caller, state, now, request_id))
        return found

    def _effect_now(
        self, caller: Caller, state: fx.State, now: datetime, request_id: str | None = None
    ) -> dict[str, Any]:
        """An effect as a replayed answer gives it, as `effect_answer` does, with its claim if
        the caller took it with the same token: with `request_id`, in that program."""
        record = None if state.claim is None else self.claims.records.load(state.claim)
        mine = (
            record is not None
            and record.taken_by(caller.id, caller.token_id)
            and (request_id is None or record.request_id == request_id)
        )
        return self.effect_answer(state, now, state.claim if mine else None)

    def _is_asked(self, asking: _Asking, key: str) -> bool:
        """Whether `key` was asked already: by the change the call is part of, or kept and not
        freed since, by that change or before. It settles a state its write didn't write
        (`Outbox.asked`): hold the lock."""
        if key in asking.pending:
            return True
        return key not in asking.freed and self.outbox.asked(self.store, key) is not None

    def _answered_effect(self, key: str, ref: str, now: datetime) -> Committed:
        """What a call of an effect asked already answers, without running: on HEAD, the
        effect as it is now."""
        state = self.outbox.load(key) if ref == "HEAD" else None
        effects = (
            None if ref != "HEAD" else [] if state is None else [self.effect_answer(state, now)]
        )
        return Committed(None, [], None, answered=[key], effects=effects)

    def _branch_asked(self, record: tx.Record) -> tuple[set[str], set[str]]:
        """The keys of the effects an open transaction's calls asked for, and didn't undo, and
        those its undos freed."""
        entries = self.store.log(since=record.base, ref=tx.ref(record.id))
        asked, freed = _branch_effects(entries)
        return {one["key"] for _, one in asked}, set(freed)

    def _freed_by(self, commit: str) -> dict[str, str]:
        """The keys an undo of `commit` frees, each with `commit`: those of the effects it
        asked for, but for one asked again since by another commit. It settles a state its
        write didn't write (`Outbox.asked`): hold the lock."""
        entry = self.store.entry(commit)
        asked = [] if entry is None else entry.effects or []
        found = {one["key"]: self.outbox.asked(self.store, one["key"]) for one in asked}
        return {
            key: commit for key, state in found.items() if state is None or state.commit == commit
        }

    def _undo_refused(self, freed: Mapping[str, str], now: datetime) -> Refusal | None:
        """The refusal of an undo, under the write lock, that would free effects it can't:
        any but one waiting, or reported failed, may have gone out, and can't be taken back.
        `freed` holds each key with the commit that asked for it. None when it may be kept."""
        blocked = []
        for key, commit in freed.items():
            state = self.outbox.asked(self.store, key)
            status = None if state is None else fx.status(state, self.claims.holds, now)
            if state is not None and state.commit == commit and status not in fx.UNDOABLE:
                blocked.append(f"{key}, which is {status}")
        if not blocked:
            return None
        return Refusal(message=UNDO_ASKED.format(effects=listed(blocked)))

    def _effects_refused(
        self,
        caller: Caller,
        asked: list[dict[str, Any]],
        now: datetime,
        *,
        claim: bool = True,
        freed: Collection[str] = (),
        completed: Collection[str] = (),
    ) -> Refusal | None:
        """The refusal of a change about to be kept, under the write lock, that asks for
        effects it can't: one another change asked for meanwhile, or, with `claim`, more than
        the app's live claims leave room for, or a key another claim holds, so that each is
        claimed once kept. A key the change frees first, among `freed`, may be asked again,
        and one it completes, among `completed`, is never claimed. None when it may be
        kept."""
        keys = [one["key"] for one in asked]
        again = [
            key
            for key in keys
            if key not in freed and self.outbox.asked(self.store, key) is not None
        ]
        if again:
            many = len(again) > 1
            return Refusal(
                message=ASKED_MEANWHILE.format(
                    keys=listed(again),
                    were="were" if many else "was",
                    them="them" if many else "it",
                    it_is="they are" if many else "it is",
                )
            )
        keys = [key for key in keys if key not in completed]
        if not keys or not claim:
            return None
        live = self.claims.live(now)
        if len(live) + len(keys) > claim_rules.MAX_LIVE:
            return Refusal(message=NO_ROOM)
        held = {key: record for record in live for key in record.keys}
        lines = [
            cl.held_text(key, held[key], now, self.is_owner(caller)).removesuffix(".")
            for key in keys
            if key in held
        ]
        if lines:
            return Refusal(
                message=f"{', and '.join(lines)}. Nothing was kept: an effect is claimed as it "
                "is asked for, so ask for it once that claim ends."
            )
        return None

    def _ask(
        self,
        caller: Caller,
        commit: str,
        asked: list[dict[str, Any]],
        now: datetime,
        token_name: str | None = None,
        request_id: str | None = None,
        *,
        completed: Collection[str] = (),
        claim: bool = True,
    ) -> list[dict[str, Any]]:
        """Ask for the effects a change kept now as `commit`, under the write lock: a claim on
        each key for the caller, for its effect's minutes, then its state. Answer each as
        `effect_answer`, with its claim. A refusal checked before (`_effects_refused`) never
        leaves one unclaimed, but if one were, it would be waiting, never asked twice.

        One the change completes too, among `completed`, is done at once, with no claim:
        nobody performs it. Without `claim`, as for a call on its own, each is left waiting,
        for an agent to claim."""
        answers = []
        for one in asked:
            key, effect = one["key"], one["effect"]
            state = fx.asked_state(key, effect, one["arguments"], commit, now)
            kind = self._kinds.get(effect)
            taken = None
            if key in completed:
                state.set(fx.DONE, now)
            elif kind is not None and claim:
                taken = self.claims.take(
                    [key],
                    now + timedelta(minutes=kind["minutes"]),
                    now,
                    caller=caller.id,
                    token_id=caller.token_id,
                    token_name=token_name,
                    role=caller.role,
                    request_id=request_id,
                    transaction=None,
                    owner=self.is_owner(caller),
                )
            held = taken.id if isinstance(taken, cl.Record) else None
            if isinstance(taken, cl.Record):
                state.set(fx.CLAIMED, now, claim=taken.id, until=taken.until)
            self.outbox.save(state)
            answers.append(self.effect_answer(state, now, held))
        return answers

    def _listed_effects(self, keys: Collection[str], now: datetime) -> list[dict[str, Any]]:
        """The effects of `keys` as they are now, as a program's answer lists those it was
        answered without asking: with no claim."""
        found = (self.outbox.load(key) for key in keys)
        return [
            self.effect_answer(state, now)
            for state in found
            if state is not None and state.status != fx.FREED
        ]

    # The inbox

    def inbox_add(
        self,
        caller: Caller,
        kind: object,
        source: object,
        id: object,
        subject: object = "",
        text: object = "",
        fields: object = None,
        files: Mapping[str, bytes] | Callable[[], Mapping[str, bytes]] | None = None,
        *,
        agent: str | None = None,
        capped: bool = True,
        handling: Handling | None = None,
    ) -> dict[str, Any]:
        """Keep an item in the inbox as it arrived, once per kind, `source` and `id`, as the
        caller, for a kind its role may add, or any for the app's owner. Answer its `key`, its
        `status` and whether it is `new`: a repeat answers the item kept, never its content,
        and changes nothing. A repeat is answered before anything but its kind, source and id
        is checked, so one that grew past a limit since is answered too. `files` are the
        files by name, or what reads them, called only for a new item.

        A new item of a kind with a handler is applied at once, under the same lock: the
        handler runs as the caller, with the item, and its change is checked and kept on HEAD
        as any other, carrying `agent`, the name of the caller's token. A kept change
        completes the item, with its commit. A refusal, the handler's or a role's that may
        not call it, stays on the item, which waits for an agent. `handler` says which, or is
        None when no handler ran. One that fails, as the app's code may, leaves its refusal
        on the item too (`_handle`), and `handling` keeps its error for the app's owner.
        When `handling` says why no handler may run now, such as the month's sandbox time
        used, the item keeps that as its refusal, and the handler doesn't run.

        Raises `Denied` for a kind the caller may not add to, the same for one the app lacks,
        `InvalidArguments` for arguments of the wrong form, and `Refused` past a limit: the
        inbox's, or `MAX_INBOX_ADD` of `files`, each name with its bytes. Without `capped`,
        only the inbox's: for the server's own page, whose files come in no message."""
        self._authorize(caller, None, "the inbox")
        spec = self._inbox_kind(caller, kind, "add")
        for word, value in {"source": source, "id": id}.items():
            if not isinstance(value, str):
                raise InvalidArguments(f"{word} must be a string.")
        assert isinstance(source, str) and isinstance(id, str)
        with self._locked() as now:
            kept = self.inbox.find(spec["name"], source, id)
            if kept is not None:
                status = self._item_status(kept.key, self._held(now))
                return {"key": kept.key, "status": status, "new": False, "handler": None}
            for word, value in {"subject": subject, "text": text}.items():
                if not isinstance(value, str):
                    raise InvalidArguments(f"{word} must be a string.")
            if fields is not None and not isinstance(fields, dict):
                raise InvalidArguments('fields must be a JSON object, such as {"status": "open"}.')
            given = dict((files if isinstance(files, Mapping) else files()) if files else {})
            size = sum(len(content) for content in given.values())
            if capped and size > MAX_INBOX_ADD:
                raise Refused(INBOX_ADD_TOO_BIG.format(size=size))
            assert isinstance(subject, str) and isinstance(text, str)
            item, new = self.inbox.add(
                spec["name"], source, id, subject, text, fields or {}, given, caller, now
            )
            handled = None
            if new and spec.get("handler") in self._handlers:
                asked = None if handling is None else handling.held
                why = None if asked is None else asked(item.key)
                if why is not None:
                    handled = self._handler_refused(item, why, now)
                else:
                    failed = None if handling is None else handling.failed
                    handled = self._handle(caller, item, spec["handler"], now, agent, failed)
            status = self._item_status(item.key, self._held(now))
            return {"key": item.key, "status": status, "new": new, "handler": handled}

    def inbox_add_tool(
        self,
        caller: Caller,
        arguments: Mapping[str, Any],
        agent: str | None,
        handling: Handling | None = None,
    ) -> dict[str, Any]:
        """`inbox_add` with the tool's checked `arguments`, its files each in base64, as a
        program or an agent's tool call gives them, and `handling`. Raises as `inbox_add`
        does."""
        return self.inbox_add(
            caller,
            arguments["kind"],
            arguments["source"],
            arguments["id"],
            arguments.get("subject", ""),
            arguments.get("text", ""),
            arguments.get("fields"),
            lambda: inbox_files(arguments.get("files")),
            agent=agent,
            handling=handling,
        )

    def _handle(
        self,
        caller: Caller,
        item: ib.Item,
        handler: str,
        now: datetime,
        agent: str | None,
        failed: Callable[[str, str], object] | None = None,
    ) -> dict[str, Any]:
        """Apply a new item with its kind's `handler`, as the caller, under the write lock, and
        answer whether its change was kept, with its commit, or why it was refused, which the
        item keeps. One that fails is refused so too, with `HANDLER_FAILED`: the item stays
        waiting for an agent, the server's log has what failed, and `failed` keeps it for the
        app's owner, as `Handling` says."""
        spec = self._handlers[handler]
        try:
            self._authorize(caller, spec["roles"], f"the action {handler!r}")
        except Denied as error:
            return self._handler_refused(item, f"Denied: {error}.", now)
        argument = next(iter(spec["input_schema"].get("properties", {})))
        arguments = {argument: self._handed(item)}

        def run(files: dict[str, bytes], at: datetime) -> Changes | Refusal:
            return self.engine.run_action(caller, at, handler, arguments, files)

        # It completes the item it applies, whatever its arguments.
        completing = _Completing({}, [], arguments, items=[item.key])
        trailers = _trailers(None, None, agent)
        try:
            outcome = self._attempts(
                caller, handler, now, run, trailers, None, "HEAD", None, completing=completing
            )
        except Exception as error:  # the app's code, the sandbox or Cliquet itself failed
            told = _handler_failed(handler, item, error, failed)
            return self._handler_refused(item, told, now)
        if isinstance(outcome, Refusal):
            return self._handler_refused(item, refusal_text(outcome), now)
        return {"kept": True, "commit": outcome.commit, "refusal": None}

    def item_file(self, caller: Caller, reference: str) -> Upload:
        """The file of an inbox item that an action's file argument names as
        `inbox:<key>/<file name>`, for a caller whose role handles the item's kind: placed as
        an upload is, and never used up, since the item keeps it. Taking it raises `Refused`
        with `NO_ITEM_FILE` for a file there isn't, and the same for an item whose kind the
        caller's role doesn't handle, the owner's too, or that isn't due."""

        def take() -> Input:
            key, slash, name = reference.removeprefix(INBOX_FILE).partition("/")
            item = self._readable_item(caller, key, self._now(), owner=False) if slash else None
            path = None if item is None else self.inbox.file(item.key, name)
            if path is None:
                raise Refused(NO_ITEM_FILE.format(reference=cl.shown(reference)))
            return Input(name, path.read_bytes())

        return _ItemFile(take)

    def _item_files(
        self, caller: Caller, spec: Mapping[str, Any], arguments: Mapping[str, Any]
    ) -> dict[str, Upload]:
        """What a call of the action of `spec` takes for its file argument when it names an
        inbox item's file (`item_file`), by the argument's name: nothing otherwise."""
        argument = spec.get("file_argument")
        reference = arguments.get(argument) if isinstance(argument, str) else None
        if not isinstance(reference, str) or not reference.startswith(INBOX_FILE):
            return {}
        return {str(argument): self.item_file(caller, reference)}

    def _handler_refused(self, item: ib.Item, message: str, now: datetime) -> dict[str, Any]:
        """Keep why an item's handler was refused on it, and answer it as `_handle` does."""
        self.inbox.refused(item.key, message, now)
        return {"kept": False, "commit": None, "refusal": message}

    def _handed(self, item: ib.Item) -> dict[str, Any]:
        """An item as its kind's handler takes it, as `InboxItem`: added in the app's zone, as
        `ctx.now` is."""
        return {**item.plain(), "added": item.added.astimezone(self._zone).isoformat()}

    def inbox_list(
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
        self._authorize(caller, None, "the inbox")
        if status not in INBOX_STATUSES:
            raise InvalidArguments(f"status must be one of {listed(list(INBOX_STATUSES))}.")
        whole = isinstance(limit, int) and not isinstance(limit, bool)
        if not whole or not 1 <= limit <= INBOX_MOST:
            raise InvalidArguments(f"limit must be a whole number from 1 to {INBOX_MOST}.")
        if subject is not None and not isinstance(subject, str):
            raise InvalidArguments("subject must be a string: an item's subject, exactly.")
        if kind is None:
            kinds = self._inbox_kinds(caller)
        else:
            kinds = [self._inbox_kind(caller, kind, "roles")["name"]]
        now = self._now()
        held = self._held(now)
        if status == ib.DONE:
            found = self.inbox.listed(kinds, ib.DONE, subject, limit, now)
        else:
            claimed = status == "claimed"
            found = [
                item
                for item in self.inbox.waiting(kinds, now)
                if (item.key in held) == claimed and subject in (None, item.subject)
            ][:limit]
        return _bounded(INBOX, [self._listed(item, held) for item in found])

    def inbox_current(self, caller: Caller, limit: int) -> tuple[list[dict[str, Any]], int]:
        """The items waiting or claimed that the caller sees on the server's inbox page, the
        newest first, as `_listed` gives them, with `claimed_by`, the login that claims one
        of a kind it handles, and how many past `limit` there are. Of a kind its role handles,
        or any for the app's owner, every item; of a kind it may only add, those it added in
        this role, without who claims them. It takes no lock and writes nothing."""
        self._authorize(caller, None, "the inbox")
        handled = set(self._inbox_kinds(caller))
        kinds = handled | set(self._inbox_kinds(caller, "add"))
        now = self._now()
        holders = {key: record.caller for record in self.claims.live(now) for key in record.keys}
        seen = [
            item
            for item in reversed(self.inbox.waiting(kinds, now))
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

    def inbox_item(self, caller: Caller, key: object) -> dict[str, Any]:
        """The item of `key`, whole, as `_listed` gives it, with its text, its fields, its
        files' names and sizes, and once done, when, and the commit that completed it. Raises
        `Denied` for an item of a kind the caller may not handle, the same for one there
        isn't. It takes no lock and writes nothing."""
        self._authorize(caller, None, "the inbox")
        now = self._now()
        item = self._readable_item(caller, key, now)
        if item is None:
            raise Denied(
                f"{cl.shown(key)} is no item of the inbox you may read: see the items you may "
                f"with {CLIQUET}.{INBOX}()."
            )
        return {
            **self._listed(item, self._held(now)),
            "text": item.text,
            "fields": item.fields,
            "files": [dict(one) for one in item.files],
            "done_at": None if item.done_at is None else self._zoned(item.done_at),
            "commit": item.done_commit,
        }

    def _readable_item(
        self, caller: Caller, key: object, now: datetime, *, owner: bool = True
    ) -> ib.Item | None:
        """The item of `key` if the caller may read it: of a kind of this version that its
        role handles, or with `owner`, any for the app's owner, and due. None otherwise."""
        spec = self._item_kind(key)
        if spec is None:
            return None
        if not (owner and self.is_owner(caller)) and caller.role not in spec["roles"]:
            return None
        item = self.inbox.load(str(key))
        return item if item is not None and item.is_due(now) else None

    def _inbox_kind(self, caller: Caller, kind: object, word: str) -> dict[str, Any]:
        """The kind of item named `kind`, if the caller's role is among its `word`, `add` or
        `roles`, or it is the app's owner. Raises `Denied` otherwise, the same for a kind the
        app lacks, so a member isn't told which kinds the app has."""
        yours = self._inbox_kinds(caller, word)
        if kind in yours:
            return self._inbox[str(kind)]
        what = "add" if word == "add" else "handle"
        raise Denied(
            f"{cl.shown(kind)} is not a kind of item you may {what}: {listed(yours) or 'none'}."
        )

    def _inbox_kinds(self, caller: Caller, word: str = "roles") -> list[str]:
        """The kinds of item whose `word`, `add` or `roles`, holds the caller's role: those it
        may add, or handle, by default. Every one for the app's owner."""
        owner = self.is_owner(caller)
        return [name for name, spec in self._inbox.items() if owner or caller.role in spec[word]]

    def _held(self, now: datetime) -> set[str]:
        """The keys a live claim holds at `now`."""
        return {key for record in self.claims.live(now) for key in record.keys}

    def _item_status(self, key: str, held: Collection[str]) -> str:
        """The status of the item of `key`: waiting, claimed while a live claim of `held`
        holds it, or done."""
        item = self.inbox.load(key)
        assert item is not None
        return _status(item, held)

    def _listed(self, item: ib.Item, held: Collection[str]) -> dict[str, Any]:
        """An item as `inbox_list` lists it: its key, kind, source and id, its subject, its
        files' names, when it was added, in the app's zone, its status, and why its handler
        refused it, if it did."""
        return {
            "key": item.key,
            "kind": item.kind,
            "source": item.source,
            "id": item.id,
            "subject": item.subject,
            "files": [one["name"] for one in item.files],
            "added": self._zoned(item.added),
            "status": _status(item, held),
            "refusal": None if item.refusal is None else item.refusal["message"],
        }

    def _zoned(self, moment: datetime) -> str:
        """A time as an answer gives it: in the app's zone, to the second."""
        return moment.astimezone(self._zone).isoformat(timespec="seconds")

    def check_views(self) -> list[Problem]:
        """Lay out every view on the current data, once for each role that may open it."""
        files = self.store.read_declared(self.store.head(), self._files)
        return self.engine.check(self._now(), files).views

    def change(self, caller: Caller, edit: Callable[[], None], label: str = CHANGE) -> Outcome:
        """Apply an edit made outside any action, through the invariants. For tests."""
        return self._write(
            caller,
            label,
            lambda files, now: self._worker().edit(caller, label, files, edit),
        )

    def check(self) -> Refusal | None:
        """Run every invariant on the current data. Returns the refusal, if any."""
        files = self.store.read_declared(self.store.head(), self._files)
        return self.engine.check(self._now(), files).refusal

    # Programs

    def execute(
        self,
        caller: Caller,
        program: Program,
        interpreter: Interpreter,
        *,
        person: str,
        read_only: bool = False,
        request_id: str | None = None,
        remark: str | None = None,
        if_unchanged_since: str | None = None,
        agent: str | None = None,
        transaction: str | None = None,
        files: Inputs | None = None,
        claims: list[str] | None = None,
        handling: Handling | None = None,
    ) -> Executed | NotKept | Outcome:
        """Run an agent's program over the app's functions as `caller`, in the sandbox of
        `person`, and keep what it changes as one commit, or nothing.

        It runs on a branch of its own, from the current commit. Each action call runs as
        `call` runs one, every invariant checked, and commits on that branch, holding the
        write lock only meanwhile; each query, and the history, read that branch. A refusal,
        a call the role may not make and wrong arguments are exceptions the program may
        catch; anything else, such as the app's code failing, goes on to the caller of
        `execute`, and nothing is kept.

        When it ends, its change is kept as one commit on the commit it began from, whose
        history entry lists its calls, so one undo reverses it all. An uncaught exception or
        a limit keeps nothing: the answer is `NotKept`. If someone commits meanwhile, it runs
        again from the start on the new data, up to `_ATTEMPTS` runs, then is refused; so it
        does when the sandbox lost it (`Lost`), then raises it. One lost after it acted at once,
        or lost in a transaction, isn't run again: it is `NotKept`, with `LOST_RUN`. With
        `if_unchanged_since`, it runs only on that version, and is refused with `CHANGED` on any
        other, as a write is.

        `read_only` runs it on the current version, with no branch and no lock, and an action
        call raises `Denied`. A `request_id` already kept answers its commit again,
        `replayed`, without running: the program's value isn't stored. `remark` and `agent`
        are kept on the commit, as for a write.

        With a `transaction`, the caller's open one, each call is made in it, as a tool call
        with `transaction` is, for a person to review: see `_execute_in`. A program that
        begins, commits or rolls back a transaction acts at once, outside its own change: from
        then on it reads the data as it is, changes none, and never runs again.

        A file argument is the reference `ask_for_file` gave, which `files` takes for the
        caller the first time a call takes it, or an inbox item's file (`item_file`). It is
        held while the program runs, again too, and used up only when the change of the call
        that took it is kept; else given back.

        The claims it takes outlive it, with its `request_id` and `agent`. Each of its calls
        passes them, and `claims`, the ids of claims the caller took in earlier programs, each
        of which must be the caller's own and live when a call relies on the claims it passes.
        A run again that takes the same keys gets the same claim back. A run
        kept as one change keeps nothing, and is refused, unless every claim its calls relied
        on still holds their keys when it ends, and no claim it didn't take holds a key they
        changed that nobody held.

        `handling` is told of the handlers of the items it adds, as `inbox_add` tells it.
        """
        self._authorize(caller, None, "programs")
        trailers = _trailers(request_id, remark, agent)
        version = _version(if_unchanged_since)
        uploads = _ProgramUploads(files, caller.id, lambda found: self.item_file(caller, found))
        taken = _ProgramClaims(agent, request_id, claim_ids(claims))
        try:
            if transaction is not None:
                if request_id is not None:
                    raise InvalidArguments(NO_REQUEST_IN_TRANSACTION)
                return self._execute_in(
                    caller,
                    program,
                    interpreter,
                    person,
                    transaction,
                    read_only,
                    trailers,
                    version,
                    uploads,
                    taken,
                    handling,
                )
            return self._execute_alone(
                caller,
                program,
                interpreter,
                person,
                read_only,
                request_id,
                trailers,
                version,
                uploads,
                taken,
                handling,
            )
        finally:
            uploads.settle()

    def _execute_alone(
        self,
        caller: Caller,
        program: Program,
        interpreter: Interpreter,
        person: str,
        read_only: bool,
        request_id: str | None,
        trailers: dict[str, str],
        version: str | None,
        uploads: _ProgramUploads,
        claims: _ProgramClaims,
        handling: Handling | None,
    ) -> Executed | NotKept | Outcome:
        """Run a program on a branch of its own, and keep its change as one commit: see
        `execute`."""
        if not read_only:
            self._sweep_programs()
        lost: Lost | None = None
        for runs in range(1, _ATTEMPTS + 1):
            base = self.store.head()
            known = None if read_only else request_id
            answered = self._answered(caller, EXECUTE_ACTION, known, version, base)
            if answered is not None:
                return answered
            branch = None if read_only else self._program_branch(base)
            run = _ProgramRun(base, branch, uploads, claims, handling=handling)
            try:
                ended = interpreter.run(person, program, partial(self._answer, caller, run))
                acted = tuple(run.acted)
                if isinstance(ended, Failed):
                    return NotKept(ended, run.calls, acted=acted)
                if read_only:
                    version = data_version(base)
                    return Executed(
                        ended.value,
                        None,
                        [],
                        [],
                        version,
                        runs,
                        printed=ended.printed,
                        **self._run_effects(run),
                    )
                done = self._keep(caller, run, ended, trailers, runs)
                if isinstance(done, Executed) and done.commit is not None:
                    uploads.keep(run.taken)
                return done
            except Lost as error:
                if run.acted:
                    # What it did at once can't be done again, nor be undone.
                    return NotKept(LOST_RUN, run.calls, acted=tuple(run.acted))
                lost = error
            except _DataMoved, Moved:
                lost = None
            finally:
                if branch is not None:
                    self._end_program_branch(branch)
        if lost is not None:
            raise lost
        return Refusal(message=CHANGED if version is not None else KEPT_CHANGING)

    def _execute_in(
        self,
        caller: Caller,
        program: Program,
        interpreter: Interpreter,
        person: str,
        transaction: str,
        read_only: bool,
        trailers: dict[str, str],
        version: str | None,
        uploads: _ProgramUploads,
        claims: _ProgramClaims,
        handling: Handling | None,
    ) -> Executed | NotKept | Outcome:
        """Run a program in the caller's open transaction: each action call commits on the
        transaction's branch, as a tool call in it does, with the program's remark and agent,
        and the program is neither kept as one commit nor run again.

        It reads the transaction's data, and with `version`, runs only on that version of it.
        When it stops before its end, its calls are taken out of the transaction, which is as
        it was before it, unless another call came between or after them: then they stay.
        """
        self._authorize(caller, self._writer_roles(), "transactions")
        start = self.transactions.read_tip(caller.id, transaction, self._now())
        if version is not None and version != data_version(start):
            return Refusal(message=CHANGED)
        branch = None if read_only else tx.ref(transaction)
        run = _ProgramRun(
            start,
            branch,
            uploads,
            claims,
            direct=True,
            transaction=transaction,
            trailers=trailers,
            handling=handling,
        )
        ended: Ended | None = None
        stayed = False
        try:
            ended = interpreter.run(person, program, partial(self._answer, caller, run))
        except Lost:
            # Never run again: it answers as one that stopped, with what its transaction holds.
            ended = LOST_RUN
        finally:
            if not isinstance(ended, Finished) and run.commits:
                with self._locked() as now:
                    dropped = self.transactions.drop_calls(
                        caller.id, transaction, start, run.commits, now
                    )
                stayed = not dropped
            if isinstance(ended, Finished) or stayed:
                uploads.keep(run.taken)
        if isinstance(ended, Failed):
            return NotKept(ended, run.calls, transaction, stayed)
        assert ended is not None
        tip = run.commits[-1] if run.commits else start
        files = self.store.changed(start, tip) if run.commits else []
        calls = _kept_calls(run.calls)
        version = data_version(tip)
        return Executed(
            ended.value,
            None,
            files,
            calls,
            version,
            1,
            transaction,
            printed=ended.printed,
            **self._run_effects(run),
        )

    def answer(self, caller: Caller, call: Call) -> Answer:
        """Answer one call of a program whose every change is kept at once, as a write of its
        own, as a builder's program on a preview: its run is never one change, and never runs
        again. A refusal, a call the role may not make and wrong arguments are the `Raised`
        the program gets; anything else, such as the app's code failing, raises. It takes no
        file: a preview has none. Each call is a run of its own, so a call passes no claim:
        not even one an earlier call took."""
        run = _ProgramRun(None, "HEAD", _ProgramUploads(None, caller.id), direct=True)
        return self._answer(caller, run, call)

    def _answer(self, caller: Caller, run: _ProgramRun, call: Call) -> Answer:
        """Answer one call of a program's run. Raises `_DataMoved` when someone committed
        since the run began, and anything a call can't answer, such as the app failing."""
        name, arguments = call.function, dict(call.arguments)
        if run.ref is not None:
            self._check_base(run)
        own = call.namespace == APP and (name in self._actions or name in self._queries)
        built_in = call.namespace == CLIQUET and name in BUILT_IN
        if not own and not built_in:
            return Raised(WRONG_ARGUMENTS, self._no_function(call.namespace, name))
        if call.positional:
            # Values given by position that no one named, as for a function the caller's
            # role may not call: refused, never dropped.
            usable = app_functions(self.manifest, caller.role, owner=self.is_owner(caller))
            return Raised(WRONG_ARGUMENTS, not_named(call, signatures(usable.namespaces)))
        theirs = [key for key in arguments if reserved(key)]
        if theirs:
            return Raised(WRONG_ARGUMENTS, _program_arguments(name, theirs, built_in))
        try:
            if own and name in self._actions:
                return self._program_action(caller, run, name, arguments)
            if own:
                self._check_query(caller, name)
                state = self._program_state(caller, run)
                return Returned(self._query_at(caller, name, arguments, state))
            if name in PROGRAM_BUILT_INS:
                return self._program_built_in(caller, run, name, arguments)
            if name in PROGRAM_TRANSACTIONS:
                return self._program_transaction(caller, run, name, arguments)
            if name in PROGRAM_CLAIMS and BUILT_IN[name].gets(self._access(caller)):
                return self._program_claim(caller, run, name, arguments)
        except Refused as error:
            return Raised(REFUSED, error.message)
        except Denied as error:
            return Raised(DENIED, str(error))
        except (InvalidArguments, OldData) as error:
            return Raised(WRONG_ARGUMENTS, str(error))
        except TooLarge as error:
            # The caller asked for too much: the same kind as wrong arguments, since narrower
            # ones are the way out. Its size is told only to the owner, so never here.
            return Raised(WRONG_ARGUMENTS, error.caller_text())
        return Raised(WRONG_ARGUMENTS, self._no_function(call.namespace, name))

    def _no_function(self, namespace: str, name: str) -> str:
        """What a program's call of a function it doesn't have is told: where it is, when it
        is on the other namespace or had an older name, or to look at the app's functions."""
        if name.removeprefix(PREFIX) == ASK_FOR_FILE:
            return ASK_IN_A_PROGRAM
        if namespace not in (APP, CLIQUET):
            return (
                f"There is no {namespace}: call the app's functions on {APP}, and Cliquet's "
                f"built-ins on {CLIQUET}."
            )
        unprefixed = name.removeprefix(PREFIX)
        if namespace == APP and unprefixed in BUILT_IN:
            return (
                f"There is no function {APP}.{name}: Cliquet's built-ins are called on "
                f"{CLIQUET}, without a prefix, as {CLIQUET}.{unprefixed}(...)."
            )
        if namespace == CLIQUET and name in (*self._actions, *self._queries):
            return (
                f"There is no function {CLIQUET}.{name}: the app's own functions are called on "
                f"{APP}, as {APP}.{name}(...)."
            )
        return f"There is no function {namespace}.{name}: see describe_app."

    def _program_action(
        self, caller: Caller, run: _ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """Run an action on a program's branch, as `call` runs one. Its file argument is the
        reference `ask_for_file` gave, or an inbox item's file, which the run's uploads take.
        It passes the claims the program was given and those it took."""
        spec = self._actions[name]
        self._authorize(caller, spec["roles"], f"the action {name!r}")
        self._check_items(spec, arguments)
        claiming = self._claiming(name, arguments, run.claims.passed, run.claims.given)
        completing = self._completing(name, arguments, run.claims.passed)
        asking = self._asking(name, arguments, run.pending(), run.freed)
        argument = spec.get("file_argument")
        reference = arguments.get(argument) if isinstance(argument, str) else None
        key: _FileKey | None = None
        if isinstance(argument, str) and reference is not None:
            if not isinstance(reference, str) or not reference:
                return Raised(WRONG_ARGUMENTS, A_REFERENCE.format(argument=argument))
            key = (name, argument, reference)

        def write(files: dict[str, bytes], now: datetime) -> Changes | Refusal:
            inputs = None if key is None else {key[1]: run.uploads.take(key)}
            return self.engine.run_action(caller, now, name, arguments, files, inputs=inputs)

        outcome = self._program_write(
            caller, run, name, write, {}, arguments, claiming, completing, asking
        )
        if isinstance(outcome, Raised):
            return outcome
        if key is not None and outcome.commit is not None:
            run.taken.add(key)
        return Returned(outcome.result)

    def _program_built_in(
        self, caller: Caller, run: _ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """Answer a program's call of a built-in tool, on its branch. What it answers outlives
        the run: the versions `changes_since` answers are kept ones (`_kept_version`), and
        in a run kept as one change, `revert` answers no commit, since the program's own
        commit keeps the undo."""
        if name in PROGRAM_EFFECTS:
            return self._program_effects(caller, run, name, arguments)
        if name in PROGRAM_INBOX:
            return self._program_inbox(caller, run, name, arguments)
        tool = BUILT_IN[name]
        problem = tool.problem(access(self.manifest, caller.role), arguments, program=True)
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        given = {key: value for key, value in arguments.items() if value is not None}
        if name in (NEEDS_YOU, DISMISS):
            return self._program_needs_you(caller, run, name, given)
        self._authorize(caller, None, "the history")
        state = self._program_state(caller, run)
        if name == HISTORY:
            limit = given.get("limit", HISTORY_LIMIT)
            entries = self._history(caller, state, limit, given.get("since"))
            return Returned(_bounded(name, [history_entry(entry) for entry in entries]))
        if name == CHANGES_SINCE:
            query, since = given["query"], given["since"]
            more = given.get("arguments", {})
            self._check_changes(caller, query, more)
            changes = self._changes_since(caller, query, more, since, state)
            # The run's own commits are never kept: a version it would name is its base's.
            for key in ("then", "now"):
                changes[key] = self._kept_version(run, changes[key])
            return Returned(changes)
        try:
            write, trailers, kept = self._undo(caller, given["commit"], state)
        except StoreError as error:
            if isinstance(error, GitFailed):
                raise
            return Raised(WRONG_ARGUMENTS, str(error))
        outcome = self._program_write(caller, run, REVERT_ACTION, write, trailers, kept)
        if isinstance(outcome, Raised):
            return outcome
        # The run's own commits are squashed into one when it ends, and never kept.
        commit = None if run.one_change else outcome.commit
        return Returned({"commit": commit, "files": outcome.files})

    def _program_needs_you(
        self, caller: Caller, run: _ProgramRun, name: str, given: dict[str, Any]
    ) -> Answer:
        """List what needs the caller, or dismiss an item of it. A dismissal acts at once,
        outside the program's change, as beginning a transaction does: a read-only run can't
        make one, a run kept as one change only before it changes data, and then changes
        none. Neither is a function of a caller who doesn't get it."""
        if not BUILT_IN[name].gets(self._access(caller)):
            return Raised(WRONG_ARGUMENTS, self._no_function(CLIQUET, name))
        if name == NEEDS_YOU:
            return Returned(self.needs_you(caller, limit=given.get("limit", NEEDS_YOU_LIMIT)))
        if run.ref is None:
            return Raised(DENIED, READ_ONLY_DISMISS)
        if run.one_change and run.calls:
            return Raised(DENIED, CHANGED_FIRST.format(name=DISMISS))
        found = self.dismiss(caller, given["key"])
        if run.one_change:
            # It took effect at once: the run is never run again, and changes no data after it.
            run.act(name)
        return Returned(found)

    def _program_effects(
        self, caller: Caller, run: _ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """List the effects the caller may see, or report one. A report acts at once, outside
        the program's change, as a dismissal does (`_program_needs_you`). Neither is a function
        of a caller who doesn't get it."""
        tool = BUILT_IN[name]
        usable = self._access(caller)
        if not tool.gets(usable):
            return Raised(WRONG_ARGUMENTS, self._no_function(CLIQUET, name))
        problem = tool.problem(usable, arguments, program=True)
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        given = {key: value for key, value in arguments.items() if value is not None}
        if name == EFFECTS:
            limit = given.get("limit", EFFECTS_LIMIT)
            return Returned(self.effects(caller, given.get("status"), limit))
        if run.ref is None:
            return Raised(DENIED, READ_ONLY_REPORT.format(name=name))
        if run.one_change and run.calls:
            return Raised(DENIED, CHANGED_FIRST.format(name=name))
        status = fx.DONE if name == EFFECT_DONE else fx.FAILED
        reported = self.report(
            caller,
            status,
            given.get(CLAIM_ID),
            given.get("key"),
            result=given.get("result"),
            reason=given.get("reason"),
        )
        if run.one_change:
            # It took effect at once: the run is never run again, and changes no data after it.
            run.act(name)
        return Returned(reported)

    def _program_inbox(
        self, caller: Caller, run: _ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """List the inbox's items the caller may handle, read one, or add one. An add acts at
        once, outside the program's change, as a dismissal does (`_program_needs_you`): a
        handler's change is kept on its own. None is a function of a caller who doesn't get
        it."""
        tool = BUILT_IN[name]
        usable = self._access(caller)
        if not tool.gets(usable):
            return Raised(WRONG_ARGUMENTS, self._no_function(CLIQUET, name))
        problem = tool.problem(usable, arguments, program=True)
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        given = {key: value for key, value in arguments.items() if value is not None}
        if name == INBOX:
            status = given.get("status", INBOX_STATUSES[0])
            limit = given.get("limit", INBOX_LIMIT)
            listed = self.inbox_list(caller, given.get("kind"), status, given.get("subject"), limit)
            return Returned(listed)
        if name == INBOX_ITEM:
            return Returned(self.inbox_item(caller, given["key"]))
        if run.ref is None:
            return Raised(DENIED, READ_ONLY_INBOX)
        if run.one_change and run.calls:
            return Raised(DENIED, CHANGED_FIRST.format(name=name))
        added = self.inbox_add_tool(caller, given, run.claims.agent, run.handling)
        if run.one_change:
            # It took effect at once: the run is never run again, and changes no data after it.
            run.act(name)
        return Returned(added)

    def _program_transaction(
        self, caller: Caller, run: _ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """Answer a program's call of a transaction's tool, as the tool answers. Listing a
        transaction's calls only reads. Beginning, committing and rolling one back act at once,
        outside the program's own change, so a run kept as one change may do it only before
        it changes data, and then changes none (`_ProgramRun.acted`)."""
        problem = BUILT_IN[name].problem(
            access(self.manifest, caller.role), arguments, program=True
        )
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        if name == TRANSACTION_CALLS:
            return Returned(self.transaction_calls(caller, arguments[TRANSACTION_ARGUMENT]))
        if run.ref is None:
            return Raised(DENIED, READ_ONLY.format(name=name))
        if run.transaction is not None:
            told = IN_ITS_TRANSACTION.format(transaction=run.transaction, name=name)
            return Raised(DENIED, told)
        if run.one_change and run.calls:
            return Raised(DENIED, CHANGED_FIRST.format(name=name))
        try:
            if name == BEGIN_TRANSACTION:
                record = self.begin_record(caller)
                run.act(name)
                return Returned({"transaction": record.id, DATA_VERSION: record.base})
            transaction = arguments[TRANSACTION_ARGUMENT]
            if name == ROLLBACK_TRANSACTION:
                self.rollback(caller, transaction)
                run.act(name)
                return Returned(None)
            # A commit refused because the data moved ends the transaction all the same.
            run.act(name)
            outcome = self.commit_transaction(caller, transaction, run.claims.agent)
        except StoreError as error:
            if isinstance(error, GitFailed):
                raise
            return Raised(WRONG_ARGUMENTS, str(error))
        if isinstance(outcome, Refusal):
            return Raised(REFUSED, outcome.message or str(outcome))
        committed: dict[str, Any] = {"commits": outcome.commits, "files": outcome.files}
        if outcome.commit is not None:
            committed[DATA_VERSION] = outcome.commit
        if outcome.effects is not None:
            committed["effects"] = outcome.effects
        return Returned(committed)

    def _program_write(
        self,
        caller: Caller,
        run: _ProgramRun,
        label: str,
        write: _Run,
        trailers: dict[str, str],
        arguments: dict[str, Any],
        claiming: _Claiming | None = None,
        completing: _Completing | None = None,
        asking: _Asking | None = None,
    ) -> Committed | Raised:
        """Run a write on a program's branch, holding the write lock only meanwhile, or in its
        transaction, as a call in it is made, and remember it as one of its calls if it changed
        the data. A refusal, or any write in a read-only run, is the exception the program
        gets."""
        if run.ref is None:
            return Raised(DENIED, READ_ONLY.format(name=label))
        if run.one_change and run.acted:
            acted = next((name for name in run.acted if name in _AT_ONCE), None)
            told = ACTED_FIRST if acted is None else DISMISSED_FIRST
            return Raised(DENIED, told.format(name=label, acted=acted))
        if run.transaction is not None:
            lines = {**trailers, **run.trailers}
            outcome = self._write(
                caller,
                label,
                write,
                lines,
                None,
                run.transaction,
                arguments,
                claiming=claiming,
                completing=completing,
                asking=asking,
            )
        else:
            with self._locked() as now:
                self._check_base(run)
                outcome = self._attempts(
                    caller,
                    label,
                    now,
                    write,
                    trailers,
                    None,
                    run.ref,
                    None,
                    claiming,
                    completing,
                    asking,
                )
        if isinstance(outcome, Refusal):
            return Raised(REFUSED, outcome.message or str(outcome))
        if outcome.commit is not None:
            run.calls.append({"action": label, "arguments": arguments})
            run.commits.append(outcome.commit)
            run.rely(outcome.relied, outcome.unheld)
            if run.one_change:
                # Asked for, and freed, once the run is kept. An undo of one of its own calls
                # takes back what that call asked for: the run never asks for it.
                run.asked += outcome.asked
                for key, commit in outcome.freed.items():
                    if commit in run.commits:
                        run.asked = [one for one in run.asked if one["key"] != key]
                    else:
                        run.freed[key] = commit
                # An undo of one of its own calls takes back what that call completes, which
                # nothing counted yet; of an earlier change, it reopens its items once kept.
                reverted = trailers.get(REVERTS)
                if reverted is not None and reverted in run.commits[:-1]:
                    run.uncomplete(reverted)
                elif reverted is not None:
                    run.reverted.append(reverted)
        run.answered += [key for key in outcome.answered if key not in run.answered]
        # A call that changed nothing completes its keys too, once the run ends.
        run.complete(outcome.completed, outcome.commit)
        return outcome

    def _program_claim(
        self, caller: Caller, run: _ProgramRun, name: str, arguments: dict[str, Any]
    ) -> Answer:
        """Take, renew or release a claim for a program, at once: claims outlive it. A take
        in a transaction ends with it. A run kept as one change can't release a claim its
        change relies on, as its change would then be kept with none."""
        if run.ref is None:
            return Raised(DENIED, READ_ONLY_CLAIMS.format(name=name))
        problem = BUILT_IN[name].problem(self._access(caller), arguments, program=True)
        if problem is not None:
            return Raised(WRONG_ARGUMENTS, problem)
        minutes, given = arguments.get("minutes"), arguments.get(CLAIM_ID)
        try:
            if name == TAKE_CLAIM:
                keys = arguments["keys"]
                known = run.claims.known(keys)
                record = None if known is None else self.claims.settled(known, self._now())
                if record is None or record.ended is not None:
                    record = self.take_claim(
                        caller,
                        keys,
                        minutes,
                        token_name=run.claims.agent,
                        request_id=run.claims.request_id,
                        transaction=run.transaction,
                    )
                if isinstance(record, cl.Record):
                    run.claims.add(record)
            elif name == RENEW_CLAIM:
                record = self.renew_claim(caller, given, minutes)
            else:
                record = self.release(caller, given, run.relied if run.one_change else ())
                # One the program was given and released is passed no more: its later calls
                # are told of a key it held as of any other free key.
                run.claims.given -= {record.id}
        except cl.ClaimEnded as error:
            return Raised(REFUSED, str(error))
        if isinstance(record, Refusal):
            return Raised(REFUSED, record.message or str(record))
        return Returned(claim_answer(record))

    def _access(self, caller: Caller) -> Access:
        """What the caller may use of the app: as their role, and as its owner if they are."""
        return access(self.manifest, caller.role, owner=self.is_owner(caller))

    def _keep(
        self,
        caller: Caller,
        run: _ProgramRun,
        ended: Finished,
        trailers: dict[str, str],
        runs: int,
    ) -> Executed | Refusal:
        """Keep a finished run's change as one commit on the commit it began from, under the
        claims its calls relied on. Raises `_DataMoved` if someone committed since, and is
        refused, keeping nothing, when a claim no longer holds the keys they relied on it for,
        or a claim the program didn't take holds a key they changed that nobody held.
        A run that acted at once changed nothing of its own: it leaves the data as it is now.

        The keys its calls complete count once it is kept, and so do those of a run that
        changed nothing, as long as it would not be refused: its work is done all the same.
        That run raises `_DataMoved` too, when it completes keys and someone committed since."""
        value, printed = ended.value, ended.printed
        acted = tuple(run.acted)
        # Only this run moves its branch: its last commit is read once, without the lock.
        tip = None if run.ref is None else self.store.head(run.ref)
        files = [] if tip is None else self.store.changed(run.base, tip)
        if tip is None or not files:
            if run.completed:
                with self._locked() as now:
                    # Never on a stale run: one whose data moved runs again, as any other.
                    self._check_base(run)
                    if self._run_lost(caller, run, now) is None:
                        self._complete(caller, run.completed, run.claims.passed, now, None)
            at = self.store.head() if acted else run.base
            version = data_version(at)
            effects = self._run_effects(run)
            return Executed(
                value, None, [], [], version, runs, acted=acted, printed=printed, **effects
            )
        calls = _kept_calls(run.calls)
        with self._locked() as now:
            self._check_base(run)
            lost = self._run_lost(caller, run, now)
            if lost is not None:
                return Refusal(
                    message=f"{lost} Nothing the program changed was kept: take a claim again, "
                    "then run it again."
                )
            refused = self._effects_refused(
                caller, run.asked, now, freed=run.freed, completed=run.completed
            ) or self._undo_refused(run.freed, now)
            if refused is not None:
                return refused
            self.store.check_clean()
            trailers = with_claims(trailers, list(run.relied))
            lines = {CODE: self._app_blob, **trailers, CALLS: calls_value(calls)}
            message = _message(EXECUTE_ACTION, caller, lines, run.completed, run.asked, run.freed)
            commit = self.store.squash(run.base, tip, message, caller.id, now)
            self.store.advance(commit, run.base)
            self.outbox.free(run.freed, now)
            for reverted in run.reverted:
                self._reopen_items(reverted, now)
            # Only once its change is kept. A stop before, or right after, leaves the keys to
            # drop as never completed: an item someone completes or the owner dismisses, never
            # work that looks done when it isn't.
            # First its effects, each claimed, then its state written: a stop before leaves
            # them waiting, settled from the commit's trailers. One it completes too is done.
            asked = self._ask(
                caller,
                commit,
                run.asked,
                now,
                run.claims.agent,
                run.claims.request_id,
                completed=run.completed,
            )
            self._complete(caller, run.completed, run.claims.passed, now, commit)
        effects = self._run_effects(run, asked)
        return Executed(value, commit, files, calls, commit, runs, printed=printed, **effects)

    def _run_effects(
        self, run: _ProgramRun, asked: list[dict[str, Any]] | None = None
    ) -> dict[str, Any]:
        """What a program's answer lists of its effects, as `Executed` takes them: `effects`,
        those it asked for, as `_ask` answered them, then those it was answered without
        asking, whose keys are `answered`. No `effects` in an app without effects."""
        if not self._effects:
            return {"effects": None}
        pending = run.pending()
        answered = [key for key in run.answered if key not in pending]
        listed = self._listed_effects(answered, self._now())
        return {
            "effects": [*(asked or []), *listed],
            "answered": tuple(one["key"] for one in listed),
        }

    def _run_lost(self, caller: Caller, run: _ProgramRun, now: datetime) -> str | None:
        """Why a program's run may no longer keep what it did (`_claims_lost`), under the
        claims it passed: None while it may."""
        if not run.relied and not run.unheld:
            return None
        return self._claims_lost(
            caller, run.relied, run.unheld, lambda claim: claim.id in run.claims.passed, now=now
        )

    def _check_base(self, run: _ProgramRun) -> None:
        """Raise `_DataMoved` if someone committed since a program's run began: never for a
        direct run, which reads the data as it is."""
        if not run.direct and self.store.head() != run.base:
            raise _DataMoved

    def _kept_version(self, run: _ProgramRun, commit: str | None) -> str | None:
        """A commit a program's run read, as a version that outlives it: `commit` itself when
        the data it began from holds it, else the version it began from, from which nothing
        the run changed is missed. A direct run's commits are kept as they are made, and a
        transaction's as long as it is."""
        if run.direct or commit is None or commit == run.base:
            return commit
        if run.base is not None and self.store.is_ancestor(commit, run.base):
            return commit
        return run.base

    def _program_state(self, caller: Caller, run: _ProgramRun) -> str | None:
        """The commit a program's run reads: its transaction's last, the data as it is for a
        direct run, its branch's last, or the one it began from."""
        if run.transaction is not None:
            return self._state(caller, run.transaction)
        if run.direct:
            return self.store.head()
        if run.ref is None:
            return run.base
        return self.store.head(run.ref) or run.base

    def _program_branch(self, base: str | None) -> str:
        """Make a branch for a program's run from `base`, and mark it live in this process.
        With no data yet, the branch is made by its first commit."""
        name = f"{_PROGRAMS}p-{int(self._now().timestamp())}-{secrets.token_hex(8)}"
        # Made before it is marked live: a sweep meanwhile spares it, named as begun now.
        if base is not None:
            self.store.branch(name, base)
        with _LIVE_LOCK:
            _LIVE.add((self.store.git_dir, name))
        return name

    def _end_program_branch(self, name: str) -> None:
        """Drop a program's branch: what it kept, its run kept on HEAD."""
        try:
            self.store.drop(name)
        finally:
            with _LIVE_LOCK:
                _LIVE.discard((self.store.git_dir, name))

    def _sweep_programs(self) -> None:
        """Drop the branches left by runs that stopped without dropping theirs, as when the
        process stopped: those not live in this process, and idle for `_PROGRAM_IDLE`."""
        now = self._now()
        with _LIVE_LOCK:
            live = {name for git_dir, name in _LIVE if git_dir == self.store.git_dir}
        for name, tip in self.store.tips(_PROGRAMS).items():
            found = _PROGRAM_REF.fullmatch(name)
            began = datetime.fromtimestamp(int(found[1]), UTC) if found else tip.time
            if name not in live and max(began, tip.time) + _PROGRAM_IDLE <= now:
                self.store.drop(name)

    # History

    def history(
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
        self._authorize(caller, None, "the history")
        return self._history(caller, self._state(caller, transaction), limit, since)

    def _history(
        self, caller: Caller, head: str | None, limit: int, since: str | None
    ) -> list[Entry]:
        """The caller's changes in `head`'s history, as `history` lists them."""
        then = None if since is None else self._then(since, head)[0]
        if head is None:
            return []
        return self.store.log(since=then, limit=limit, caller=self._whose(caller), ref=head)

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
        self._authorize(caller, None, "the history")
        self._check_changes(caller, query, arguments)
        return self._changes_since(
            caller, query, arguments, since, self._state(caller, transaction)
        )

    def _check_changes(self, caller: Caller, query: object, arguments: object) -> None:
        """Raise `InvalidArguments` or `Denied` unless `changes_since` may run `query` with
        `arguments` for the caller."""
        if not isinstance(query, str):
            raise InvalidArguments("query must be the name of one of your queries")
        if not isinstance(arguments, dict):
            raise InvalidArguments(f"arguments must be an object: the arguments of {query}")
        yours = list(access(self.manifest, caller.role).queries)
        if self.is_owner(caller) or not self.manifest["roles"]:
            self._check_query(caller, query)
        elif query not in yours:
            # The same answer for a query the app lacks and one the role may not use, so a
            # member isn't told which queries the app has.
            raise Denied(f"{query} is not one of your queries: {', '.join(yours) or 'none'}")

    def _changes_since(
        self,
        caller: Caller,
        query: str,
        arguments: dict[str, Any],
        since: str,
        head: str | None,
    ) -> dict[str, Any]:
        """What changed in a query's answer since `since`, in `head`'s history, as
        `changes_since` says, once `_check_changes` let the call through."""
        now = self._now()
        # The same claims, what needs the caller and effects on both sides: what changed is
        # the data's.
        seen = self._shown(caller, now, query, "queries")
        then, shown = self._then(since, head)
        current = self.store.read_declared(head, self._files)
        old = current if then == head else self.store.read_declared(then, self._files)
        added: list[Any] = []
        removed: list[Any] = []
        if old != current:
            # The old data first, so a failure there throws no work away. No state: the
            # worker keeps one snapshot of the data, which stays the current one.
            try:
                before = self.engine.query_json(caller, now, query, arguments, old, None, **seen)
            except (AppFailed, AppError, Refused) as error:
                if isinstance(error, AppFailed) and error.kind == NotRead.__name__:
                    raise  # the same on any data
                told = f"{query} can't run on the data of {shown}."
                raise OldData(f"{told} Ask about a later time or version.") from error
            answer = self.engine.query_json(caller, now, query, arguments, current, head, **seen)
            added, removed = _difference(before, answer)
        else:
            # The same data: the same answer. Run once, so bad arguments are still told.
            self.engine.query_json(caller, now, query, arguments, current, head, **seen)
        changes = {
            "query": query,
            "since": shown,
            "then": then,
            "now": head,
            "added": added,
            "removed": removed,
        }
        return _bounded(query, changes, changes=True)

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
            if head is not None and (since == head or self.store.is_ancestor(since, head)):
                return since, since
            raise InvalidArguments(
                f"since {since} is no version of this data. Pass a time, or the "
                f"{DATA_VERSION} of an answer from this app."
            )
        when = _parse_time(since)
        return (None if head is None else self.store.at(when, head)), when.isoformat()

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
        self._authorize(caller, None, "the history")
        run, trailers, arguments = self._undo(caller, commit, self._state(caller, transaction))
        return self._write(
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

    def _undo(
        self, caller: Caller, commit: str, head: str | None
    ) -> tuple[_Run, dict[str, str], dict[str, Any]]:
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
        self._authorize(caller, self._undo_roles(entry), f"undoing {entry.action or 'this change'}")
        parent = self.store.parent(entry.commit)
        before = self.store.read_declared(parent, self._files)
        after = self.store.read_declared(entry.commit, self._files)

        def run(files: dict[str, bytes], now: datetime) -> Changes | Refusal:
            if entry.freed:
                many = len(entry.freed) > 1
                told = UNDO_FREED.format(
                    keys=listed(entry.freed),
                    them="them" if many else "it",
                    they="they" if many else "it",
                )
                return Refusal(message=told)
            return self.engine.apply(
                caller, REVERT_ACTION, files, undo_files(files, before, after, entry.commit)
            )

        return run, {REVERTS: entry.commit}, {"commit": entry.commit}

    def _undo_roles(self, entry: Entry) -> list[str] | None:
        """The roles that may undo a change: those that may call its action, and for a kept
        program, every action it called that the app still has. Any role that writes for a
        change of Cliquet's own, or of an action the app no longer has. None for any role."""
        actions = [entry.action or ""]
        if entry.action == EXECUTE_ACTION and entry.calls:
            actions = [str(call.get("action")) for call in entry.calls]
        specs = [self._actions[name] for name in actions if name in self._actions]
        if not specs:
            return self._writer_roles()
        limited = [spec["roles"] for spec in specs if spec["roles"] is not None]
        if not limited:
            return None
        return [role for role in self.manifest["roles"] if all(role in r for r in limited)]

    def _whose(self, caller: Caller) -> str | None:
        """Whose changes the caller sees: their own, by their id as a commit's trailer
        holds it, or None, every one, for the owner."""
        return None if self.is_owner(caller) else trailer_value(caller.id)

    def _visible(
        self, caller: Caller, commit: str, head: str | None
    ) -> tuple[str, Entry | None] | None:
        """The full id of `commit` and its change to the data (None when it made none), if
        `head`'s history holds it and the caller may see it: any commit for the app's owner,
        one of their own changes for anyone else."""
        try:
            full = self.store.resolve(commit)
        except StoreError:
            return None
        if head is None or not self.store.is_ancestor(full, head):
            return None
        # Resolved once: `entry` reads the commit by its full id.
        entry = self.store.entry(full)
        whose = self._whose(caller)
        if whose is not None and (entry is None or entry.caller != whose):
            return None
        return full, entry

    # The write path

    def _write(
        self,
        caller: Caller,
        label: str,
        run: _Run,
        trailers: dict[str, str] | None = None,
        request_id: str | None = None,
        transaction: str | None = None,
        arguments: dict[str, Any] | None = None,
        remark: str | None = None,
        unchanged_since: str | None = None,
        agent: str | None = None,
        claiming: _Claiming | None = None,
        completing: _Completing | None = None,
        asking: _Asking | None = None,
    ) -> Outcome:
        trailers = {**(trailers or {}), **_trailers(request_id, remark, agent)}
        version = _version(unchanged_since)
        with self._locked() as now:
            if transaction is None:
                return self._attempts(
                    caller,
                    label,
                    now,
                    run,
                    trailers,
                    request_id,
                    "HEAD",
                    version,
                    claiming,
                    completing,
                    asking,
                )
            record = self.transactions.open(caller.id, transaction, now)
            trailers[TRANSACTION] = record.id
            ref = tx.ref(record.id)
            if asking is not None:
                # What the transaction's own calls asked for is asked once it is committed.
                asked, freed = self._branch_asked(record)
                asking.pending |= asked
                asking.freed |= freed
            outcome = self._attempts(
                caller,
                label,
                now,
                run,
                trailers,
                request_id,
                ref,
                version,
                claiming,
                completing,
                asking,
            )
            passed = () if completing is None else completing.passed
            self.transactions.called(record, outcome, label, arguments or {}, passed)
            return outcome

    def _attempts(
        self,
        caller: Caller,
        label: str,
        now: datetime,
        run: _Run,
        trailers: dict[str, str],
        request_id: str | None,
        ref: str,
        version: str | None,
        claiming: _Claiming | None = None,
        completing: _Completing | None = None,
        asking: _Asking | None = None,
    ) -> Outcome:
        """Run a write on `ref`, again if someone committed meanwhile. Expects the locks.

        Each attempt reads `ref` once: the request id is looked for in its history, the
        change runs on its data, and with a `version`, only if that is its version. So a
        write that runs again is checked again, against the commit it would then build on.

        With `claiming`, each attempt reads the live claims once, then refuses, before the
        change runs, a call on a key held by a claim it doesn't pass: by the keys its
        arguments make as sent, then, once it ran, as the action validated them.

        With `asking`, a call of an effect whose key, as sent, was asked already answers it
        without running: then, once it ran, as the action validated it (`_attempt`).
        """
        for attempt in range(1, _ATTEMPTS + 1):
            try:
                base = self.store.head(ref)
                answered = self._answered(caller, label, request_id, version, base)
                if answered is not None:
                    return answered
                key = None if asking is None else asking.sent_key()
                if asking is not None and key is not None and self._is_asked(asking, key):
                    return self._answered_effect(key, ref, now)
                live = None
                if claiming is not None:
                    keys = claiming.keys(claiming.arguments)
                    live = self.claims.live(now) if keys or claiming.given else None
                    refused = self._check_claims(caller, claiming, keys, live or [], now)
                    if refused is not None:
                        return refused
                return self._attempt(
                    caller, label, now, run, trailers, ref, base, claiming, live, completing, asking
                )
            except Moved:
                self.outbox.forget()
                # Someone committed outside Cliquet meanwhile. Actions have no other
                # effect than their commit, so running it again on the new state is safe.
                if attempt == _ATTEMPTS:
                    raise
        raise AssertionError("unreachable")

    def _answered(
        self,
        caller: Caller,
        label: str,
        request_id: str | None,
        version: str | None,
        base: str | None,
    ) -> Outcome | None:
        """What a write on `base` answers without running: the outcome of the request id it
        already made, or `CHANGED` when `base` isn't the version it was decided on."""
        if request_id is not None:
            done = self._already_done(caller, label, request_id, base)
            if done is not None:
                return done
        if version is not None and version != data_version(base):
            return Refusal(message=CHANGED)
        return None

    def _already_done(
        self, caller: Caller, label: str, request_id: str, base: str | None
    ) -> Committed | None:
        """The outcome of a call already committed under this request id, if any, in the
        history of `base`."""
        entry = self.store.find_request(request_id, base)
        if entry is None:
            return None
        own = entry.caller == trailer_value(caller.id)
        if entry.action != label or not own:
            # Who used it, and for what, is someone else's history.
            mine = own or self.is_owner(caller)
            how = f" by {entry.caller} for {entry.action} ({entry.commit[:7]})" if mine else ""
            raise InvalidArguments(
                f"{REQUEST_ID} {request_id!r} was already used{how}. Use a new id for a new call."
            )
        return Committed(entry.commit, entry.files, replayed=True)

    def _attempt(
        self,
        caller: Caller,
        label: str,
        now: datetime,
        run: _Run,
        trailers: dict[str, str],
        ref: str,
        base: str | None,
        claiming: _Claiming | None = None,
        live: list[cl.Record] | None = None,
        completing: _Completing | None = None,
        asking: _Asking | None = None,
    ) -> Outcome:
        """Run a write on the data of `base`, the commit `ref` points at, and commit it on
        `ref`. Raises `Moved` if `ref` moved meanwhile.

        With `claiming`, the keys the action's validated arguments make are checked against
        the `live` claims, read once for the attempt, before anything is kept: a commit made
        under claims carries their ids. With `completing`, its commit carries the keys it
        completes, which count at once on HEAD: elsewhere, once a program or a transaction
        keeps it. A call that changes nothing has no commit, yet completes its keys all the
        same on HEAD, and in a program kept as one change; in a transaction, it completes
        nothing, as nothing of it is kept.

        With `asking`, a call of an effect whose key, as validated, was asked already answers
        it, and nothing of its run is kept. One that changed no data is refused: no commit
        would carry it. Its commit carries the effect, which is asked at once on HEAD, with a
        claim for the caller: elsewhere, once a program or a transaction keeps it.

        An undo of a change that asked for effects is refused unless each is waiting or was
        reported failed (`_undo_refused`). Its commit frees their keys, at once on HEAD:
        elsewhere, once a program or a transaction keeps it."""
        if ref == "HEAD":
            # It finishes a write cut off after its commit, which leaves HEAD where it is.
            self.store.check_clean()
        # A transaction's branch is in git only: the files on disk are HEAD's.
        files = self.store.read_declared(base, self._files)
        try:
            result = run(files, now)
        except Refused as e:
            return Refusal(message=e.message)
        if isinstance(result, Refusal):
            return result
        relied: dict[str, list[str]] = {}
        unheld: list[str] = []
        if claiming is not None:
            if not claim_rules.validated_values_cover(
                result.keyed, claiming.keyed, claiming.arguments
            ):
                raise AppFailed(f"the engine gave no values for the arguments {label} claims")
            assert result.keyed is not None
            refused = claiming.unkeyed(result.keyed)
            if refused is not None:
                return refused
            keys = claiming.keys(result.keyed)
            if live is None and (keys or claiming.given):
                live = self.claims.live(now)
            refused = self._check_claims(caller, claiming, keys, live or [], now)
            if refused is not None:
                return refused
            relied, unheld = claiming.relied, claiming.unheld
            trailers = with_claims(trailers, list(relied))
        completed: list[str] = []
        if completing is not None:
            if completing.claimables and not claim_rules.validated_values_cover(
                result.keyed, completing.keyed, completing.arguments
            ):
                raise AppFailed(f"the engine gave no values for the arguments {label} completes")
            completed = completing.keys(result.keyed or {})
        asked: list[dict[str, Any]] = []
        if asking is not None:
            if not claim_rules.validated_values_cover(result.keyed, asking.keyed, asking.arguments):
                raise AppFailed(f"the engine gave no value for the argument {label}'s key is of")
            assert result.keyed is not None
            key = asking.key(result.keyed)
            if key is None:
                return Refusal(
                    message=f"{asking.argument} {cl.shown(result.keyed.get(asking.argument))} "
                    f"can't make the key of {label}: a key's value is "
                    f"{claim_rules.KEY_VALUE_TEXT}. Nothing was changed: give it in that form."
                )
            if self._is_asked(asking, key):
                return self._answered_effect(key, ref, now)
            if not result.files:
                return Refusal(message=NO_RECORD.format(name=label))
            # Recorded with its key's argument as validated, as its key is.
            arguments = {**asking.arguments, asking.argument: result.keyed[asking.argument]}
            asked = [{"key": key, "effect": asking.effect, "arguments": arguments}]
            if ref == "HEAD":
                refused = self._effects_refused(
                    caller, asked, now, claim=asking.claim, completed=completed
                )
                if refused is not None:
                    return refused
        if not result.files:
            # Nothing to commit, but the work is done: on HEAD it counts at once, and in a
            # program once its run ends. A transaction keeps nothing of it.
            if ref == "HEAD" and completing is not None:
                self._complete(caller, completed, completing.passed, now, None)
            done = completed if ref == "HEAD" or ref.startswith(_PROGRAMS) else []
            return Committed(None, [], result.result, completed=done)
        refused = _too_much_data(files, result.files)
        if refused is not None:
            return refused
        freed = {} if REVERTS not in trailers else self._freed_by(trailers[REVERTS])
        refused = self._undo_refused(freed, now)
        if refused is not None:
            return refused
        # An undo is stored as `revert`, and its trailer makes it read as `REVERT` again.
        stored = UNDO if REVERTS in trailers else label
        lines = {CODE: self._app_blob, **trailers}
        message = _message(stored, caller, lines, completed, asked, freed)
        commit = self.store.commit(base, result.files, message, caller.id, now, ref=ref)
        effects = None
        if ref == "HEAD":
            self.outbox.free(freed, now)
            if REVERTS in trailers:
                self._reopen_items(trailers[REVERTS], now)
            # Its effects first, then the keys it completes, as a program keeps them: one it
            # completes too is done. A call on its own, as from a screen, has no agent to
            # perform what it asks: each effect waits, for an agent to claim, but in the test
            # harness.
            if self._effects:
                agent, request = trailers.get(AGENT), trailers.get(REQUEST)
                claim = asking is not None and asking.claim
                effects = self._ask(
                    caller, commit, asked, now, agent, request, completed=completed, claim=claim
                )
            if completing is not None:
                self._complete(caller, completed, completing.passed, now, commit)
        return Committed(
            commit,
            list(result.files),
            result.result,
            relied=relied,
            unheld=unheld,
            completed=completed,
            asked=asked,
            freed=freed,
            effects=effects,
        )

    # Helpers

    @contextmanager
    def _locked(self) -> Generator[datetime]:
        """The app's write lock, in this process and across processes, and the time once it is
        held: a write is dated when it lands, since dated while it waited, it could land after
        a check made since that date."""
        with self._write_lock, self.store.write_lock():
            # What the history said of keys never asked may be stale once another write ran.
            self.outbox.forget()
            yield self._now()

    def _now(self) -> datetime:
        now = self._clock()
        if now.tzinfo is None:
            raise ValueError("the runtime's clock must return a timezone-aware datetime")
        return now

    def _authorize(self, caller: Caller, roles: list[str] | None, what: str) -> None:
        app_roles = self.manifest["roles"]
        if not app_roles:
            return
        if caller.role not in app_roles:
            raise Denied(f"{caller.role!r} is not a role of this app ({', '.join(app_roles)})")
        if roles is not None and caller.role not in roles:
            raise Denied(f"the role {caller.role!r} may not use {what}")

    def _writer_roles(self) -> list[str]:
        actions = self._actions.values()
        return [r for r in self.manifest["roles"] if any(r in a["roles"] for a in actions)]

    def _worker(self) -> Worker:
        if not isinstance(self.engine, Worker):
            raise TypeError("this needs the app's code in this process")
        return self.engine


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


class _Uploads:
    """The files one call takes, each once, the first time the call runs: a write that runs
    again gets the same."""

    def __init__(self, inputs: Mapping[str, Upload]) -> None:
        self._inputs = dict(inputs)
        self._taken: dict[str, Upload] = {}
        self._given: dict[str, Input] | None = None

    def take(self) -> dict[str, Input]:
        """The files, taken now if they weren't yet. Raises `Refused` for one that can't be
        had, or that is past `MAX_FILE_ARGUMENT`."""
        if self._given is None:
            given = {}
            for argument, upload in self._inputs.items():
                given[argument] = upload.take()
                self._taken[argument] = upload
                if len(given[argument].content) > MAX_FILE_ARGUMENT:
                    raise Refused(file_too_big("changed"))
            self._given = given
        return self._given

    def settle(self, outcome: Outcome | None) -> None:
        """Use the files up after a commit, and give them back after anything else."""
        used = isinstance(outcome, Committed) and outcome.commit is not None
        for upload in self._taken.values():
            if used:
                upload.use()
            else:
                upload.release()


def _too_much_data(files: dict[str, bytes], changes: dict[str, bytes | None]) -> Refusal | None:
    """The refusal of `changes` to the app's data `files`, when they would make it larger than
    an app keeps, and larger than it is.

    Only the files the app's declaration matches count. A migration also gets any other file
    left in the repository, but publish refuses a version that leaves one behind.
    """
    before = sum(len(content) for content in files.values())
    after = before + sum(
        (0 if content is None else len(content)) - len(files.get(name, b""))
        for name, content in changes.items()
    )
    sentence = data_problem("This change", before, after)
    if sentence is None:
        return None
    return Refusal(message=f"{sentence} Remove data before adding more.")


def _parse_time(since: object) -> datetime:
    """A caller's time: ISO 8601 with its zone. Raises `InvalidArguments` otherwise, saying
    that a version of the data does too.

    It is parsed here, so a caller's text never reaches git.
    """
    when = None
    if isinstance(since, str):
        with suppress(ValueError):
            when = datetime.fromisoformat(since)
    if when is None:
        raise InvalidArguments(
            "since must be a time in ISO 8601 with its zone, such as 2026-11-01T00:00:00+01:00, "
            f"or the {DATA_VERSION} of an answer from this app"
        )
    if when.tzinfo is None:
        raise InvalidArguments(
            "since must be a time with its zone, such as 2026-11-01T00:00:00+01:00 or "
            "2026-11-01T00:00:00Z"
        )
    return when


def history_entry(entry: Entry) -> dict[str, Any]:
    """A change as `history` answers it. `app` is the blob id of the app.py that checked
    it: kept in git, not useful to a caller. `claim` is there only for a change made under a
    claim, and `completed` for one that completed keys, so an app that declares no kind of
    claim answers as before claims were. The effects a change asked for, and those an undo
    freed, are `cliquet.effects`' to list, never the history's."""
    return {
        key: value
        for key, value in asdict(entry).items()
        if key not in ("app", "effects", "freed")
        and not (key in ("claim", "completed") and value is None)
    }


def _kept_calls(calls: list[dict[str, Any]]) -> list[dict[str, Any]]:
    """A program's calls as its history entry keeps them: each with its arguments while they
    fit in what an answer shows, as a transaction's are; once one call's don't, no later call
    keeps its own."""
    kept: list[dict[str, Any]] = []
    shown: list[str | None] = []
    for call in calls:
        text = tx.arguments_text(call["arguments"])
        fits = tx.fits(shown, text)
        shown.append(text if fits else None)
        kept.append({"action": call["action"], "arguments": call["arguments"] if fits else None})
    return kept


def data_version(commit: str | None) -> str:
    """The version of the data at `commit`, as a caller is given it: the commit's full id,
    or git's `NULL_ID` before the first. A caller's version is compared with it here, and never
    given to git."""
    return commit or NULL_ID


def _version(given: object) -> str | None:
    """A caller's `if_unchanged_since`, or None when there is none: left out, or empty,
    as a client may send an argument it has no value for. Raises `InvalidArguments` unless it
    has the form of a version."""
    if given is None or given == "":
        return None
    if not isinstance(given, str) or not FULL_ID.fullmatch(given):
        raise InvalidArguments(
            f"{UNCHANGED} must be the {DATA_VERSION} of a query's answer, a commit's id of 40 "
            "lower-case hexadecimal characters: call the query again and pass the one it gives"
        )
    return given


def _trailers(request_id: object, remark: object, agent: str | None) -> dict[str, str]:
    """The trailers a write keeps of what its caller sent: its request id, its remark and the
    agent that made it. Raises `InvalidArguments` for a request id or a remark of the wrong
    form."""
    trailers = {}
    if request_id is not None:
        if not isinstance(request_id, str) or not _REQUEST_ID.fullmatch(request_id):
            raise InvalidArguments(
                f"{REQUEST_ID} must be 1 to 200 letters, digits or . _ : / + = -"
            )
        trailers[REQUEST] = request_id
    kept = _remark(remark)
    if kept is not None:
        trailers[REMARK] = kept
    if agent:
        trailers[AGENT] = agent
    return trailers


@dataclass(frozen=True)
class _AppFiles:
    """What an app's files say of its claims, effects and inbox, as its live version's
    manifest reads them, with no app code: what `count_needs_you` and `role_work` read."""

    manifest: Mapping[str, Any]
    git_dir: Path
    # The actions that are effects, and the inbox's kinds by name, with their spec.
    effects: set[str]
    inbox: dict[str, Mapping[str, Any]]
    # The claimables by name, with their spec, and those whose keys a claim drops when it
    # ends: those some action completes, but an effect's.
    kinds: dict[str, Mapping[str, Any]]
    drops: frozenset[str]
    claims: cl.Claims

    def shown(self, every: bool, roles: Collection[str | None]) -> set[str]:
        """The claimables whose dropped items a caller sees (`_shown_claimables`)."""
        return _shown_claimables(self.drops, self.kinds, self.manifest["roles"], every, roles)

    def handled(self, every: bool, roles: Collection[str | None]) -> dict[str, Mapping[str, Any]]:
        """The inbox's kinds a caller handles: `every` one, or those one of `roles` does."""
        return {
            name: spec
            for name, spec in self.inbox.items()
            if every or set(roles) & {*spec["roles"]}
        }

    def needing_effects(
        self, every: bool, roles: Collection[str | None], now: datetime
    ) -> list[tuple[fx.State, str]]:
        """The effects a caller sees that need someone at `now` (`_needing`)."""
        # An effect is seen by its claimable's roles, as a dropped item.
        seen = _shown_claimables(self.effects, self.kinds, self.manifest["roles"], every, roles)
        states = fx.Outbox(self.git_dir).open(seen)
        return _needing(states, self.claims.holds, now)


def _app_files(manifest: Mapping[str, Any], data_dir: Path, git_dir: Path) -> _AppFiles | None:
    """What an app's files say of its claims, effects and inbox: those of its repository,
    `git_dir`, beside its data, in `data_dir`, as its live version's `manifest` reads them.
    None for an app whose actions complete nothing, with no effect and no inbox."""
    completes = frozenset(one for spec in manifest["actions"] for one in _completes(spec))
    effects = {spec["name"] for spec in manifest["actions"] if _effect_key(spec)}
    inbox = {spec["name"]: spec for spec in manifest.get("inbox", [])}
    if not completes and not effects and not inbox:
        return None

    @cache
    def transactions() -> tx.Transactions:
        # Only a claim taken in a transaction asks when it ended, so the store opens only then.
        return tx.Transactions(GitStore(data_dir), "")

    kinds = {one["name"]: one for one in manifest.get("claimables", [])}
    # An effect's claimable drops nothing: its outbox lists it (`Runtime._serve`).
    drops = completes - {name for name, kind in kinds.items() if kind.get("once")}
    claims = cl.Claims(git_dir, lambda one, at: transactions().ended_at(one, at), drops)
    return _AppFiles(manifest, git_dir, effects, inbox, kinds, drops, claims)


def count_needs_you(
    manifest: Mapping[str, Any],
    data_dir: Path,
    git_dir: Path,
    *,
    owner: bool,
    roles: Collection[str],
    now: datetime,
) -> int | None:
    """How many items what needs you has for the app's owner, or for a member holding `roles`,
    as `Runtime.needs_you_count` counts them, from the app's files alone: those of its
    repository, `git_dir`, beside its data, in `data_dir`, as its live version's `manifest`
    reads them. So it runs no app code, and starts nothing. None for an app whose actions
    complete nothing, with no effect and no inbox, which has no such list. It takes no lock and
    writes nothing."""
    app = _app_files(manifest, data_dir, git_dir)
    if app is None:
        return None
    every = owner or not manifest["roles"]
    claims = app.claims
    effects = app.needing_effects(every, roles, now)
    # An inbox item is seen by its kind's roles.
    items = _needing_items(
        ib.Inbox(git_dir), app.handled(every, roles), claims, now, _dropped(claims, now)
    )
    return _count(claims, app.shown(every, roles), now) + len(effects) + len(items)


def role_work(
    manifest: Mapping[str, Any],
    data_dir: Path,
    git_dir: Path,
    *,
    role: str | None,
    now: datetime,
) -> frozenset[str]:
    """The keys of the work a runner of `role` could take at `now`, read from the app's files
    alone as `count_needs_you` reads them: so it runs no app code, takes no lock and writes
    nothing. `role` is None only for an app that declares no roles, whose work is all of it;
    a role the app doesn't declare has none.

    The work is held by no live claim, and not dismissed by the owner: the inbox items
    waiting and due, at once rather than past their kind's wait, of the kinds `role` handles;
    the effects waiting, failed or ambiguous whose claimable `role` may claim; and the keys a
    claim dropped when it ended, neither completed nor dismissed since, of the claimables
    `role` may claim. Those dropped past the most an app keeps have no key, and aren't in it.
    """
    app = _app_files(manifest, data_dir, git_dir)
    if app is None:
        return frozenset()
    every = role is None and not manifest["roles"]
    roles = [role]
    claims = app.claims
    # Work from its first minute, not past its kind's wait as what needs you lists it.
    kinds = {name: {**spec, "wait_minutes": 0} for name, spec in app.handled(every, roles).items()}
    items = _needing_items(ib.Inbox(git_dir), kinds, claims, now, lambda _: False)
    effects = app.needing_effects(every, roles, now)
    pending = _unswept_drops(claims, now)[0]
    dropped = _dropped_items(claims.dropped, app.shown(every, roles), pending)
    held = {key for record in claims.live(now) for key in record.keys}
    keys = {item.key for item in items} | {state.key for state, _ in effects} | set(dropped)
    return frozenset(keys - held)


def _needing_items(
    inbox: ib.Inbox,
    kinds: Mapping[str, Mapping[str, Any]],
    claims: cl.Claims,
    now: datetime,
    dropped: Callable[[str], bool],
) -> list[ib.Item]:
    """The items of `kinds`, by name with their spec, that need someone at `now`: due,
    waiting longer than their kind's wait, held by no live claim, not dismissed, and not
    among those `dropped` lists, which a claim dropped and needs you lists as such."""
    held = {key for record in claims.live(now) for key in record.keys}
    return [
        item
        for name, spec in kinds.items()
        for item in inbox.waiting([name], now)
        if item.since <= now - timedelta(minutes=spec["wait_minutes"])
        and item.key not in held
        and not item.dismissed
        and not dropped(item.key)
    ]


def _dropped(claims: cl.Claims, now: datetime) -> Callable[[str], bool]:
    """Whether a key is among the items claims dropped at `now`, kept or not swept yet."""
    pending = {item.key for item in _unswept_drops(claims, now)[0]}
    return lambda key: key in pending or claims.dropped.has(key)


def _shown_claimables(
    completes: Collection[str],
    kinds: Mapping[str, Mapping[str, Any]],
    app_roles: Collection[str],
    every: bool,
    roles: Collection[str | None],
) -> set[str]:
    """The claimables whose dropped items a caller sees: of those the version `completes`,
    `every` one to the owner, else those one of their `roles` may claim, as `kinds` says."""
    if every:
        return set(completes)
    return {
        name
        for name in completes
        if any(role in _claimable_roles(kinds, name, app_roles) for role in roles)
    }


def _claimable_roles(
    kinds: Mapping[str, Mapping[str, Any]], name: str, app_roles: Collection[str]
) -> list[str]:
    """The roles that may claim the claimable `name`, as `kinds` declares it: every role of
    the app, `app_roles`, for one declared with no roles, and none for one not declared."""
    kind = kinds.get(name)
    if kind is None:
        return []
    roles = kind.get("roles")
    return list(app_roles if roles is None else roles)


def _count(claims: cl.Claims, shown: set[str], now: datetime) -> int:
    """How many items of the `shown` claimables need someone at `now`, with those not kept,
    opening none of them."""
    store = claims.dropped
    pending, counted = _unswept_drops(claims, now)
    new = {item.key for item in pending if item.claimable in shown and not store.has(item.key)}
    return store.count(shown) + len(new) + _not_kept(claims, shown, counted)


def _dropped_items(
    store: dr.Dropped, shown: set[str], pending: Iterable[dr.Item]
) -> dict[str, dr.Item]:
    """The items of the `shown` claimables that claims dropped, by key: those `store` keeps,
    and those `pending`, which the next sweep keeps (`_unswept_drops`), each with the earlier
    of its two times. Those past the most an app keeps have no key, and aren't in it."""
    found = {item.key: item for item in store.items(shown)}
    for item in pending:
        kept = found.get(item.key)
        if item.claimable in shown and (kept is None or item.since_time() < kept.since_time()):
            found[item.key] = item
    return found


def _unswept_drops(claims: cl.Claims, now: datetime) -> tuple[list[dr.Item], list[str]]:
    """What the claims that ended by `now` but aren't swept yet drop, as the next sweep keeps
    it: the items it keeps, a key kept already included, and the claimable of each it only
    counts, past the most an app keeps."""
    store = claims.dropped
    total = store.total()
    new: set[str] = set()
    kept: list[dr.Item] = []
    counted: list[str] = []
    for record in claims.ended_unswept(now):
        since = record.ended_at or record.until
        for key in record.dropped(claims.completes):
            claimable = dr.claimable_of(key)
            if claimable is None:
                continue
            item = dr.Item(key, claimable, record.ended or cl.EXPIRED, since)
            if key in new or store.has(key):
                kept.append(item)
            elif total >= claim_rules.MAX_DROPPED:
                counted.append(claimable)
            else:
                total += 1
                new.add(key)
                kept.append(item)
    return kept, counted


def _not_kept(claims: cl.Claims, shown: set[str], counted: list[str]) -> int:
    """How many items of the `shown` claimables were dropped and not kept, with those the
    next sweep only counts."""
    counts = claims.dropped.not_kept()
    return sum(counts.get(name, 0) for name in shown) + sum(1 for name in counted if name in shown)


def _completes_by_argument(spec: Mapping[str, Any]) -> dict[str, list[str]]:
    """An action's `completes`, as its manifest declares it: the claimables each of its
    arguments completes, by its name in the schema. Read with care: it comes from a sandbox."""
    completes = spec.get("completes")
    if not isinstance(completes, dict):
        return {}
    return {
        str(name): [one for one in claimables if isinstance(one, str)]
        for name, claimables in completes.items()
        if isinstance(claimables, list)
    }


def _needing(
    states: Iterable[fx.State], holds: fx.Holds, now: datetime
) -> list[tuple[fx.State, str]]:
    """The effects of `states` that need someone at `now`, each with its status: waiting,
    failed or ambiguous, and not dismissed since."""
    found = ((state, fx.status(state, holds, now)) for state in states)
    return [
        (state, status) for state, status in found if status in fx.NEEDING and not state.dismissed
    ]


def _effect_since(state: fx.State, status: str, claims: cl.Claims) -> datetime:
    """When an effect began to need someone: when it was asked, for one waiting, reported,
    for one failed, and for one ambiguous, when its claim ended."""
    if status == fx.WAITING:
        return datetime.fromisoformat(state.asked)
    if status == fx.FAILED:
        return datetime.fromisoformat(state.changed)
    record = None if state.claim is None else claims.records.load(state.claim)
    ended = None if record is None else record.ended_at or record.until
    return datetime.fromisoformat(ended or state.until or state.changed)


def _effect_began(state: fx.State, status: str, claims: cl.Claims) -> str:
    """When an effect's `status` began, to the second: for one that needs someone, as what
    needs you says it (`_effect_since`), else when it was claimed or reported done."""
    if status in fx.NEEDING:
        return _effect_since(state, status, claims).isoformat(timespec="seconds")
    return _second(state.changed)


def _branch_effects(
    entries: list[Entry],
) -> tuple[list[tuple[str, dict[str, Any]]], dict[str, str]]:
    """The effects a branch's commits, newest first as `GitStore.log` reads them, ask for,
    oldest first, each with the commit that asks for it, and the keys their undos free, each
    with the commit that asked for it. An undo of one of the branch's own commits takes back
    what it asked for: the branch neither asks for it nor frees it."""
    asked: dict[str, tuple[str, dict[str, Any]]] = {}
    freed: dict[str, str] = {}
    for entry in reversed(entries):
        for one in entry.effects or []:
            asked[one["key"]] = (entry.commit, one)
        for key in entry.freed or []:
            if key in asked and asked[key][0] == entry.reverts:
                del asked[key]
            elif entry.reverts is not None:
                freed[key] = entry.reverts
    return list(asked.values()), freed


def _newest_first(state: fx.State) -> tuple[float, str]:
    """How `effects` orders states: the newest asked first, then by key."""
    return (-datetime.fromisoformat(state.asked).timestamp(), state.key)


def _report(status: str, result: object, reason: object) -> tuple[Any, str | None]:
    """A report's result and reason, checked: a done one's result is JSON within
    `MAX_RESULT`, and a failed one's reason one line within `MAX_REASON`. Raises
    `InvalidArguments` otherwise."""
    if status == fx.DONE:
        if reason is not None:
            raise InvalidArguments("A done effect takes a result, not a reason.")
        try:
            size = len(json.dumps(result, ensure_ascii=False, separators=(",", ":")).encode())
        except (TypeError, ValueError) as error:
            raise InvalidArguments(
                "result must be plain JSON: objects, lists, text and numbers."
            ) from error
        if size > fx.MAX_RESULT:
            raise InvalidArguments(
                f"result is {size:,} bytes of JSON, past the {size_text(fx.MAX_RESULT)} an effect "
                "keeps: report what identifies what was done, such as a message's id."
            )
        return result, None
    if result is not None:
        raise InvalidArguments("A failed effect takes a reason, not a result.")
    text = reason.strip() if isinstance(reason, str) else ""
    if not text or len(text) > fx.MAX_REASON or not text.isprintable():
        raise InvalidArguments(
            f"reason must be one line of at most {fx.MAX_REASON} characters: why nothing went out."
        )
    return None, text


def _unclaimable_effect(
    key: str, state: fx.State | None, holds: fx.Holds, now: datetime
) -> Refusal | None:
    """Why an effect's key can't be claimed, as its `state` says at `now`: never asked, done,
    or ambiguous, which is never claimed again. None for one waiting or failed, and for one
    claimed, whose claim refuses it as held, or gives a program run again its own back."""
    status = None if state is None else fx.status(state, holds, now)
    if status is None or status == fx.FREED:
        told = "was never asked for, so it can't be claimed: a change that asks for it claims it"
    elif status == fx.DONE:
        told = "is done: it is never claimed again"
    elif status == fx.AMBIGUOUS:
        told = (
            "is ambiguous: its claim ended without a report, so it is never claimed again. Check "
            f"whether it was performed, then report it with {CLIQUET}.{EFFECT_DONE}(key=...) or "
            f"{CLIQUET}.{EFFECT_FAILED}(key=...)"
        )
    else:
        return None
    return Refusal(message=f"{key} {told}. Nothing was claimed.")


def _effect_key(spec: Mapping[str, Any]) -> str | None:
    """The argument an effect's key is made of, by its name in the schema, as its manifest
    declares it: None for an action that isn't an effect. Read with care: it comes from a
    sandbox."""
    effect = spec.get("effect")
    key = effect.get("key") if isinstance(effect, dict) else None
    return key if isinstance(key, str) and key else None


def _completes(spec: Mapping[str, Any]) -> list[str]:
    """The claimables an action completes, for any of its arguments."""
    return [one for claimables in _completes_by_argument(spec).values() for one in claimables]


def claim_ids(claims: object) -> frozenset[str]:
    """The ids of the claims given to a program or a call: none for None. Raises
    `InvalidArguments` for anything but a list of ids."""
    if claims is None:
        return frozenset()
    if not isinstance(claims, list) or not all(isinstance(one, str) and one for one in claims):
        raise InvalidArguments(
            f'{CLAIMS} must be a list of the ids {CLIQUET}.{TAKE_CLAIM} gave, such as ["c-…"].'
        )
    return frozenset(claims)


def with_claims(trailers: dict[str, str], claims: list[str]) -> dict[str, str]:
    """`trailers` with the `App-Claim` of a change made under `claims`, by their ids, in
    order: unchanged under none."""
    return {**trailers, CLAIM: ", ".join(claims)} if claims else trailers


def claim_answer(record: cl.Record) -> dict[str, Any]:
    """A claim as a program's call answers it: its id, its keys, and `until`, when it ends,
    or when it ended once it did, to the second."""
    until = record.ended_at if record.ended is not None and record.ended_at else record.until
    return {"claim": record.id, "keys": list(record.keys), "until": _second(until)}


def _second(moment: str) -> str:
    """A time Cliquet keeps, as an answer gives it: to the second."""
    return datetime.fromisoformat(moment).isoformat(timespec="seconds")


def _remark(remark: object) -> str | None:
    """A caller's remark as its commit keeps it, or None when there is none. Raises
    `InvalidArguments` unless it is one line of at most `MAX_REMARK` characters."""
    if remark is None:
        return None
    if not isinstance(remark, str):
        raise InvalidArguments(f"{REMARK_ARGUMENT} must be a string: one line on why")
    text = remark.strip()
    if len(text) > MAX_REMARK or not text.isprintable():
        raise InvalidArguments(
            f"{REMARK_ARGUMENT} must be one line of at most {MAX_REMARK} characters: say why "
            "the change is made, and leave the data out"
        )
    return text or None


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


def _bounded[T](query: str, data: T, *, changes: bool = False) -> T:
    """`data`, an answer of `query` or what changed in it, unless its JSON is past
    `MAX_QUERY_ANSWER`: then raise `TooLarge`."""
    size = json_length(data)
    if size > MAX_QUERY_ANSWER:
        raise TooLarge(query, size, changes=changes)
    return data


def _status(item: ib.Item, held: Collection[str]) -> str:
    """An item's status: claimed while it waits and a live claim of `held` holds it."""
    return "claimed" if item.status == ib.WAITING and item.key in held else item.status


def refusal_text(refusal: Refusal) -> str:
    """A refusal as one message: the action's own, then each invariant's problems."""
    parts = [refusal.message] if refusal.message else []
    for name, problems in refusal.invariants.items():
        found = "; ".join(problem.rstrip(".") for problem in problems)
        parts.append(f"Refused by {refusal.descriptions.get(name, name)}: {found}.")
    return " ".join(parts) or "Refused."


def _handler_failed(
    handler: str, item: ib.Item, error: Exception, keep: Callable[[str, str], object] | None
) -> str:
    """`HANDLER_FAILED` for an `error` of `handler` on `item`: the type of what the app's
    code raised, or the sentence of a fault in Cliquet's own words, or else of a fault of
    Cliquet's own, each with the id the server's log has the whole error under, which `keep`
    keeps for the app's owner, with its text and traceback."""
    if isinstance(error, (SafeError, Refused, Denied)):
        return HANDLER_FAILED.format(handler=handler, why=str(error).rstrip().rstrip("."))
    text = f"{handler} failed on the inbox item {item.key}: {described(error)[1]}"
    if isinstance(error, AppFailed | AppError):
        error_id = report(error, text)
        kind = error.kind if isinstance(error, AppFailed) else None
        what = "its code failed" if kind is None else f"its code raised {with_article(kind)}"
    else:
        error_id = report_unexpected(error, text)
        what = "Cliquet failed"
    if keep is not None:
        keep(error_id, f"{text}\n\n{''.join(traceback.format_exception(error))}")
    return HANDLER_FAILED.format(handler=handler, why=f"{what}, logged as error {error_id}")


def inbox_files(files: object) -> dict[str, bytes]:
    """An item's files as `inbox_add` takes them, each name with its bytes in base64, decoded.
    Raises `InvalidArguments` for anything else."""
    if files is None:
        return {}
    told = 'files must map each file\'s name to its bytes in base64, such as {"a.pdf": "JVBE…"}.'
    if not isinstance(files, dict) or not all(
        isinstance(name, str) and isinstance(content, str) for name, content in files.items()
    ):
        raise InvalidArguments(told)
    try:
        return {name: base64.b64decode(content, validate=True) for name, content in files.items()}
    except binascii.Error:
        raise InvalidArguments(told) from None


def _blob_id(content: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()


def _message(
    label: str,
    caller: Caller,
    trailers: dict[str, str],
    completed: Collection[str] = (),
    asked: Collection[dict[str, Any]] = (),
    freed: Collection[str] = (),
) -> str:
    """A commit's message: its label, then its trailers, with an `App-Completed` for each key
    it completes, an `App-Effect` for each effect it asks for, and an `App-Effect-Freed` for
    each key it frees."""
    lines = {ACTION: label, CALLER: caller.id}
    if caller.role is not None:
        lines[ROLE] = caller.role
    lines.update(trailers)
    pairs = [
        *lines.items(),
        *((COMPLETED, key) for key in completed),
        *((EFFECT, effect_value(one["key"], one["effect"], one["arguments"])) for one in asked),
        *((EFFECT_FREED, freed_value(key)) for key in freed),
    ]
    body = "\n".join(f"{k}: {trailer_value(v)}" for k, v in pairs)
    return f"{label}\n\n{body}\n"
