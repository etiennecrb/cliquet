"""The commands that serve: `run`, until stopped, and the first try on a person's machine, which
`start` serves, `mcp` starts for a coding agent and passes its requests on to, and `stop` stops.
A file in the data folder, which the first try locks, names its process and its port."""

import contextlib
import fcntl
import getpass
import json
import logging
import os
import signal
import socket
import subprocess
import sys
import threading
import time
import webbrowser
from collections.abc import Callable
from pathlib import Path
from typing import Any, TextIO

import httpx
import platformdirs
import uvicorn
from starlette.types import ASGIApp

from cliquet_server.addresses import LOCAL_PORT, local_agents, me_address
from cliquet_server.app import create_app
from cliquet_server.bridge import Server, answered_build, bridge, health
from cliquet_server.build import this_build
from cliquet_server.identity import login_problem, name_login
from cliquet_server.middleware import LocalHosts
from cliquet_server.settings import LOCAL_NAMES, Settings, SettingsError, has_web_sign_in, how_used

_log = logging.getLogger(__name__)

# Where `start` sends a person who wants app code in a sandbox.
_COMPOSE_DOCS = "https://cliquet.dev/docs/guides/self-hosting/compose/"
# How long `start` waits for the server to answer before it opens the console.
_BROWSER_WAIT = 60
# How long `mcp` waits for the server to answer, and `stop` for it to stop, in seconds.
_SERVER_WAIT = 60
_STOP_WAIT = 30
# How large the log of a server that `mcp` starts grows before it starts a new one, in bytes.
_LOG_LIMIT = 1_000_000


def warn_about_root(settings: Settings) -> None:
    """Say that the local executor runs app code as root, where the read-only modes hold nothing."""
    if settings.executor == "local" and os.geteuid() == 0:
        _log.warning(
            "the server runs as root: app code under the local executor can write anywhere, "
            "and a query or a view that writes is not refused. Run the server as a user of its own."
        )


def run(host: str, port: int) -> int:
    """Read the settings, open the database, say where the server listens, and serve it
    until stopped."""
    settings = Settings.from_env()
    app = create_app(settings)
    # After the app is made: a server that refuses to start says only why.
    warn_about_root(settings)
    _log.info("listening on http://%s:%s, data in %s", host, port, settings.data_dir)
    _serve(app, settings, host, port)
    return 0


def _serve(app: ASGIApp, settings: Settings, host: str, port: int) -> None:
    """Serve the app until stopped: on a local address, only to requests for a local name."""
    if host in LOCAL_NAMES:
        app = LocalHosts(app, settings.base_url)
    uvicorn.run(app, host=host, port=port, log_level="warning")


def start(port: int, *, browser: bool, by_mcp: bool = False) -> int:
    """Serve a first try on this machine, say how to connect a coding agent to it, and open
    the console in the browser once it answers. With `by_mcp`, its pid file says that an
    agent's `mcp` started it."""
    host = "127.0.0.1"
    settings = _start_settings(port)
    if port_taken(host, port):
        print(
            f"cliquet-server: port {port} is in use, maybe by a Cliquet server started "
            "already: stop it, or pass --port with another port.",
            file=sys.stderr,
        )
        return 1
    pid_file = _pid_file(settings)
    claimed = _claim(pid_file, port, by_mcp=by_mcp)
    if claimed is None:
        running = _running(pid_file)
        print(
            f"cliquet-server: a Cliquet server runs already with its data in "
            f"{settings.data_dir}: stop it first, with cliquet-server stop "
            f"--port {running[1] if running else port}.",
            file=sys.stderr,
        )
        return 1
    # SIGTERM, as `stop` sends, ends it as Ctrl+C does, through this `finally`: uvicorn shuts
    # down, then raises the signal again, to this handler.
    terminated = signal.signal(signal.SIGTERM, signal.default_int_handler)
    try:
        app = create_app(settings, first_try=True)
        warn_about_root(settings)
        print(_start_text(settings, port), flush=True)
        # A server with no web sign-in has no console to open.
        if browser and _has_display() and has_web_sign_in(settings):
            address = f"http://{host}:{port}"
            threading.Thread(
                target=_open_console,
                args=(address, settings.base_url),
                name="browser",
                daemon=True,
            ).start()
        _serve(app, settings, host, port)
    finally:
        signal.signal(signal.SIGTERM, terminated)
        pid_file.unlink(missing_ok=True)
        claimed.close()
    return 0


def _start_settings(port: int, *, login: bool = True) -> Settings:
    """The settings of `start`: the environment's, over a first try's defaults. These are a
    data folder in the person's home, the port's local address, and, with `login`, the
    development login as the person's user name."""
    env = {name: value for name, value in os.environ.items() if value}
    defaults = {
        "CLIQUET_DATA_DIR": platformdirs.user_data_dir("cliquet"),
        "CLIQUET_BASE_URL": f"http://127.0.0.1:{port}",
    }
    # Not beside another sign-in the environment gives, which the mode is inferred from.
    other = "CLIQUET_EMBED_TOKEN" in env or any(name.startswith("CLIQUET_OIDC_") for name in env)
    wanted = login and "CLIQUET_DEV_LOGIN" not in env and not other
    if wanted and env.get("CLIQUET_AUTH", "dev") == "dev":
        defaults["CLIQUET_DEV_LOGIN"] = _user_login()
    return Settings.from_env({**defaults, **env})


def _pid_file(settings: Settings) -> Path:
    """The file that names the process `start` serves from, and its port, while it does."""
    return settings.data_dir / "server.pid"


def _claim(pid_file: Path, port: int, *, by_mcp: bool = False) -> TextIO | None:
    """Lock the pid file, and write this process, its port and its build in it, and with
    `by_mcp` that an agent's `mcp` started it: None when another `start` holds it. The lock
    lasts while the file is open, and ends with the process, however it ends, so a pid file
    nobody holds names nobody."""
    pid_file.parent.mkdir(parents=True, exist_ok=True)
    handle = pid_file.open("a+")
    try:
        fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
        # Not the file of a server that removed it as it stopped.
        if os.fstat(handle.fileno()).st_ino != pid_file.stat().st_ino:
            raise BlockingIOError
    except OSError:
        handle.close()
        return None
    handle.truncate(0)
    record = {"pid": os.getpid(), "port": port, "build": this_build().id}
    handle.write(json.dumps(record | ({"by": "mcp"} if by_mcp else {})))
    handle.flush()
    return handle


def _holder(pid_file: Path) -> dict[str, Any] | None:
    """What the `start` that holds the pid file wrote in it, if one does."""
    try:
        with pid_file.open() as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_SH | fcntl.LOCK_NB)
            except BlockingIOError:
                record = json.loads(handle.read())
                return record if isinstance(record, dict) else None
    except OSError, ValueError:
        pass
    return None


def _running(pid_file: Path) -> tuple[int, int] | None:
    """The process and the port of the `start` that holds the pid file, if one does."""
    record = _holder(pid_file)
    if record is None:
        return None
    try:
        return int(record["pid"]), int(record["port"])
    except ValueError, TypeError, KeyError:
        return None


def mcp(port: int, *, browser: bool) -> int:
    """Pass an agent's MCP requests over stdio on to the server on the port, after starting
    it in the background when nothing answers there, or in place of an older one that an
    agent's `mcp` started."""
    settings = _start_settings(port, login=False)
    address = f"http://127.0.0.1:{port}"
    stopped = health(address) is None
    # Only a first start opens the console: not one when another agent's started it already.
    server = Server(
        address,
        _SERVER_WAIT,
        _starter(settings, port, browser=browser and stopped),
        _replacer(settings, port),
    )
    if stopped:
        server.start()
    bridge(server).run("stdio", show_banner=False)
    return 0


def _starter(
    settings: Settings, port: int, *, browser: bool
) -> Callable[[], Callable[[], str | None]]:
    """What starts the server in the background for the bridge, as `_start_in_background`
    does: the first time with the console in the browser, if `browser`, and never again, so
    a start after the server stopped opens no tab in the middle of a session."""
    opens = browser

    def start() -> Callable[[], str | None]:
        nonlocal opens
        first, opens = opens, False
        return _start_in_background(settings, port, browser=first)

    return start


def _start_in_background(
    settings: Settings, port: int, *, browser: bool
) -> Callable[[], str | None]:
    """Run `start` on the port in a process of its own, which outlives this one, with its
    output in the data folder's `server.log`, which moves to `server.log.1` first once it is
    over `_LOG_LIMIT` bytes. Return what says why it stopped, if it did while no other `start`
    runs: one that another agent's `mcp` ran, say, serves instead."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    log = settings.data_dir / "server.log"
    with contextlib.suppress(FileNotFoundError):
        if log.stat().st_size > _LOG_LIMIT:
            log.replace(log.with_name("server.log.1"))
    command = [sys.executable, "-m", "cliquet_server.cli", "start", "--port", str(port), "--by-mcp"]
    if not browser:
        command.append("--no-browser")
    with log.open("ab") as output:
        child = subprocess.Popen(
            command,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
    _log.info("starting the server on port %s, with its log in %s", port, log)

    def failed() -> str | None:
        if child.poll() is None or _running(_pid_file(settings)) is not None:
            return None
        said = log.read_text(errors="replace").strip().splitlines() or [""]
        return f"The Cliquet server didn't start: {said[-1]} (from its log, {log})"

    return failed


def stop(port: int) -> int:
    """Stop the server that `start` serves on the port, and wait for its process to end."""
    settings = _start_settings(port, login=False)
    pid_file = _pid_file(settings)
    running = _running(pid_file)
    if running is None or running[1] != port:
        if health(f"http://127.0.0.1:{port}") is None:
            print(f"No Cliquet server runs on port {port}.")
            return 0
        print(
            f"cliquet-server: the Cliquet server on port {port} isn't one that start runs with "
            f"its data in {settings.data_dir}: stop it where it runs.",
            file=sys.stderr,
        )
        return 1
    if not _stopped(pid_file, running[0]):
        print(
            f"cliquet-server: the server on port {port} didn't stop within {_STOP_WAIT} "
            f"seconds: stop its process, {running[0]}, yourself.",
            file=sys.stderr,
        )
        return 1
    print(f"Stopped the Cliquet server on port {port}.")
    return 0


def _stopped(pid_file: Path, pid: int) -> bool:
    """Ask the `start` process `pid` to stop, and wait up to `_STOP_WAIT` seconds for it to let
    go of the pid file: whether it did."""
    with contextlib.suppress(ProcessLookupError):
        os.kill(pid, signal.SIGTERM)
    deadline = time.monotonic() + _STOP_WAIT
    while _running(pid_file) is not None:
        if time.monotonic() > deadline:
            return False
        time.sleep(0.1)
    return True


def _replacer(settings: Settings, port: int) -> Callable[[str], str | None]:
    """What stops the server on the port for the bridge, to start its own build in its place:
    only one of the build `/healthz` named, that an agent's `mcp` started with this data
    folder, as its pid file says. It returns None once that server is gone, else why it
    isn't, and raises TimeoutError when it didn't stop in time."""
    pid_file = _pid_file(settings)
    address = f"http://127.0.0.1:{port}"
    refused = f"{pid_file} doesn't say that cliquet-server mcp started it"

    def replace(build: str) -> str | None:
        record = _holder(pid_file) or {}
        if record.get("build") != build:
            # The pid file names no server of that build: it stopped, or another agent's
            # bridge replaced it, unless it still answers, as one that `run` serves does.
            still = health(address)
            return refused if still is not None and answered_build(still) == build else None
        if record.get("by") != "mcp" or record.get("port") != port:
            return refused
        try:
            stopped = _stopped(pid_file, int(record["pid"]))
        except (OSError, ValueError, KeyError) as error:
            return f"it can't be stopped: {error}"
        if not stopped:
            raise TimeoutError(f"it didn't stop within {_STOP_WAIT} seconds")
        return None

    return replace


def _user_login() -> str:
    """The login the person's user name reads as, or why it reads as none."""
    try:
        user = getpass.getuser()
    except OSError:
        user = ""
    login = name_login(user)
    if login is None or login_problem(login) is not None:
        raise SettingsError(
            f"your user name, {user!r}, can't be a login: set CLIQUET_DEV_LOGIN to the login to "
            "sign in as, such as sam"
        )
    return login


def port_taken(host: str, port: int) -> bool:
    """Whether something listens on the port already."""
    with socket.socket() as probe:
        # As uvicorn binds: a port that only a closed connection still holds is free.
        probe.setsockopt(socket.SOL_SOCKET, socket.SO_REUSEADDR, 1)
        try:
            probe.bind((host, port))
        except OSError:
            return True
    return False


def _start_text(settings: Settings, port: int) -> str:
    """What `start` says: where the server is, or with no web sign-in how it is used, what it
    is, how to connect an agent, and how to stop it: with Ctrl+C in a terminal, else with
    `stop`, as for a server that `mcp` started."""
    if has_web_sign_in(settings):
        who = f", where you're signed in as {settings.dev_login}" if settings.dev_login else ""
        lines = [f"Cliquet starts at {settings.base_url}/{who}."]
    else:
        lines = [f"Cliquet starts at {settings.base_url}. {how_used(settings)}"]
    if settings.executor == "local":
        lines.append(
            "Dev preview, not for production: the local executor runs app code as you, with "
            f"your files and network. Docker Compose runs it in a sandbox: {_COMPOSE_DOCS}"
        )
    else:
        lines.append("Dev preview, not for production.")
    lines += [f"Data: {settings.data_dir}", ""]
    agents = local_agents(settings, bridged=True)
    if agents is not None:
        for agent, (_, command) in agents.items():
            lines += [f"To connect {agent}, run:", f"  {command}"]
    else:
        lines.append(f"Connect your agent to {me_address(settings.base_url)}")
    if sys.stdout.isatty():
        lines += ["", "Press Ctrl+C to stop."]
    else:
        stop = "cliquet-server stop" + (f" --port {port}" if port != LOCAL_PORT else "")
        lines += ["", f"Run {stop} to stop it."]
    return "\n".join(lines)


def _has_display() -> bool:
    """Whether a browser can open here: always on macOS, and with a display on Linux."""
    return sys.platform == "darwin" or bool(
        os.environ.get("DISPLAY") or os.environ.get("WAYLAND_DISPLAY")
    )


def _open_console(address: str, base_url: str) -> None:
    """Open the console in the browser once the server at `address` answers, if it does
    within `_BROWSER_WAIT` seconds."""
    deadline = time.monotonic() + _BROWSER_WAIT
    while time.monotonic() < deadline:
        try:
            # Any answer will do: a part that fails says so on the console's pages.
            httpx.get(f"{address}/healthz", timeout=1, trust_env=False)
        except httpx.TransportError:
            time.sleep(0.1)
            continue
        webbrowser.open(f"{base_url}/")
        return
