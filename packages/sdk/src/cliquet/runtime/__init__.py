"""The runtime: the write path, queries and the history tools for one app.

Every write is a transaction. The change runs on a working copy of the data, every invariant runs
on the result, then the runtime commits it or refuses it. The app's code runs in an engine: the
SDK's `Worker` in this process, or the server's engine in a sandbox. The runtime relies on the
manifest, and otherwise only calls the engine.
"""

from cliquet.context import Caller
from cliquet.outcomes import Committed, InvalidArguments, Outcome, Refusal

from .answers import (
    CHANGED,
    GONE_RUN,
    LOST,
    LOST_RUN,
    Executed,
    NotKept,
    OldData,
    TooLarge,
    claim_answer,
    data_version,
    history_entry,
)
from .arrivals import Handling, inbox_files
from .core import Runtime
from .given import checked_limit
from .needs_you import count_needs_you, role_work
from .program_calls import A_REFERENCE, PROGRAM_BUILT_INS
from .program_run import NO_FILES
from .programs import KEPT_CHANGING
from .served import EVERYONE, Everyone, Replaced
from .writes import with_claims

__all__ = [
    "A_REFERENCE",
    "CHANGED",
    "EVERYONE",
    "GONE_RUN",
    "KEPT_CHANGING",
    "LOST",
    "LOST_RUN",
    "NO_FILES",
    "PROGRAM_BUILT_INS",
    "Caller",
    "Committed",
    "Everyone",
    "Executed",
    "Handling",
    "InvalidArguments",
    "NotKept",
    "OldData",
    "Outcome",
    "Refusal",
    "Replaced",
    "Runtime",
    "TooLarge",
    "checked_limit",
    "claim_answer",
    "count_needs_you",
    "data_version",
    "history_entry",
    "inbox_files",
    "role_work",
    "with_claims",
]
