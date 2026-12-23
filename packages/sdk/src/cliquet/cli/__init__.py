"""The `cliquet` command line.

Commands that load an app run in the app's own environment, built by uv from its PEP 723
block: the command replaces itself with the app's Python and runs again.
"""

import argparse
import os
import sys
from datetime import datetime
from pathlib import Path

from cliquet.errors import AppError, AppFailed
from cliquet.logs import log_to_stderr
from cliquet.scaffold import ScaffoldError
from cliquet.screenshot import THEMES
from cliquet.store import StoreError

from . import apps, previewing, sandbox, serving


def main(argv: list[str] | None = None) -> int:
    """Run one `cliquet` command, and return its exit code."""
    argv = sys.argv[1:] if argv is None else argv
    args = _parser().parse_args(argv)
    # Cliquet's log, such as an error's id and traceback, goes to stderr as it is written.
    log_to_stderr(("cliquet",))
    try:
        match args.command:
            case "new":
                return apps.new(args.dir, args.source, args.name)
            case "manifest":
                return apps.print_manifest(args.app, argv)
            case "check":
                return apps.check(args.app, argv)
            case "test":
                return apps.run_tests(args.app.resolve(), args.pytest_args)
            case "serve":
                http = (args.host, args.port) if args.http else None
                return serving.serve(args.app, args.role, args.id, http, argv)
            case "preview":
                shown = previewing.Shown(
                    app_dir=args.app,
                    role=args.role,
                    caller_id=args.id,
                    views=args.view,
                    data=args.data,
                    now=args.now,
                    theme=args.theme,
                    browser=args.browser,
                    no_sandbox=args.browser_no_sandbox,
                )
                if args.piped:
                    return previewing.piped_preview(shown, argv)
                return previewing.preview(
                    shown,
                    argv,
                    where=(args.host, args.port),
                    screenshots=args.screenshot.resolve() if args.screenshot else None,
                    script=args.script,
                    out=args.out,
                )
            case "sandbox":
                return sandbox.serve_sandbox(
                    args.root, args.host, args.port, args.uds, args.launcher, args.shard
                )
    except (AppError, AppFailed, ScaffoldError, StoreError) as e:
        _fail(e)
        return 1
    return 2


def _parser() -> argparse.ArgumentParser:
    """The commands, and what each takes."""
    parser = argparse.ArgumentParser(
        prog="cliquet", description="Create, check and run Cliquet apps."
    )
    commands = parser.add_subparsers(dest="command", required=True)

    new = commands.add_parser("new", help="create an app folder with its own git repository")
    new.add_argument("dir", type=Path, help="the folder to create")
    new.add_argument("--from", dest="source", type=Path, help="copy this app, such as an example")
    new.add_argument("--name", help="the app's name, by default the folder's")

    manifest = commands.add_parser("manifest", help="print an app's manifest as JSON")
    manifest.add_argument("app", type=Path, help="the app's folder")

    check = commands.add_parser("check", help="check an app's definition and current data")
    check.add_argument("app", type=Path, help="the app's folder")

    test = commands.add_parser("test", help="run an app's tests through the runtime")
    test.add_argument("app", type=Path, help="the app's folder, holding app.py and tests/")
    test.add_argument("pytest_args", nargs=argparse.REMAINDER, help="passed on to pytest")

    serve = commands.add_parser("serve", help="serve an app over MCP, for one caller")
    serve.add_argument("app", type=Path, help="the app's folder, the root of its git repository")
    serve.add_argument("--role", help="the role to act with; required if the app has several")
    serve.add_argument("--id", help="who is calling, by default your git user name")
    serve.add_argument("--http", action="store_true", help="serve streamable HTTP, not stdio")
    serve.add_argument("--host", default="127.0.0.1", help="the address for --http")
    serve.add_argument("--port", type=int, default=8765, help="the port for --http")

    preview = commands.add_parser(
        "preview", help="show an app's views in a browser, on a copy of its data"
    )
    preview.add_argument("app", type=Path, help="the app's folder")
    preview.add_argument("--role", help="the role to act with; required if the app has several")
    preview.add_argument("--id", default="preview", help="who is looking")
    preview.add_argument("--host", default="127.0.0.1", help="the address to serve on")
    preview.add_argument("--port", type=int, default=8766, help="the port to serve on")
    preview.add_argument(
        "--data",
        type=Path,
        metavar="FOLDER",
        help="show the app on a copy of the files in this folder, not on its own data",
    )
    preview.add_argument(
        "--view",
        action="append",
        metavar="NAME",
        help="only this view; may be given several times",
    )
    preview.add_argument(
        "--screenshot",
        type=Path,
        metavar="FOLDER",
        help="save a picture of each view in this folder, then stop",
    )
    preview.add_argument(
        "--script",
        type=Path,
        metavar="FILE",
        help="run the steps in this JSON file on one view, then stop",
    )
    preview.add_argument(
        "--out",
        type=Path,
        metavar="FOLDER",
        help="where --script writes screen.png and result.json",
    )
    preview.add_argument(
        "--now",
        type=_moment,
        metavar="TIME",
        help="start the preview's clock at this time, such as 2026-11-23T09:00+01:00",
    )
    preview.add_argument(
        "--theme",
        choices=THEMES,
        default="light",
        help="draw the views in this theme, light by default",
    )
    preview.add_argument(
        "--browser",
        metavar="PATH",
        help="the browser for --screenshot and --script, instead of the one found here",
    )
    preview.add_argument(
        "--browser-no-sandbox",
        action="store_true",
        help="run that browser without its own sandbox, as a container without one needs",
    )
    preview.add_argument(
        "--piped",
        action="store_true",
        help="with --screenshot or --script, as the sandbox asks: read the data and the "
        "script as JSON on standard input, and answer with JSON on standard output",
    )

    sandbox = commands.add_parser("sandbox", help="run the sandbox for the server")
    sandbox.add_argument("--root", type=Path, required=True, help="keep versions of apps here")
    sandbox.add_argument("--host", default="127.0.0.1", help="the address to listen on")
    sandbox.add_argument("--port", type=int, default=8900, help="the port to listen on")
    sandbox.add_argument(
        "--uds",
        metavar="PATH",
        help="listen on a unix socket here instead of an address: it needs a token",
    )
    sandbox.add_argument(
        "--launcher",
        type=Path,
        default=os.environ.get("CLIQUET_SANDBOX_LAUNCHER") or None,
        help="run each owner's apps as a user of their own, through the root-owned launcher "
        "at this path: for owners who share the sandbox's machine (CLIQUET_SANDBOX_LAUNCHER)",
    )
    sandbox.add_argument(
        "--shard",
        default=os.environ.get("CLIQUET_SANDBOX_SHARD") or None,
        help="the shard this sandbox is: it refuses a request that names another "
        "(CLIQUET_SANDBOX_SHARD)",
    )
    return parser


def _fail(error: Exception) -> None:
    if isinstance(error, AppError):
        print("cliquet: the app's definition has problems:", file=sys.stderr)
        for problem in error.problems:
            print(f"  {problem}", file=sys.stderr)
    elif isinstance(error, AppFailed):
        print(f"cliquet: the app failed: {error}", file=sys.stderr)
    else:
        print(f"cliquet: {error}", file=sys.stderr)


def _moment(text: str) -> datetime:
    """A time given on the command line, in this machine's time zone when it names none."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text!r} isn't a time: give one such as 2026-11-23T09:00+01:00"
        ) from None
    return moment if moment.tzinfo is not None else moment.astimezone()
