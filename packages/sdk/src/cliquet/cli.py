"""The `cliquet` command line.

Commands that load an app run in the app's own environment, built by uv from its PEP 723
block: the command replaces itself with the app's Python and runs again.
"""

import argparse
import base64
import contextlib
import getpass
import hashlib
import json
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from collections.abc import Callable, Generator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cliquet.errors import AppError, AppFailed
from cliquet.files import LOCK, declares
from cliquet.logs import answers_apart, log_to_stderr
from cliquet.manifest import (
    lock_source_problem,
    sdk_source_problem,
    uv_environment,
    without_uv_settings,
)
from cliquet.scaffold import ScaffoldError, new_app, sdk_folder, set_sdk_source
from cliquet.screenshot import THEMES, Theme
from cliquet.store import StoreError, scratch_repository, write_atomically, write_files

if TYPE_CHECKING:
    from starlette.applications import Starlette

    from cliquet.execution import Interpreter
    from cliquet.mcp_server import AppServer
    from cliquet.outcomes import Refusal
    from cliquet.script import ScriptResult

# Set when the command runs again inside the app's own environment.
_IN_APP_ENV = "CLIQUET_IN_APP_ENV"
# Set for `cliquet serve` inside the app's environment: the Python it was started from, which
# runs agents' programs with Monty, as the app's environment never holds Monty.
_PROGRAMS_PYTHON = "CLIQUET_PROGRAMS_PYTHON"
# What `cliquet serve` says where Monty isn't installed.
NO_MONTY = (
    "cliquet serve runs agents' programs with Pydantic's Monty, which isn't installed with "
    "this SDK. Install the SDK with its interpreter extra, cliquet-sdk[interpreter]: in "
    "Cliquet's repository, uv sync installs it."
)


def main(argv: list[str] | None = None) -> int:
    """Run one `cliquet` command, and return its exit code."""
    argv = sys.argv[1:] if argv is None else argv
    args = _parser().parse_args(argv)
    # Cliquet's log, such as an error's id and traceback, goes to stderr as it is written.
    log_to_stderr(("cliquet",))
    try:
        match args.command:
            case "new":
                return _new(args.dir, args.source, args.name)
            case "manifest":
                return _manifest(args.app, argv)
            case "check":
                return _check(args.app, argv)
            case "test":
                return run_tests(args.app.resolve(), args.pytest_args)
            case "serve":
                http = (args.host, args.port) if args.http else None
                return _serve(args.app, args.role, args.id, http, argv)
            case "preview":
                shown = _Shown(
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
                    return _piped_preview(shown, argv)
                return _preview(
                    shown,
                    argv,
                    where=(args.host, args.port),
                    screenshots=args.screenshot.resolve() if args.screenshot else None,
                    script=args.script,
                    out=args.out,
                )
            case "sandbox":
                return _sandbox(
                    args.root, args.host, args.port, args.uds, args.launcher, args.shard
                )
    except (AppError, AppFailed, ScaffoldError, StoreError) as e:
        _fail(e)
        return 1
    return 2


def _parser() -> argparse.ArgumentParser:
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


# Commands


def _new(target: Path, source: Path | None, name: str | None) -> int:
    folder = new_app(target, source=source, name=name)
    print(f"Created {folder}, with its own git repository.")
    print(f"Next: cliquet test {target}")
    return 0


def _manifest(app_dir: Path, argv: list[str]) -> int:
    _in_app_env(app_dir, argv)
    from cliquet.manifest import build_manifest

    sys.path.insert(0, str(app_dir.resolve()))
    print(json.dumps(build_manifest(_app_py(app_dir)), indent=2))
    return 0


def _check(app_dir: Path, argv: list[str]) -> int:
    """Check the definition, then the current data: committed, and passing every invariant."""
    _in_app_env(app_dir, argv)
    from cliquet.limits import data_problem
    from cliquet.runtime import Runtime
    from cliquet.tools import view_problems

    sys.path.insert(0, str(app_dir.resolve()))
    runtime = Runtime(_app_py(app_dir))
    try:
        dirty = runtime.store.dirty()
        if dirty:
            # Perhaps a write that `cliquet serve` is at: read again once it is done. Where the
            # lock can't be made, nobody writes.
            with contextlib.suppress(OSError), runtime.store.write_lock():
                dirty = runtime.store.dirty()
        if dirty:
            print(
                f"cliquet: data/ has changes not committed: {', '.join(dirty)}. "
                "Commit or discard them.",
                file=sys.stderr,
            )
            return 1
        files = runtime.store.read_declared(runtime.store.head(), runtime.manifest["files"])
        size = sum(len(content) for content in files.values())
        too_much = data_problem("The current data", 0, size)
        if too_much is not None:
            print(
                f"cliquet: {too_much} The server refuses it: keep less in data/.", file=sys.stderr
            )
            return 1
        refusal = runtime.check()
        if refusal is not None:
            return _broken_rules(refusal)
        reserved = view_problems(runtime.manifest)
        if reserved:
            print("cliquet: the app's views take names Cliquet keeps:", file=sys.stderr)
            for problem in reserved:
                print(f"  {problem}", file=sys.stderr)
            return 1
        problems = runtime.check_views()
        if problems:
            print("cliquet: the app's views have problems:", file=sys.stderr)
            for problem in problems:
                print(f"  {problem}", file=sys.stderr)
            return 1
    finally:
        runtime.close()
    print(
        f"{runtime.manifest['name']}: the definition, the current data and the views "
        "pass every check."
    )
    return 0


def _serve(
    app_dir: Path,
    role: str | None,
    caller_id: str | None,
    http: tuple[str, int] | None,
    argv: list[str],
) -> int:
    """Check the app and its data, then serve it over MCP for one caller, who may run
    programs over the app's functions."""
    interpreter = _programs()
    if interpreter is None:
        print(f"cliquet: {NO_MONTY}", file=sys.stderr)
        return 1
    root = _repository_root(app_dir)
    if root != app_dir.resolve():
        where = f"inside the repository at {root}" if root else "not in a git repository"
        raise StoreError(
            f"{app_dir} is {where}. cliquet serve commits to the app's own repository, so "
            f"the app folder must be its root. Make a copy with: cliquet new <dir> --from {app_dir}"
        )
    _in_app_env(app_dir, argv)
    from cliquet.runtime import EVERYONE, Runtime

    sys.path.insert(0, str(app_dir.resolve()))
    # One person serves their own copy of the app: they are its owner.
    runtime = Runtime(_app_py(app_dir), owner=EVERYONE)
    caller = runtime.caller(caller_id or _default_id(app_dir), _serve_role(runtime.manifest, role))
    with runtime.store.write_lock():
        dirty = runtime.store.repair()
    if dirty:
        raise StoreError(
            f"data/ has changes not made by Cliquet: {', '.join(dirty)}. Commit or discard them."
        )
    refusal = runtime.check()
    if refusal is not None:
        return _broken_rules(refusal)
    from cliquet.mcp_server import AppServer, read_instructions, serve_http, serve_stdio

    instructions = read_instructions(_app_py(app_dir))
    server = AppServer(runtime, caller, instructions, interpreter=interpreter)
    who = f"{caller.id} ({caller.role})" if caller.role else caller.id
    where = f"http://{http[0]}:{http[1]}/mcp" if http else "stdio"
    print(f"{runtime.manifest['name']}: serving as {who} on {where}.", file=sys.stderr)
    with _cleaned_up(runtime.close):
        if http:
            serve_http(server, *http)
        else:
            serve_stdio(server)
    return 0


@contextlib.contextmanager
def _cleaned_up(clean: Callable[[], None]) -> Generator[None]:
    """Call `clean` once the command is done, or told to stop: SIGTERM would otherwise end it
    at once, and leave its copies of the app's data on the disk. Only for a command whose own
    thread runs none of the app's code, which could hold what `clean` waits for."""

    def stopped(*_: object) -> None:
        signal.signal(signal.SIGTERM, signal.SIG_DFL)
        try:
            clean()
        finally:
            signal.raise_signal(signal.SIGTERM)

    before = signal.signal(signal.SIGTERM, stopped)
    try:
        yield
    finally:
        # Put back first, so that it never cleans up in the middle of itself.
        signal.signal(signal.SIGTERM, before)
        clean()


def _programs() -> Interpreter | None:
    """What runs agents' programs for `cliquet serve`: the Python it was started from, inside
    the app's environment, which never holds Monty, or else Monty in this process. None when
    Monty isn't installed here."""
    from cliquet.interpreter import MontyInterpreter, ProcessInterpreter
    from cliquet.sandbox import monty_binary

    python = os.environ.get(_PROGRAMS_PYTHON)
    if python:
        return ProcessInterpreter(python)
    if monty_binary() is None:
        return None
    if not os.environ.get(_IN_APP_ENV):
        # Read again once the command runs in the app's environment.
        os.environ[_PROGRAMS_PYTHON] = sys.executable
    return MontyInterpreter()


def _moment(text: str) -> datetime:
    """A time given on the command line, in this machine's time zone when it names none."""
    try:
        moment = datetime.fromisoformat(text)
    except ValueError:
        raise argparse.ArgumentTypeError(
            f"{text!r} isn't a time: give one such as 2026-11-23T09:00+01:00"
        ) from None
    return moment if moment.tzinfo is not None else moment.astimezone()


@dataclass(frozen=True, kw_only=True)
class _Shown:
    """What a preview shows, and how: the app in `app_dir`, to `caller_id` acting with `role`.

    It shows these `views`, or without them each view of the role, on the files in the folder
    `data`, or without it on the app's own. With `now`, its clock starts at that time and runs on
    from there; without it, it is the real clock. The views are drawn in `theme`. Their pictures
    are taken with the browser at the path `browser`, or without it the one found here, and with
    `no_sandbox`, without that browser's own sandbox.
    """

    app_dir: Path
    role: str | None
    caller_id: str
    views: list[str] | None
    data: Path | None
    now: datetime | None
    theme: Theme
    browser: str | None
    no_sandbox: bool


def _preview(
    shown: _Shown,
    argv: list[str],
    *,
    where: tuple[str, int],
    screenshots: Path | None,
    script: Path | None,
    out: Path | None,
) -> int:
    """Serve the app's views to a browser, on a copy of its data that is thrown away.

    With `screenshots`, save a picture of each view in that folder instead, and stop.
    With `script`, run the steps in that JSON file on one view, and write the result in `out`.
    """
    _in_app_env(shown.app_dir, argv)
    from cliquet.preview import preview_server, screenshot_preview, serve_preview
    from cliquet.script import run_script

    scripted = None
    if script is not None:
        if screenshots is not None:
            raise StoreError("use --script or --screenshot, not both")
        if out is None:
            raise StoreError("--script needs --out FOLDER")
        scripted = _script_of(script)
        shown = replace(shown, views=[scripted[0]])

    sys.path.insert(0, str(shown.app_dir.resolve()))
    with _on_a_copy(shown) as (server, views):
        if scripted is not None:
            view, steps, width = scripted
            with preview_server(server, views, driver=True) as base_url:
                result = run_script(
                    base_url, view, steps, width, shown.browser, shown.no_sandbox, shown.theme
                )
            assert out is not None
            _keep_result(result, out)
            return 0
        if screenshots is not None:
            taken = screenshot_preview(
                server, views, screenshots, shown.browser, shown.no_sandbox, shown.theme
            )
            for path, _ in taken:
                print(path)
            return 0
        host, port = where
        print(
            f"{server.runtime.manifest['name']}: previewing on a copy of the data. "
            "Changes made here are thrown away.",
            file=sys.stderr,
        )
        dark = "&theme=dark" if shown.theme == "dark" else ""
        for view in views:
            print(f"  http://{host}:{port}/?view={view}{dark}", file=sys.stderr)
        serve_preview(server, host, port, views)
    return 0


def _script_of(path: Path) -> tuple[str, list[dict[str, Any]], int]:
    """The script in a JSON file: its view, its steps, and how many pixels wide the view is."""
    from cliquet.script import check_steps

    try:
        payload = json.loads(path.read_text())
    except (OSError, json.JSONDecodeError) as error:
        raise StoreError(f"can't read the script: {error}") from error
    if not isinstance(payload, dict) or not isinstance(payload.get("view"), str):
        raise StoreError('a script is {"view": "<name>", "steps": [...]}.')
    width = payload.get("width", 768)
    if isinstance(width, bool) or not isinstance(width, int) or width <= 0:
        raise StoreError("a script's width is a whole number of pixels.")
    return payload["view"], check_steps(payload.get("steps")), width


@contextlib.contextmanager
def _on_a_copy(shown: _Shown) -> Generator[tuple[AppServer, list[str]]]:
    """The app at work on a copy of the data, thrown away at the end, and the views to show."""
    from cliquet.mcp_server import AppServer
    from cliquet.preview import running_from
    from cliquet.runtime import EVERYONE, Runtime

    manifest, files = _data_shown(shown)
    with tempfile.TemporaryDirectory(prefix="cliquet-preview-") as scratch:
        # A preview shows the app to the person developing it: they are its owner.
        runtime = Runtime(
            _app_py(shown.app_dir),
            # Dated `now`, so that the history's times agree with the preview's clock.
            data_dir=scratch_repository(Path(scratch), files, when=shown.now),
            owner=EVERYONE,
            clock=running_from(shown.now) if shown.now is not None else None,
        )
        caller = runtime.caller(shown.caller_id, _serve_role(manifest, shown.role))

        def clean() -> None:
            runtime.close()
            shutil.rmtree(scratch, ignore_errors=True)

        with _cleaned_up(clean):
            server = AppServer(runtime, caller)
            yield server, _views_shown(server, shown.views)


def _data_shown(shown: _Shown) -> tuple[dict[str, Any], dict[str, bytes]]:
    """The app's manifest, and the data files its preview shows, by name."""
    from cliquet.manifest import build_manifest
    from cliquet.runtime import Runtime

    if shown.data is not None:
        data = shown.data.resolve()
        if not data.is_dir():
            raise StoreError(f"{data} isn't a folder")
        manifest = build_manifest(_app_py(shown.app_dir))
        found = (p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file())
        return manifest, {
            name: (data / name).read_bytes()
            for name in sorted(found)
            if declares(manifest["files"], name)
        }
    source = Runtime(_app_py(shown.app_dir))
    try:
        manifest = source.manifest
        return manifest, source.store.read_declared(source.store.head(), manifest["files"])
    finally:
        source.close()


def _views_shown(server: AppServer, asked: list[str] | None) -> list[str]:
    """The views `asked` for, or each view of the caller's role. Refused when one isn't theirs,
    or when they have none."""
    available = [tool.name for tool in server.views]
    if asked:
        missing = [name for name in asked if name not in available]
        if missing:
            raise StoreError(
                f"no view {', '.join(missing)}. The views are: {', '.join(available) or 'none'}."
            )
        return asked
    if not available:
        role = server.caller.role
        who = f" for the role {role}" if role else ""
        name = server.runtime.manifest["name"]
        raise StoreError(f"{name} has no view{who}. Add one with @app.view.")
    return available


def _keep_result(result: ScriptResult, out: Path) -> None:
    """Write what a script gave in the folder `out`, its picture and its calls, and say where."""
    folder = out.resolve()
    folder.mkdir(parents=True, exist_ok=True)
    (folder / "screen.png").write_bytes(result.png)
    (folder / "result.json").write_text(
        json.dumps(
            {"calls": result.calls, "error": result.error, "height": result.height}, indent=2
        )
    )
    print(folder / "screen.png")
    print(folder / "result.json")


def _piped_preview(shown: _Shown, argv: list[str]) -> int:
    """Take pictures of the app's views, or run a script on one, for a caller that shares no
    folder with this process: the sandbox, which may run as another user.

    Standard input is one JSON object: `files`, the data files in base64 by name, and `script`,
    a script's `view`, `width` and `steps`, or nothing for pictures. The answer is one JSON
    object on standard output, where nothing else is written: `pictures`, each with its
    `view`, `width`, `height` and `png` in base64, and `failed` when one couldn't be captured;
    or a script's `png`, `calls`, `error` and `height`.
    """
    _in_app_env(shown.app_dir, argv)
    # What the app's code prints goes to standard error, as a worker's does.
    with answers_apart() as answers:
        try:
            given = json.loads(sys.stdin.buffer.read())
            files = {name: base64.b64decode(text) for name, text in given["files"].items()}
            script = given.get("script")
        except (ValueError, KeyError, TypeError, AttributeError) as error:
            raise StoreError(f"can't read the request on standard input: {error}") from error
        with tempfile.TemporaryDirectory(prefix="cliquet-piped-") as scratch:
            data, out = Path(scratch, "data"), Path(scratch, "out")
            data.mkdir()
            write_files(data, files)
            steps = None
            if script is not None:
                steps = Path(scratch, "steps.json")
                steps.write_text(json.dumps(script))
            answer: dict[str, Any] = {}
            try:
                code = _preview(
                    replace(shown, data=data),
                    argv,
                    where=("127.0.0.1", 0),
                    screenshots=None if script is not None else out,
                    script=steps,
                    out=out if script is not None else None,
                )
                if script is not None:
                    answer = json.loads((out / "result.json").read_text())
                    answer["png"] = base64.b64encode((out / "screen.png").read_bytes()).decode()
            finally:
                if script is None:
                    answer = _pictures_taken(out)
                answers.write(json.dumps(answer, separators=(",", ":")) + "\n")
    return code


def _pictures_taken(out: Path) -> dict[str, Any]:
    """What `take_screenshots` left in `out`: each picture with its PNG, and the one it failed
    to capture, if any."""
    try:
        listed = json.loads((out / "pictures.json").read_text())
    except OSError, ValueError:
        return {"pictures": [], "failed": None}
    pictures = [
        {
            "view": one["view"],
            "width": one["width"],
            "height": one["height"],
            "png": base64.b64encode((out / one["file"]).read_bytes()).decode(),
        }
        for one in listed["pictures"]
    ]
    return {"pictures": pictures, "failed": listed.get("failed")}


def clear_socket(path: str) -> str | None:
    """Remove the socket an earlier sandbox left there, or say why this path can't be bound."""
    here = Path(path)
    if here.is_socket():
        here.unlink()
        return None
    if here.exists():
        return f"{path} is not a socket: remove it, or give --uds another path"
    return None


def _sandbox(
    root: Path,
    host: str,
    port: int,
    uds: str | None,
    launcher: Path | None = None,
    shard: str | None = None,
) -> int:
    """Serve the sandbox, which builds versions and keeps their workers warm.

    On a unix socket it always takes a token: an address has 127.0.0.1 to fall back on. With
    `launcher`, each owner's apps run as a user of their own, and with `shard`, a request for
    another shard is refused.
    """
    import uvicorn

    from cliquet.launcher import launcher_command
    from cliquet.sandbox import create_sandbox

    token = os.environ.get("CLIQUET_SANDBOX_TOKEN")
    command = None
    if launcher is not None:
        if not launcher.is_file():
            print(
                f"cliquet: there is no launcher at {launcher}. Install the one "
                "cliquet.launcher.launcher_script writes, as root, and run its setup.",
                file=sys.stderr,
            )
            return 1
        command = launcher_command(launcher.resolve())
        # The owners' own users read the versions this process writes.
        os.umask(0o022)

    def app() -> Starlette:
        return create_sandbox(root, token, launcher=command, shard=shard)

    how = "" if command is None else ", each owner's apps as a user of their own"
    if uds is not None:
        if not token:
            print(f"cliquet: set CLIQUET_SANDBOX_TOKEN to listen on {uds}", file=sys.stderr)
            return 1
        problem = clear_socket(uds)
        if problem is not None:
            print(f"cliquet: {problem}", file=sys.stderr)
            return 1
        print(
            f"cliquet sandbox: listening on the socket {uds}, keeping versions in {root}{how}",
            file=sys.stderr,
        )
        # The socket is bound here, not by uvicorn: uvicorn opens up its permissions, and a
        # folder shared with the host, as Docker's is, can refuse that. The server's own token
        # is what keeps the sandbox to itself.
        sock = socket.socket(socket.AF_UNIX, socket.SOCK_STREAM)
        sock.bind(uds)
        if command is None:
            # Never with a launcher: an owner's user would reach the socket by its path.
            with contextlib.suppress(OSError):
                os.chmod(uds, 0o666)
        uvicorn.Server(uvicorn.Config(app(), log_level="warning")).run(sockets=[sock])
        return 0
    if not token and host not in ("127.0.0.1", "localhost"):
        print(f"cliquet: set CLIQUET_SANDBOX_TOKEN to listen on {host}", file=sys.stderr)
        return 1
    print(
        f"cliquet sandbox: listening on http://{host}:{port}, keeping versions in {root}{how}",
        file=sys.stderr,
    )
    uvicorn.run(app(), host=host, port=port, log_level="warning")
    return 0


def _serve_role(manifest: dict[str, object], role: str | None) -> str | None:
    roles = manifest["roles"]
    assert isinstance(roles, list)
    if not roles:
        if role is not None:
            raise StoreError(f"this app has no roles, so --role {role} doesn't apply")
        return None
    if role is None:
        if len(roles) > 1:
            raise StoreError(
                f"this app has several roles: choose one with --role ({', '.join(roles)})"
            )
        return roles[0]
    if role not in roles:
        raise StoreError(f"{role!r} is not one of this app's roles ({', '.join(roles)})")
    return role


def run_tests(app_dir: Path, pytest_args: list[str]) -> int:
    """Check the app's definition, then run its tests in its own environment."""
    app_py = _app_py(app_dir)
    if os.environ.get(_IN_APP_ENV):
        return _run_tests_here(app_dir, pytest_args)
    python = app_python(app_py)
    command = [
        "uv", "run", "--quiet", "--no-project", "--python", python, "--with", "pytest",
        "python", "-m", "cliquet.cli", "test", str(app_dir), *pytest_args,
    ]  # fmt: skip
    env = {**uv_environment(), _IN_APP_ENV: "1"}
    return subprocess.run(command, cwd=app_dir, env=env).returncode


def _run_tests_here(app_dir: Path, pytest_args: list[str]) -> int:
    import pytest

    from cliquet import testing
    from cliquet.manifest import build_manifest

    sys.path.insert(0, str(app_dir))
    manifest = build_manifest(app_dir / "app.py")
    # Every invariant must refuse in the tests, even if no test uses the harness.
    key = str((app_dir / "app.py").resolve())
    testing.seen[key] = (manifest["name"], [i["name"] for i in manifest["invariants"]])
    testing.refused.setdefault(key, set())
    args = [
        str(app_dir / "tests"),
        "--rootdir", str(app_dir),
        # Nor anything above it: an example sits inside the server's package.
        "--confcutdir", str(app_dir),
        "-o", "addopts=",  # the app's environment has no xdist or repo test options
        "-p", "cliquet.pytest_plugin",
        "-p", "no:cacheprovider",
        *pytest_args,
    ]  # fmt: skip
    return int(pytest.main(args))


# Helpers


def _broken_rules(refusal: Refusal) -> int:
    """Say why the current data breaks the app's rules, and return the command's exit code."""
    print(f"cliquet: the current data breaks the app's rules:\n{refusal}", file=sys.stderr)
    return 1


def _app_py(app_dir: Path) -> Path:
    app_py = app_dir.resolve() / "app.py"
    if not app_py.is_file():
        raise StoreError(f"{app_dir} has no app.py")
    return app_py


def _in_app_env(app_dir: Path, argv: list[str]) -> None:
    """Unless already there, replace this process with the same command in the app's env."""
    if os.environ.get(_IN_APP_ENV):
        return
    python = app_python(_app_py(app_dir))
    os.execve(python, [python, "-m", "cliquet.cli", *argv], {**os.environ, _IN_APP_ENV: "1"})


def app_python(app_py: Path) -> str:
    """The Python of the app's environment, built by uv from its PEP 723 block.

    The server keeps `app.py` with no `[tool.uv]`, so a downloaded app names no folder for
    the SDK. uv then builds from a copy that names `sdk_folder()`, as the sandbox does, and
    the app's own files stay as they are.
    """
    source = app_py.read_text()
    sdk = sdk_folder()
    filled = sdk is not None and without_uv_settings(source)
    if filled:
        source = set_sdk_source(source, sdk)
    # What uv reads is checked first: it takes the SDK from a folder, never an index.
    problem = sdk_source_problem(source, sdk)
    lock = app_py.with_name(LOCK)
    if problem is None and lock.is_file():
        problem = lock_source_problem(lock.read_text())
    if problem is not None:
        raise StoreError(problem)
    if shutil.which("uv") is None:
        raise StoreError("cliquet needs uv on the PATH to build the app's environment")
    script = _copy_for_uv(app_py.resolve(), source) if filled else app_py
    env = uv_environment()
    synced = subprocess.run(
        ["uv", "sync", "--quiet", "--script", str(script)], capture_output=True, text=True, env=env
    )
    if synced.returncode != 0:
        raise StoreError(f"uv can't build the app's environment: {synced.stderr.strip()}")
    found = subprocess.run(
        ["uv", "python", "find", "--script", str(script)], capture_output=True, text=True, env=env
    )
    if found.returncode != 0:
        raise StoreError(f"uv can't find the app's Python: {found.stderr.strip()}")
    return found.stdout.strip()


def _copy_for_uv(app_py: Path, source: str) -> Path:
    """Write `source`, and the app's lock if it has one, to this app's folder in the cache.

    uv keeps one environment per script path, so an app always gets the same folder. uv may
    update the copy of the lock; the app's own lock is never written.
    """
    cache = Path(os.environ.get("XDG_CACHE_HOME") or Path.home() / ".cache")
    folder = cache / "cliquet" / "apps" / hashlib.sha256(str(app_py).encode()).hexdigest()[:16]
    write_atomically(folder / "app.py", source.encode())
    lock = app_py.with_name(LOCK)
    if lock.is_file():
        write_atomically(folder / LOCK, lock.read_bytes())
    else:
        (folder / LOCK).unlink(missing_ok=True)
    return folder / "app.py"


def _repository_root(folder: Path) -> Path | None:
    result = subprocess.run(
        ["git", "rev-parse", "--show-toplevel"], cwd=folder, capture_output=True, text=True
    )
    return Path(result.stdout.strip()).resolve() if result.returncode == 0 else None


def _default_id(app_dir: Path) -> str:
    result = subprocess.run(
        ["git", "config", "user.name"], cwd=app_dir, capture_output=True, text=True
    )
    return result.stdout.strip() or getpass.getuser()


if __name__ == "__main__":
    sys.exit(main())
