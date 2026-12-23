"""The apps' servers, one per app, role, caller and token, made when first asked for, with the
MCP sessions each one's own address serves."""

import contextlib
import time
from collections.abc import AsyncGenerator, Callable, Mapping
from dataclasses import dataclass
from functools import partial
from typing import Any

import anyio
import mcp_types as types
from anyio.abc import TaskGroup, TaskStatus
from mcp.server.streamable_http_manager import (
    DEFAULT_SESSION_IDLE_TIMEOUT,
    StreamableHTTPSessionManager,
)

from cliquet import tools
from cliquet.context import Caller
from cliquet.errors import new_error_id
from cliquet.mcp_server import AppServer, Hosting
from cliquet.roles import NoSuchRole
from cliquet_server import tokens
from cliquet_server.admission import Admission, OwnerBudget, app_key
from cliquet_server.app_bar import BAR, app_bar
from cliquet_server.app_errors import keeper
from cliquet_server.app_icon import app_icons
from cliquet_server.apps import Apps, Live
from cliquet_server.db import AppInfo, PersonInfo, TokenExpired
from cliquet_server.inputs import References
from cliquet_server.limiter import Limits
from cliquet_server.opened import NoRole, NotYours, Opened, ShareWaiting, UnknownRole, opening
from cliquet_server.programs import CallerSandbox
from cliquet_server.roles import NO_ROLE, caller_role, role_of
from cliquet_server.sandbox_time import PROGRAM_GRACE
from cliquet_server.settings import has_web_sign_in
from cliquet_server.token_words import token_giver

# What an error of an app kept before any tool was called names as its tool: a refusal of the
# token an agent connected with.
_CONNECT = "(connect)"

# The key of an app's server: the owner's login, the app's name, the role, the caller, and the
# API token the caller connected with, by its name and id, None for a sign-in. A token made
# again under the same name has a new id, so it never gets the old one's server.
_Key = tuple[str, str, str, str, tokens.ApiToken | None]
# How many of the sessions a publish ended are remembered, so their next request is told why.
# Each is remembered for the library's idle time: by then it would have ended anyway.
_ENDED_MOST = 4096
_ENDED_FOR = DEFAULT_SESSION_IDLE_TIMEOUT
# How long an entry stays with no request: twice a session's idle time. Both clocks start
# after the last request, so the library has ended an entry's sessions before it is dropped,
# and the drop ends no session a client could still use.
IDLE_FOR = 2 * DEFAULT_SESSION_IDLE_TIMEOUT


@dataclass(eq=False)
class _Served:
    """A running session manager at `key`, the scope of its task, and how many requests it
    is serving now. The count is the entry's own, so a new entry at the key starts at none."""

    key: _Key
    manager: StreamableHTTPSessionManager
    scope: anyio.CancelScope
    busy: int = 0


class NudgingServer(AppServer):
    """An app's server that calls `nudge` once each of its calls ends, whatever it answers,
    since one may have changed the app's work: added an item to its inbox, kept a change, or
    asked for an effect. Every way to call an app goes through one of these three: its own
    endpoint, the person's, its page's screens, its inbox page, and the console's undo."""

    def __init__(self, *args: Any, nudge: Callable[[], None], **kwargs: Any) -> None:
        super().__init__(*args, **kwargs)
        self._nudge = nudge

    def call(
        self,
        name: str,
        arguments: dict[str, Any],
        draws_screens: bool = False,
        *,
        advice: Callable[[str, str], str] | None = None,
        added: dict[str, Any] | None = None,
    ) -> types.CallToolResult:
        """`AppServer.call`, then the nudge."""
        try:
            return super().call(name, arguments, draws_screens, advice=advice, added=added)
        finally:
            self._nudge()

    def call_built_in(
        self,
        name: str,
        arguments: dict[str, Any],
        *,
        advice: Callable[[str, str], str] | None = None,
    ) -> types.CallToolResult:
        """`AppServer.call_built_in`, then the nudge."""
        try:
            return super().call_built_in(name, arguments, advice=advice)
        finally:
            self._nudge()

    def inbox_add_from_page(
        self, kind: str, subject: str, text: str, files: Mapping[str, bytes]
    ) -> dict[str, Any] | str:
        """`AppServer.inbox_add_from_page`, then the nudge."""
        try:
            return super().inbox_add_from_page(kind, subject, text, files)
        finally:
            self._nudge()


def _no_nudge(login: str, name: str) -> None:
    """Nudge nothing: a registry with no webhooks' calls to tell."""


class Registry:
    """The apps' servers and MCP endpoints, one per app, role, caller and token, made when
    first asked for, and dropped once their app changes or after `IDLE_FOR` unused. A change
    made through one keeps the token's name, and the app's code sees the token's id.

    No lock of the registry is held while an app starts, which can take minutes: a call
    waits for its own app, never for another's.
    """

    def __init__(
        self,
        apps: Apps,
        limits: Limits | None = None,
        nudge: Callable[[str, str], None] = _no_nudge,
    ) -> None:
        """`nudge` is told the app's login and name once each call of one of its servers
        ends, for its webhooks' calls (`NudgingServer`)."""
        self._apps = apps
        self._nudge = nudge
        self._programs = CallerSandbox(apps, PROGRAM_GRACE)
        settings = apps.settings
        # Whether the apps have web pages: only with web sign-in.
        self._pages = has_web_sign_in(settings)
        # The references to the files people upload for an action, for every app's servers,
        # with their upload pages, when the server has them.
        uploads = settings.base_url if self._pages else None
        self.inputs = References(settings.data_dir / "inputs", uploads)
        # Where the apps' icons are served, and the site's address: the server's own unless a
        # deployment sets it apart.
        self._base_url = apps.settings.base_url
        self._website_url = apps.settings.website_url
        # What limits the calls of the apps' MCP clients, each app on its own: none in tests
        # that don't ask for it.
        self.limits = limits
        self._group: TaskGroup | None = None
        # Guards the dictionaries, for a moment: never across an app's start.
        self._lock = anyio.Lock()
        # A manager serves the server stored at its key.
        self._servers: dict[_Key, AppServer] = {}
        self._managers: dict[_Key, _Served] = {}
        # When each key was last looked up or ended a request, on `monotonic`.
        self._used: dict[_Key, float] = {}
        # The sessions a publish ended, by key and session id, with when, on `monotonic`: the
        # oldest first, so a lookup tells a client why its session is gone.
        self._ended: dict[tuple[_Key, str], float] = {}
        # The clock of `_ended` and `_used`: a test can make time pass.
        self.monotonic: Callable[[], float] = time.monotonic

    @contextlib.asynccontextmanager
    async def running(self) -> AsyncGenerator[None]:
        """Run the session managers' tasks until the block ends."""
        async with anyio.create_task_group() as group:
            self._group = group
            try:
                yield
            finally:
                group.cancel_scope.cancel()

    def _sweep(self) -> None:
        """Drop the entries made from an app that isn't the one served now: published again,
        or forgotten, even after the entry was stored. Drop as well those with no request in
        flight that went `IDLE_FOR` unused. Call it with `self._lock` held.

        It is lazy: a publish drops nothing, and the next lookup of any app sweeps, so a
        session's next request finds its manager gone, and is told the app was published, or
        after an idle drop only that its session ended, as the library had already ended it."""
        now = self.monotonic()
        for key, server in list(self._servers.items()):
            served = self._apps.current(key[0], key[1])
            if served is None or served.runtime is not server.runtime:
                self._drop(key, published=True)
                continue
            found = self._managers.get(key)
            if (found is None or not found.busy) and now - self._used[key] >= IDLE_FOR:
                self._drop(key, published=False)

    def _drop(self, key: _Key, *, published: bool) -> None:
        """Drop the server and manager at `key`, ending its sessions. When `published`, the
        sessions are remembered as ended by a publish. Call it with `self._lock` held."""
        self._servers.pop(key, None)
        self._used.pop(key, None)
        found = self._managers.pop(key, None)
        if found is None:
            return
        if published:
            # Read before the cancel, which makes the manager forget its sessions. A library
            # that renamed it gives none: those sessions are then told only that they ended.
            sessions: dict[str, object] = getattr(found.manager, "_server_instances", {})
            now = self.monotonic()
            for session_id in sessions:
                self._ended[(key, session_id)] = now
            self._prune(now)
        found.scope.cancel()

    def _prune(self, now: float) -> None:
        """Forget the ended sessions past `_ENDED_FOR`, then the oldest over `_ENDED_MOST`."""
        ended = self._ended
        while ended:
            oldest = next(iter(ended))
            if now - ended[oldest] < _ENDED_FOR and len(ended) <= _ENDED_MOST:
                break
            del ended[oldest]

    def ended_by_publish(self, opened: Opened, who: str, session_id: str) -> bool:
        """Whether a publish ended the session `session_id` of `who` at the app `open_for`
        opened, in the last 30 minutes."""
        info = opened.live.info
        key = (info.login, info.name, opened.address, who, opened.agent)
        at = self._ended.get((key, session_id))
        return at is not None and self.monotonic() - at < _ENDED_FOR

    async def _serve(
        self,
        server: AppServer,
        *,
        task_status: TaskStatus[
            tuple[StreamableHTTPSessionManager, anyio.CancelScope]
        ] = anyio.TASK_STATUS_IGNORED,
    ) -> None:
        # An entry outlives its sessions: see `IDLE_FOR`.
        manager = StreamableHTTPSessionManager(
            app=server.server, session_idle_timeout=DEFAULT_SESSION_IDLE_TIMEOUT
        )
        with anyio.CancelScope() as scope:
            async with manager.run():
                task_status.started((manager, scope))
                await anyio.sleep_forever()

    async def app_server(
        self,
        login: str,
        name: str,
        role: str,
        who: str = "guest",
        agent: tokens.ApiToken | None = None,
    ) -> AppServer:
        """The app's MCP server for this role and caller, made if needed. `agent` is the API
        token the caller connected with: each change keeps its name, and the app sees its id."""
        key = (login, name, role, who, agent)
        async with self._lock:
            self._sweep()
            found = self._servers.get(key)
            if found is not None:
                self._used[key] = self.monotonic()
                return found
        live = await self._apps.started(login, name)
        async with self._lock:
            # Made by another call while this one waited for the app.
            found = self._servers.get(key)
            if found is not None:
                self._used[key] = self.monotonic()
                return found
            server = self._make(live, key)
            self._servers[key] = server
            self._used[key] = self.monotonic()
            return server

    def _make(self, live: Live, key: _Key) -> AppServer:
        """The MCP server of the live app for the role, the caller and the token of `key`."""
        login, name, role, who, agent = key
        token_id = None if agent is None else agent.id
        limited = agent is not None and agent.limited
        role_used = caller_role(live.runtime.manifest, role)
        caller = live.runtime.caller(who, role_used, token_id, limited=limited)
        # The errors of the app's code are kept for its owner, whoever the caller is.
        keep = keeper(self._apps, login, name)
        admission = Admission(self._apps, self.limits, live.info, caller, agent, keep)
        told = partial(admission.tell_over, tools.EXECUTE)
        programs = OwnerBudget(self._programs, self._apps, login, told, admission.tell_held)
        return NudgingServer(
            live.runtime,
            caller,
            live.instructions,
            agent=None if agent is None else agent.name,
            person=who,
            interpreter=programs,
            nudge=partial(self._nudge, login, name),
            hosting=Hosting(
                keep_error=keep,
                admit=admission.admit,
                limiter=self._apps.calls,
                icons=app_icons(live.info, self._base_url),
                website_url=self._website_url,
                files=self.inputs.for_app(login, name),
                upload_pages=self._pages,
                handlers_held=programs.handlers_held,
                # A token limited to a group is never the owner: its bar offers no Manage.
                screen_meta=partial(self._bar, live.info, role, who, owner=as_owner(agent)),
            ),
        )

    def _bar(
        self, info: AppInfo, role: str, who: str, server: AppServer, *, owner: bool = True
    ) -> dict[str, Any]:
        """The `_meta` of a screen the app's own address shows: the app's bar, for `who` as
        the token's one role, so it offers no other, and not as the `owner` for a token
        limited to a group. Read in a worker thread: the person's right to build, which
        Manage needs, as it is now."""
        person = self._apps.database.person_by_login(who)
        if person is None:
            return {}
        bar = app_bar(
            "assistant",
            self._base_url,
            person,
            info,
            server,
            role,
            [role],
            pages=self._pages,
            owner=owner,
        )
        return {BAR: bar}

    async def tell_expired(self, login: str, name: str, expired: TokenExpired) -> None:
        """Keep a refusal of an expired token at the app's address as an error of the app,
        once an hour per token, as a call over a limit is, so its owner sees that an agent of
        theirs, or a share's, still uses it. Only for a token limited to the app whose person
        still holds its role there, as `open_for` checks a live one: its owner made it for
        another place, or not at all, or no longer shares the app, otherwise."""
        role = next(
            (one.role for one in expired.limits or () if (one.login, one.name) == (login, name)),
            None,
        )
        if role is None or self.limits is None:
            return
        who = expired.person.login
        database = self._apps.database
        if not await anyio.to_thread.run_sync(database.may_use, who, login, name, role):
            return
        key = f"expired {app_key(login, name)} {expired.token.id}"
        if not self.limits.told.first(key):
            return
        giver = token_giver(self._apps.settings)
        made = f"from {giver}" if giver else f"made at {self._base_url}/tokens"
        told = (
            f"{who} with the token {expired.token.name!r} was refused at the app's address: "
            f"the token expired on {tokens.expiry(expired.at)}. If an agent still uses it, "
            f"give it a new token, {made}."
        )
        caller = Caller(who, role_of(role), expired.token.id)
        keep = keeper(self._apps, login, name)
        await anyio.to_thread.run_sync(keep, caller, _CONNECT, new_error_id(), told)

    async def manager(
        self, login: str, name: str, role: str, who: str, agent: tokens.ApiToken | None = None
    ) -> _Served:
        """The app's MCP session manager for this role, caller and token, made if
        needed: only ever for the server stored for that key, read under the same lock. It
        is held for one request, and kept until `left` is called with it."""
        key = (login, name, role, who, agent)
        while True:
            server = await self.app_server(login, name, role, who, agent)
            async with self._lock:
                if self._servers.get(key) is not server:
                    # Dropped while this call waited for the lock: get the one served now.
                    continue
                # A manager stored at the key serves that server: dropping one drops both.
                found = self._managers.get(key)
                if found is None:
                    if self._group is None:
                        raise RuntimeError("the registry is not running")
                    # Quick: it starts the manager's task, so two calls never make two managers.
                    manager, scope = await self._group.start(self._serve, server)
                    found = self._managers[key] = _Served(key, manager, scope)
                found.busy += 1
                return found

    def left(self, served: _Served) -> None:
        """A request `manager` held `served` for has ended: it counts as a use. With no await,
        so it needs no lock and runs even in a cancelled request."""
        served.busy -= 1
        if self._managers.get(served.key) is served:
            self._used[served.key] = self.monotonic()

    async def open_for(
        self,
        person: PersonInfo,
        login: str,
        name: str,
        role: str | None,
        *,
        only: bool = False,
        agent: tokens.ApiToken | None = None,
    ) -> Opened:
        """The app opened for the person as `role`, an address's role, or with no role named,
        the first role they hold, or with `only` the one they hold. `agent` names the token
        that acts, as `app_server` keeps it: one limited to a group holds only the roles the
        group gives, in the person's own apps too, and is never their owner. Every surface
        that opens an app asks here. Raises `Unopened`, and `AppStarting` while the app starts.

        A share that waits gives nothing, and an app the person may not open is missing.
        The database is called in threads, each call short, never on the event loop.
        """
        database = self._apps.database
        group = None if agent is None else agent.group
        may_open = partial(database.may_open, only_group=group)
        if not await anyio.to_thread.run_sync(may_open, person.login, login, name):
            if group is None:
                shares = await anyio.to_thread.run_sync(database.pending_shares, person.id)
                waiting = [one.role for one in shares if (one.login, one.name) == (login, name)]
                if waiting:
                    raise ShareWaiting(login, name, waiting)
            raise NotYours(f"there is no app {login}/{name}")
        with opening(self._apps.settings, person.login, login, name):
            live = await self._apps.started(login, name)
        held_roles = partial(self._apps.held_roles, only_group=group)
        held = await anyio.to_thread.run_sync(held_roles, person, live)
        roles = list(live.runtime.manifest["roles"])
        if role is None and roles:
            if not held or (only and len(held) > 1):
                raise NoRole(None, held)
            role = held[0]
        else:
            # A role named, or the one role of an app without roles, which the person must
            # still hold.
            named, role = role is not None, role or NO_ROLE
            may_use = await anyio.to_thread.run_sync(
                partial(database.may_use, only_group=group), person.login, login, name, role
            )
            if named:
                try:
                    caller_role(live.runtime.manifest, role)
                except NoSuchRole as error:
                    listed = str(error) if may_use else None
                    raise UnknownRole(role, roles, held, listed) from None
            if not may_use:
                raise NoRole(role if named else None, held)
        with opening(self._apps.settings, person.login, login, name, role, held):
            server = await self.app_server(login, name, role, person.login, agent)
        return Opened(live, role, held, server, agent)

    async def made_from(self, opened: Opened, person: PersonInfo) -> tuple[Live, list[str]]:
        """The app the opened server was made from, and the roles the person holds there: the
        app now live, if a publish just replaced the one the server was opened on. Raises
        `Unopened` when it can't be started any more, and `AppStarting` while it starts."""
        live = opened.live
        if live.runtime is opened.server.runtime:
            return live, opened.held
        login, name = live.info.login, live.info.name
        with opening(self._apps.settings, person.login, login, name):
            live = await self._apps.started(login, name)
        held = await anyio.to_thread.run_sync(self._apps.held_roles, person, live)
        return live, held

    async def opened_manager(self, opened: Opened, who: str) -> _Served:
        """The MCP session manager of an app `open_for` opened, held as `manager` holds it.
        Raises `Unopened` only if the app was published again meanwhile and changed."""
        info = opened.live.info
        settings = self._apps.settings
        with opening(settings, who, info.login, info.name, opened.address, opened.held):
            return await self.manager(info.login, info.name, opened.address, who, opened.agent)


def as_owner(agent: tokens.ApiToken | None) -> bool:
    """Whether the token a caller connected with may act as the owner of the person's own
    apps, as their bar's Manage does: any but one limited to a group."""
    return agent is None or agent.group is None
