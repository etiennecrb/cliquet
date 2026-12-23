"""The calls under way in one sandbox, which wait while it is stopped or set up again."""

import contextlib
import threading
from collections.abc import Generator

from .errors import SandboxAway


class Traffic:
    """The calls under way in one sandbox, and the way to hold new ones back while it is
    stopped, or set up again."""

    def __init__(self) -> None:
        self._changed = threading.Condition()
        self._calls = 0
        self._held = False

    @property
    def held(self) -> bool:
        """Whether new calls are held back now."""
        return self._held

    @contextlib.contextmanager
    def call(self, patience: float, why: str) -> Generator[None]:
        """A call, which begins once the sandbox takes calls: `SandboxAway`, saying `why`, if
        it takes none for `patience` seconds."""
        with self._changed:
            if not self._changed.wait_for(lambda: not self._held, patience):
                raise SandboxAway(why)
            self._calls += 1
        try:
            yield
        finally:
            with self._changed:
                self._calls -= 1
                self._changed.notify_all()

    @contextlib.contextmanager
    def hold(self, patience: float) -> Generator[bool]:
        """Hold new calls back for the block, which starts once the calls under way have
        ended, or after `patience` seconds: it is told whether they all ended."""
        with self._changed:
            self._held = True
            idle = self._changed.wait_for(lambda: not self._calls, patience)
        try:
            yield idle
        finally:
            with self._changed:
                self._held = False
                self._changed.notify_all()
