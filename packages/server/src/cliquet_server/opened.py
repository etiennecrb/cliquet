"""An app opened for a person as a role, or why it can't be, which each surface says in its own
way: its page, the person's endpoint and the app's own address."""

import contextlib
import hashlib
import threading
import time
from collections.abc import Generator
from dataclasses import dataclass
from functools import cached_property

import mcp_types as types

from cliquet.errors import report, shown
from cliquet.mcp_server import AppServer
from cliquet.roles import NoSuchRole
from cliquet_server import tokens
from cliquet_server.app_errors import where_kept
from cliquet_server.apps import Live, UnknownApp
from cliquet_server.executor import SandboxError
from cliquet_server.roles import NO_ROLE, role_of
from cliquet_server.sandbox_time import OverBudget
from cliquet_server.settings import Settings


class Unopened(Exception):
    """Why a person can't open an app as a role: each surface answers it in its own way."""


class NotYours(Unopened):
    """The person may not open the app, or it isn't published: answered as a missing app."""


class ShareWaiting(NotYours):
    """A share of the app waits for the person to accept it. Only what Cliquet knows itself:
    the app's owner and name, and the roles shared. A surface that offers no way to accept
    it answers it as a missing app."""

    def __init__(self, login: str, name: str, roles: list[str]) -> None:
        super().__init__(f"{login}/{name} waits for you to accept it")
        self.login, self.name, self.roles = login, name, roles


class NoRole(Unopened):
    """The person doesn't hold `role`, which the app has, or, with no role named, holds none
    to pick. `held` is the roles they hold."""

    def __init__(self, role: str | None, held: list[str]) -> None:
        super().__init__(f"you don't hold the role {role}" if role else "you hold no role")
        self.role, self.held = role, held


class UnknownRole(Unopened):
    """The app has no role `role`, as an address names it. `roles` is the app's roles, None
    when a publish changed them meanwhile, and `held` the person's. `listed` names the app's
    roles, for a person who may read them: the owner, or a member whose role it dropped."""

    def __init__(
        self, role: str, roles: list[str] | None, held: list[str], listed: str | None
    ) -> None:
        super().__init__(listed or f"there is no role {role}")
        self.role, self.roles, self.held, self.listed = role, roles, held, listed


class NotStarted(Unopened):
    """The app can't be started: `why`, as the person may read it. `retry_after` is set when
    the month's sandbox time is used, to the seconds until it resets."""

    def __init__(self, why: str, retry_after: int | None = None) -> None:
        super().__init__(why)
        self.why, self.retry_after = why, retry_after


@dataclass(frozen=True)
class Opened:
    """An app opened for a person: its live version, the role in the address (`-` for an app
    without roles), the roles the person holds, and the server for that role."""

    live: Live
    address: str
    held: list[str]
    server: AppServer
    agent: tokens.ApiToken | None = None

    @property
    def role(self) -> str | None:
        """The role the person acts with: None in an app without roles."""
        return role_of(self.address)

    @property
    def app(self) -> str:
        """The app as the person's endpoint names it: owner/name."""
        return f"{self.live.info.login}/{self.live.info.name}"

    @cached_property
    def tools(self) -> dict[str, types.Tool]:
        """The role's tools, by name, as the app's own endpoint lists them: its views,
        `execute`, `screen_call` and maybe `ask_for_file`."""
        return {tool.name: tool for tool in self.server.tools}


@contextlib.contextmanager
def opening(
    settings: Settings,
    who: str,
    login: str,
    name: str,
    address: str = NO_ROLE,
    held: list[str] | None = None,
) -> Generator[None]:
    """Turn a failed start or a missing app into why the person can't open it, and a role
    the app no longer has, when it was published again while it was opened as `address`."""
    try:
        yield
    except UnknownApp:
        raise NotYours(f"there is no app {login}/{name}") from None
    except NoSuchRole as error:
        raise UnknownRole(address, None, held or [], str(error)) from None
    except SandboxError as error:
        wait = error.retry_after if isinstance(error, OverBudget) else None
        raise NotStarted(why_not_started(error, who, login, name, settings), wait) from None


def why_not_started(
    error: SandboxError, who: str, login: str, name: str, settings: Settings
) -> str:
    """Why `login`'s app `name` can't be started, as the person `who` may read it: in full
    for the app's owner. For anyone else, an id in place of any text from the app's code,
    such as its build problems: the one the failed start is kept under for the owner, or else
    one the server's log has. The month's sandbox time, used, is said as it is, and logged
    where it is counted."""
    if isinstance(error, OverBudget):
        return error.told(who == login)
    kept = error.error_id
    if kept is None:
        return shown(error, str(error), who == login, "", error_id=_logged(error, login, name))
    # Kept as the start failed: only the sentence that says where the owner reads it is new.
    return shown(
        error,
        str(error),
        who == login,
        "",
        error_id=kept,
        keep=lambda *_: where_kept(kept, settings),
    )


def cant_start(error: SandboxError, who: str, login: str, name: str, settings: Settings) -> str:
    """The sentence that says `login`'s app `name` can't be started, and why, as the person
    `who` may read it (`why_not_started`)."""
    return f"{login}/{name} can't be started: {why_not_started(error, who, login, name, settings)}"


# How long one failure to start keeps its id, and how many are kept.
_LOGGED_FOR = 600.0
_LOGGED_MOST = 256
_logged_ids: dict[tuple[str, str, str], tuple[str, float]] = {}
_logged_lock = threading.Lock()
_now = time.monotonic


def _logged(error: SandboxError, login: str, name: str) -> str:
    """The id an app's failure to start is logged under: logged once, with its traceback,
    and then the same id for ten minutes, however often it is met."""
    key = (login, name, hashlib.sha256(str(error).encode()).hexdigest())
    now = _now()
    with _logged_lock:
        found = _logged_ids.get(key)
        if found is not None and now - found[1] < _LOGGED_FOR:
            return found[0]
    error_id = report(error, f"{login}/{name} can't be started: {error}")
    with _logged_lock:
        _logged_ids.pop(key, None)
        _logged_ids[key] = (error_id, now)
        while len(_logged_ids) > _LOGGED_MOST:
            del _logged_ids[next(iter(_logged_ids))]
    return error_id
