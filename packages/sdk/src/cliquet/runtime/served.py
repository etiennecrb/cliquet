"""The app a runtime serves: the version of it that runs, its data and what Cliquet keeps beside
it, the clock and the write lock. Every part of the runtime shares it."""

import hashlib
import threading
from collections.abc import Callable, Generator
from contextlib import contextmanager
from datetime import UTC, datetime, tzinfo
from enum import Enum
from pathlib import Path
from zoneinfo import ZoneInfo

from cliquet import claims as cl
from cliquet import effects as fx
from cliquet import inbox as ib
from cliquet import transactions as tx
from cliquet.context import Caller
from cliquet.errors import Denied, SafeError
from cliquet.outcomes import Engine
from cliquet.store import GitStore
from cliquet.tools import Access, access
from cliquet.worker import Worker

from .declared import Declared


class Everyone(Enum):
    """The owner of a runtime where every caller is the owner: pass `EVERYONE` as `owner`."""

    EVERYONE = "everyone"


# For a runtime with one person behind it, who owns the app: `cliquet serve`, a preview and
# the test harness. Never for a live app, where the owner's rights would be every member's.
EVERYONE = Everyone.EVERYONE


class Replaced(SafeError):
    """The app was published again since the version a runtime serves, whose code changes the
    data no more: the new version may keep it in another form, or under other rules."""

    passes = True


class Deleted(SafeError):
    """The app was deleted while a call ran, which then failed for want of its files."""


class ServedApp:
    """The app one runtime serves.

    It stays the same object while versions come and go: `serve` changes it in place, under the
    write lock. So a part reads what it needs from it at each call, and never keeps a store or an
    engine of its own: a write that waited for the lock while a version came runs on the new one.
    """

    def __init__(
        self,
        file: Path,
        store: GitStore,
        engine: Engine,
        *,
        clock: Callable[[], datetime] | None = None,
        owner: str | Everyone | None = None,
        code_at: str | None = None,
    ) -> None:
        self.file, self.store, self.owner = file, store, owner
        self.clock = clock or (lambda: datetime.now().astimezone())
        self.write_lock = threading.Lock()
        self.serve(engine, code_at)

    def serve(self, engine: Engine, code_at: str | None = None) -> None:
        """Take the version of the app that `engine` runs: its manifest, and `app.py` as it is
        now, or at the commit `code_at`."""
        self.engine: Engine = engine
        self.manifest = engine.manifest
        self.declared = Declared.of(self.manifest)
        # The git blob id of app.py: which rules checked each commit.
        self.code = _blob_id(self.file.read_bytes()) if code_at is None else self._code_of(code_at)
        # Whether it was read from a commit: only then does a change check that its own holds it.
        self._committed = code_at is not None
        # The app's own zone, as a query's `ctx.now` is in.
        zone = self.manifest.get("timezone") or "UTC"
        self.zone: tzinfo = UTC if zone == "UTC" else ZoneInfo(zone)
        git_dir = self.store.git_dir
        self.transactions = tx.Transactions(self.store, self.code)
        # A claim taken in a transaction ends with it.
        self.claims = cl.Claims(git_dir, self.transactions.ended_at, self.declared.drops)
        self.outbox = fx.Outbox(git_dir)
        self.inbox = ib.Inbox(git_dir)

    def _code_of(self, commit: str | None) -> str:
        """The git blob id of `app.py` at a commit, empty when it has none."""
        path = self.file.relative_to(self.store.root.resolve()).as_posix()
        return self.store.blob_at(commit, path) or ""

    def check_base(self, head: str | None) -> None:
        """Raise `Replaced` when `head`, the commit a change is about to build on, holds other
        code than the version served: the app was published again. Only a runtime told which
        commit its code is of can tell: any other may run code nobody committed."""
        if self._committed and self._code_of(head) != self.code:
            raise Replaced("the app was published again before this could be done")

    @contextmanager
    def until_deleted(self) -> Generator[None]:
        """Raise `Deleted` in place of what fails in the block, once the app is deleted: a call
        then fails in as many ways as it reads and writes files, and its app isn't to blame."""
        try:
            yield
        except Exception as error:
            if self.store.exists():
                raise
            raise Deleted("the app was deleted") from error

    def is_owner(self, caller: Caller) -> bool:
        """Whether the caller is the app's owner: the person whose app it is, never a role."""
        return self.owner is EVERYONE or caller.id == self.owner

    def access(self, caller: Caller) -> Access:
        """What the caller may use of the app: as their role, and as its owner if they are."""
        return access(self.manifest, caller.role, owner=self.is_owner(caller))

    def authorize(self, caller: Caller, roles: list[str] | None, what: str) -> None:
        """Raise `Denied` unless the caller's role is one of the app's and among `roles`, those
        that may use `what`: None for whoever has a role."""
        app_roles = self.manifest["roles"]
        if not app_roles:
            return
        if caller.role not in app_roles:
            raise Denied(f"{caller.role!r} is not a role of this app ({', '.join(app_roles)})")
        if roles is not None and caller.role not in roles:
            raise Denied(f"the role {caller.role!r} may not use {what}")

    def writer_roles(self) -> list[str]:
        """The roles that may call an action."""
        actions = self.declared.actions.values()
        return [r for r in self.manifest["roles"] if any(r in a["roles"] for a in actions)]

    def state(self, caller: Caller, transaction: str | None) -> str | None:
        """The commit a read sees: HEAD's, or the tip of the caller's open transaction. None
        when there is no data yet."""
        if transaction is None:
            return self.store.head()
        return self.transactions.read_tip(caller.id, transaction, self.now())

    def files(self, commit: str | None) -> dict[str, bytes]:
        """The data files this version of the app declares, as `commit` holds them."""
        return self.store.read_declared(commit, self.declared.files)

    def zoned(self, moment: datetime) -> str:
        """A time as an answer gives it: in the app's zone, to the second."""
        return moment.astimezone(self.zone).isoformat(timespec="seconds")

    def worker(self) -> Worker:
        """The engine, for what needs the app's code in this process."""
        if not isinstance(self.engine, Worker):
            raise TypeError("this needs the app's code in this process")
        return self.engine

    def now(self) -> datetime:
        """The time by the app's clock, with its zone."""
        now = self.clock()
        if now.tzinfo is None:
            raise ValueError("the runtime's clock must return a timezone-aware datetime")
        return now

    @contextmanager
    def locked(self) -> Generator[datetime]:
        """The app's write lock, in this process and across processes, and the time once it is
        held: a write is dated when it lands, since dated while it waited, it could land after
        a check made since that date."""
        with self.write_lock, self.store.write_lock():
            # What the history said of keys never asked may be stale once another write ran.
            self.outbox.forget()
            yield self.now()


def _blob_id(content: bytes) -> str:
    return hashlib.sha1(b"blob %d\0" % len(content) + content, usedforsecurity=False).hexdigest()
