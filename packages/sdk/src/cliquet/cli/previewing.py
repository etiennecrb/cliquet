"""`cliquet preview`: an app's views on a copy of its data, in a browser, as pictures or for a
script, and piped, as the sandbox asks for it."""

import base64
import contextlib
import json
import shutil
import sys
import tempfile
from collections.abc import Generator
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import TYPE_CHECKING, Any

from cliquet.files import declares
from cliquet.logs import answers_apart
from cliquet.screenshot import Theme
from cliquet.store import StoreError, scratch_repository, write_files

from .environment import app_file, enter_app_env
from .serving import acting_role, cleaned_up

if TYPE_CHECKING:
    from cliquet.mcp_server import AppServer
    from cliquet.script import ScriptResult


@dataclass(frozen=True, kw_only=True)
class Shown:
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


def preview(
    shown: Shown,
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
    enter_app_env(shown.app_dir, argv)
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
def _on_a_copy(shown: Shown) -> Generator[tuple[AppServer, list[str]]]:
    """The app at work on a copy of the data, thrown away at the end, and the views to show."""
    from cliquet.mcp_server import AppServer
    from cliquet.preview import running_from
    from cliquet.runtime import EVERYONE, Runtime

    manifest, files = _data_shown(shown)
    with tempfile.TemporaryDirectory(prefix="cliquet-preview-") as scratch:
        # A preview shows the app to the person developing it: they are its owner.
        runtime = Runtime(
            app_file(shown.app_dir),
            # Dated `now`, so that the history's times agree with the preview's clock.
            data_dir=scratch_repository(Path(scratch), files, when=shown.now),
            owner=EVERYONE,
            clock=running_from(shown.now) if shown.now is not None else None,
        )
        caller = runtime.caller(shown.caller_id, acting_role(manifest, shown.role))

        def clean() -> None:
            runtime.close()
            shutil.rmtree(scratch, ignore_errors=True)

        with cleaned_up(clean):
            server = AppServer(runtime, caller)
            yield server, _views_shown(server, shown.views)


def _data_shown(shown: Shown) -> tuple[dict[str, Any], dict[str, bytes]]:
    """The app's manifest, and the data files its preview shows, by name."""
    from cliquet.manifest import build_manifest
    from cliquet.runtime import Runtime

    if shown.data is not None:
        data = shown.data.resolve()
        if not data.is_dir():
            raise StoreError(f"{data} isn't a folder")
        manifest = build_manifest(app_file(shown.app_dir))
        found = (p.relative_to(data).as_posix() for p in data.rglob("*") if p.is_file())
        return manifest, {
            name: (data / name).read_bytes()
            for name in sorted(found)
            if declares(manifest["files"], name)
        }
    source = Runtime(app_file(shown.app_dir))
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


def piped_preview(shown: Shown, argv: list[str]) -> int:
    """Take pictures of the app's views, or run a script on one, for a caller that shares no
    folder with this process: the sandbox, which may run as another user.

    Standard input is one JSON object: `files`, the data files in base64 by name, and `script`,
    a script's `view`, `width` and `steps`, or nothing for pictures. The answer is one JSON
    object on standard output, where nothing else is written: `pictures`, each with its
    `view`, `width`, `height` and `png` in base64, and `failed` when one couldn't be captured;
    or a script's `png`, `calls`, `error` and `height`.
    """
    enter_app_env(shown.app_dir, argv)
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
                code = preview(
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
