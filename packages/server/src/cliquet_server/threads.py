"""What the server's threads share: a lock for each key, and a thread for what is done every so
often."""

import logging
import threading
from collections.abc import Callable

_log = logging.getLogger(__name__)


class KeyedLocks[K, L](dict[K, L]):
    """One lock for each key, such as an app: `locks[key]` makes it the first time, then gives
    the same one to every thread. None is dropped, as a thread may still wait for it."""

    def __init__(self, make: Callable[[], L]) -> None:
        super().__init__()
        self._make = make
        self._making = threading.Lock()

    def __missing__(self, key: K) -> L:
        with self._making:
            return self.setdefault(key, self._make())


class Repeated(threading.Thread):
    """A thread that takes a turn every `every` seconds, from `start` until `close`. `first`,
    if given, runs once as it starts, and the first turn right after it.

    A turn that fails is logged as `failed` says, and the next is taken all the same. One that
    `close` cuts off isn't: nothing is wrong with a server that stops.
    """

    def __init__(
        self,
        name: str,
        turn: Callable[[], None],
        *,
        every: float,
        failed: str,
        first: Callable[[], None] | None = None,
    ) -> None:
        super().__init__(name=name, daemon=True)
        self._turn, self._first = turn, first
        self._every, self._failed = every, failed
        self._closing = threading.Event()

    def run(self) -> None:
        """Take the turns, in the thread that `start` starts."""
        if self._first is not None:
            self._take(self._first)
            self._take(self._turn)
        while not self._closing.wait(self._every):
            self._take(self._turn)

    def close(self) -> None:
        """Take no more turns. One under way has 5 seconds to end, then goes on alone: a stop
        never waits longer for it."""
        self._closing.set()
        if self.is_alive():
            self.join(timeout=5)

    def _take(self, turn: Callable[[], None]) -> None:
        try:
            turn()
        except Exception:
            if not self._closing.is_set():
                _log.exception(self._failed)
