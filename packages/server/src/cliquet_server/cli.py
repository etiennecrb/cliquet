"""The `cliquet-server` command line."""

import argparse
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
from collections.abc import Callable, Generator
from pathlib import Path
from typing import Any, TextIO

import httpx
import platformdirs
import uvicorn
from starlette.types import ASGIApp

from cliquet.logs import log_to_stderr
from cliquet_server import __version__
from cliquet_server.accounts import Accounts
from cliquet_server.app import create_app
from cliquet_server.app_auth import (
    LOCAL_PORT,
    app_address,
    has_web_sign_in,
    how_used,
    local_agents,
    me_address,
)
from cliquet_server.apps import Apps
from cliquet_server.bridge import Server, answered_build, bridge, health
from cliquet_server.build import this_build
from cliquet_server.builder import Builder, builder_enabled
from cliquet_server.candidate import PublishRefused
from cliquet_server.clock import utc_now
from cliquet_server.db import AppExists, Database, Forgotten, Right, open_database
from cliquet_server.executor import BuildProblems, SandboxError, make_executor
from cliquet_server.identity import login_problem, name_login
from cliquet_server.middleware import LocalHosts
from cliquet_server.migrations import DatabaseRefused
from cliquet_server.settings import LOCAL_NAMES, Settings, SettingsError

# Named, not `__name__`: run as `python -m cliquet_server.cli`, as `mcp` starts `start`, the
# module is `__main__`, outside the loggers `main` sets up.
_log = logging.getLogger("cliquet_server.cli")

# Where `start` sends a person who wants app code in a sandbox.
_COMPOSE_DOCS = "https://cliquet.dev/docs/guides/self-hosting/compose/"
# How long `start` waits for the server to answer before it opens the console.
_BROWSER_WAIT = 60
# How long `mcp` waits for the server to answer, and `stop` for it to stop, in seconds.
_SERVER_WAIT = 60
_STOP_WAIT = 30
# How large the log of a server that `mcp` starts grows before it starts a new one, in bytes.
_LOG_LIMIT = 1_000_000


def main(argv: list[str] | None = None) -> int:
    """Run one command, from the process's own arguments unless given, and return its exit code."""
    args = _parser().parse_args(sys.argv[1:] if argv is None else argv)
    # The server's own lines and the SDK's, such as how long each app took to start, or an
    # error's id and traceback: uvicorn sets up only its own loggers. One prefix for both, so
    # `cliquet-server: unexpected:` finds every failure of Cliquet's own.
    log_to_stderr(("cliquet_server", "cliquet"), "cliquet-server: %(message)s")
    try:
        match args.command:
            case "run":
                return _run(args.host, args.port)
            case "start":
                return _start(args.port, browser=not args.no_browser, by_mcp=args.by_mcp)
            case "mcp":
                return _mcp(args.port, browser=not args.no_browser)
            case "stop":
                return _stop(args.port)
            case "import":
                return _import(args.folder, args.owner, args.name, args.email)
            case "grant" | "withdraw":
                return _change_right(args.command, args.login, args.right)
            case "forget-sandbox":
                return _forget_sandbox(args.login)
            case "delete-account":
                return _delete_account(args.login, args.confirm)
    except SettingsError as e:
        print(f"cliquet-server: {e}", file=sys.stderr)
        return 1
    except DatabaseRefused as e:
        if e.__cause__ is None:
            _log.error("%s", e)
        else:
            # A revision that failed is a fault of Cliquet's own.
            _log.error("unexpected: %s", e, exc_info=e.__cause__)
        return 1
    return 2


def _parser() -> argparse.ArgumentParser:
    """The commands, and what each takes."""
    parser = argparse.ArgumentParser(prog="cliquet-server", description="Run the Cliquet server.")
    parser.add_argument("--version", action=_Version)
    commands = parser.add_subparsers(dest="command", required=True)

    run = commands.add_parser("run", help="run the server")
    run.add_argument("--host", default="127.0.0.1", help="the address to listen on")
    run.add_argument("--port", type=int, default=8800, help="the port to listen on")

    start = commands.add_parser(
        "start", help="try Cliquet on this machine: a dev preview, not for production"
    )
    start.add_argument("--port", type=int, default=LOCAL_PORT, help="the port to listen on")
    start.add_argument(
        "--no-browser", action="store_true", help="don't open the console in the browser"
    )
    # Given by `mcp` only: it marks the server as one a newer `mcp` may stop and replace.
    start.add_argument("--by-mcp", action="store_true", help=argparse.SUPPRESS)

    bridged = commands.add_parser(
        "mcp",
        help="connect a coding agent over stdio to the server start runs, starting it if needed",
    )
    bridged.add_argument("--port", type=int, default=LOCAL_PORT, help="the server's port")
    bridged.add_argument(
        "--no-browser",
        action="store_true",
        help="don't open the console in the browser when it starts the server",
    )

    stop = commands.add_parser("stop", help="stop the server that start runs")
    stop.add_argument("--port", type=int, default=LOCAL_PORT, help="the server's port")

    import_app = commands.add_parser("import", help="import an app folder as a new app")
    import_app.add_argument("folder", type=Path, help="the app's folder")
    import_app.add_argument("--owner", required=True, help="the login that will own it")
    import_app.add_argument("--name", help="the app's name, by default the folder's")
    import_app.add_argument(
        "--email",
        help="the email the owner signs in with; needed when the login has no person yet",
    )

    for command, verb in (("grant", "grant a person"), ("withdraw", "withdraw from a person")):
        change = commands.add_parser(command, help=f"{verb} a right across the server")
        change.add_argument("login", help="the person's login")
        change.add_argument("right", help=f"the right: {', '.join(Right)}")

    forget = commands.add_parser(
        "forget-sandbox",
        help="have an owner's sandbox set up again: on Sprites, the whole Sprite they are "
        "assigned to, for every owner on it",
    )
    forget.add_argument("login", help="the owner whose sandbox should be set up again")

    delete = commands.add_parser(
        "delete-account", help="delete a person's account, with everything it owns"
    )
    delete.add_argument("login", help="the person's login")
    delete.add_argument("--confirm", required=True, help="the same login again, to confirm")
    return parser


class _Version(argparse.Action):
    """`--version`: print the version and the build, and exit. The build is read only then,
    not for every command."""

    def __init__(self, option_strings: list[str], dest: str, **_: object) -> None:
        super().__init__(
            option_strings, dest, nargs=0, help="show the version and the build, and exit"
        )

    def __call__(
        self,
        parser: argparse.ArgumentParser,
        namespace: argparse.Namespace,
        values: object,
        option_string: str | None = None,
    ) -> None:
        print(f"cliquet-server {__version__} ({this_build().id})")
        parser.exit()


def _database(settings: Settings) -> contextlib.closing[Database]:
    """The server's database, for a command: closed as its `with` ends."""
    return contextlib.closing(open_database(settings.data_dir, settings.database_url))


@contextlib.contextmanager
def _apps(settings: Settings, database: Database) -> Generator[Apps]:
    """The server's apps, for a command: closed as its `with` ends, then their sandboxes."""
    with (
        contextlib.closing(make_executor(settings, database)) as executor,
        contextlib.closing(Apps(settings, database, executor)) as apps,
    ):
        yield apps


def _import(folder: Path, owner: str, name: str | None, email: str | None) -> int:
    """Import an app folder, publish it, and say where it is served."""
    settings = Settings.from_env()
    _warn_about_root(settings)
    with _database(settings) as database:
        if email is None and database.person_by_login(owner) is None:
            print(
                f"cliquet-server: {owner} has no person yet: pass --email with the email they "
                "sign in with, so that only that email can claim the app",
                file=sys.stderr,
            )
            return 1
        with _apps(settings, database) as apps:
            try:
                live = apps.import_folder(folder, owner, name, email=email)
            except (BuildProblems, PublishRefused, AppExists, ValueError, SandboxError) as error:
                _fail_import(error)
                return 1
    _print_imported(settings, live)
    return 0


def _change_right(command: str, login: str, name: str) -> int:
    """Grant or withdraw a right, and say whether the person holds it now."""
    if name not in Right:
        rights = ", ".join(Right)
        print(
            f"cliquet-server: there is no right called {name!r}: the rights are {rights}.",
            file=sys.stderr,
        )
        return 1
    settings = Settings.from_env()
    with _database(settings) as database:
        change = database.grant if command == "grant" else database.withdraw
        try:
            change(login, Right(name))
        except ValueError as error:
            print(f"cliquet-server: {error}", file=sys.stderr)
            return 1
    print(f"{login} {'now has' if command == 'grant' else 'no longer has'} the right {name}.")
    if name == Right.PLUS:
        print("A running server applies it within a minute.")
    return 0


def _forget_sandbox(login: str) -> int:
    """Have the owner's sandbox set up again, and say what that does and to whom.

    On Sprites, the Sprite the owner is assigned to is marked in the database, for the server
    to set up again once no call runs in it: this process is not the server's. Elsewhere the
    owner's record is removed, and the server sets their sandbox up again once restarted.
    """
    settings = Settings.from_env()
    with _database(settings) as database:
        if settings.executor != "sprites":
            database.delete_sandbox(login)
            print(
                f"Forgot the sandbox for {login}. Restart the server: until then, it keeps "
                "using it."
            )
            return 0
        shard = database.forget_shard(login, utc_now())
    if shard is None:
        print(
            f"{login} is assigned to no Sprite, so there is nothing to forget: their next "
            "call sets one up."
        )
        return 0
    others = len(shard.owners) - 1
    if others:
        shared = "another owner shares" if others == 1 else f"{others} other owners share"
        whose = (
            f"{shared} it with {login}: the apps of all {others + 1} wait while it is set up, "
            "and each is built again at its next call."
        )
    else:
        whose = f"Only {login} is assigned to it."
    print(f"Asked for the Sprite {shard.name} to be set up again. {whose[0].upper()}{whose[1:]}")
    print(
        "A running server sees it within a minute. It holds the Sprite's new calls back, "
        "waits for the ones running to end, then sets it up, which takes a minute or two. "
        "With no server running, the next start does it."
    )
    return 0


def _delete_account(login: str, confirm: str) -> int:
    """Delete the account with this login and everything it owns, or finish a deletion that
    stopped, and say what to delete at the sign-in provider."""
    if confirm != login:
        print(
            f"cliquet-server: to delete the account {login}, pass --confirm {login}: "
            "nothing was deleted.",
            file=sys.stderr,
        )
        return 1
    settings = Settings.from_env()
    with _database(settings) as database:
        account = database.account(login)
        if account is None:
            print(f"cliquet-server: nobody has or had the login {login!r} here.", file=sys.stderr)
            return 1
        if account.deleted_at is not None:
            print(f"The account {login} was deleted already: finishing what is left of it.")
        with _apps(settings, database) as apps:
            builder = Builder(apps, settings) if builder_enabled(settings) else None
            try:
                Accounts(apps, builder).delete(login, forgotten=_print_forgotten)
            except SandboxError as error:
                said = str(error).rstrip(".")
                print(
                    f"cliquet-server: the deletion stopped: {said}. The account is closed: run "
                    "the same command again to finish it.",
                    file=sys.stderr,
                )
                return 1
    print(f"Deleted the account {login} and everything it owned. Its login stays reserved.")
    return 0


def _print_forgotten(forgotten: Forgotten) -> None:
    """Say what was forgotten of the person's identity, for the operator to delete them at
    the sign-in provider, as soon as it is: nothing else keeps it."""
    if forgotten.issuer is None and forgotten.subject is None and forgotten.email is None:
        print("It has no identity to forget: it had none, or an earlier run forgot it.")
        return
    print("Forgot its identity. Delete the person at the sign-in provider too:")
    print(f"  Issuer: {forgotten.issuer or 'none'}")
    print(f"  Subject: {forgotten.subject or 'none'}")
    print(f"  Email: {forgotten.email or 'none'}")


def _print_imported(settings: Settings, live) -> None:
    login, name = live.info.login, live.info.name
    print(f"Imported {login}/{name}, version {live.version}.")
    if has_web_sign_in(settings):
        print(f"  Page: {settings.base_url}/apps/{login}/{name}")
    print(f"  MCP, for an assistant: {me_address(settings.base_url)}")
    print(f"  MCP, with a token limited to the app: {app_address(settings.base_url, login, name)}")


def _fail_import(error: Exception) -> None:
    if isinstance(error, BuildProblems):
        print("cliquet-server: the version can't be built:", file=sys.stderr)
        for problem in error.problems:
            print(f"  {problem}", file=sys.stderr)
    elif isinstance(error, PublishRefused):
        print("cliquet-server: the version can't go live:", file=sys.stderr)
        for reason in error.reasons:
            print(f"  {reason}", file=sys.stderr)
    else:
        print(f"cliquet-server: {error}", file=sys.stderr)


def _warn_about_root(settings: Settings) -> None:
    """Say that the local executor runs app code as root, where the read-only modes hold nothing."""
    if settings.executor == "local" and os.geteuid() == 0:
        _log.warning(
            "the server runs as root: app code under the local executor can write anywhere, "
            "and a query or a view that writes is not refused. Run the server as a user of its own."
        )


def _run(host: str, port: int) -> int:
    """Read the settings, open the database, say where the server listens, and serve it
    until stopped."""
    settings = Settings.from_env()
    app = create_app(settings)
    # After the app is made: a server that refuses to start says only why.
    _warn_about_root(settings)
    _log.info("listening on http://%s:%s, data in %s", host, port, settings.data_dir)
    _serve(app, settings, host, port)
    return 0


def _serve(app: ASGIApp, settings: Settings, host: str, port: int) -> None:
    """Serve the app until stopped: on a local address, only to requests for a local name."""
    if host in LOCAL_NAMES:
        app = LocalHosts(app, settings.base_url)
    uvicorn.run(app, host=host, port=port, log_level="warning")


def _start(port: int, *, browser: bool, by_mcp: bool = False) -> int:
    """Serve a first try on this machine, say how to connect a coding agent to it, and open
    the console in the browser once it answers. With `by_mcp`, its pid file says that an
    agent's `mcp` started it."""
    host = "127.0.0.1"
    settings = _start_settings(port)
    if _port_taken(host, port):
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
        _warn_about_root(settings)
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


def _mcp(port: int, *, browser: bool) -> int:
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


def _stop(port: int) -> int:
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


def _port_taken(host: str, port: int) -> bool:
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


if __name__ == "__main__":
    sys.exit(main())
