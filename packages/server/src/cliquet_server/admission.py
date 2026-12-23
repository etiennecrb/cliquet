"""What lets a call of an app through: counted for the app, within the month's sandbox time of
the app's owner, and of its caller for a program, which runs in their own sandbox."""

import contextlib
from collections.abc import AsyncGenerator, Callable

import anyio

from cliquet import tools
from cliquet.context import Caller
from cliquet.errors import new_error_id
from cliquet.execution import DENIED, Answer, Call, Ended, Interpreter, Program, Raised
from cliquet.mcp_server import KeepError
from cliquet_server import tokens
from cliquet_server.apps import SETTING_UP_TOLD, Apps, SandboxStarting
from cliquet_server.db import AppInfo
from cliquet_server.limiter import Limits, counted, why
from cliquet_server.sandbox_time import (
    GRACE_TOLD,
    HANDLER_HELD,
    PROGRAM_GRACE,
    OverBudget,
    call_runs_app_code,
    runs_app_code,
)


def app_key(login: str, name: str) -> str:
    """The key an app's calls are counted under, on its address and its pages alike."""
    return f"app {login}/{name}"


async def own_sandbox_refusal(apps: Apps, login: str) -> str | None:
    """Why the person can't run a program now, or None once their own sandbox is ready for it:
    it runs there, on their own month's time, and a little past it (`PROGRAM_GRACE`), to end a
    transaction or a claim. The sandbox is waited for here, holding no thread: the program's
    call then takes one only once it can run."""
    over = apps.over_budget(login, PROGRAM_GRACE)
    if over is not None:
        return over.told(True)
    try:
        await apps.own_sandbox_ready(login)
    except SandboxStarting:
        return SETTING_UP_TOLD
    return None


class Admission:
    """Lets the calls one caller makes at an app's own address through, or refuses one, and
    tells the app's owner of it with `keep`, which keeps an error of the app: each kind once
    an hour, and none without the server's `limits`."""

    def __init__(
        self,
        apps: Apps,
        limits: Limits | None,
        info: AppInfo,
        caller: Caller,
        agent: tokens.ApiToken | None,
        keep: KeepError,
    ) -> None:
        self.apps, self.limits, self.caller, self.keep = apps, limits, caller, keep
        self.login, self.name = info.login, info.name
        self.key = app_key(info.login, info.name)
        # Who calls, as the app's owner reads it among its errors.
        self.who = caller.id if agent is None else f"{caller.id} with the token {agent.name!r}"

    @contextlib.asynccontextmanager
    async def admit(self, tool: str) -> AsyncGenerator[str | None]:
        """Run the block as one call of `tool`, counted for the app whichever token calls,
        yielding None, or yield why it is refused: logged once a minute, and kept once an hour
        as an error of the app, so its owner sees that an agent of theirs, or a share's, is
        stuck in a loop.

        A call that runs in the owner's sandbox is refused first once the month's sandbox time
        that holds it is used (`tell_over`)."""
        over = self.apps.over_budget(self.login) if runs_app_code(tool) else None
        if over is not None:
            await anyio.to_thread.run_sync(self.tell_over, tool, over)
            yield over.told(self.caller.id == self.login)
            return
        if tool == tools.EXECUTE:
            # Past the caller's own time, `OwnerBudget` refuses the program's other calls.
            unready = await own_sandbox_refusal(self.apps, self.caller.id)
            if unready is not None:
                yield unready
                return
        with counted(self.limits, self.key, self.who) as refusal:
            if refusal is None:
                yield None
                return
        refused = why(refusal, f"{self.login}/{self.name}")
        if self._first_in_an_hour(self.key):
            told = (
                f"{self.who} hit a limit at the app's address, and calls over it are refused: "
                f"{refused} If an agent is stuck in a loop, stop it, or revoke its token."
            )
            await anyio.to_thread.run_sync(self.keep, self.caller, tool, new_error_id(), told)
        yield refused

    def tell_over(self, tool: str, over: OverBudget) -> None:
        """Keep a refusal past the owner's sandbox time as an error of the app, once an hour, so
        its owner sees why their agents stopped. The whole server's is no owner's to see."""
        if not over.server and self._first_in_an_hour(f"budget {self.key}"):
            said = f"{self.who} was refused at the app's address: {over}"
            self.keep(self.caller, tool, new_error_id(), said)

    def tell_held(self, item: str, over: OverBudget) -> None:
        """Keep a handler held past the owner's sandbox time as an error of the app, once an
        hour, so its owner sees why an item added, by a program or from the app's page, waits
        for an agent: nothing was refused. The whole server's is no owner's to see."""
        if not over.server and self._first_in_an_hour(f"held {self.key}"):
            said = f"{self.who} added {item}, and its kind's handler was held: {over}"
            self.keep(self.caller, tools.INBOX_ADD, new_error_id(), said)

    def _first_in_an_hour(self, key: str) -> bool:
        """Whether nothing was told under `key` in the last hour, now that this is."""
        return self.limits is not None and self.limits.told.first(key)


class OwnerBudget:
    """Runs an app's programs, and refuses each call one makes into the app's owner's sandbox
    once the month's sandbox time that holds it is used, as the call's tool was refused. A
    program admitted on the grace past its sender's own time has every such call refused.
    The program goes on, so it may still read the history, end a transaction and release
    a claim. An item it adds is kept, and its kind's handler held (`handlers_held`), which
    `told_held` tells the owner of, with the item's key, as `told` tells them of a refusal."""

    def __init__(
        self,
        programs: Interpreter,
        apps: Apps,
        login: str,
        told: Callable[[OverBudget], None],
        told_held: Callable[[str, OverBudget], None],
    ) -> None:
        self.programs, self.apps, self.login, self.told = programs, apps, login, told
        self.told_held = told_held

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        """Run `program` for `person`, answering each call with `answer` unless refused."""
        # Decided once, as it is admitted: a program that began with time left keeps going.
        graced = self.apps.over_budget(person) is not None

        def answered(call: Call) -> Answer:
            if call_runs_app_code(call):
                if graced:
                    return Raised(DENIED, GRACE_TOLD)
                over = self.apps.over_budget(self.login)
                if over is not None:
                    self.told(over)
                    return Raised(DENIED, over.told(person == self.login))
            return answer(call)

        return self.programs.run(person, program, answered)

    def handlers_held(self, person: str | None, item: str) -> str | None:
        """Why a kind's handler, which runs in the owner's sandbox, may not run now on the item
        of key `item` a program of `person`'s adds, or the app's page with None: `HANDLER_HELD`
        once the month's sandbox time of `person`'s, or of the owner's, is used, each read as
        `run` reads it. The owner is told of the handler held (`told_held`). Asked as the item
        is added, so a program that began with time left may find its sender's used by then."""
        if person is not None and self.apps.over_budget(person) is not None:
            return HANDLER_HELD
        over = self.apps.over_budget(self.login)
        if over is None:
            return None
        self.told_held(item, over)
        return HANDLER_HELD
