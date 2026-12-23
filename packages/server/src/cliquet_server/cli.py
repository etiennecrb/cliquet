"""The `cliquet-server` command line: what each command takes, and the operator's commands over
the server's data. `serving` holds the ones that serve."""

import argparse
import contextlib
import logging
import sys
from collections.abc import Generator
from pathlib import Path

from cliquet.logs import log_to_stderr
from cliquet_server import __version__, serving
from cliquet_server.accounts import Accounts
from cliquet_server.addresses import LOCAL_PORT, app_address, me_address
from cliquet_server.apps import Apps
from cliquet_server.build import this_build
from cliquet_server.builder import Builder, builder_enabled
from cliquet_server.candidate import PublishRefused
from cliquet_server.clock import utc_now
from cliquet_server.db import AppExists, Database, Forgotten, MoveRefused, Right, open_database
from cliquet_server.executor import BuildProblems, SandboxError, make_executor
from cliquet_server.migrations import DatabaseRefused
from cliquet_server.settings import Settings, SettingsError, has_web_sign_in

# Named, not `__name__`: run as `python -m cliquet_server.cli`, as `mcp` starts `start`, the
# module is `__main__`, outside the loggers `main` sets up.
_log = logging.getLogger("cliquet_server.cli")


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
                return serving.run(args.host, args.port)
            case "start":
                return serving.start(args.port, browser=not args.no_browser, by_mcp=args.by_mcp)
            case "mcp":
                return serving.mcp(args.port, browser=not args.no_browser)
            case "stop":
                return serving.stop(args.port)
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
    serving.warn_about_root(settings)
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
            except (
                BuildProblems,
                PublishRefused,
                AppExists,
                MoveRefused,
                ValueError,
                SandboxError,
            ) as error:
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


if __name__ == "__main__":
    sys.exit(main())
