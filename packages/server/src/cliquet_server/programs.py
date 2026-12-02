"""Where an agent's program runs: in its caller's own sandbox, as its time.

An app's code runs in its owner's sandbox, and a program in its caller's, whoever they are:
a person who owns no app gets a sandbox the first time they run one, with no app in it, only
the interpreter. The program's own run counts as its caller's sandbox time, and each action
it calls as its owner's, as any call of the app's does.
"""

from collections.abc import Callable

from cliquet.execution import Answer, Call, Ended, Program
from cliquet_server.apps import Apps
from cliquet_server.executor import SandboxClient
from cliquet_server.interpreter import SandboxInterpreter


class CallerSandbox:
    """Runs each program in its person's own sandbox, counted as time that sandbox is busy,
    and refused once the month's sandbox time that holds it is used, and `grace` seconds past
    the person's own."""

    def __init__(self, apps: Apps, grace: float = 0.0) -> None:
        self.apps, self.grace = apps, grace
        self.interpreter = SandboxInterpreter(self)

    def sandbox(self, owner: str) -> SandboxClient:
        """The sandbox of `owner`, the person whose program runs: `SandboxStarting` while it
        is set up, as an app's first call is told to come back."""
        return self.apps.own_sandbox(owner)

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        """Run `program` in the sandbox of `person`: raises `OverBudget` when its month's
        time is used."""
        over = self.apps.over_budget(person, self.grace)
        if over is not None:
            raise over
        with self.apps.busy(person):
            return self.interpreter.run(person, program, answer)
