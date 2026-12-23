"""Where sandboxes come from: what every executor does, and the one the settings ask for."""

from typing import Protocol

from cliquet.screenshot import no_browser
from cliquet.wheels import Wheels
from cliquet_server.db import Database
from cliquet_server.sdk import server_sdk
from cliquet_server.settings import Settings

from .client import SandboxClient
from .docker import DockerExecutor
from .docker_api import DockerApi
from .local import LocalExecutor
from .sprites import SpritesExecutor
from .sprites_api import SpritesApi


class Executor(Protocol):
    """Where sandboxes come from."""

    def sandbox(self, owner: str) -> SandboxClient:
        """The client for this owner's sandbox, started or woken if needed."""
        ...

    def sweep(self, owners: set[str]) -> None:
        """As the server starts: remove what this executor left for owners the server no
        longer has, and bring its sandboxes in line with the settings. It never holds the
        start up for long."""
        ...

    def destroy(self, owner: str) -> None:
        """Destroy this owner's sandbox and all it keeps, and forget its client, under the
        owner's lock: a setup that runs waits, then its own record is refused. Where owners
        share a sandbox, the owner is removed from theirs, which is destroyed once nobody is
        left on it. It never sets a sandbox up, and a sandbox that isn't there is fine."""
        ...

    def close(self) -> None:
        """Stop what the executor runs."""
        ...


def no_screenshots(executor: Executor) -> str | None:
    """That `executor`'s sandbox can take no screenshot nor click, why, and how to get a
    browser, when the server can tell: only the local executor's sandbox runs on this machine,
    with what `find_browser` reads of its environment. Docker's image and each Sprite's setup
    install Chromium."""
    why = no_browser() if isinstance(executor, LocalExecutor) else None
    return None if why is None else f"Screenshots and clicks can't be taken on this server: {why}"


def make_executor(settings: Settings, database: Database) -> Executor:
    """The executor the settings ask for, building apps against the SDK's folder `server_sdk`
    finds."""
    sdk = server_sdk(settings.data_dir)
    wheels = Wheels(settings.data_dir / "wheels", sdk=sdk)
    match settings.executor:
        case "local":
            return LocalExecutor(settings.data_dir / "sandbox", wheels, sdk)
        case "sprites":
            assert settings.sprites_token is not None
            token = settings.sprites_token.get_secret_value()
            return SpritesExecutor(
                SpritesApi(token),
                database,
                token,
                prefix=settings.sprites_prefix,
                owners_per_sprite=settings.sprites_owners_per_sprite,
                sdk_root=sdk,
                wheels=wheels,
            )
        case "docker":
            return DockerExecutor(
                DockerApi(settings.docker_socket),
                database,
                settings.sandbox_sockets,
                sockets_host=settings.sandbox_sockets_host,
                sockets_volume=settings.sandbox_sockets_volume,
                image=settings.sandbox_image,
                prefix=settings.sandbox_prefix,
                idle_seconds=settings.sandbox_idle_seconds,
                memory_mb=settings.sandbox_memory_mb,
                sdk_root=sdk,
                wheels=wheels,
            )
