"""The notes of the moves under way, so that no stop leaves an app half moved.

A move to another account renames the app's folder before the database keeps its new rows. A
stop between the two leaves the folder at one address and the rows at the other, where someone
could make an app over the folder, or delete it with one of theirs. So a move writes a note
first, on the disk, and removes it once the rows are kept. A note still there is settled by
what the rows say: the app is at its new address, or its folder goes back to its old one.

The server settles every note as it starts, before it serves an app, and whatever is about to
make, publish, move or delete an app settles those of its address first. `Moves.settled` holds
a lock meanwhile that a move holds from before its note until after its rows, across every
process with the same data folder, so none settles a move that goes on in another.
"""

import contextlib
import fcntl
import logging
import os
from collections.abc import Callable, Generator
from pathlib import Path

from cliquet_server.db import Database, MoveRefused
from cliquet_server.repos import AppRepo, sync_folder

_log = logging.getLogger(__name__)

# An app's address: its owner's login and its name.
type Address = tuple[str, str]
# A move's old address, then its new one.
type Move = tuple[Address, Address]


class MoveUnsettled(MoveRefused):
    """An address that a move cut off left in a state the server can't settle by itself."""


class Moves:
    """The notes in `folder`, each an empty file named after its move, so that none is ever
    half written: `<login>.<name>.<new login>.<new name>`, as no login or name has a dot."""

    def __init__(
        self, folder: Path, database: Database, repo: Callable[[str, str], AppRepo]
    ) -> None:
        self.folder = folder
        self.database = database
        self.repo = repo

    @contextlib.contextmanager
    def settled(self, *addresses: tuple[str, str | None]) -> Generator[None]:
        """Settle the moves cut off from or to `addresses`, each an app's, or all of an owner's
        with None, then let no move begin or end in this block. Not reentrant: it waits for
        itself. Raises `MoveUnsettled` for one it can't settle, with nothing changed."""
        with self._held():
            for move in self._noted():
                if any(
                    (login, None) in addresses or (login, name) in addresses for login, name in move
                ):
                    self.settle(*move)
            yield

    def settle_all(self) -> list[Move]:
        """Settle every move cut off, as the server starts, and give those that were done. One
        it can't settle is logged, and never keeps the server from starting."""
        done = []
        with self._held():
            for move in self._noted():
                try:
                    if self.settle(*move):
                        done.append(move)
                except MoveUnsettled as unsettled:
                    _log.error(
                        "unexpected: %s Put the app's folder, whole, under %s, where its owner in "
                        "the database has it, and nothing at its other address. Then remove %s.",
                        unsettled,
                        self.repo(*move[0]).folder.parent.parent,
                        self.folder / _name(*move),
                    )
                except Exception:
                    _log.exception("unexpected: the move %s wasn't settled", _name(*move))
        return done

    def note(self, old: Address, new: Address) -> None:
        """Note a move, on the disk, before it touches a file. Expects the lock."""
        (self.folder / _name(old, new)).touch()
        sync_folder(self.folder)

    def settle(self, old: Address, new: Address) -> bool:
        """Settle a noted move by its rows, and answer whether it was done: else the folder is
        back at its old address. Expects the lock, and no transaction of the move's still
        open. Raises `MoveUnsettled`, with nothing changed, unless the rows and the folders are
        as a stop leaves them."""
        here, there = self.repo(*old), self.repo(*new)
        rows = self.database.app(*old) is not None, self.database.app(*new) is not None
        done = rows == (False, True) and there.exists()
        if rows == (True, False) and there.exists() and not os.path.lexists(here.folder):
            there.folder.rename(here.folder)
            sync_folder(here.folder.parent)
            sync_folder(there.folder.parent)
            _log.warning("the move %s was cut off: its files are back", _name(old, new))
        elif not done and not (rows == (True, False) and here.exists() and not there.exists()):
            raise MoveUnsettled(
                f"The move of {'/'.join(old)} to {'/'.join(new)} was cut off, and its files "
                "aren't where a stop leaves them, so none was touched: use another name, or ask "
                "whoever runs this server, whose log says what to do."
            )
        # On the disk too: a note that came back after a power cut would name addresses that
        # may be other apps' by then.
        (self.folder / _name(old, new)).unlink(missing_ok=True)
        sync_folder(self.folder)
        return done

    def _noted(self) -> list[Move]:
        """The moves noted. A file of another name isn't a note."""
        noted = []
        for one in sorted(self.folder.iterdir()):
            match one.name.split("."):
                case [login, name, to, new_name] if all((login, name, to, new_name)):
                    noted.append(((login, name), (to, new_name)))
        return noted

    @contextlib.contextmanager
    def _held(self) -> Generator[None]:
        """Hold the lock on the notes' folder, across this process's threads and every other
        process. A process that stops lets it go."""
        if not self.folder.is_dir():
            self.folder.mkdir(parents=True, exist_ok=True)
            sync_folder(self.folder.parent)
        handle = os.open(self.folder, os.O_RDONLY)
        try:
            fcntl.flock(handle, fcntl.LOCK_EX)
            yield
        finally:
            # Closing it frees the lock.
            os.close(handle)


def _name(old: Address, new: Address) -> str:
    return ".".join((*old, *new))
