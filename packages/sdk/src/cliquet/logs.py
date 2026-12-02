"""Where Cliquet's log goes: Python's `logging`, never a print. Each command that runs
Cliquet sends its records to stderr with `log_to_stderr`."""

import logging
import os
import sys
from collections.abc import Generator
from contextlib import contextmanager
from typing import TextIO


class _Stderr(logging.StreamHandler):
    """Writes each record to `sys.stderr` as it is when the record comes, which a test or a
    worker may have replaced."""

    def emit(self, record: logging.LogRecord) -> None:
        """Write the record to the current stderr."""
        self.stream = sys.stderr
        super().emit(record)


def log_to_stderr(names: tuple[str, ...], form: str = "%(message)s") -> None:
    """Send the records of the loggers `names`, from INFO up, to stderr as `form` says. One
    handler per logger, however often it is called, in the form of the latest call: a process
    that runs both the SDK's command and the server's writes the server's prefix."""
    for name in names:
        logger = logging.getLogger(name)
        handler = next((h for h in logger.handlers if isinstance(h, _Stderr)), None)
        if handler is None:
            handler = _Stderr()
            logger.addHandler(handler)
        handler.setFormatter(logging.Formatter(form))
        logger.setLevel(logging.INFO)


@contextmanager
def answers_apart() -> Generator[TextIO]:
    """Keep standard output for the answers, written to the stream this gives, and send all
    else printed there, by the app's code or a library, at any level, to standard error."""
    with os.fdopen(os.dup(1), "w") as answers:
        os.dup2(2, 1)
        sys.stdout = sys.stderr
        yield answers
