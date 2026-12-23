"""The branches programs run on: one per run, dropped when the run ends."""

import logging
import re
import secrets
import threading
from collections.abc import Generator
from contextlib import contextmanager
from datetime import UTC, datetime, timedelta
from pathlib import Path

from cliquet.store import StoreError

from .served import ServedApp

_log = logging.getLogger(__name__)

# Where a program's run keeps its calls' commits: one branch per run, named by when it began.
PROGRAM_BRANCHES = "refs/app/programs/"
_NAME = re.compile(re.escape(PROGRAM_BRANCHES) + r"p-([0-9]{1,12})-[0-9a-f]{16}")
# How long a program's branch is kept after it began and after its last commit, unless its run
# is live in this process: past it, the run that left it is taken as stopped.
_IDLE = timedelta(hours=1)
# The branches of the runs live in this process, by their repository's git folder.
_LIVE: set[tuple[Path, str]] = set()
_LIVE_LOCK = threading.Lock()


class ProgramBranches:
    """The branches of one app's programs."""

    def __init__(self, app: ServedApp) -> None:
        self.app = app

    @contextmanager
    def opened(self, base: str | None) -> Generator[str]:
        """A branch for a program's run from `base`, live in this process until the run ends,
        then dropped: what the run kept is on HEAD. With no data yet, the branch is made by its
        first commit. One that can't be dropped is logged, never raised in place of what the run
        answers: the app may have moved since the write lock was let go. A later program's
        `sweep` drops it."""
        store = self.app.store
        name = f"{PROGRAM_BRANCHES}p-{int(self.app.now().timestamp())}-{secrets.token_hex(8)}"
        # Made before it is marked live: a sweep meanwhile spares it, named as begun now.
        if base is not None:
            store.branch(name, base)
        with _LIVE_LOCK:
            _LIVE.add((store.git_dir, name))
        try:
            yield name
        finally:
            try:
                store.drop(name)
            except (OSError, StoreError) as error:
                _log.warning("could not drop %s in %s: %s", name, store.git_dir, error)
            finally:
                with _LIVE_LOCK:
                    _LIVE.discard((store.git_dir, name))

    def sweep(self) -> None:
        """Drop the branches left by runs that stopped without dropping theirs, as when the
        process stopped: those not live in this process, and idle for `_IDLE`."""
        now, store = self.app.now(), self.app.store
        with _LIVE_LOCK:
            live = {name for git_dir, name in _LIVE if git_dir == store.git_dir}
        for name, tip in store.tips(PROGRAM_BRANCHES).items():
            found = _NAME.fullmatch(name)
            began = datetime.fromtimestamp(int(found[1]), UTC) if found else tip.time
            if name not in live and max(began, tip.time) + _IDLE <= now:
                store.drop(name)
