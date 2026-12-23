import fcntl
import json
import logging
import os
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
from collections.abc import Generator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import pytest

from cliquet import scaffold
from cliquet.context import Caller
from cliquet.logs import log_to_stderr
from cliquet.mcp_server import AppServer
from cliquet.scaffold import ScaffoldError, local_sdk, new_app, sdk_pin, set_sdk_source
from cliquet.script import ScriptResult
from cliquet.store import GitStore

REPO = Path(__file__).parents[3]
# The test apps, as conftest names them: a file with a `# /// script` block in a string
# is a script to ty, which then can't import conftest.
APPS = Path(__file__).parent / "apps"
GIT_ENV = {
    "GIT_AUTHOR_NAME": "Sam",
    "GIT_AUTHOR_EMAIL": "sam@localhost",
    "GIT_COMMITTER_NAME": "Sam",
    "GIT_COMMITTER_EMAIL": "sam@localhost",
}


@pytest.fixture(autouse=True)
def git_identity(monkeypatch: pytest.MonkeyPatch) -> None:
    for key, value in GIT_ENV.items():
        monkeypatch.setenv(key, value)


@pytest.fixture
def in_app_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """Commands run in this process, as in the app's environment."""
    monkeypatch.setenv("CLIQUET_IN_APP_ENV", "1")
    monkeypatch.setattr(sys, "path", [*sys.path])
    # A command loads the app under this name, which is free again after the test.
    monkeypatch.setitem(sys.modules, "app", sys)
    del sys.modules["app"]


def test_cliquet_s_log_goes_to_stderr_once(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    logger = logging.getLogger("cliquet-test-log")
    monkeypatch.setattr(logger, "handlers", [])
    # Each command sets it up, however often: one line per record, on stderr as it is now.
    log_to_stderr(("cliquet-test-log",), "cliquet: %(message)s")
    log_to_stderr(("cliquet-test-log",), "cliquet: %(message)s")
    logger.info("hello")
    try:
        raise KeyError("x")
    except KeyError:
        logger.exception("Error e-0123456789ab: KeyError: 'x'")
    out = capsys.readouterr()
    assert out.out == ""
    assert out.err.startswith("cliquet: hello\ncliquet: Error e-0123456789ab: KeyError: 'x'\n")
    assert "Traceback" in out.err
    # A later command with another form, such as the server's after the SDK's in one process,
    # writes in its own.
    log_to_stderr(("cliquet-test-log",), "cliquet-server: %(message)s")
    logger.info("hello")
    assert capsys.readouterr().err == "cliquet-server: hello\n"


def cliquet(*args: str, cwd: Path = REPO) -> subprocess.CompletedProcess[str]:
    """Run the CLI with this test's Python, as if already in the app's environment."""
    env = {**os.environ, **GIT_ENV, "CLIQUET_IN_APP_ENV": "1"}
    return subprocess.run(
        [sys.executable, "-m", "cliquet.cli", *args],
        cwd=cwd,
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
    )


def git(cwd: Path, *args: str) -> str:
    env = {**os.environ, **GIT_ENV}
    result = subprocess.run(["git", *args], cwd=cwd, capture_output=True, text=True, env=env)
    return result.stdout


BLOCK = """\
# /// script
# requires-python = ">=3.14"
# dependencies = ["cliquet-sdk>=0.0.1,<0.1", "beancount"]
#
# [tool.uv.sources]
# cliquet-sdk = { path = "../..", editable = true }
# ///
x = 1
"""


def test_set_sdk_source_points_at_a_local_sdk() -> None:
    out = set_sdk_source(BLOCK, Path("/opt/cliquet"))
    assert '# cliquet-sdk = { path = "/opt/cliquet", editable = true }' in out
    assert '"../.."' not in out
    assert out.endswith("# ///\nx = 1\n")


def test_set_sdk_source_removes_the_source_for_an_installed_sdk() -> None:
    out = set_sdk_source(BLOCK, None)
    assert "tool.uv.sources" not in out
    assert out.startswith('# /// script\n# requires-python = ">=3.14"\n# dependencies')
    assert '"beancount"]\n# ///\nx = 1\n' in out


def test_set_sdk_source_needs_a_whole_script_block() -> None:
    with pytest.raises(ScaffoldError, match=r"has no `# /// script` block"):
        set_sdk_source("x = 1\n", None)
    with pytest.raises(ScaffoldError, match=r"never closed.*`# ///`"):
        set_sdk_source(BLOCK.replace("# ///\nx", "x"), None)


def test_sdk_pin_allows_patch_releases_only() -> None:
    assert sdk_pin() == "cliquet-sdk>=0.0.1,<0.1"


def test_this_sdk_is_a_local_checkout() -> None:
    sdk = local_sdk()
    assert sdk is not None and (sdk / "src" / "cliquet").is_dir()


@pytest.mark.parametrize(
    ("direct_url", "found"),
    [
        ({"url": "file://{sdk}", "dir_info": {"editable": True}}, True),
        ({"url": "file://{sdk}", "dir_info": {}}, True),
        ({"url": "file://{sdk}/missing", "dir_info": {}}, False),
        ({"url": "file:///wheels/cliquet_sdk-0.0.1-py3-none-any.whl", "archive_info": {}}, False),
        (
            {
                "url": "git+file://{repo}",
                "vcs_info": {"vcs": "git", "commit_id": "0" * 40},
                "subdirectory": "packages/sdk",
            },
            False,
        ),
        ({"url": "https://github.com/etiennecrb/cliquet", "vcs_info": {"vcs": "git"}}, False),
        (None, False),
    ],
)
def test_only_a_folder_s_install_has_a_local_sdk(
    monkeypatch: pytest.MonkeyPatch, direct_url: dict[str, object] | None, found: bool
) -> None:
    sdk = REPO / "packages" / "sdk"
    if direct_url is not None:
        url = str(direct_url["url"]).format(sdk=sdk, repo=REPO)
        text = json.dumps({**direct_url, "url": url})
    else:
        text = None

    class Installed:
        def read_text(self, name: str) -> str | None:
            return text if name == "direct_url.json" else None

    monkeypatch.setattr(scaffold, "distribution", lambda name: Installed())
    assert local_sdk() == (sdk if found else None)


def test_new_from_the_template(tmp_path: Path) -> None:
    app = new_app(tmp_path / "Groceries List")
    assert sorted(p.name for p in app.iterdir()) == [
        ".git",
        ".gitignore",
        "app.py",
        "app.py.lock",
        "data",
        "instructions.md",
        "tests",
    ]
    assert 'groceries_list = App("groceries-list"' in (app / "app.py").read_text()
    assert git(app, "log", "--format=%s").splitlines() == ["Create the app"]
    assert git(app, "status", "--porcelain") == ""
    result = cliquet("test", str(app), "-q")
    assert result.returncode == 0, result.stdout + result.stderr
    assert "every invariant refused at least once" in result.stdout


def test_a_new_app_s_name_is_one_an_app_may_have(tmp_path: Path) -> None:
    # A long folder name is cut to the 45 characters that leave room for Cliquet's tools.
    app = new_app(tmp_path / "my household budget and shopping tracker and more", lock=False)
    assert 'App("my-household-budget-and-shopping-tracker-and"' in (app / "app.py").read_text()
    result = cliquet("manifest", str(app))
    assert result.returncode == 0, result.stdout + result.stderr
    for name in ("n" * 46, "shop\n"):
        with pytest.raises(ScaffoldError, match="use at most 45 lower case letters and digits"):
            new_app(tmp_path / "refused", name=name, lock=False)


def test_a_name_that_shadows_a_builtin_still_works(tmp_path: Path) -> None:
    app = new_app(tmp_path / "list", lock=False)
    assert 'app = App("list"' in (app / "app.py").read_text()
    result = cliquet("test", str(app), "-q")
    assert result.returncode == 0, result.stdout + result.stderr


def test_new_copies_an_example(tmp_path: Path) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    assert (app / "data" / "products.csv").read_text() == (
        APPS / "stock" / "data" / "products.csv"
    ).read_text()
    assert not (app / "app.py.lock").exists()
    source = (app / "app.py").read_text()
    sdk = local_sdk()
    assert f'path = "{sdk}"' in source and '"../.."' not in source
    assert git(app, "log", "--format=%s").splitlines() == ["Create the app from stock"]


def test_new_refuses_a_folder_that_isnt_empty(tmp_path: Path) -> None:
    (tmp_path / "taken").mkdir()
    (tmp_path / "taken" / "notes.txt").write_text("mine")
    with pytest.raises(ScaffoldError, match="isn't empty"):
        new_app(tmp_path / "taken")
    result = cliquet("new", str(tmp_path / "taken"))
    assert result.returncode == 1 and "isn't empty" in result.stderr


def test_manifest_prints_json(tmp_path: Path) -> None:
    result = cliquet("manifest", str(APPS / "stock"))
    assert result.returncode == 0, result.stderr
    assert json.loads(result.stdout)["name"] == "shop"


def test_check_passes_on_valid_data_even_in_place() -> None:
    result = cliquet("check", str(APPS / "stock"))
    assert result.returncode == 0, result.stderr
    assert "pass every check" in result.stdout


def test_check_reports_data_that_breaks_a_rule(tmp_path: Path) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    movements = app / "data" / "movements.csv"
    movements.write_text(
        movements.read_text() + "2026-11-08,TEA-SEN,-100,sale,R-9999/TEA-SEN,8.50\n"
    )
    result = cliquet("check", str(app))
    assert result.returncode == 1 and "changes not committed: movements.csv" in result.stderr
    git(app, "commit", "-qam", "edited by hand")
    result = cliquet("check", str(app))
    assert result.returncode == 1
    assert "Refused by: Stock never goes below zero" in result.stderr


RESERVED_VIEWS = '''

@shop.view(roles=["owner"])
def execute(ctx: QueryContext) -> Screen:
    """A view named like the tool that runs programs."""
    return Screen("<p>Run</p>")


@shop.view(roles=["owner"])
def receipts(ctx: QueryContext, transaction: str | None = None) -> Screen:
    """A view whose argument is named like the one Cliquet adds to every view's tool."""
    return Screen("<p>Receipts</p>")
'''


def test_check_refuses_a_view_named_like_cliquet_s_tools_or_their_argument(
    tmp_path: Path,
) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    with (app / "app.py").open("a") as source:
        source.write(RESERVED_VIEWS)
    git(app, "commit", "-qam", "two views Cliquet can't offer")
    result = cliquet("check", str(app))
    assert result.returncode == 1
    assert "The view execute can't be offered: execute, ask_for_file and screen_call are" in (
        result.stderr
    )
    assert "The view receipts can't be offered: it takes an argument named transaction" in (
        result.stderr
    )


def test_check_refuses_an_unknown_timezone(tmp_path: Path) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    source = (app / "app.py").read_text()
    (app / "app.py").write_text(source.replace('"Europe/Paris"', '"Paris"'))
    result = cliquet("check", str(app))
    assert result.returncode == 1
    assert "timezone='Paris' is not a time zone. Write its IANA name" in result.stderr


def test_check_reports_data_the_server_would_refuse(tmp_path: Path) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    (app / "data" / "movements.csv").write_bytes(b"x" * (22 * 1024 * 1024))
    git(app, "commit", "-qam", "a large export")

    result = cliquet("check", str(app))

    assert result.returncode == 1
    assert "more than the 21 MB an app keeps" in result.stderr
    assert "The server refuses it: keep less in data/." in result.stderr


def test_check_reports_an_invariant_that_fails(tmp_path: Path) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    with (app / "app.py").open("a") as source:
        source.write(
            '\n\n@shop.invariant("Never checked")\n'
            "def fails(ctx: InvariantContext) -> list[str]:\n"
            '    raise RuntimeError("it went boom")\n'
        )
    git(app, "commit", "-qam", "an invariant that fails")
    result = cliquet("check", str(app))
    assert result.returncode == 1
    assert "cliquet: the app failed: RuntimeError: it went boom, in the invariant fails" in (
        result.stderr
    )
    assert "Traceback" not in result.stderr


def test_an_app_with_a_dot_file_is_refused(tmp_path: Path) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    source = (app / "app.py").read_text()
    (app / "app.py").write_text(
        source.replace("files=[PRODUCTS, MOVEMENTS]", 'files=[".git/config"]')
    )
    result = cliquet("check", str(app))
    assert result.returncode == 1
    assert "'.git/config' can't be a data file" in result.stderr


def test_preview_refuses_a_time_it_can_t_read() -> None:
    result = cliquet("preview", "app", "--now", "Monday")
    assert result.returncode == 2
    assert "'Monday' isn't a time: give one such as 2026-11-23T09:00+01:00" in result.stderr


@pytest.mark.usefixtures("in_app_env")
def test_preview_says_what_is_wrong_one_thing_at_a_time(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    from cliquet import cli

    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    script, data = tmp_path / "steps.json", tmp_path / "data"
    flags = ["--data", str(data), "--script", str(script)]

    def told(*more: str) -> str:
        assert cli.main(["preview", str(app), *flags, *more]) == 1
        return capsys.readouterr().err.removeprefix("cliquet: ").removesuffix("\n")

    # Everything is wrong at first: each time, one thing less.
    both = told("--screenshot", str(tmp_path / "shots"))
    assert both == "use --script or --screenshot, not both"
    assert told() == "--script needs --out FOLDER"
    flags += ["--out", str(tmp_path / "out")]
    assert told().startswith("can't read the script: ")
    for wrong in ('["cellar"]', '{"steps": [], "width": 0}'):
        script.write_text(wrong)
        assert told() == 'a script is {"view": "<name>", "steps": [...]}.'
    for width in ("0", "true", '"768"'):
        script.write_text(f'{{"view": "cellar", "width": {width}}}')
        assert told() == "a script's width is a whole number of pixels."
    script.write_text('{"view": "cellar"}')
    assert told().startswith("steps must be a list.")
    script.write_text('{"view": "cellar", "steps": []}')
    assert told() == f"{data} isn't a folder"
    data.mkdir()
    assert told() == "this app has several roles: choose one with --role (owner, staff)"
    flags += ["--role", "staff"]
    assert told() == "no view cellar. The views are: till, shelves, delivery."
    # The script's view is the one that counts.
    assert told("--view", "till") == "no view cellar. The views are: till, shelves, delivery."
    flags = ["--role", "staff", "--view", "till", "--view", "takings"]
    assert told() == "no view takings. The views are: till, shelves, delivery."
    assert not (tmp_path / "out").exists()


@pytest.mark.usefixtures("in_app_env")
def test_preview_runs_a_script_or_takes_pictures_or_serves(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from cliquet import cli, preview, script

    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    asked: list[Any] = []

    @contextmanager
    def server(server: AppServer, views: list[str], *, driver: bool) -> Generator[str]:
        asked.append((server.caller, views, driver))
        yield "http://here"

    def run(*given: Any) -> ScriptResult:
        asked.append(given)
        return ScriptResult(b"a picture", [{"name": "stock"}], None, 900)

    def pictures(server: AppServer, *given: Any) -> list[tuple[Path, int]]:
        asked.append(given)
        return [(Path("shots/till.png"), 800)]

    def serve(server: AppServer, *given: Any) -> None:
        store = server.runtime.store
        head = store.head()
        asked.append((store.read_declared(head, server.runtime.manifest["files"]), given))

    monkeypatch.setattr(preview, "preview_server", server)
    monkeypatch.setattr(script, "run_script", run)
    monkeypatch.setattr(preview, "screenshot_preview", pictures)
    monkeypatch.setattr(preview, "serve_preview", serve)

    steps, out = [{"click": "Sell"}], tmp_path / "out"
    (tmp_path / "steps.json").write_text(json.dumps({"view": "till", "steps": steps}))
    how = ["--browser", "chrome", "--browser-no-sandbox", "--theme", "dark"]
    scripted = ["--script", str(tmp_path / "steps.json"), "--out", str(out)]
    assert cli.main(["preview", str(app), "--role", "staff", "--id", "sam", *how, *scripted]) == 0
    assert asked == [
        (Caller("sam", "staff", owner=True), ["till"], True),
        ("http://here", "till", steps, 768, "chrome", True, "dark"),
    ]
    assert capsys.readouterr().out == f"{out / 'screen.png'}\n{out / 'result.json'}\n"
    assert (out / "screen.png").read_bytes() == b"a picture"
    result = json.loads((out / "result.json").read_text())
    assert result == {"calls": [{"name": "stock"}], "error": None, "height": 900}

    asked.clear()
    shots = tmp_path / "shots"
    flags = ["--role", "owner", "--view", "till", "--view", "takings", "--screenshot", str(shots)]
    assert cli.main(["preview", str(app), *flags]) == 0
    assert asked == [(["till", "takings"], shots, None, False, "light")]
    assert capsys.readouterr().out == "shots/till.png\n"

    asked.clear()
    files = {path.name: path.read_bytes() for path in (app / "data").iterdir()}
    where = ["--host", "localhost", "--port", "1"]
    assert cli.main(["preview", str(app), "--role", "staff", *where]) == 0
    assert asked == [(files, ("localhost", 1, ["till", "shelves", "delivery"]))]
    text = "shop: previewing on a copy of the data. Changes made here are thrown away.\n"
    address = "  http://localhost:1/?view="
    lines = [f"{address}{view}\n" for view in ("till", "shelves", "delivery")]
    assert capsys.readouterr() == ("", text + "".join(lines))

    # On the files of a folder: those the app declares, in place of its own.
    asked.clear()
    data = tmp_path / "data"
    data.mkdir()
    (data / "movements.csv").write_bytes(files["movements.csv"].splitlines(keepends=True)[0])
    (data / "notes.txt").write_text("not the app's")
    given = ["--role", "staff", "--view", "till", "--data", str(data), "--theme", "dark"]
    assert cli.main(["preview", str(app), *given, *where]) == 0
    here = {"movements.csv": (data / "movements.csv").read_bytes()}
    assert asked == [(here, ("localhost", 1, ["till"]))]
    assert capsys.readouterr().err == f"{text}{address}till&theme=dark\n"


def test_serve_needs_a_role_when_the_app_has_several(tmp_path: Path) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    result = cliquet("serve", str(app))
    assert result.returncode == 1 and "choose one with --role (owner, staff)" in result.stderr
    result = cliquet("serve", str(app), "--role", "admin")
    assert "'admin' is not one of this app's roles" in result.stderr
    result = cliquet("serve", str(app), "--role", "staff", "--id", "till")
    assert "serving as till (staff) on stdio" in result.stderr


def test_serve_without_monty_says_how_to_install_it(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    from cliquet import cli, sandbox
    from cliquet.cli.serving import NO_MONTY

    app = new_app(tmp_path / "groceries", lock=False)
    monkeypatch.setattr(sandbox, "monty_binary", lambda: None)
    monkeypatch.delenv("CLIQUET_PROGRAMS_PYTHON", raising=False)
    assert cli.main(["serve", str(app)]) == 1
    assert capsys.readouterr().err == f"cliquet: {NO_MONTY}\n"
    assert "cliquet-sdk[interpreter]" in NO_MONTY


@pytest.mark.usefixtures("in_app_env")
@pytest.mark.parametrize("command", ["check", "serve"])
def test_a_command_waits_for_the_write_another_process_is_at(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, command: str
) -> None:
    from cliquet import cli

    app = new_app(tmp_path / "groceries", lock=False)
    status = GitStore.dirty

    def midway(store: GitStore) -> list[str]:
        """What git says while another process writes, which holds the lock until it is done."""
        with (store.git_dir / "app.lock").open("a") as lock:
            try:
                fcntl.flock(lock, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return status(store)  # the command holds it, so nobody writes
        return ["items.json"]

    monkeypatch.setattr(GitStore, "dirty", midway)
    monkeypatch.setattr("cliquet.mcp_server.serve_stdio", lambda server: None)
    assert cli.main([command, str(app)]) == 0


@pytest.mark.parametrize("command", ["serve", "preview"])
def test_a_command_told_to_stop_leaves_no_copy_of_the_data(tmp_path: Path, command: str) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    copies = tmp_path / "copies"
    copies.mkdir()
    port = ["--port", "0"] if command == "preview" else []
    process = subprocess.Popen(
        [sys.executable, "-m", "cliquet.cli", command, str(app), "--role", "owner", *port],
        env={**os.environ, "CLIQUET_IN_APP_ENV": "1", "TMPDIR": str(copies)},
        stdin=subprocess.PIPE,
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    assert process.stdin and process.stdout and process.stderr
    try:
        assert "shop: " in process.stderr.readline()
        if command == "serve":
            # The first read keeps a copy for the next ones.
            hello = {"protocolVersion": "2025-06-18", "capabilities": {}}
            hello["clientInfo"] = {"name": "test", "version": "1"}
            read = {"name": "execute", "arguments": {"code": "len(app.stock())", "read_only": True}}
            for asked in (
                {"id": 1, "method": "initialize", "params": hello},
                {"method": "notifications/initialized"},
                {"id": 2, "method": "tools/call", "params": read},
            ):
                print(json.dumps({"jsonrpc": "2.0", **asked}), file=process.stdin, flush=True)
                if "id" in asked:
                    assert "error" not in json.loads(process.stdout.readline())
        assert list(copies.iterdir())
        process.terminate()
        assert process.wait(timeout=20) == -signal.SIGTERM
    finally:
        process.kill()
        process.communicate()
    assert list(copies.iterdir()) == []


def test_serve_takes_the_only_role_and_the_git_user(tmp_path: Path) -> None:
    app = new_app(tmp_path / "groceries", lock=False)
    result = cliquet("serve", str(app))
    assert "groceries: serving as" in result.stderr
    result = cliquet("serve", str(app), "--role", "owner")
    assert "this app has no roles" in result.stderr


def test_the_sandbox_on_a_socket_needs_a_token(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    # A unix socket has no "127.0.0.1 only" rule to fall back on: it always takes a token.
    monkeypatch.delenv("CLIQUET_SANDBOX_TOKEN", raising=False)
    result = cliquet("sandbox", "--root", str(tmp_path), "--uds", str(tmp_path / "sandbox.sock"))
    assert result.returncode == 1
    assert "set CLIQUET_SANDBOX_TOKEN to listen on" in result.stderr


def test_the_sandbox_on_a_socket_refuses_a_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("CLIQUET_SANDBOX_TOKEN", "the-token")
    path = tmp_path / "sandbox.sock"
    path.write_text("not a socket")
    result = cliquet("sandbox", "--root", str(tmp_path), "--uds", str(path))
    assert result.returncode == 1
    assert "is not a socket" in result.stderr


def test_the_sandbox_with_a_launcher_that_is_not_there_says_what_to_install(
    tmp_path: Path,
) -> None:
    missing = tmp_path / "launcher"
    result = cliquet("sandbox", "--root", str(tmp_path), "--launcher", str(missing))
    assert result.returncode == 1
    assert result.stderr.strip() == (
        f"cliquet: there is no launcher at {missing}. Install the one "
        "cliquet.launcher.launcher_script writes, as root, and run its setup."
    )


def test_the_sandbox_takes_its_launcher_and_its_shard_from_flags_or_the_environment(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    import uvicorn

    from cliquet import cli, sandbox

    made: list[Any] = []
    monkeypatch.setattr(sandbox, "create_sandbox", lambda *a, **k: made.append((a, k)))
    monkeypatch.setattr(uvicorn, "run", lambda app, **options: None)
    monkeypatch.setattr(os, "geteuid", lambda: 1001)
    monkeypatch.delenv("CLIQUET_SANDBOX_TOKEN", raising=False)
    launcher = tmp_path / "launcher"
    launcher.write_text("#!/bin/bash\n")
    root = tmp_path / "root"
    before = os.umask(0o077)
    try:
        flags = ["--launcher", str(launcher), "--shard", "shard-3"]
        assert cli.main(["sandbox", "--root", str(root), *flags]) == 0
        # The owners' own users read what the sandbox writes.
        assert os.umask(0o077) == 0o022
        monkeypatch.setenv("CLIQUET_SANDBOX_LAUNCHER", str(launcher))
        monkeypatch.setenv("CLIQUET_SANDBOX_SHARD", "shard-4")
        assert cli.main(["sandbox", "--root", str(root)]) == 0
        assert os.umask(0o077) == 0o022
        monkeypatch.delenv("CLIQUET_SANDBOX_LAUNCHER")
        monkeypatch.delenv("CLIQUET_SANDBOX_SHARD")
        assert cli.main(["sandbox", "--root", str(root)]) == 0
        assert os.umask(0o077) == 0o077, "without a launcher, nothing changes"
    finally:
        os.umask(before)
    through_sudo = ["sudo", "-n", str(launcher)]
    assert made == [
        ((root, None), {"launcher": through_sudo, "shard": "shard-3"}),
        ((root, None), {"launcher": through_sudo, "shard": "shard-4"}),
        ((root, None), {"launcher": None, "shard": None}),
    ]


def test_a_stale_socket_is_replaced() -> None:
    from cliquet.cli.sandbox import clear_socket

    # A unix socket's path is short: a test's own folder is too long for one.
    folder = Path(tempfile.mkdtemp(prefix="cliquet-socket-"))
    try:
        path = folder / "sandbox.sock"
        with socket.socket(socket.AF_UNIX) as bound:
            bound.bind(str(path))
            assert clear_socket(str(path)) is None
        assert not path.exists()
    finally:
        shutil.rmtree(folder, ignore_errors=True)


def test_serve_refuses_an_app_inside_another_repository() -> None:
    result = cliquet("serve", str(APPS / "stock"), "--role", "owner")
    assert result.returncode == 1
    assert "the app folder must be its root" in result.stderr
    assert "cliquet new <dir> --from" in result.stderr


def an_app_as_the_server_keeps_it(tmp_path: Path) -> tuple[Path, str]:
    """A copy of the stock example whose `app.py` has no source for the SDK, and its text."""
    app_dir = tmp_path / "shop"
    new_app(app_dir, source=APPS / "stock", lock=False)
    app_py = app_dir / "app.py"
    stored = set_sdk_source(app_py.read_text(), None)
    app_py.write_text(stored)
    return app_dir, stored


def with_a_fake_uv(tmp_path: Path) -> dict[str, str]:
    """An environment whose uv logs each call to `uv.log` and keeps the script it syncs as
    `synced.py`. It finds this test's Python as the app's, and fails any other command.
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    fake_uv = bin_dir / "uv"
    fake_uv.write_text(
        "#!/bin/sh\n"
        f'echo "$*" >> "{tmp_path}/uv.log"\n'
        f'env | grep "^UV_" >> "{tmp_path}/uv.env"\n'
        'case "$1" in\n'
        f'  sync) cp "$4" "{tmp_path}/synced.py" ;;\n'
        f'  python) echo "{sys.executable}" ;;\n'
        "  *) exit 99 ;;\n"
        "esac\n"
    )
    fake_uv.chmod(0o755)
    env = {**os.environ, **GIT_ENV, "PATH": f"{bin_dir}:{os.environ['PATH']}"}
    env["XDG_CACHE_HOME"] = str(tmp_path / "cache")
    for key in ("CLIQUET_IN_APP_ENV", "CLIQUET_SDK_PATH"):
        env.pop(key, None)
    return env


def run_cliquet(env: dict[str, str], *args: str) -> subprocess.CompletedProcess[str]:
    return subprocess.run(
        [sys.executable, "-m", "cliquet.cli", *args],
        capture_output=True,
        text=True,
        env=env,
        stdin=subprocess.DEVNULL,
    )


def test_an_app_as_the_server_keeps_it_builds_with_this_sdk(tmp_path: Path) -> None:
    app_dir, stored = an_app_as_the_server_keeps_it(tmp_path)
    env = with_a_fake_uv(tmp_path)

    checked = run_cliquet(env, "check", str(app_dir))

    assert checked.returncode == 0, checked.stderr
    assert "pass every check" in checked.stdout
    assert (app_dir / "app.py").read_text() == stored
    sync, find = (tmp_path / "uv.log").read_text().splitlines()
    script = Path(sync.removeprefix("sync --quiet --script "))
    assert script.parent.parent == tmp_path / "cache" / "cliquet" / "apps"
    assert find == f"python find --script {script}"
    assert (tmp_path / "synced.py").read_text() == set_sdk_source(stored, local_sdk())

    other = tmp_path / "other-sdk"
    with_other = run_cliquet({**env, "CLIQUET_SDK_PATH": str(other)}, "check", str(app_dir))
    assert with_other.returncode == 0, with_other.stderr
    assert (tmp_path / "synced.py").read_text() == set_sdk_source(stored, other)
    assert (app_dir / "app.py").read_text() == stored


def test_an_app_that_could_take_the_sdk_from_an_index_is_refused_before_uv_runs(
    tmp_path: Path,
) -> None:
    app_dir, stored = an_app_as_the_server_keeps_it(tmp_path)
    app_py = app_dir / "app.py"
    # The real uv could fetch a package called `cliquet-sdk` or `cliquet` from an index.
    env = with_a_fake_uv(tmp_path)
    line = f'# cliquet-sdk = {{ path = "{local_sdk()}", editable = true }}'

    def refused(settings: str) -> subprocess.CompletedProcess[str]:
        # The block's first line is `# /// script`, so the first `# ///` line is its end.
        app_py.write_text(stored.replace("# ///\n", f"#\n{settings}# ///\n", 1))
        result = run_cliquet(env, "test", str(app_dir))
        assert result.returncode == 1
        return result

    from_an_index = refused('# [tool.uv.sources]\n# cliquet-sdk = { index = "pypi" }\n')
    assert "package index" in from_an_index.stderr and line in from_an_index.stderr
    # Any other uv setting gets no folder: `no-sources` would make uv skip it.
    assert line in refused("# [tool.uv]\n# no-sources = true\n").stderr
    app_py.write_text(stored.replace('"cliquet-sdk>=', '"cliquet>='))
    old_name = run_cliquet(env, "test", str(app_dir))
    assert old_name.returncode == 1 and "isn't this SDK" in old_name.stderr
    assert not (tmp_path / "uv.log").exists()


def test_a_command_without_uv_or_its_python_says_so(tmp_path: Path) -> None:
    app_dir, _ = an_app_as_the_server_keeps_it(tmp_path)
    env = with_a_fake_uv(tmp_path)
    fake_uv = tmp_path / "bin" / "uv"
    finds = f'echo "{sys.executable}" ;;'
    assert finds in fake_uv.read_text()
    fake_uv.write_text(fake_uv.read_text().replace(finds, 'echo "no Python here" >&2; exit 2 ;;'))
    lost = run_cliquet(env, "check", str(app_dir))
    assert (lost.returncode, lost.stderr) == (
        1,
        "cliquet: uv can't find the app's Python: no Python here\n",
    )
    fake_uv.unlink()
    missing = run_cliquet({**env, "PATH": str(fake_uv.parent)}, "check", str(app_dir))
    assert (missing.returncode, missing.stderr) == (
        1,
        "cliquet: cliquet needs uv on the PATH to build the app's environment\n",
    )


def test_uv_can_t_be_made_to_skip_the_sdk_s_folder(tmp_path: Path) -> None:
    app_dir, stored = an_app_as_the_server_keeps_it(tmp_path)
    app_py = app_dir / "app.py"
    sources = (
        f'# [tool.uv.sources]\n# cliquet-sdk = {{ path = "{local_sdk()}", editable = true }}\n'
    )
    env = with_a_fake_uv(tmp_path)

    def refused(settings: str) -> str:
        # The block's first line is `# /// script`, so the first `# ///` line is its end.
        app_py.write_text(stored.replace("# ///\n", f"#\n{sources}{settings}# ///\n", 1))
        result = run_cliquet(env, "check", str(app_dir))
        assert result.returncode == 1
        return result.stderr

    # With a folder for the SDK, a setting that makes uv skip it is refused all the same.
    assert "sets no-sources" in refused("# [tool.uv]\n# no-sources = true\n")
    assert "sets index-url" in refused('# [tool.uv]\n# index-url = "https://example.com/simple"\n')
    app_py.write_text(stored.replace("# ///\n", f"#\n{sources}# ///\n", 1))
    (app_dir / "app.py.lock").write_text(
        'version = 1\n\n[[package]]\nname = "cliquet-sdk"\nversion = "0.0.1"\n'
        'source = { registry = "https://pypi.org/simple" }\n'
    )
    from_the_lock = run_cliquet(env, "check", str(app_dir))
    assert from_the_lock.returncode == 1 and "app.py.lock" in from_the_lock.stderr
    assert not (tmp_path / "uv.log").exists()

    # Nor can the person's environment, or a configuration file uv would find.
    (app_dir / "app.py.lock").unlink()
    skipping = {"UV_NO_SOURCES": "1", "UV_NO_SOURCES_PACKAGE": "cliquet-sdk"}
    config = tmp_path / "uv.toml"
    config.write_text("no-sources = true\n")
    checked = run_cliquet({**env, **skipping, "UV_CONFIG_FILE": str(config)}, "check", str(app_dir))
    assert checked.returncode == 0, checked.stderr
    seen = (tmp_path / "uv.env").read_text().splitlines()
    assert len((tmp_path / "uv.log").read_text().splitlines()) == 2
    assert seen.count("UV_NO_CONFIG=1") == 2
    assert not [line for line in seen if line.startswith(("UV_NO_SOURCES", "UV_CONFIG_FILE"))]


READS_BACK = """

from pydantic import computed_field


class Count(BaseModel):
    n: int

    @computed_field
    @property
    def twice(self) -> int:
        return 2 * self.n


@shop.query()
def counted(ctx: QueryContext) -> Count:
    \"\"\"A count.\"\"\"
    return Count(n=1)
"""


@pytest.mark.parametrize(
    ("app_py", "test", "found"),
    [
        ("\n\nimport uuid\n\nID = uuid.uuid4()\n", None, "uuid.uuid4 is random"),
        ("\n\nimport subprocess\n", None, "import subprocess isn't allowed"),
        ("\n\nimport sys\n\nsys.path.append('lib')\n", None, "changes sys.path"),
        (
            "",
            "def test_first() -> None:\n    open('data/products.csv')\n",
            "tests/test_first.py:2: 'data/products.csv' names the app's data/ folder",
        ),
        (READS_BACK, None, "Count.twice is a computed_field"),
    ],
    ids=["randomness", "subprocess", "sys.path", "tests reading data", "result"],
)
def test_check_and_test_refuse_what_the_guides_rule_out(
    tmp_path: Path, app_py: str, test: str | None, found: str
) -> None:
    app = new_app(tmp_path / "shop", source=APPS / "stock", lock=False)
    with (app / "app.py").open("a") as source:
        source.write(app_py)
    if test is not None:
        (app / "tests" / "test_first.py").write_text(test)
    for command in ("check", "test"):
        result = cliquet(command, str(app))
        assert result.returncode == 1, result.stdout
        assert "the app's definition has problems" in result.stderr
        assert found in result.stderr
