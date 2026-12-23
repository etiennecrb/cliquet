"""What the server's threads share: a lock for each key."""

import threading
from collections.abc import Callable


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
