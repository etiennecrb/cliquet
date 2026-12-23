"""The ways a sandbox fails, or refuses what it was asked.

What `SandboxError` says may quote the app, so only its owner reads it. A `SandboxFault` is in
Cliquet's own words, for everybody.
"""

from cliquet.errors import SafeError


class SandboxError(Exception):
    """The sandbox failed, or could not be reached.

    Its text may quote what the sandbox answered or printed, which can come from the app's
    code: only the app's owner reads it. `SandboxFault` is the exception.

    `error_id` is the id an app's failed start is kept under for its owner, once it is.
    """

    error_id: str | None = None


class SandboxFault(SandboxError, SafeError):
    """The sandbox failed, said in Cliquet's own fixed words, such as "the sandbox can't be
    reached": every caller reads it."""


class SandboxAway(SandboxFault):
    """The sandbox can't be reached, or took too long: a call made again may work."""

    passes = True


class WrongShard(SandboxAway):
    """The sandbox answered that it is another shard than the one the call named: the server
    has its address for owners it placed elsewhere, or it was set up for another server."""


class OwnerGone(SandboxFault):
    """The owner's account was deleted while their sandbox was set up or woken: none is made
    for them again."""


class CaptureFailed(SandboxError):
    """A view was laid out, but the browser couldn't take its picture."""


class UnknownVersion(SandboxError):
    """The sandbox doesn't have this version. Put it again."""


class UnknownProgram(SandboxError):
    """The sandbox has no such program: it ended, was stopped, or the sandbox lost it."""


class TooManyPrograms(SandboxFault):
    """The sandbox runs as many programs at once as it may."""


class MissingWheels(SandboxError):
    """The sandbox lacks some of the wheels a version needs. Send them, then put it again."""

    def __init__(self, names: list[str]) -> None:
        self.names = names
        super().__init__(f"the sandbox lacks {len(names)} wheels")


class BuildProblems(SandboxError):
    """The version can't be built. `problems` says why, one sentence each.

    They may quote the app's code, as an error it raised on import: only the owner reads them.
    """

    def __init__(self, problems: list[str]) -> None:
        self.problems = problems
        super().__init__("\n".join(problems))
