"""How a new Sprite is made and set up with the sandbox as its service.

In a Sprite, the sandbox runs as a user of its own, `cliquet`, and starts each owner's app code
as that owner's own Unix user, through the root-owned launcher of `cliquet.launcher`: whatever
the number of owners, so that app code never runs as the sandbox, which holds its token. Python,
the SDK and the browser are root's, for every owner's user to read.
"""

import contextlib
import logging
import threading
import time
from collections.abc import Callable
from datetime import datetime
from pathlib import Path
from typing import Any

from cliquet.launcher import SERVICE, launcher_script, sudoers_rule
from cliquet_server.db import Database, Shard
from cliquet_server.executor import (
    SandboxClient,
    SandboxError,
    SandboxFault,
    SdkArchive,
    save_or_destroy,
    wait_until_healthy,
)
from cliquet_server.sprites_api import SpritesApi

_log = logging.getLogger(__name__)

# Where things are in a Sprite. What root installs, for every user to read and only root to
# write: uv, the launcher and the script that starts the sandbox in `bin`, Python, the SDK, the
# sandbox's own environment, the browser, and the shard's name.
INSTALLED = "/opt/cliquet"
# What changes: the home of the sandbox's user, which only it enters, with its token, its
# versions' wheels and uv's cache, then the two folders of the launcher. Each owner passes
# through `OWNERS` to their own folder, and `LAUNCHER_STATE` is root's alone.
KEPT = "/var/lib/cliquet"
SERVICE_HOME = f"{KEPT}/service"
OWNERS = f"{KEPT}/apps"
LAUNCHER_STATE = f"{KEPT}/state"
LAUNCHER_PATH = f"{INSTALLED}/bin/launcher"
START_PATH = f"{INSTALLED}/bin/start-sandbox"
# The home of the Sprite's own user, where the server's files arrive. That user is root's
# equal, through `sudo`: the setup closes its home to every other user.
SENT = "/home/sprite"

LAUNCHER = launcher_script(Path(OWNERS), Path(LAUNCHER_STATE), SERVICE)
"""The launcher as a Sprite holds it: every start finds `/.sprite` empty."""
SUDOERS = sudoers_rule(Path(LAUNCHER_PATH), SERVICE)
"""All the sandbox's user may do as root: run the launcher."""

START_SANDBOX = f"""\
#!/bin/bash
# Starts Cliquet's sandbox in a Sprite, written from cliquet_server/sprite_setup.py: edit it there.
#
# The Sprite's service runs it as the Sprite's own user: it starts again as the sandbox's
# user, which may run the launcher through sudo and nothing else.
set -euo pipefail
if [ "$(id -un)" != {SERVICE} ]; then
\texec sudo -n -u {SERVICE} {START_PATH}
fi
export HOME={SERVICE_HOME}
export PATH={INSTALLED}/bin:/usr/local/bin:/usr/bin:/bin
export LANG=C.UTF-8
export UV_CACHE_DIR={SERVICE_HOME}/uv-cache
export UV_PYTHON_INSTALL_DIR={INSTALLED}/python
export UV_PYTHON_DOWNLOADS=never
export CLIQUET_SDK_PATH={INSTALLED}/sdk
export PLAYWRIGHT_BROWSERS_PATH={INSTALLED}/browsers
token=$(cat {SERVICE_HOME}/token)
shard=$(cat {INSTALLED}/shard)
export CLIQUET_SANDBOX_TOKEN=$token
cd {SERVICE_HOME}
exec {INSTALLED}/venv/bin/python -m cliquet.cli sandbox --host 0.0.0.0 --port 8080 \\
\t--root {SERVICE_HOME}/sandbox --launcher {LAUNCHER_PATH} --shard "$shard"
"""

SETUP = f"""\
#!/bin/bash
# Sets up a new Sprite for Cliquet, written from cliquet_server/sprite_setup.py: edit it there.
#
# Root runs it once, on a Sprite just made, before any app code runs there. Its one argument is
# the shard the Sprite is. The server's files are in the home of the Sprite's own user.
set -euo pipefail
export PATH=/usr/local/sbin:/usr/local/bin:/usr/sbin:/usr/bin:/sbin:/bin
export HOME=/root
umask 022
if [ $# -ne 1 ] || [ -z "$1" ]; then
\techo "cliquet-setup: give the shard this Sprite is, and nothing else" >&2
\texit 64
fi
shard=$1
sent={SENT}
installed={INSTALLED}
home={SERVICE_HOME}

# The Sprite's own user is root's equal: no owner's user reads its home.
chmod 0700 "$sent"

# The sandbox's user, with no password and no shell, and its home, which only it enters.
getent passwd {SERVICE} >/dev/null ||
\tuseradd --system --user-group --no-create-home --home-dir "$home" \\
\t\t--shell /usr/sbin/nologin {SERVICE}
install -d -o root -g root -m 0755 "$installed" "$installed/bin"
install -d -o root -g root -m 0711 {KEPT}
install -d -o {SERVICE} -g {SERVICE} -m 0700 "$home"
install -o {SERVICE} -g {SERVICE} -m 0600 "$sent/sandbox-token" "$home/token"
printf '%s\\n' "$shard" > "$installed/shard"

# uv: the Sprite's own is under /.sprite, off root's PATH, which no owner's process sees.
uv=
for found in /.sprite/bin/uv /usr/local/bin/uv /usr/bin/uv "$sent/.local/bin/uv"; do
\tif [ -x "$found" ]; then
\t\tuv=$found
\t\tbreak
\tfi
done
if [ -z "$uv" ]; then
\techo "cliquet-setup: this Sprite has no uv to install Python with" >&2
\texit 1
fi
install -o root -g root -m 0755 "$uv" "$installed/bin/uv"
export PATH=$installed/bin:$PATH
# The sandbox builds each version offline, from what uv keeps here: its cache is the
# sandbox's own from the start.
export UV_CACHE_DIR=$home/uv-cache
export UV_PYTHON_INSTALL_DIR=$installed/python
export UV_PYTHON_PREFERENCE=only-managed

# Python, the SDK with its bytecode, the sandbox's environment with Monty, which runs agents'
# programs, and the browser: root's, so that every owner's user reads them and none changes them.
uv python install 3.14
rm -rf "$installed/sdk" "$installed/venv"
install -d -o root -g root -m 0755 "$installed/sdk"
tar -xzf "$sent/cliquet-sdk.tar.gz" -C "$installed/sdk" --no-same-owner --no-same-permissions
uv venv --python 3.14 "$installed/venv"
uv pip install --python "$installed/venv/bin/python" --link-mode copy --compile-bytecode \\
\t-e "$installed/sdk[interpreter]"
"$installed/venv/bin/python" -m compileall -q "$installed/sdk/src"
PLAYWRIGHT_BROWSERS_PATH=$installed/browsers \\
\tuv tool run --python 3.14 playwright install --with-deps chromium

# The launcher and what starts the sandbox: root's, like the one rule that lets the sandbox's
# user run the launcher as root. A file with a dot in its name is not read as a rule yet.
install -o root -g root -m 0755 "$sent/cliquet-launcher" {LAUNCHER_PATH}
install -o root -g root -m 0755 "$sent/cliquet-start-sandbox" {START_PATH}
install -o root -g root -m 0440 "$sent/cliquet-sudoers" /etc/sudoers.d/{SERVICE}.new
visudo -cf /etc/sudoers.d/{SERVICE}.new >/dev/null
mv -f /etc/sudoers.d/{SERVICE}.new /etc/sudoers.d/{SERVICE}
chown -R {SERVICE}:{SERVICE} "$home"
# uv leaves lock files that every user may write: no owner's user writes anything here.
chmod -R go-w "$installed"

# Last, once nothing more is installed: the launcher lists the folders every user may write in.
{LAUNCHER_PATH} setup
rm -f "$sent/sandbox-token" "$sent/cliquet-sdk.tar.gz" "$sent/cliquet-launcher" \\
\t"$sent/cliquet-start-sandbox" "$sent/cliquet-sudoers" "$sent/cliquet-setup.sh"
"""

# The Sprite's policies. Measured on 2026-11-13: these are the
# hosts setup and builds ask for. A denied name gets `REFUSED` from the Sprite's own resolver.
SETUP_HOSTS = (
    "pypi.org",
    "files.pythonhosted.org",
    "releases.astral.sh",
    "archive.ubuntu.com",
    "security.ubuntu.com",
    "cdn.playwright.dev",
    "playwright.download.prss.microsoft.com",
    "storage.googleapis.com",
)
_DENY_THE_REST = {"action": "deny", "domain": "*"}
SETUP_POLICY: dict[str, Any] = {
    "rules": [*({"action": "allow", "domain": host} for host in SETUP_HOSTS), _DENY_THE_REST]
}
"""The network while a new Sprite is set up, before any app code has run there."""
BUILD_POLICY: dict[str, Any] = {"rules": [_DENY_THE_REST]}
"""The network from then on: none. The server sends the wheels each version needs.
Never send an empty list of rules: Sprites reads it as no policy, an open network."""
RESOURCES_POLICY: dict[str, Any] = {"memory": {"limit_mb": 8192, "autoscale": False}}
"""Fly's default memory limit, written down so that it is checked. Reaching it restarts the
Sprite, with every app of every owner assigned to it."""

# How many Sprites are set up at once, a minute or two each: after a deploy that changes the
# SDK's code, every Sprite is.
SETUPS_AT_ONCE = 4
# How long a Sprite may take to run a command again once its policies are set.
EXEC_WAIT = 60.0


def is_shard(health: Any, name: str) -> bool:
    """Whether a sandbox's health answer says it is this shard, and runs each owner's apps as
    a user of their own."""
    return (
        isinstance(health, dict) and health.get("launcher") is True and health.get("shard") == name
    )


class SpriteMaker:
    """Makes Sprites, each set up with the sandbox as its service, a few at a time."""

    def __init__(
        self,
        api: SpritesApi,
        database: Database,
        sdk: SdkArchive,
        clock: Callable[[], datetime],
        probe: Callable[[str, str, str], contextlib.AbstractContextManager[SandboxClient]],
    ) -> None:
        """Every Sprite is set up with `sdk`. `probe` gives a client of the sandbox at a URL,
        given its token and its shard's name, on a connection closed after the block."""
        self._api = api
        self._database = database
        self._sdk = sdk
        self._clock = clock
        self._probe = probe
        self._setups = threading.Semaphore(SETUPS_AT_ONCE)

    def make(self, shard: Shard, token: str) -> Shard:
        """Destroy the Sprite if it is there, make it and set it up with `token` as its
        sandbox's, and keep that it is ready, as `save_or_destroy` says. Expects the Sprite's
        lock."""
        wanted = self._sdk.hash()
        name = shard.name
        with self._setups:
            # A Sprite is set up only while new: app code may have changed anything on an old
            # one, so it never gets the setup hosts back.
            started = time.monotonic()

            def step(what: str) -> None:
                _log.info("sandbox %s: %s after %.1f s", name, what, time.monotonic() - started)

            self._api.destroy(name)
            # From here it is not ready, and nobody need ask again for it to be set up. Had
            # Sprites not answered, it would stay as it was, to be tried again.
            self._database.shard_torn_down(shard.id, token)
            sprite = self._api.create(name)
            step("made")
            url = sprite["url"]
            self._set_policies(name, {"network": SETUP_POLICY, "resources": RESOURCES_POLICY})
            self._wait_for_exec(name)
            step("policies set")
            self._write_files(name, self._sdk.archive(), token)
            setup = self._api.exec(name, ["sudo", "-n", "bash", f"{SENT}/cliquet-setup.sh", name])
            step("set up")
            if setup.code != 0:
                raise SandboxError(
                    f"setting up the sandbox failed: {(setup.stdout + setup.stderr)[-2000:]}"
                )
            created = self._api.exec(
                name,
                [
                    "sprite-env",
                    "services",
                    "create",
                    "cliquet-sandbox",
                    "--cmd",
                    "/bin/bash",
                    "--args",
                    START_PATH,
                    "--http-port",
                    "8080",
                    "--no-stream",
                ],
            )
            if created.code != 0:
                raise SandboxError(
                    f"creating the sandbox service failed: "
                    f"{(created.stdout + created.stderr)[-2000:]}"
                )
            step("service created")
            with self._probe(url, token, name) as probe:
                wait_until_healthy(probe)
                self._check_walls(name, probe.health())
            step("sandbox answered")
            # No version is put before the network is down to the build hosts.
            self._set_policies(name, {"network": BUILD_POLICY})
            step("network cut")
            return save_or_destroy(
                lambda: self._database.shard_set_up(shard.id, url, wanted, self._clock()),
                lambda: self._api.destroy(name),
            )

    def _check_walls(self, name: str, health: Any) -> None:
        """Refuse a Sprite whose sandbox doesn't say it is this shard, running each owner's
        apps as a user of their own: owners would share it with nothing between them."""
        if is_shard(health, name):
            return
        said = str(health)[:300]
        raise SandboxFault(
            f"the sandbox set up in the Sprite {name} doesn't say that it is that shard and "
            f"runs each owner's apps as a user of their own. It said {said}. It is not used: "
            "make the call again to set it up anew, and look at the server's log if it fails."
        )

    def _set_policies(self, name: str, policies: dict[str, dict[str, Any]]) -> None:
        """Set each policy, and check it reads back as set. A Sprite is never left open."""
        for kind, body in policies.items():
            self._api.set_policy(name, kind, body)
        for kind, body in policies.items():
            found = self._api.policy(name, kind)
            if found != body:
                raise SandboxError(
                    f"the Sprite's {kind} policy reads back as {str(found)[:300]}, "
                    "not as it was set. The sandbox was not set up: try again later."
                )

    def _wait_for_exec(self, name: str) -> None:
        """Wait until the Sprite runs a command: a new policy may restart its container."""
        deadline = time.monotonic() + EXEC_WAIT
        last = "it didn't answer"
        while time.monotonic() < deadline:
            try:
                if self._api.exec(name, ["true"], timeout=30).code == 0:
                    return
            except SandboxError as error:
                last = str(error)
            time.sleep(0.5)
        raise SandboxError(f"the Sprite didn't come back after its policies were set: {last}")

    def _write_files(self, name: str, archive: bytes, sandbox_token: str) -> None:
        """Send the Sprite what its setup installs, to the home of its own user."""
        self._api.write(name, f"{SENT}/cliquet-sdk.tar.gz", archive)
        self._api.write(name, f"{SENT}/sandbox-token", sandbox_token.encode())
        self._api.write(name, f"{SENT}/cliquet-launcher", LAUNCHER.encode())
        self._api.write(name, f"{SENT}/cliquet-sudoers", SUDOERS.encode())
        self._api.write(name, f"{SENT}/cliquet-start-sandbox", START_SANDBOX.encode())
        self._api.write(name, f"{SENT}/cliquet-setup.sh", SETUP.encode())
