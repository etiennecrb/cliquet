"""The Docker executor: one sandbox container per owner, on this machine's Docker."""

import contextlib
import logging
import os
import secrets
import shutil
import threading
import time
from collections.abc import Callable, Generator
from datetime import datetime
from pathlib import Path

from cliquet.store import write_atomically
from cliquet.wheels import Wheels, default_cache
from cliquet_server.clock import utc_now
from cliquet_server.db import Database, SandboxInfo
from cliquet_server.docker_api import DockerApi
from cliquet_server.docker_container import ContainerSpec
from cliquet_server.executor import (
    OwnerGone,
    SandboxAway,
    SandboxClient,
    SandboxError,
    SandboxFault,
    SdkArchive,
    Traffic,
    new_sandbox_token,
    owned,
    save_or_destroy,
    wait_until_healthy,
)
from cliquet_server.settings import (
    DEFAULT_PREFIX,
    DEFAULT_SANDBOX_IDLE_SECONDS,
    DEFAULT_SANDBOX_IMAGE,
    DEFAULT_SANDBOX_MEMORY_MB,
)
from cliquet_server.threads import KeyedLocks, Repeated

_log = logging.getLogger(__name__)

# The file the setup command writes last, named for this setup: the image's sandbox waits for it
# before it starts, so it never runs a line of the image's own copy or of an earlier SDK.
SETUP_DONE = "/sandbox/ready-"

# The setup command, run in a new container: the server's own SDK, from the archive it put in the
# sandbox's own folder, into the container's volume, with the dependencies the image holds. It
# reaches no package index.
SETUP = (
    "rm -rf /sandbox/sdk && mkdir -p /sandbox/sdk && "
    "tar -xzf /sock/sdk.tar.gz -C /sandbox/sdk && "
    "uv pip install --quiet --offline --no-deps --force-reinstall -e /sandbox/sdk && "
    f'touch "{SETUP_DONE}$CLIQUET_SANDBOX_SETUP"'
)

# How long the container has to open its socket, and then to answer as this SDK's sandbox.
SOCKET_WAIT = 60.0
# The longest socket path Cliquet takes: a unix socket's own is 104 bytes on macOS, with the
# byte that ends it.
MAX_SOCKET_PATH = 100
# How many owners' containers are set up at once: each is a create, an install and a wait.
SETUPS_AT_ONCE = 4
# How long a call waits for its container, idle and being stopped, before it is told to come
# back.
HELD_FOR = 20.0
STOPPING = "the sandbox was idle, and is being stopped: make the call again in a minute"


def socket_path_problem(path: Path) -> str | None:
    """Why the server can't connect to the sandbox's socket path, or None when it fits."""
    length = len(os.fsencode(path))
    if length <= MAX_SOCKET_PATH:
        return None
    return (
        f"the sandbox's socket path takes {length} bytes, and a unix socket's at most "
        f"{MAX_SOCKET_PATH}: set CLIQUET_SANDBOX_SOCKETS to a shorter folder."
    )


def wait_for_socket(path: Path, seconds: float = SOCKET_WAIT) -> None:
    """Wait until the sandbox has opened its socket, for at most `seconds`."""
    deadline = time.monotonic() + seconds
    while time.monotonic() < deadline:
        if path.is_socket():
            return
        time.sleep(0.05)
    raise SandboxFault("the sandbox didn't open its socket")


class DockerExecutor:
    """One sandbox container per owner, on this machine's Docker."""

    def __init__(
        self,
        api: DockerApi,
        database: Database,
        sockets: Path,
        *,
        sockets_host: Path,
        sockets_volume: str | None = None,
        image: str = DEFAULT_SANDBOX_IMAGE,
        prefix: str = DEFAULT_PREFIX,
        idle_seconds: int = DEFAULT_SANDBOX_IDLE_SECONDS,
        memory_mb: int = DEFAULT_SANDBOX_MEMORY_MB,
        sdk_root: Path | None = None,
        clock: Callable[[], datetime] | None = None,
        monotonic: Callable[[], float] | None = None,
        wheels: Wheels | None = None,
    ) -> None:
        self._api = api
        self._database = database
        self._sockets = Path(sockets)
        self._spec = ContainerSpec(prefix, sockets_host, sockets_volume, memory_mb)
        self._image = image
        self._clock = clock or utc_now
        self._wheels = wheels or Wheels(default_cache(), sdk=sdk_root)
        # Each owner's, held while their container is made, started or removed.
        self._locks: KeyedLocks[str, threading.Lock] = KeyedLocks(threading.Lock)
        # Held for a moment, to read or change what is kept of every owner.
        self._guard = threading.Lock()
        self._clients: dict[str, SandboxClient] = {}
        self._sdk = SdkArchive(sdk_root)
        # How many owners' containers are set up at once, since each takes a while.
        self._setups = threading.Semaphore(SETUPS_AT_ONCE)
        # The calls under way in each owner's sandbox, and when it last took one, to stop the
        # ones left idle.
        self._idle = idle_seconds
        self._monotonic = monotonic or time.monotonic
        self._traffic: dict[str, Traffic] = {}
        self._used: dict[str, float] = {}
        # Once a minute, or once per idle time when that is shorter.
        self._sweeper = Repeated(
            "sandbox-idle",
            self.stop_idle,
            every=min(float(idle_seconds), 60.0),
            failed="unexpected: the idle sandboxes weren't stopped",
        )
        if self._idle > 0:
            self._sweeper.start()

    def sandbox(self, owner: str) -> SandboxClient:
        """The client for this owner's container, started or set up again if it isn't there."""
        with self._locks[owner]:
            return self._set_up(owner)

    def close(self) -> None:
        """Close the clients and stop the sweeper. Never removes a container."""
        self._sweeper.close()
        with self._guard:
            clients = list(self._clients.values())
            self._clients.clear()
        for client in clients:
            client.close()
        self._api.close()

    def stop_idle(self) -> None:
        """Stop the containers no call has used for `idle_seconds`, so a small host can rest."""
        if self._idle <= 0:
            return
        now = self._monotonic()
        with self._guard:
            owners = list(self._clients)
        for owner in owners:
            # A call that comes while its container is being stopped waits, then wakes it.
            with self._traffic_in(owner).hold(0) as idle:
                last = self._used.get(owner)
                if idle and last is not None and now - last >= self._idle:
                    self._stop(owner)

    def _stop(self, owner: str) -> None:
        """Stop the owner's idle container. Expects its new calls to be held back."""
        name = self._spec.name(owner)
        try:
            self._api.stop(name)
        except SandboxError as error:
            _log.warning("sandbox %s: not stopped after %s s idle: %s", name, self._idle, error)
            return
        self._used.pop(owner, None)
        _log.info("sandbox %s: stopped after %s s idle", name, self._idle)

    def sweep(self, owners: set[str]) -> None:
        """Remove the containers and volumes of owners the server no longer has."""
        for name in self._api.containers(label="cliquet.sandbox=1"):
            if not name.startswith(self._spec.prefix):
                continue  # another server's container
            owner = name[len(self._spec.prefix) :]
            if not owner or owner in owners:
                continue
            try:
                self._remove(owner)
            except SandboxError as error:
                _log.warning("sandbox %s: not swept at boot: %s", name, error)

    def _set_up(self, owner: str) -> SandboxClient:
        """The owner's client, from their container: the one that is there when it is as this
        server would make it, started again if it was stopped, or else a new one. Expects the
        owner's lock, so that one container is made once."""
        wanted = self._sdk.hash()
        info = self._database.sandbox(owner)
        socket = self._socket(owner)
        problem = socket_path_problem(socket)
        if problem is not None:
            raise SandboxFault(problem)
        try:
            found = self._api.inspect(self._spec.name(owner))
        except SandboxError as error:
            raise self._failure(None, error) from error
        if info is not None and found is not None and self._spec.as_made(info, found, wanted):
            state = found.get("State") or {}
            if state.get("Running") is True:
                client = self._clients.get(owner) or self._client(socket, info.token, owner)
                return self._keep(owner, client)
            if state.get("Status") == "exited" and info.token:
                try:
                    return self._wake(owner, info, socket)
                except OwnerGone:
                    raise
                except SandboxError:
                    pass  # the container can't come back: it is made anew
        return self._make(owner, info, socket, wanted)

    def _wake(self, owner: str, info: SandboxInfo, socket: Path) -> SandboxClient:
        """Start a container that was set up and stopped, and wait for its service."""
        started = time.monotonic()
        self._api.start(info.name)
        self._wait_until_it_answers(socket, info.token, owner)
        client = self._clients.get(owner) or self._client(socket, info.token, owner)
        woken = SandboxInfo(owner, info.name, str(socket), info.token, info.sdk, self._clock())
        self._save(woken, client)
        _log.info("sandbox %s: awake in %.1f s", info.name, time.monotonic() - started)
        return self._keep(owner, client)

    def _make(
        self, owner: str, info: SandboxInfo | None, socket: Path, wanted: str
    ) -> SandboxClient:
        """Make the owner's container, in place of any that is there and of the one their row,
        `info`, names, and set it up with the SDK whose hash is `wanted`. One that didn't set
        up is removed. Expects the owner's lock."""
        name = self._spec.name(owner)
        token = info.token if info is not None and info.token else new_sandbox_token()
        container: str | None = None
        try:
            self._share_sdk(socket)
            if info is not None and info.name != name:
                # A container named for another prefix, as on Sprites: it serves nobody now.
                self._api.remove(info.name)
            with self._setups:
                self._api.remove(name)
                # Labelled, so an operator finds every volume the server made.
                for volume in (self._spec.volume(owner), self._spec.venv(owner)):
                    self._api.create_volume(
                        volume, labels={"cliquet.sandbox": "1", "cliquet.owner": owner}
                    )
                # This setup's marker: a container made again must wait for its own setup.
                setup = secrets.token_hex(8)
                container = self._api.create(
                    name,
                    image=self._image,
                    env={"CLIQUET_SANDBOX_TOKEN": token, "CLIQUET_SANDBOX_SETUP": setup},
                    labels=self._spec.labels(owner, wanted),
                    host_config=self._spec.host_config(owner),
                    subpath=self._spec.sockets_volume is not None,
                )
                self._api.start(container)
                ran = self._api.exec(container, ["sh", "-c", SETUP])
                if ran.code != 0:
                    raise SandboxFault(
                        f"setting up the sandbox failed: {(ran.stdout + ran.stderr)[-2000:]}"
                    )
                wait_for_socket(socket)
                self._wait_until_it_answers(socket, token, owner)
        except SandboxError as error:
            failure = self._failure(container, error)
            if container is not None:
                # A container that didn't set up would answer nothing for ever: remove it.
                with contextlib.suppress(SandboxError):
                    self._api.remove(container)
            raise failure from error
        client = self._client(socket, token, owner)
        self._save(SandboxInfo(owner, name, str(socket), token, wanted, self._clock()), client)
        return self._keep(owner, client)

    def _share_sdk(self, socket: Path) -> None:
        """Put the SDK in the folder of the container's socket, where its setup reads it, and
        make room for the socket. The container's own user reads and writes there, and may not
        be the server's: the folder is open to every user."""
        socket.parent.mkdir(parents=True, exist_ok=True)
        socket.parent.chmod(0o777)
        # Not `write_bytes`: a path app code can write must not be followed when it is a link.
        # Readable by all: the container's user, not the server's, unpacks it.
        write_atomically(socket.parent / "sdk.tar.gz", self._sdk.archive(), mode=0o644)
        # A socket left by the container before: the new sandbox can't bind it.
        socket.unlink(missing_ok=True)

    def _keep(self, owner: str, client: SandboxClient) -> SandboxClient:
        """Keep `client` as the owner's, and that it was just used."""
        self._clients[owner] = client
        self._note_used(owner)
        return client

    def _wait_until_it_answers(self, socket: Path, token: str, owner: str) -> None:
        """Wait for the service in the owner's container, just started. The probe never wakes
        it: this thread holds the owner's lock, which a wake takes."""
        probe = self._client(socket, token, owner, wake=False)
        try:
            wait_until_healthy(probe)
        finally:
            probe.close()

    def _save(self, info: SandboxInfo, client: SandboxClient) -> None:
        """Keep the record of the owner's container just set up or woken, or, when their
        account was deleted meanwhile, close its client and remove it, as `save_or_destroy`
        says. Expects the owner's lock."""

        def destroy() -> None:
            client.close()
            self._destroy(info.login)

        save_or_destroy(lambda: self._database.save_sandbox(info), destroy, info.login)

    def destroy(self, owner: str) -> None:
        """Remove the owner's container, the one its record names with another prefix, both
        its volumes and its socket's folder, and forget its client."""
        with self._locks[owned(owner)]:
            self._destroy(owner)

    def _destroy(self, owner: str) -> None:
        """What `destroy` does. Expects the owner's lock."""
        with self._guard:
            client = self._clients.pop(owner, None)
        if client is not None:
            client.close()
        self._used.pop(owner, None)
        info = self._database.sandbox(owner)
        if info is not None and info.name != self._spec.name(owner):
            self._api.remove(info.name)
        self._remove(owner)
        shutil.rmtree(self._socket(owner).parent, ignore_errors=True)

    def _remove(self, owner: str) -> None:
        """Remove the owner's container and both its volumes."""
        self._api.remove(self._spec.name(owner))
        self._api.remove_volume(self._spec.volume(owner))
        self._api.remove_volume(self._spec.venv(owner))

    def _note_used(self, owner: str) -> None:
        self._used[owner] = self._monotonic()

    @contextlib.contextmanager
    def _call_in(self, owner: str) -> Generator[None]:
        """A call to the owner's container: it may not be stopped until the call ends, and may
        rest once it has been idle long enough after."""
        with self._traffic_in(owner).call(HELD_FOR, STOPPING):
            self._note_used(owner)
            try:
                yield
            finally:
                self._note_used(owner)

    def _traffic_in(self, owner: str) -> Traffic:
        with self._guard:
            return self._traffic.setdefault(owner, Traffic())

    def _failure(self, container: str | None, error: SandboxError) -> SandboxError:
        """Why a container wasn't set up, in Cliquet's words, with what it printed."""
        said = str(error).strip()
        if not said.endswith((".", "!", "?")):
            said = f"{said}."
        tail = self._tail(container) if container is not None else ""
        # A daemon that can't be reached is worth another call; a setup that failed is not.
        fault = SandboxAway if isinstance(error, SandboxAway) else SandboxFault
        return fault(
            f"the sandbox container didn't start: {said} Its log ends with: {tail}"
            if tail
            else f"the sandbox container didn't start: {said}"
        )

    def _tail(self, container: str) -> str:
        """The last lines the container printed: nothing when it has no log to read."""
        try:
            text = self._api.logs(container, tail=20)
        except SandboxError:
            return ""
        return "\n".join(text.splitlines()[-20:])

    def _client(self, socket: Path, token: str, owner: str, *, wake: bool = True) -> SandboxClient:
        """A client for this owner's sandbox: the probe of a setup passes `wake=False`."""
        return SandboxClient(
            "http://sandbox",
            token,
            socket=str(socket),
            wheels=self._wheels,
            calls=lambda: self._call_in(owner),
            wake=(lambda: self._wake_client(owner)) if wake else None,
        )

    def _wake_client(self, owner: str) -> None:
        """Start the owner's container again if it was stopped, for a client's next retry."""
        self.sandbox(owner)

    def _socket(self, owner: str) -> Path:
        """This owner's socket, which only its sandbox can be reached on."""
        return self._sockets / owner / "sandbox.sock"
