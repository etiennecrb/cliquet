"""The sandboxes that run people's apps: where they come from, and the server's way to one.

`core` says what every executor does, and makes the one the settings ask for: `local` runs one
sandbox for everybody on this machine, `docker` a container for each owner, and `sprites` a Fly
Sprite, for one owner or for several. `client` speaks a sandbox's HTTP API, `answers` reads what
it says, and `errors` names the ways it fails.
"""

from .answers import (
    MAX_ERROR,
    Built,
    Picture,
    Scripted,
    cut,
    decoded,
    encoded,
    field,
    png_height,
)
from .client import SandboxClient, SandboxConnection, wait_until_healthy
from .core import Executor, make_executor, no_screenshots
from .errors import (
    BuildProblems,
    CaptureFailed,
    SandboxAway,
    SandboxError,
    SandboxFault,
    UnknownProgram,
    UnknownVersion,
    WrongShard,
)
from .local import LocalExecutor

__all__ = [
    "MAX_ERROR",
    "BuildProblems",
    "Built",
    "CaptureFailed",
    "Executor",
    "LocalExecutor",
    "Picture",
    "SandboxAway",
    "SandboxClient",
    "SandboxConnection",
    "SandboxError",
    "SandboxFault",
    "Scripted",
    "UnknownProgram",
    "UnknownVersion",
    "WrongShard",
    "cut",
    "decoded",
    "encoded",
    "field",
    "make_executor",
    "no_screenshots",
    "png_height",
    "wait_until_healthy",
]
