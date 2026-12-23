"""What runs on a built version: a call to its warm worker, its tests, and its previews, for the
pictures of its views or a script's steps on one."""

import json
import threading
from pathlib import Path
from typing import Any

from cliquet.files import data_name_problem
from cliquet.limits import MAX_ANSWER, TEST_OUTPUT, size_text, too_many_values
from cliquet.screenshot import THEMES, find_browser, no_sandbox_asked
from cliquet.store import StoreError

from .pool import WorkerPool
from .processes import DIRECT, MEMORY_LIMIT, PRINTS_KEPT, Refusal, Starter, run_limited
from .versions import built_version, unbase64

TEST_SECONDS = 300
"""Time, and CPU time, of `cliquet test`."""

# Runs `cliquet.cli` in the app's own Python without uv: the version was built already.
_IN_APP = (
    "import os, sys; os.environ['CLIQUET_IN_APP_ENV'] = '1'; "
    "from cliquet.cli import main; sys.exit(main(sys.argv[1:]))"
)


def run_call(
    pool: WorkerPool, starter: Starter, folder: Path, body: dict[str, Any]
) -> tuple[dict[str, Any], int]:
    """Ask a version's warm worker one thing, and answer what it says."""
    python = built_version(folder)["python"]
    return pool.request(folder, body, python=python, starter=starter), 200


def run_tests(starter: Starter, folder: Path, body: dict[str, Any]) -> tuple[dict[str, Any], int]:
    """Run a version's own tests, and answer whether they pass, with the end of their output."""
    python = built_version(folder)["python"]
    command = [python, "-c", _IN_APP, "test", str(folder), "-q", "--color=no"]
    only = body.get("only")
    if only is not None:
        command += ["-k", str(only)]
    # Four bytes per character at most: the last characters are all kept.
    code, output, _ = run_limited(
        command, folder, TEST_SECONDS, MEMORY_LIMIT, TEST_OUTPUT * 4, True, starter
    )
    if code is None:
        return {
            "passed": False,
            "output": "The tests took more than five minutes and were stopped.",
        }, 200
    text = output.decode(errors="replace")[-TEST_OUTPUT:]
    return {"passed": code == 0, "output": text}, 200


def _check_data(files: Any) -> None:
    """Refuse the `files` of a preview unless they are data files, in base64, by name."""
    if not isinstance(files, dict):
        raise Refusal(422, "there is no files mapping")
    for name, text in files.items():
        problem = data_name_problem(name) if isinstance(name, str) else "it isn't a string"
        if problem is not None:
            raise Refusal(422, f"not a data file: {problem}")
        unbase64(name, text)


def _preview_arguments(folder: Path, body: dict[str, Any]) -> list[str]:
    """What `cliquet preview` is told for pictures and for a script alike: the version, and the
    theme and the role a request asks for."""
    theme, role = body.get("theme", "light"), body.get("role")
    if theme not in THEMES:
        raise Refusal(422, 'theme must be "light" or "dark"')
    arguments = [str(folder), "--piped", "--theme", theme]
    return arguments if role is None else [*arguments, "--role", str(role)]


# What a preview answers on its pipe: the pictures it took, in base64, and no more than the
# sandbox answers in turn.
_PREVIEW_ANSWER = MAX_ANSWER + (1 << 20)


def _run_preview(
    python: str,
    arguments: list[str],
    cwd: Path,
    timeout: int,
    given: dict[str, Any] | None = None,
    starter: Starter = DIRECT,
) -> tuple[int | None, str, str]:
    """Run `cliquet preview` on app code, and return its code, what it answered and what it
    printed. The data and the script go to it on its pipe and the pictures come back on its
    pipe: the sandbox opens no file the app's code could name, write or replace.

    An answer larger than `_PREVIEW_ANSWER` is refused, with a 500: the server reads it as the
    sandbox's failure, not as a problem in the app's code."""
    # The sandbox finds the browser, with its own CLIQUET_CHROME and PLAYWRIGHT_BROWSERS_PATH:
    # the preview runs app code, which starts with nothing of the sandbox's environment.
    try:
        browser = find_browser()
    except StoreError as e:
        return 1, "", str(e)
    if browser is not None:
        arguments = [*arguments, "--browser", browser]
    # Chrome can take no picture in a container with Docker's own seccomp profile. Nor as an
    # owner's own user, which gets no user namespace for Chrome to build its sandbox from: the
    # page it draws is the owner's own code, which runs there without one already.
    if no_sandbox_asked() or starter.runs_apart:
        arguments = [*arguments, "--browser-no-sandbox"]
    command = [python, "-c", _IN_APP, "preview", *arguments]
    # Chromium reserves far more address space than it uses: the Sprite's limit covers it.
    sent = json.dumps(given or {}).encode()
    # One byte more than an answer may hold is kept, to know when it held more.
    code, stdout, stderr = run_limited(
        command, cwd, timeout, None, _PREVIEW_ANSWER + 1, False, starter, sent
    )
    if code is None:
        return None, "", f"the preview took more than {timeout} seconds and was stopped."
    if len(stdout) > _PREVIEW_ANSWER or too_many_values(stdout):
        raise Refusal(
            500,
            f"the pictures were too large: more than {size_text(_PREVIEW_ANSWER)} in all, so "
            "none was kept. Take pictures of fewer views at once, or of a shorter view.",
        )
    return code, stdout.decode(errors="replace"), stderr[-PRINTS_KEPT:].decode(errors="replace")


def _preview_answer(stdout: str) -> dict[str, Any]:
    """The JSON object a preview answered on its pipe, empty when it answered none."""
    try:
        answer = json.loads(stdout)
    except ValueError:
        return {}
    return answer if isinstance(answer, dict) else {}


def take_pictures(
    semaphore: threading.Semaphore,
    starter: Starter,
    folder: Path,
    body: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Take a picture of each view of a version, or of the views asked for, on the data given."""
    python = built_version(folder)["python"]
    _check_data(body.get("files"))
    views = body.get("views")
    if views is not None and not isinstance(views, list):
        return {"error": "views must be a list or null"}, 422
    arguments = _preview_arguments(folder, body)
    for view in views or []:
        arguments += ["--view", str(view)]
    with semaphore:
        code, stdout, stderr = _run_preview(
            python, arguments, folder, 180, {"files": body["files"]}, starter
        )
        taken = _preview_answer(stdout)
        if code != 0:
            answer: dict[str, Any] = {"error": stderr[-2000:]}
            if taken.get("failed"):
                answer["capture_failed"] = True  # the view drew, but its picture failed
            return answer, 422
        found = [
            {
                "view": one.get("view"),
                "width": one.get("width"),
                "height": one.get("height"),
                "png": one.get("png"),
            }
            for one in taken.get("pictures") or []
            if isinstance(one, dict) and isinstance(one.get("png"), str)
        ]
        return {"pictures": found}, 200


def run_script(
    semaphore: threading.Semaphore,
    starter: Starter,
    folder: Path,
    body: dict[str, Any],
) -> tuple[dict[str, Any], int]:
    """Run a script's steps on one view of a version, on the data given, and answer the calls it
    made and a picture of the view at the end."""
    python = built_version(folder)["python"]
    _check_data(body.get("files"))
    view = body.get("view")
    if not isinstance(view, str):
        return {"error": "there is no view"}, 422
    steps = body.get("steps")
    if not isinstance(steps, list):
        return {"error": "steps must be a list"}, 422
    arguments = _preview_arguments(folder, body)
    script = {"view": view, "width": body.get("width", 768), "steps": steps}
    given = {"files": body["files"], "script": script}
    with semaphore:
        code, stdout, stderr = _run_preview(python, arguments, folder, 120, given, starter)
        if code != 0:
            return {"error": stderr[-2000:]}, 422
        result = _preview_answer(stdout)
        if not isinstance(result.get("png"), str):
            return {"error": "the preview wrote no result"}, 422
        return {
            "png": result["png"],
            "calls": result.get("calls", []),
            "error": result.get("error"),
            "height": result.get("height"),
        }, 200
