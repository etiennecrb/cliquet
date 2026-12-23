"""The Sprites executor: Fly Sprites, each for one owner or shared by several, with the sandbox
as its service.

The database says which Sprite each owner is assigned to. `owners_per_sprite` owners at most
share one: with 1, each owner has a Sprite of their own, named for them. A Sprite is told its
name as its shard when it is set up, and refuses a call that names another. Only a Sprite the
database names is ever destroyed.
"""

import contextlib
import logging
import secrets
import threading
import time
from collections.abc import Callable, Generator
from dataclasses import dataclass, field
from datetime import datetime
from pathlib import Path
from typing import Any, NamedTuple

import httpx

from cliquet.wheels import Wheels, default_cache
from cliquet_server.clock import utc_now
from cliquet_server.db import AccountDeleted, Database, Shard
from cliquet_server.executor import (
    DELETED,
    OwnerGone,
    SandboxAway,
    SandboxClient,
    SandboxConnection,
    SandboxError,
    SandboxFault,
    SdkArchive,
    Traffic,
    new_sandbox_token,
    owned,
)
from cliquet_server.identity import MAX_LOGIN
from cliquet_server.limiter import Once
from cliquet_server.settings import DEFAULT_OWNERS_PER_SPRITE, DEFAULT_PREFIX
from cliquet_server.sprite_setup import SpriteMaker, is_shard
from cliquet_server.sprites_api import SpritesApi
from cliquet_server.threads import KeyedLocks, Repeated

_log = logging.getLogger(__name__)

# How long after an owner's last use of its sandbox the next call may pay for a Sprite waking:
# a Sprite goes cold about 30 s after its last command.
COLD_AFTER = 30.0
# How long the probe of a waking sandbox waits for it to answer. It has its own, shorter than a
# call's: the caller waits behind it, and its own call wakes the Sprite when the probe gives up.
WAKE_TIMEOUT = 10.0
# How long the Sprite's state, which only the wake line reads, may take: a slow control plane
# must not hold the caller's own call behind it.
STATE_TIMEOUT = 1.0


def _wake_told(health: dict[str, Any], failure: SandboxError | None, awake: float) -> str:
    """What the wake line says of the wait: the probe's answer, or why it got none."""
    if failure is not None:
        return f"no answer in {awake:.1f} s: {failure}. The caller's own call wakes it."
    # A sandbox may answer anything, and only the SDK's sandbox says this of its worker.
    worker = health.get("worker")
    if not isinstance(worker, bool):
        return f"awake in {awake:.1f} s, and it didn't say whether its worker ran"
    running = "worker was running" if worker else "worker started"
    return f"awake in {awake:.1f} s, {running}"


# What a shared Sprite's name starts with, after the prefix. The rest is random, so that two
# databases never pick the same name, and makes the whole one character longer than a login
# may be: no owner's own Sprite, named for their login, can have that name.
SHARED = "shard-"
# How often a running server reads which Sprites `cliquet-server forget-sandbox` asked to be
# set up again, in seconds.
FORGOTTEN_READ_EVERY = 60.0
# How long a Sprite to set up again is waited for to be idle: as long as its longest call, a
# build, may take, and a little more.
IDLE_WAIT = 660.0
# How long a call waits for a Sprite that is being set up again before it is told to come back.
HELD_FOR = 20.0
REBUILDING = (
    "the sandbox is being set up again, which takes a minute or two: make the call again then"
)


def shared_name(prefix: str) -> str:
    """A new name for a Sprite several owners share: one no login can give, and that no other
    database would pick."""
    random = MAX_LOGIN + 1 - len(SHARED)
    return f"{prefix}{SHARED}{secrets.token_hex(random // 2 + 1)[:random]}"


@dataclass(eq=False)
class _Sprite:
    """What this server keeps of one Sprite, by its name, until it destroys it."""

    # Taken after an owner's lock: a Sprite is set up once, whoever asks.
    lock: threading.Lock = field(default_factory=threading.Lock)
    # The calls under way in it.
    traffic: Traffic = field(default_factory=Traffic)
    # When its setup last failed, and why: the owners who waited for it are told, rather than
    # each try it again in turn.
    failure: tuple[float, SandboxError] | None = None
    # The one connection its owners' clients share, once one has a client, and the record it
    # speaks to the Sprite by.
    connection: SandboxConnection | None = None
    shard: Shard | None = None


@dataclass(frozen=True)
class _Owner:
    """An owner's one client, which the apps started with it hold, and the name of the Sprite
    it speaks to."""

    client: SandboxClient
    sprite: str


class _Setup(NamedTuple):
    """Why a Sprite must be set up again, and whether with a fresh token."""

    reason: str
    # A fresh token when the Sprite before may be broken, or no longer Cliquet's. A new SDK
    # keeps it, so that a server that still runs the SDK before goes on speaking to it.
    fresh: bool


class SpritesExecutor:
    """Fly Sprites, each for one owner or shared by `owners_per_sprite`, with the sandbox as
    its service."""

    def __init__(
        self,
        api: SpritesApi,
        database: Database,
        token: str,
        *,
        prefix: str = DEFAULT_PREFIX,
        owners_per_sprite: int = DEFAULT_OWNERS_PER_SPRITE,
        sdk_root: Path | None = None,
        sdk: SdkArchive | None = None,
        clock: Callable[[], datetime] | None = None,
        wheels: Wheels | None = None,
        wakes: Once | None = None,
        checks: Once | None = None,
        idle_wait: float = IDLE_WAIT,
        held_for: float = HELD_FOR,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._api = api
        self._database = database
        self._token = token
        self._prefix = prefix
        self._shared_by = owners_per_sprite
        self._clock = clock or utc_now
        self._wheels = wheels or Wheels(default_cache(), sdk=sdk_root)
        # How every request reaches a Sprite's sandbox: the network, unless given.
        self._transport = transport
        # Each owner's, taken first, then their Sprite's: an owner is assigned once, whoever
        # asks.
        self._locks: KeyedLocks[str, threading.Lock] = KeyedLocks(threading.Lock)
        # What this server keeps of each owner who has a client, and of each Sprite, read and
        # changed with the guard held for a moment.
        self._guard = threading.Lock()
        self._owners: dict[str, _Owner] = {}
        self._sprites: dict[str, _Sprite] = {}
        self._idle_wait = idle_wait
        self._held_for = held_for
        # When each Sprite was last woken: one wake line, at most, per `COLD_AFTER`.
        self._wakes = wakes or Once(COLD_AFTER)
        # When each Sprite was last looked for after a call that couldn't reach it.
        self._checks = checks or Once(COLD_AFTER)
        # The SDK each Sprite is set up with: the one in `sdk_root` unless given.
        self._sdk = sdk or SdkArchive(sdk_root)
        self._maker = SpriteMaker(api, database, self._sdk, self._clock, self._probe)
        # What keeps the Sprites as the settings and the operator ask, once the server started.
        self._stopping = threading.Event()
        self._keeper: Repeated | None = None

    def sandbox(self, owner: str) -> SandboxClient:
        """The owner's client, which speaks to the Sprite they are assigned to: assigned if
        they have none, and the Sprite set up if needed, anew when Sprites no longer has it,
        as after it was destroyed by hand or the token moved to another organization. It
        stays the same client, so the apps started with it follow."""
        with self._locks[owner]:
            held = self._held(owner) or self._set_up(owner)
        # Outside the locks: a probe waits for a waking Sprite, and every other caller of
        # this Sprite has nothing to wait for.
        if not self._note_wake(held.sprite, held.client):
            self._set_up_if_needed(held.sprite)
        return held.client

    def sweep(self, owners: set[str]) -> None:
        """Start what keeps the Sprites as they should be, in the background, as the server
        starts: it brings them in line with the settings, then sets up again, each minute,
        the ones `cliquet-server forget-sandbox` asked for. Only a Sprite the database names
        is ever destroyed, so `owners` is not read."""
        if self._keeper is not None:
            return
        self._keeper = Repeated(
            "sprites-keeper",
            self.rebuild_forgotten,
            first=self.bring_in_line,
            every=FORGOTTEN_READ_EVERY,
            failed="unexpected: the Sprites weren't kept in line",
        )
        self._keeper.start()

    def destroy(self, owner: str) -> None:
        """Remove the owner from the Sprite they are assigned to, with all it keeps of them,
        and forget their client and their assignment. The Sprite is destroyed once nobody is
        assigned to it.

        The assignment stays until the Sprite confirms the removal, or is destroyed: a
        Sprite that can't be reached raises `SandboxError`, and the next try finishes it."""
        with self._locks[owned(owner)]:
            with self._guard:
                held = self._owners.pop(owner, None)
            if held is not None:
                held.client.close()
            shard = self._database.shard(owner)
            if shard is not None:
                self._leave(shard, owner)
            else:
                # One made for them before its record was forgotten: a login is reserved for
                # ever, and no shared Sprite's name fits one, so the name is theirs alone.
                self._api.destroy(f"{self._prefix}{owner}")

    def close(self) -> None:
        """Close the clients and the API. Never destroys a Sprite."""
        self._stopping.set()
        if self._keeper is not None:
            # One it is setting up goes on in its thread: the server never waits for it.
            self._keeper.close()
        with self._guard:
            clients = [held.client for held in self._owners.values()]
            self._owners.clear()
            connections = [sprite.connection for sprite in self._sprites.values()]
            for sprite in self._sprites.values():
                sprite.connection = sprite.shard = None
        for client in clients:
            client.close()
        for connection in connections:
            if connection is not None:
                connection.close()
        self._api.close()

    def bring_in_line(self) -> None:
        """Bring every owner's assignment in line with the settings: the Sprites this server
        would not make now are destroyed, their owners assigned again at their next call, and
        the owners a Sprite holds beyond `owners_per_sprite` are removed from it. A Sprite
        nobody is assigned to is destroyed. One that fails is logged, and tried again at the
        server's next start."""
        for shard in self._database.shards():
            if self._stopping.is_set():
                return
            try:
                if not shard.owners:
                    self._drop_empty(shard)
                    continue
                # Whoever a Sprite holds beyond its share leaves it. One this server would
                # not make goes at its first owner's turn, with everyone assigned to it.
                wanted = self._wanted(shard)
                for login in shard.logins[self._shared_by :] if wanted else shard.logins[:1]:
                    with self._locks[login]:
                        found = self._database.shard(login)
                        if found is not None and found.id == shard.id:
                            self._in_line(found, login)
            except SandboxError as error:
                # Sprites being away at boot is the operator's, not Cliquet's fault.
                _log.warning("sandbox %s: not brought in line at boot: %s", shard.name, error)
            except Exception:
                self._log_unexpected("unexpected: sandbox %s wasn't brought in line", shard.name)

    def rebuild_forgotten(self) -> None:
        """Set up again each Sprite `cliquet-server forget-sandbox` asked for, once no call
        runs in it, holding its new calls back meanwhile. One that fails is logged: the next
        call of one of its owners tries again."""
        for asked in self._database.forgotten_shards():
            if self._stopping.is_set():
                return
            try:
                with self._sprite_lock(asked.name) as sprite:
                    # Another process may have set it up again meanwhile.
                    shard = self._database.shard_at(asked.id)
                    setup = None if shard is None else self._setup_needed(shard)
                    if shard is None or shard.forgotten_at is None or setup is None:
                        continue
                    _log.info(
                        "sandbox %s: asked to be set up again, with its %d owners",
                        shard.name,
                        len(shard.owners),
                    )
                    self._rebuild(sprite, shard, setup)
            except SandboxAway as error:
                # Sprites being away is the operator's, not Cliquet's fault.
                _log.warning("sandbox %s: not set up again yet: %s", asked.name, error)
            except Exception:
                self._log_unexpected("unexpected: sandbox %s wasn't set up again", asked.name)

    def _log_unexpected(self, message: str, *args: object) -> None:
        """Log the exception being handled, unless the executor is closed: a close, as at a
        deploy, cuts off what it does in the background."""
        if not self._stopping.is_set():
            _log.exception(message, *args)

    def _set_up(self, owner: str) -> _Owner:
        """The owner's client, made for the Sprite they are assigned to, which is set up for
        this SDK or set up anew. Expects the owner's lock."""
        shard = self._assigned(owner)
        asked = time.monotonic()
        with self._sprite_lock(shard.name) as sprite:
            failed = sprite.failure
            if failed is not None and failed[0] >= asked:
                # Another owner's call set it up while this one waited, and it failed.
                error = failed[1]
                fault = SandboxAway if isinstance(error, SandboxAway) else SandboxFault
                raise fault(str(error)) from error
            # Another owner's call may have set it up meanwhile, or another process removed it.
            current = self._database.shard(owner)
            if current is None or current.id != shard.id:
                raise SandboxAway(
                    "the owner's sandbox changed while it was looked for: make the call again"
                )
            setup = self._setup_needed(current, sdk=self._sdk.hash())
            if setup is not None:
                current = self._rebuild(sprite, current, setup, owner)
            return self._client_for(sprite, owner, current)

    def _assigned(self, owner: str) -> Shard:
        """The Sprite the owner is assigned to, once it is one this server would assign them
        to now: assigned first if they have none. Expects the owner's lock."""
        for _ in range(3):
            try:
                shard = self._database.assign_shard(
                    owner, self._new_name(owner), new_sandbox_token(), shared_by=self._shared_by
                )
            except AccountDeleted as error:
                raise SandboxFault(
                    "the owner's account was deleted, so no sandbox is set up for it"
                ) from error
            if self._in_line(shard, owner):
                return shard
        raise SandboxAway("the owner's sandbox keeps changing: make the call again in a minute")

    def _in_line(self, shard: Shard, owner: str) -> bool:
        """Whether the owner may stay on the Sprite they are assigned to. If not, it is put
        right: a Sprite this server would not make now is destroyed, and an owner beyond
        `owners_per_sprite` is removed from theirs. Expects the owner's lock."""
        if not self._wanted(shard):
            self._fold(shard)
            return False
        if owner in shard.logins[self._shared_by :]:
            _log.info(
                "sandbox %s: %s leaves it, as it holds more than %d owners, and is assigned "
                "again at their next call",
                shard.name,
                owner,
                self._shared_by,
            )
            self._leave(shard, owner)
            return False
        return True

    def _wanted(self, shard: Shard) -> bool:
        """Whether this server would make the Sprite now, for the owners assigned to it: one
        made for several owners, named with this prefix, or, while each owner has their own,
        one named for its owner."""
        if shard.shared:
            return shard.name.startswith(f"{self._prefix}{SHARED}")
        return self._shared_by == 1 and shard.logins == (shard.name.removeprefix(self._prefix),)

    def _new_name(self, owner: str) -> str:
        """The name of the Sprite made for this owner if none has room for them."""
        return f"{self._prefix}{owner}" if self._shared_by == 1 else shared_name(self._prefix)

    def _fold(self, shard: Shard) -> None:
        """Destroy a Sprite this server would not make now, and its record: everyone assigned
        to it is assigned again at their next call. A Sprite holds no data."""
        with self._sprite_lock(shard.name):
            if self._database.shard_at(shard.id) is None:
                return
            _log.info(
                "sandbox %s: destroyed, as the settings no longer ask for it: its %d owners "
                "are assigned again at their next call",
                shard.name,
                len(shard.owners),
            )
            self._api.destroy(shard.name)
            self._database.drop_shard(shard.id, with_owners=True)
            self._forget(shard.name)

    def _drop_empty(self, shard: Shard) -> None:
        """Destroy a Sprite nobody is assigned to, which a removal that stopped left."""
        with self._sprite_lock(shard.name):
            current = self._database.shard_at(shard.id)
            if current is None or current.owners:
                return
            self._api.destroy(shard.name)
            self._destroyed(shard)

    def _destroyed(self, shard: Shard) -> None:
        """Remove the record of a Sprite just destroyed, and forget it. An owner may have been
        assigned to it meanwhile: it is then kept as not set up, for their call to do so.
        Expects the Sprite's lock."""
        self._database.drop_shard(shard.id)
        self._database.shard_torn_down(shard.id, new_sandbox_token())
        self._forget(shard.name)

    def _leave(self, shard: Shard, owner: str) -> None:
        """Remove the owner from the Sprite they are assigned to, then their assignment, and
        destroy the Sprite once nobody is assigned to it. Expects the owner's lock."""
        with self._sprite_lock(shard.name):
            current = self._database.shard(owner)
            if current is None or current.id != shard.id:
                return
            alone = current.logins == (owner,)
            if alone:
                # Before the assignment goes, so that a stop here leaves it to be tried again.
                self._api.destroy(current.name)
            else:
                self._remove_from(current, owner)
            left = self._database.unassign_shard(owner)
            if not alone:
                if left is None or left.owners:
                    return
                # Everyone else left meanwhile.
                self._api.destroy(current.name)
            self._destroyed(current)

    def _remove_from(self, shard: Shard, owner: str) -> None:
        """Have the Sprite remove the owner, with their workers, their versions and their
        user: it confirms, or this raises `SandboxError`. Expects the Sprite's lock."""
        owner_id = shard.owner_id(owner)
        if owner_id is None or shard.ready_at is None:
            return  # never set up, or being set up again: it keeps nothing of anyone
        if self._api.get(shard.name) is None:
            return  # Sprites no longer has it
        with self._probe(shard.url, shard.token, shard.name, owner_id) as client:
            client.remove_owner(owner)
        _log.info("sandbox %s: removed %s", shard.name, owner)

    def _setup_needed(
        self, shard: Shard, *, sdk: str | None = None, look: bool = False
    ) -> _Setup | None:
        """Why the Sprite must be set up again, and with which token, or None when it is as
        the database says: it was asked for, or its last setup didn't end, with a fresh
        token; it was set up for another SDK than `sdk`, if given, with the token it has.
        With `look`, Sprites and its sandbox are asked too: one Sprites no longer has, or
        whose sandbox answers as another, gets a fresh token."""
        if shard.forgotten_at is not None:
            return _Setup("it was asked for", fresh=True)
        if shard.ready_at is None:
            return _Setup("its last setup didn't end", fresh=True)
        if sdk is not None and shard.sdk != sdk:
            return _Setup("it was set up for another SDK", fresh=False)
        if not look:
            return None
        if self._sprite_state(shard.name) is None:
            return _Setup("Sprites no longer has it", fresh=True)
        with self._probe(shard.url, shard.token, shard.name) as probe:
            try:
                health = probe.health(timeout=WAKE_TIMEOUT)
            except SandboxError:
                return None  # no answer says nothing of what it is
        if not isinstance(health, dict) or health.get("ok") is not True:
            return None  # an answer that isn't a sandbox's says nothing either
        if not is_shard(health, shard.name):
            return _Setup("it answers as another sandbox", fresh=True)
        return None

    def _rebuild(
        self, sprite: _Sprite, shard: Shard, setup: _Setup, owner: str | None = None
    ) -> Shard:
        """Set the Sprite up anew, once the calls under way in it have ended, holding new
        ones back until it is ready, and point its owners' clients at it, with the token
        `setup` says. For `owner`, it must still be theirs once set up. Expects the Sprite's
        lock."""
        token = new_sandbox_token() if setup.fresh else shard.token
        with sprite.traffic.hold(self._idle_wait) as idle:
            if not idle:
                _log.warning(
                    "sandbox %s: calls still ran in it after %d s, and are cut off",
                    shard.name,
                    self._idle_wait,
                )
            try:
                made = self._maker.make(shard, token)
            except SandboxError as error:
                sprite.failure = (time.monotonic(), error)
                raise
            sprite.failure = None
            # A Sprite just set up was just used: its next call logs no wake line.
            self._wakes.first(shard.name)
            self._point_at(sprite, made)
            if owner is not None and made.owner_id(owner) is None:
                # Their account was deleted meanwhile, and the others stay on it: the Sprite
                # works, and that is theirs alone to hear.
                raise OwnerGone(DELETED)
            return made

    def _point_at(self, sprite: _Sprite, shard: Shard) -> SandboxConnection | None:
        """Have the connection the Sprite's owners' clients share speak to it as it is now:
        the apps started with them follow. None when no client speaks to it. Expects the
        Sprite's lock."""
        connection, before = sprite.connection, sprite.shard
        if connection is None:
            return None
        if before is None or (before.url, before.token) != (shard.url, shard.token):
            connection.point_at(shard.url, shard.token, shard.name)
        sprite.shard = shard
        return connection

    def _client_for(self, sprite: _Sprite, owner: str, shard: Shard) -> _Owner:
        """The owner's one client, on the connection their Sprite's owners share, made if
        none has one yet. Expects the owner's lock and the Sprite's."""
        owner_id = shard.owner_id(owner)
        # Their own record, read under their lock, or kept by `save_or_destroy`.
        assert owner_id is not None
        connection = self._point_at(sprite, shard)
        if connection is None:
            connection = sprite.connection = self._connect(shard.url, shard.token, shard.name)
            sprite.shard = shard
        client = SandboxClient(
            connection,
            owner_id=owner_id,
            wheels=self._wheels,
            calls=lambda: self._call_in(owner),
            lost=lambda: self._check_soon(owner),
        )
        held = _Owner(client, shard.name)
        with self._guard:
            self._owners[owner] = held
        return held

    def _connect(self, url: str, token: str, name: str) -> SandboxConnection:
        """A connection to the Sprite's sandbox, as this shard, which every client of it
        uses: its owners' clients share one, and each probe has its own."""
        # Safe only while the URL keeps `sprite` auth: the Sprites proxy checks this token and
        # removes it before the request reaches the container, as the real-Sprite test checks.
        # Under `public` auth the header would pass through, and app code could read a token
        # that works on every Sprite.
        return SandboxConnection(
            url,
            token,
            shard=name,
            headers={"Authorization": f"Bearer {self._token}"},
            transport=self._transport,
        )

    @contextlib.contextmanager
    def _probe(
        self, url: str, token: str, name: str, owner_id: int | None = None
    ) -> Generator[SandboxClient]:
        """A client of the Sprite for the server's own calls, on a connection of its own,
        closed after the block: no owner's call counts them."""
        with contextlib.closing(self._connect(url, token, name)) as connection:
            yield SandboxClient(connection, owner_id=owner_id)

    def _call_in(self, owner: str) -> contextlib.AbstractContextManager[object]:
        """One of the owner's calls, counted in the Sprite their client speaks to, which it
        waits for while that Sprite is being set up again."""
        held = self._held(owner)
        if held is None:
            return contextlib.nullcontext()
        return self._traffic_in(held.sprite).call(self._held_for, REBUILDING)

    def _set_up_if_needed(self, name: str) -> None:
        """Set the Sprite up again if it is not as the database says, as `_setup_needed`
        looks. Asked again under the Sprite's lock, so that it is set up once. Nothing for a
        Sprite none of this server's clients speaks to, such as one whose owners' accounts
        were deleted."""
        with self._sprite_lock(name) as sprite:
            with self._guard:
                spoken = any(held.sprite == name for held in self._owners.values())
            home = sprite.shard if spoken else None
            shard = None if home is None else self._database.shard_at(home.id)
            if shard is None or shard.name != name:
                return
            setup = self._setup_needed(shard, look=True)
            if setup is not None:
                _log.warning("sandbox %s: %s, setting it up again", name, setup.reason)
                self._rebuild(sprite, shard, setup)
            else:
                # Another process may have set it up again: this one's clients follow.
                self._point_at(sprite, shard)

    def _check_soon(self, owner: str) -> None:
        """A call couldn't reach the owner's Sprite, or got an answer that isn't its
        sandbox's: look for it in the background, at most once per `COLD_AFTER`."""
        held = self._held(owner)
        if held is None or not self._checks.first(held.sprite):
            return
        name = held.sprite
        thread = threading.Thread(
            target=self._look_for, args=(name,), name=f"sprite check {name}", daemon=True
        )
        try:
            thread.start()
        except RuntimeError as error:
            _log.warning("sandbox %s: can't be looked for now: %s", name, error)

    def _look_for(self, name: str) -> None:
        """Set the Sprite up again if it must be, logging a failure as unexpected."""
        try:
            self._set_up_if_needed(name)
        except Exception:
            self._log_unexpected("unexpected: sandbox %s wasn't set up again", name)

    def _forget(self, name: str) -> None:
        """Forget a Sprite that was destroyed, with the clients that speak to it: their owners
        are assigned again at their next call. Expects the Sprite's lock."""
        with self._guard:
            sprite = self._sprites.pop(name, None)
            gone = [login for login, held in self._owners.items() if held.sprite == name]
            clients = [self._owners.pop(login).client for login in gone]
        for client in clients:
            client.close()
        if sprite is not None and sprite.connection is not None:
            sprite.connection.close()

    def _note_wake(self, name: str, client: SandboxClient) -> bool:
        """Log one line when this Sprite may have woken: its state, and the wait. False, with
        no line, when Sprites says it has no such Sprite."""
        if self._traffic_in(name).held or not self._wakes.first(name):
            return True
        began = time.monotonic()
        state = self._sprite_state(name)
        if state is None:
            return False
        try:
            health = client.health(timeout=WAKE_TIMEOUT)
            failure = None
        except SandboxError as error:
            # The caller's own call wakes the Sprite: a slow probe costs it the wait, no more.
            health, failure = {}, error
        if not isinstance(health, dict):
            # A sandbox may answer anything, and an answer that isn't one says nothing of it.
            health = {}
        _log.info(
            "sandbox %s: %s, %s", name, state, _wake_told(health, failure, time.monotonic() - began)
        )
        return True

    def _sprite_state(self, name: str) -> str | None:
        """The Sprite's state as Sprites says it, before a call, or None when Sprites says it
        has no such Sprite: a reading that never fails."""
        try:
            sprite = self._api.get(name, timeout=STATE_TIMEOUT)
        except SandboxError:
            # Sprites may be away, or answer a page that isn't JSON: that says nothing of it.
            return "state unknown"
        if sprite is None:
            return None
        state = sprite.get("status") if isinstance(sprite, dict) else None
        return state if isinstance(state, str) else "state unknown"

    def _held(self, owner: str) -> _Owner | None:
        """The owner's client and Sprite, or None when they have no client."""
        with self._guard:
            return self._owners.get(owner)

    def _sprite(self, name: str) -> _Sprite:
        """What this server keeps of the Sprite, kept from now on if it was not."""
        with self._guard:
            return self._sprites.setdefault(name, _Sprite())

    def _traffic_in(self, name: str) -> Traffic:
        return self._sprite(name).traffic

    @contextlib.contextmanager
    def _sprite_lock(self, name: str) -> Generator[_Sprite]:
        """Hold the Sprite's lock for the block, and give what this server keeps of it: the
        record kept then, though one forgotten while this waited for its lock is not."""
        while True:
            sprite = self._sprite(name)
            sprite.lock.acquire()
            with self._guard:
                if self._sprites.get(name) is sprite:
                    break
            sprite.lock.release()
        try:
            yield sprite
        finally:
            sprite.lock.release()
