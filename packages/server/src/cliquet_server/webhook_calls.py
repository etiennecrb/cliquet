"""Calling webhooks: the service that calls a runner's webhook when one role of an app has work.

It runs in the server's process, beside its other background work, and keeps its state in
memory. Every `EVERY` seconds it reads each webhook's app's work from its files, as what needs
you is read, so it runs no app code; an app is read again at once when it is nudged, after one
of its calls ends, as one may have added an item, kept a change or asked for an effect.

A webhook's call is due when a key of work appears that wasn't there at the last check, work a
lapsed claim left included, and again when a key still waiting passes each of `REMINDERS`
since it was first seen. Calls are merged: at most one per webhook every `MERGED`, and one in
flight at a time. A call that fails is tried again after each of `RETRIES`, under its delivery
id, then given up, and its owner is told, as of an app's other errors, at most once an hour per
webhook. After a start, everything present is new once.

All its state is changed on the event loop, between awaits: the files and the database are read
in threads, and the calls themselves are the only tasks it starts. A nudge comes from any
thread, and only wakes the loop.
"""

import asyncio
import contextlib
import json
import secrets
import threading
from collections import defaultdict
from collections.abc import AsyncGenerator
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial

import anyio
import httpx
from anyio.abc import TaskGroup

from cliquet.context import Caller
from cliquet.errors import new_error_id, report_unexpected
from cliquet.runtime import role_work
from cliquet_server.app_errors import WEBHOOK_TOOL, keeper
from cliquet_server.apps import Apps
from cliquet_server.arguments import Refusal as Refused
from cliquet_server.arguments import chosen_role
from cliquet_server.db import AppInfo, WebhookInfo
from cliquet_server.endpoints import why_not_started
from cliquet_server.executor import SandboxError
from cliquet_server.settings import Settings
from cliquet_server.webhooks import (
    TIMEOUT,
    Checked,
    Outcome,
    Refusal,
    Resolver,
    call,
    check_url,
    signed_headers,
    system_resolve,
    webhook_key,
    webhook_secret,
)

# How often every webhook's app is checked, in seconds, nudged or not.
EVERY = 15.0
# The shortest time between two calls of one webhook: what is due meanwhile goes in the next.
MERGED = timedelta(seconds=60)
# How long after it was first seen a key still waiting is called about again, once each.
REMINDERS = (timedelta(minutes=10), timedelta(hours=1))
# How long after each failed try a call is tried again, under the same delivery id.
RETRIES = (
    timedelta(seconds=30),
    timedelta(minutes=2),
    timedelta(minutes=10),
    timedelta(hours=1),
)
# How often the owner is told of a webhook's calls given up, at most.
TOLD_EVERY = timedelta(hours=1)
# The statuses a runner answers that are worth another try, besides every 5xx.
_TRY_AGAIN = frozenset({408, 429})
# The shortest wait of the loop between two passes, in seconds, so that it never spins on a
# deadline it rounded down.
_LEAST_WAIT = 0.1

type AppKey = tuple[str, str]
# What a pass read of each app: its roles and each role's work.
type _Read = dict[AppKey, tuple[list[str], dict[str | None, frozenset[str]]]]
# How a webhook's status says it isn't called, as when its role is gone: nothing was sent.
SKIPPED = "skipped: "


def call_body(app: str, role: str | None, waiting: int, new: int, sent_at: datetime) -> bytes:
    """What a call says, as JSON: which app and role have work, how much is waiting and how
    much is new since the last call, and a line a runner can take as its prompt. Never a key,
    nor anything an item, an effect or the data holds."""
    for_role = "" if role is None else f" for {role}"
    if new:
        text = f"{app} has {new} new {_items(new)}{for_role}"
    else:
        text = f"{app} still has {waiting} {_items(waiting)} waiting{for_role}"
    body = {
        "type": "cliquet.work",
        "app": app,
        "role": role,
        "waiting": waiting,
        "new": new,
        "sent_at": sent_at.astimezone(UTC).isoformat(),
        "text": text,
    }
    return json.dumps(body, separators=(",", ":")).encode()


def _items(count: int) -> str:
    return "item" if count == 1 else "items"


def new_delivery_id() -> str:
    """A new call's delivery id, which its tries share: random, as Standard Webhooks's `msg_`
    ids are."""
    return f"msg_{secrets.token_hex(12)}"


@dataclass
class _Delivery:
    """One call: its id and body, the same on every try, how many tries it had, and when the
    next may go."""

    id: str
    body: bytes
    next_at: datetime
    tries: int = 0
    running: bool = False


@dataclass
class _State:
    """What the service remembers of one webhook."""

    # The keys of work at the last check, each with when it was first seen.
    seen: dict[str, datetime] = field(default_factory=dict)
    # How many of `REMINDERS` each key passed.
    marks: dict[str, int] = field(default_factory=dict)
    # The keys new since the last call, still waiting.
    fresh: set[str] = field(default_factory=set)
    # The keys that passed one of `REMINDERS` since the last call, still waiting.
    reminded: set[str] = field(default_factory=set)
    # When the last call went, for `MERGED`.
    last_call: datetime | None = None
    delivery: _Delivery | None = None


class WebhookCalls:
    """Calls the webhooks of every app, as the module says. `running` runs it; `nudge` tells
    it an app's work may have changed, and `refresh` that the webhooks did."""

    def __init__(
        self,
        apps: Apps,
        *,
        transport: httpx.AsyncBaseTransport | None = None,
        resolve: Resolver = system_resolve,
        every: float = EVERY,
    ) -> None:
        """`transport`, the network by default, carries the calls, and `resolve` finds a host's
        addresses. The time is the server's clock, `apps.now`."""
        self.apps = apps
        self.resolve = resolve
        self._transport = transport
        self._every = every
        # The webhooks as last read from the database, and the apps they belong to: None
        # until the first read, when every nudge counts.
        self._hooks: list[WebhookInfo] = []
        self._watched: frozenset[AppKey] | None = None
        self._states: dict[str, _State] = {}
        # When the owner was last told of each webhook's call given up.
        self._told: dict[str, datetime] = {}
        # The statuses this process recorded for a webhook it doesn't call, so it records each
        # once.
        self._skipped: dict[str, str] = {}
        # The webhooks with a try in flight, even of a call no longer theirs: the next waits.
        self._flying: set[str] = set()
        # What nudges and refreshes ask, from any thread, under `_guard`.
        self._guard = threading.Lock()
        self._nudged: set[AppKey] = set()
        self._reread = True
        # The loop it runs on, its wake-up, its task group, and the calls in flight.
        self._loop: asyncio.AbstractEventLoop | None = None
        self._wake = asyncio.Event()
        self._group: TaskGroup | None = None
        self._passing = anyio.Lock()
        self._in_flight = 0
        self._settled = asyncio.Event()

    def nudge(self, login: str, name: str) -> None:
        """Check the app at once, if it has a webhook: its work may have changed. From any
        thread, never waiting; a no-op while the service isn't running."""
        with self._guard:
            if self._watched is not None and (login, name) not in self._watched:
                return
            self._nudged.add((login, name))
        self._poke()

    def refresh(self, login: str, name: str) -> None:
        """Read the webhooks again at once, and check the app: one of its webhooks was made or
        deleted. From any thread."""
        with self._guard:
            self._reread = True
            self._nudged.add((login, name))
        self._poke()

    def _poke(self) -> None:
        loop = self._loop
        if loop is None:
            return
        with contextlib.suppress(RuntimeError):
            # The loop closed meanwhile: the server is stopping.
            loop.call_soon_threadsafe(self._wake.set)

    @contextlib.asynccontextmanager
    async def running(self, *, checking: bool = True) -> AsyncGenerator[None]:
        """Run the service for the length of the block: with `checking`, its loop checks the
        apps every `EVERY` seconds and when nudged; without, as in a test, only `check` does."""
        async with anyio.create_task_group() as group:
            self._group = group
            self._loop = asyncio.get_running_loop()
            self._wake, self._settled = asyncio.Event(), asyncio.Event()
            if checking:
                group.start_soon(self._run)
            try:
                yield
            finally:
                self._loop = None
                self._group = None
                group.cancel_scope.cancel()

    async def check(self) -> None:
        """Check every webhook's app now, start the calls due, and wait for every call in
        flight to end, its tries due later aside."""
        await self._pass(everything=True)
        while self._in_flight:
            self._settled.clear()
            await self._settled.wait()

    async def _run(self) -> None:
        """Pass over every app now, then every `EVERY` seconds and when something is due by
        the clock, and over the apps nudged as soon as they are."""
        loop = asyncio.get_running_loop()
        everything, every_at = True, loop.time() + self._every
        while True:
            try:
                await self._pass(everything=everything)
            except Exception as error:
                report_unexpected(error, "the webhooks' calls")
            wait = min(every_at - loop.time(), self._until_due())
            nudged = False
            with anyio.move_on_after(max(wait, _LEAST_WAIT)):
                await self._wake.wait()
                nudged = True
            self._wake.clear()
            everything = not nudged or loop.time() >= every_at
            if everything:
                every_at = loop.time() + self._every

    def _until_due(self) -> float:
        """The seconds until the earliest thing due by the clock: a try, the end of a merge,
        or a key's reminder. One past already waits for the next pass over every app: what
        the last one couldn't do, such as an app whose files it couldn't read."""
        now = self.apps.now()
        due: list[datetime] = []
        for state in self._states.values():
            delivery = state.delivery
            if delivery is not None:
                if not delivery.running:
                    due.append(delivery.next_at)
                continue
            if (state.fresh or state.reminded) and state.last_call is not None:
                due.append(state.last_call + MERGED)
            for key, first in state.seen.items():
                mark = state.marks[key]
                if mark < len(REMINDERS):
                    due.append(first + REMINDERS[mark])
        ahead = [at for at in due if at > now]
        return (min(ahead) - now).total_seconds() if ahead else self._every

    async def _pass(self, *, everything: bool) -> None:
        """Read the webhooks, when asked or with `everything`, check their apps, every one or
        those nudged, and start the calls and tries due."""
        async with self._passing:
            with self._guard:
                reread, self._reread = self._reread or everything, False
                nudged, self._nudged = self._nudged, set()
            if reread:
                hooks = await anyio.to_thread.run_sync(self.apps.database.all_webhooks)
                self._hooks = hooks
                with self._guard:
                    self._watched = frozenset((one.login, one.app) for one in hooks)
                ids = {one.id for one in hooks}
                for kept in (self._states, self._told, self._skipped):
                    for gone in kept.keys() - ids:
                        del kept[gone]
            hooks = self._hooks
            if everything:
                wanted = {(one.login, one.app) for one in hooks}
            else:
                wanted = nudged & {(one.login, one.app) for one in hooks}
            now = self.apps.now()
            read = await anyio.to_thread.run_sync(self._read, hooks, wanted, now) if wanted else {}
            key = webhook_key(self.apps.settings)
            for hook in hooks:
                try:
                    await self._consider(hook, read, key, now)
                except Exception as error:
                    report_unexpected(error, f"the webhook {hook.id} of {hook.login}/{hook.app}")

    def _read(self, hooks: list[WebhookInfo], wanted: set[AppKey], now: datetime) -> _Read:
        """For each app `wanted`, its roles and the work of each role its webhooks name and it
        declares, read from its files. One it can't read is left out, its webhooks as they
        were. In a thread."""
        roles: dict[AppKey, set[str | None]] = defaultdict(set)
        for hook in hooks:
            roles[(hook.login, hook.app)].add(hook.role)
        read: _Read = {}
        for login, name in wanted:
            try:
                manifest = self.apps.kept_manifest(login, name)
                if manifest is None:
                    # Neither kept nor running: its roles are read again at the next pass.
                    continue
                declared = list(manifest["roles"])
                folder = self.apps.repo(login, name).folder
                work = {
                    role: role_work(manifest, folder / "data", folder / ".git", role=role, now=now)
                    for role in roles[(login, name)]
                    if _declares(declared, role)
                }
                read[(login, name)] = (declared, work)
            except Exception as error:
                # The others are still checked: this one is again at the next pass.
                report_unexpected(error, f"the work of {login}/{name}, for its webhooks")
        return read

    async def _consider(
        self, hook: WebhookInfo, read: _Read, key: bytes | Refusal, now: datetime
    ) -> None:
        """Bring the webhook's state up to what was `read` of its app, if it was, and start
        its call or its try, if one is due, signed with a secret derived from `key`."""
        found = read.get((hook.login, hook.app))
        if found is not None and not _declares(found[0], hook.role):
            gone = "has roles now" if hook.role is None else f"no longer declares {hook.role}"
            await self._skip(hook, f"{SKIPPED}the app {gone}")
            return
        if isinstance(key, Refusal):
            await self._skip(hook, f"{SKIPPED}{key.reason}")
            return
        self._skipped.pop(hook.id, None)
        state = self._states.setdefault(hook.id, _State())
        if found is not None:
            _seen(state, found[1][hook.role], now)
        delivery = state.delivery
        if delivery is not None:
            if not delivery.running and delivery.next_at <= now:
                self._start(hook, state, delivery, key)
            return
        # A new call only on what was just read, so it says how much waits now, and once a
        # try of one skipped meanwhile ended.
        if found is None or not (state.fresh or state.reminded) or hook.id in self._flying:
            return
        if state.last_call is not None and now < state.last_call + MERGED:
            return
        # Both are among the keys seen, so something waits.
        waiting, new = len(state.seen), len(state.fresh)
        state.fresh, state.reminded, state.last_call = set(), set(), now
        body = call_body(f"{hook.login}/{hook.app}", hook.role, waiting, new, now)
        state.delivery = _Delivery(new_delivery_id(), body, now)
        self._start(hook, state, state.delivery, key)

    async def _skip(self, hook: WebhookInfo, status: str) -> None:
        """Call the webhook no more for now, and record why, once, as no call."""
        self._states.pop(hook.id, None)
        if hook.last_status == status or self._skipped.get(hook.id) == status:
            return
        self._skipped[hook.id] = status
        at = self.apps.now()
        await anyio.to_thread.run_sync(lambda: self._record(hook, at, status, False, called=False))

    def _start(self, hook: WebhookInfo, state: _State, delivery: _Delivery, key: bytes) -> None:
        """Start a try of `delivery`, in a task of its own."""
        assert self._group is not None, "the webhooks' calls aren't running"
        delivery.running = True
        self._flying.add(hook.id)
        self._in_flight += 1
        self._group.start_soon(self._attempt, hook, state, delivery, key)

    async def _attempt(
        self, hook: WebhookInfo, state: _State, delivery: _Delivery, key: bytes
    ) -> None:
        try:
            await self._try(hook, state, delivery, key)
        except Exception as error:
            report_unexpected(error, f"a call of the webhook {hook.id}")
            if state.delivery is delivery:
                state.delivery = None
        finally:
            delivery.running = False
            self._flying.discard(hook.id)
            self._in_flight -= 1
            if not self._in_flight:
                self._settled.set()
            self._poke()

    async def _try(self, hook: WebhookInfo, state: _State, delivery: _Delivery, key: bytes) -> None:
        """Make one try of the call, record it, and decide what follows: another try, or the
        call done, or given up."""
        delivery.tries += 1
        outcome = await self._send(hook, delivery, key)
        now = self.apps.now()
        if isinstance(outcome, Refusal):
            status, ok = outcome.status, False
            again = outcome.reason == "unknown host"
        else:
            status, ok = outcome.text, outcome.status is not None and 200 <= outcome.status < 300
            again = not ok and _worth_again(outcome)
        recorded = await anyio.to_thread.run_sync(self._record, hook, now, status, ok)
        if recorded is None or self._states.get(hook.id) is not state:
            # Deleted or skipped meanwhile: it is called no more, and a skip is recorded again
            # over this try's outcome.
            self._skipped.pop(hook.id, None)
            return
        if ok:
            state.delivery = None
            return
        if again and delivery.tries <= len(RETRIES):
            wait = RETRIES[delivery.tries - 1]
            retry_after = None if isinstance(outcome, Refusal) else outcome.retry_after
            if retry_after is not None:
                wait = max(wait, _seconds(retry_after, now))
            delivery.next_at = now + wait
            return
        state.delivery = None
        await self._tell(hook, status, delivery.tries, now)

    async def _send(self, hook: WebhookInfo, delivery: _Delivery, key: bytes) -> Refusal | Outcome:
        """Check the webhook's address, then post the call to it, signed afresh: the refusal
        of the address, or what the call came to."""
        checked = await checked_in_time(hook.url, self.apps.settings, self.resolve)
        if isinstance(checked, Refusal):
            return checked
        secret = webhook_secret(key, hook.id, hook.generation)
        stamp = int(self.apps.now().timestamp())
        headers = signed_headers(secret, delivery.id, stamp, delivery.body)
        return await call(checked, headers, delivery.body, transport=self._transport)

    def _record(
        self, hook: WebhookInfo, at: datetime, status: str, ok: bool, called: bool = True
    ) -> WebhookInfo | None:
        """Keep a try's outcome on the webhook, or why it isn't `called`: None when it is gone.
        In a thread."""
        return self.apps.database.record_webhook_call(
            hook.login, hook.app, hook.id, at, status, ok=ok, called=called
        )

    async def _tell(self, hook: WebhookInfo, status: str, tries: int, now: datetime) -> None:
        """Tell the app's owner that a call was given up, as an error of the app, at most once
        every `TOLD_EVERY` for the webhook."""
        last = self._told.get(hook.id)
        if last is not None and now - last < TOLD_EVERY:
            return
        self._told[hook.id] = now
        role = "" if hook.role is None else f" for {hook.role}"
        host = httpx.URL(hook.url).host
        times = "1 try" if tries == 1 else f"{tries} tries"
        text = (
            f"The webhook{role} at {host} gave up after {times}: {status}. Its runner still "
            f"finds its work in the inbox and in what needs you. Check that the runner is up and "
            f"that {hook.url} is its address, or delete the webhook {hook.id} on the app's "
            "Webhooks tab."
        )
        keep = keeper(self.apps, hook.login, hook.app)
        caller = Caller(hook.login, hook.role, None)
        await anyio.to_thread.run_sync(keep, caller, WEBHOOK_TOOL, new_error_id(), text)


# What a call holds, as the owner is told when a webhook is made: in an MCP tool's answer and
# on the console's Webhooks tab.
CALLS_HOLD = (
    "Calls are signed as Standard Webhooks signs them, the scheme Hermes checks. Each is a POST "
    "of JSON: `type` cliquet.work, `app`, `role`, `waiting` and `new`, how many items, `sent_at` "
    "and `text`, one line the runner can take as its prompt. A call never holds what the work "
    "is: the runner claims it with its own token."
)


def hermes_command(secret: str) -> str:
    """The command that gives a webhook's `secret` to a Hermes route."""
    return f"hermes webhook subscribe <route> --secret {secret}"


def how_to_give(secret: str) -> str:
    """How the owner gives a new webhook's `secret` to its runner, and what its calls hold."""
    return f"Give it to the runner. For a Hermes route: `{hermes_command(secret)}`. {CALLS_HOLD}"


@dataclass(frozen=True)
class Made:
    """A webhook just made, with its secret, which is shown this once."""

    webhook: WebhookInfo
    secret: str


async def make_webhook(
    apps: Apps,
    calls: WebhookCalls | None,
    info: AppInfo,
    role: str | None,
    url: str,
    *,
    made_by: str | None = None,
) -> Made:
    """Make a webhook of the owner's app `info`, calling `url` about the work of `role`, left
    out in an app with one role or none, and tell `calls` of it. Checks that the server can
    sign its calls, that the app is published and declares the role, and that the address is
    one a webhook may call, with `calls`'s resolver. Raises `arguments.Refusal`, or
    `ValueError` for what the database refuses, such as `MAX_WEBHOOKS`."""
    login, name = info.login, info.name
    named = f"{login}/{name}"
    key = webhook_key(apps.settings)
    if isinstance(key, Refusal):
        raise Refused(key.message)
    if info.published_at is None:
        raise Refused(f"{named} isn't published yet: publish it before you add a webhook.")
    try:
        declared = await apps.declared_roles(login, name)
    except SandboxError as error:
        # Its roles aren't kept yet, and it can't start to read them.
        why = why_not_started(error, login, login, name, apps.settings)
        raise Refused(f"{named} can't be started: {why}") from None
    chosen = chosen_role(named, role, declared)
    given = url.strip()
    resolve = system_resolve if calls is None else calls.resolve
    checked = await checked_in_time(given, apps.settings, resolve)
    if isinstance(checked, Refusal):
        raise Refused(checked.message)
    add = apps.database.add_webhook
    made = await anyio.to_thread.run_sync(
        partial(
            add, login, name, None if chosen == "-" else chosen, given, apps.now(), made_by=made_by
        )
    )
    if calls is not None:
        calls.refresh(login, name)
    return Made(made, webhook_secret(key, made.id, made.generation))


async def forget_webhook(
    apps: Apps, calls: WebhookCalls | None, login: str, name: str, webhook_id: str
) -> bool:
    """Delete the owner's app's webhook `webhook_id`, tell `calls`, and say whether there was
    one."""
    gone = await anyio.to_thread.run_sync(apps.database.delete_webhook, login, name, webhook_id)
    if gone and calls is not None:
        calls.refresh(login, name)
    return gone


async def checked_in_time(url: str, settings: Settings, resolve: Resolver) -> Checked | Refusal:
    """`url` checked as a webhook's address (`check_url`), within the time a call has: past
    it, its host is as unknown, which may pass later."""
    with anyio.move_on_after(TIMEOUT):
        return await check_url(url, private_allowed=settings.webhook_private, resolve=resolve)
    return Refusal("unknown host", "Cliquet couldn't find the runner's host in time: try again.")


def _declares(roles: list[str], role: str | None) -> bool:
    """Whether an app declaring `roles` has the webhook's `role`: None only in one with none."""
    return role is None if not roles else role in roles


def _seen(state: _State, work: frozenset[str], now: datetime) -> None:
    """Bring `state` up to the work just read: a key gone is forgotten, so one that comes
    back, as when a claim lapses, is new again, and a key waiting long enough is called about
    again."""
    for key in state.seen.keys() - work:
        del state.seen[key]
        del state.marks[key]
    state.fresh &= work
    state.reminded &= work
    for key in work - state.seen.keys():
        state.seen[key] = now
        state.marks[key] = 0
        state.fresh.add(key)
    for key, first in state.seen.items():
        mark = state.marks[key]
        passed = sum(1 for one in REMINDERS if now - first >= one)
        if passed > mark:
            state.marks[key] = passed
            state.reminded.add(key)


def _worth_again(outcome: Outcome) -> bool:
    """Whether a call that failed so may pass on another try: no answer, or a status that
    says to wait. A redirect, or any other 4xx, won't."""
    if outcome.error is not None:
        return True
    status = outcome.status or 0
    return status in _TRY_AGAIN or status >= 500


def _seconds(retry_after: int | datetime, now: datetime) -> timedelta:
    """A `Retry-After`, in seconds or as a time, as a wait from `now`, never past the last of
    `RETRIES`."""
    if isinstance(retry_after, datetime):
        return min(max(retry_after - now, timedelta()), RETRIES[-1])
    return timedelta(seconds=min(retry_after, RETRIES[-1].total_seconds()))
