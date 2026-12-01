"""Where an agent's program runs: in its caller's own sandbox, as its time.

An app's code runs in its owner's sandbox, and a program in its caller's. Until members get a
sandbox of their own, a program runs only where both are the same: for the app's owner, and
on the local executor, whose one sandbox serves everyone. Anyone else isn't offered programs.
"""

from collections.abc import Callable

from cliquet.execution import Answer, Call, Ended, Interpreter, Program
from cliquet_server.apps import Apps
from cliquet_server.executor import LocalExecutor
from cliquet_server.interpreter import SandboxInterpreter

MEMBERS_NOT_YET = (
    "Programs run in their caller's own sandbox, which members don't have on this server yet, "
    "so this one didn't run. Call the app's tools one at a time instead."
)
"""Why a member's program doesn't run where members have no sandbox yet."""


class CallerSandbox:
    """Runs each program in its person's own sandbox, counted as time that sandbox is busy,
    and refused once the month's sandbox time that holds it is used."""

    def __init__(self, apps: Apps) -> None:
        self.apps = apps
        self.interpreter = SandboxInterpreter(apps.executor)

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        """Run `program` in the sandbox of `person`: raises `OverBudget` when its month's
        time is used."""
        over = self.apps.over_budget(person)
        if over is not None:
            raise over
        with self.apps.busy(person):
            return self.interpreter.run(person, program, answer)


def interpreter_for(apps: Apps, owner: str, caller: str) -> Interpreter | None:
    """What runs the programs `caller` sends to `owner`'s app: in the caller's sandbox, when
    it is the app's. None when it isn't: the caller has no sandbox of their own yet, so their
    server has no `app_execute`."""
    if caller == owner or isinstance(apps.executor, LocalExecutor):
        return CallerSandbox(apps)
    return None
