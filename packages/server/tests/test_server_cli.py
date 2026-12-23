import contextlib
import getpass
import logging
import os
import re
import socket
import sqlite3
import sys
import threading
from collections.abc import Callable, Generator
from pathlib import Path

import anyio
import platformdirs
import pytest
import uvicorn
from fastmcp import Client
from fastmcp.client.transports import StdioTransport
from fastmcp.exceptions import ToolError
from starlette.applications import Starlette
from starlette.responses import JSONResponse
from starlette.routing import Route

from cliquet_server import db, serving
from cliquet_server.app import create_app
from cliquet_server.bridge import Server, bridge
from cliquet_server.build import this_build
from cliquet_server.builder.server import INSTRUCTIONS as BUILDER_INSTRUCTIONS
from cliquet_server.cli import main
from cliquet_server.executor import LocalExecutor, SandboxAway
from cliquet_server.me import INSTRUCTIONS as ME_INSTRUCTIONS
from cliquet_server.middleware import LocalHosts
from cliquet_server.migrations import DatabaseRefused
from cliquet_server.settings import Settings

from .server_helpers import APPS, NOW, free_port, running


def test_the_server_logs_its_lines_and_the_sdk_s_with_one_prefix(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))

    def run(app: object, **options: object) -> None:
        try:
            raise RuntimeError("a fault")
        except RuntimeError:
            logging.getLogger("cliquet_server.apps").exception("unexpected: it failed")
        logging.getLogger("cliquet.errors").warning("Error e-0123456789ab: the app's")

    monkeypatch.setattr(serving, "create_app", lambda settings: None)
    monkeypatch.setattr(serving.uvicorn, "run", run)
    assert main(["run"]) == 0
    error = capsys.readouterr().err
    assert "cliquet-server: listening on http://127.0.0.1:8800" in error
    # One search finds the server's failures, with their traceback, whichever logger.
    assert "cliquet-server: unexpected: it failed\nTraceback" in error
    assert "RuntimeError: a fault" in error
    assert "cliquet-server: Error e-0123456789ab: the app's" in error


@pytest.mark.parametrize(
    ("env", "euid", "said"),
    [
        ({}, 0, True),
        ({}, 1000, False),
        ({"CLIQUET_EXECUTOR": "sprites", "CLIQUET_SPRITES_TOKEN": "token"}, 0, False),
    ],
)
def test_only_a_root_local_executor_warns_about_the_read_only_modes(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    env: dict[str, str],
    euid: int,
    said: bool,
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    for name, value in env.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(os, "geteuid", lambda: euid)
    monkeypatch.setattr(serving, "create_app", lambda settings: None)
    monkeypatch.setattr(serving.uvicorn, "run", lambda app, **options: None)
    assert main(["run"]) == 0
    assert ("the server runs as root" in capsys.readouterr().err) is said


@pytest.mark.parametrize(("host", "checked"), [("127.0.0.1", True), ("0.0.0.0", False)])
def test_a_server_on_a_local_address_checks_the_host_of_each_request(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, host: str, checked: bool
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    made = object()
    served: list[object] = []
    monkeypatch.setattr(serving, "create_app", lambda settings: made)
    monkeypatch.setattr(serving.uvicorn, "run", lambda app, **options: served.append(app))
    assert main(["run", "--host", host]) == 0
    [app] = served
    # A server on every address, as in a container, is reached by any name.
    assert isinstance(app, LocalHosts) is checked
    assert (app.app if isinstance(app, LocalHosts) else app) is made


def test_the_command_imports_an_app(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    assert (
        main(
            [
                "import",
                str(APPS / "stock"),
                "--owner",
                "etienne",
                "--name",
                "shop",
                "--email",
                "etienne@example.com",
            ]
        )
        == 0
    )
    out = capsys.readouterr().out
    assert "/apps/etienne/shop" in out
    assert "MCP, for an assistant: http://127.0.0.1:8800/me/mcp" in out
    assert (
        "MCP, with a token limited to the app: http://127.0.0.1:8800/apps/etienne/shop/mcp" in out
    )
    # The owner it made builds, and one it didn't make keeps their rights.
    assert _rights("etienne") == {db.Right.BUILD}
    assert main(["withdraw", "etienne", "build"]) == 0
    assert main(["import", str(APPS / "stock"), "--owner", "etienne", "--name", "cafe"]) == 0
    assert _rights("etienne") == frozenset()


def _rights(login: str) -> frozenset[db.Right]:
    """The rights of the person with this login, in the database the settings name."""
    settings = Settings.from_env()
    database = db.open_database(settings.data_dir, settings.database_url)
    try:
        person = database.person_by_login(login)
        assert person is not None
        return person.rights
    finally:
        database.close()


def test_the_command_grants_and_withdraws_build(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    settings = Settings.from_env()
    database = db.open_database(settings.data_dir, settings.database_url)
    database.person_for("https://example.auth0.com", "ann", "ann@example.com", "ann", NOW)
    database.close()
    assert main(["grant", "ann", "build"]) == 0
    assert capsys.readouterr().out == "ann now has the right build.\n"
    assert _rights("ann") == {db.Right.BUILD}
    assert main(["withdraw", "ann", "build"]) == 0
    assert capsys.readouterr().out == "ann no longer has the right build.\n"
    assert _rights("ann") == frozenset()
    # Plus is read by the sandbox meter once a minute, not at each request.
    assert main(["grant", "ann", "plus"]) == 0
    assert capsys.readouterr().out == (
        "ann now has the right plus.\nA running server applies it within a minute.\n"
    )


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (
            ["grant", "ann", "admin"],
            "cliquet-server: there is no right called 'admin': the rights are build, plus.",
        ),
        (
            ["withdraw", "nobody", "build"],
            "cliquet-server: Nobody has the login 'nobody' on this server: check it, or wait "
            "until they have signed in and chosen it.",
        ),
    ],
)
def test_the_command_refuses_an_unknown_right_or_login(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    said: str,
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    assert main(args) == 1
    assert capsys.readouterr().err.splitlines() == [said]


def test_the_command_says_why_it_failed(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    folder = tmp_path / "empty"
    folder.mkdir()
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    assert (
        main(["import", str(folder), "--owner", "etienne", "--email", "etienne@example.com"]) == 1
    )
    error = capsys.readouterr().err
    assert any(
        line.startswith("cliquet-server: ") and "has no app.py" in line
        for line in error.splitlines()
    )


WHAT_THE_SERVER_DOES = (
    "A running server sees it within a minute. It holds the Sprite's new calls back, waits "
    "for the ones running to end, then sets it up, which takes a minute or two. With no "
    "server running, the next start does it."
)


def test_forgetting_a_sandbox_on_sprites_asks_for_the_whole_sprite_and_says_who_shares_it(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CLIQUET_EXECUTOR", "sprites")
    monkeypatch.setenv("CLIQUET_SPRITES_TOKEN", "a-token")
    monkeypatch.setenv("CLIQUET_SPRITES_OWNERS_PER_SPRITE", "3")
    settings = Settings.from_env()
    database = db.open_database(settings.data_dir, settings.database_url)
    for owner in ("ann", "bob", "cyd"):
        database.assign_shard(owner, "cliquet-shard-one", "token", shared_by=3)
    database.assign_shard("dee", "cliquet-shard-two", "token", shared_by=3)
    database.assign_shard("eve", "cliquet-shard-two", "token", shared_by=3)
    database.assign_shard("fay", "cliquet-fay", "token")
    database.close()

    assert main(["forget-sandbox", "bob"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Asked for the Sprite cliquet-shard-one to be set up again. 2 other owners share it "
        "with bob: the apps of all 3 wait while it is set up, and each is built again at its "
        "next call.",
        WHAT_THE_SERVER_DOES,
    ]
    assert main(["forget-sandbox", "dee"]) == 0
    assert capsys.readouterr().out.splitlines()[0] == (
        "Asked for the Sprite cliquet-shard-two to be set up again. Another owner shares it "
        "with dee: the apps of all 2 wait while it is set up, and each is built again at its "
        "next call."
    )
    assert main(["forget-sandbox", "fay"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Asked for the Sprite cliquet-fay to be set up again. Only fay is assigned to it.",
        WHAT_THE_SERVER_DOES,
    ]
    assert main(["forget-sandbox", "nobody"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "nobody is assigned to no Sprite, so there is nothing to forget: their next call "
        "sets one up."
    ]
    # Nothing was removed: each Sprite is marked, for the server to set up again, and keeps
    # everyone assigned to it.
    database = db.open_database(settings.data_dir, settings.database_url)
    try:
        marked = database.forgotten_shards()
        assert [(shard.name, shard.logins) for shard in marked] == [
            ("cliquet-shard-one", ("ann", "bob", "cyd")),
            ("cliquet-shard-two", ("dee", "eve")),
            ("cliquet-fay", ("fay",)),
        ]
    finally:
        database.close()


def test_forgetting_a_sandbox_elsewhere_removes_its_record_until_the_server_restarts(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CLIQUET_EXECUTOR", "docker")
    settings = Settings.from_env()
    database = db.open_database(settings.data_dir, settings.database_url)
    database.save_sandbox(db.SandboxInfo("ann", "cliquet-ann", "/sockets/ann", "t", "sdk", NOW))
    database.close()
    assert main(["forget-sandbox", "ann"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Forgot the sandbox for ann. Restart the server: until then, it keeps using it."
    ]
    database = db.open_database(settings.data_dir, settings.database_url)
    try:
        assert database.sandbox("ann") is None and database.shards() == []
    finally:
        database.close()


def _an_account_to_delete(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Settings:
    """ann, with an app never published, its draft, and her builds in the local sandbox."""
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    settings = Settings.from_env()
    database = db.open_database(settings.data_dir, settings.database_url)
    database.person_for("https://example.auth0.com/", "auth0|ann", "ann@example.com", "ann", NOW)
    database.create_app("ann", "notes", NOW)
    database.close()
    for folder in ("drafts/ann/notes", "sandbox/apps/ann/notes"):
        (settings.data_dir / folder).mkdir(parents=True)
    return settings


def test_the_command_deletes_an_account_and_says_what_it_forgot(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    settings = _an_account_to_delete(tmp_path, monkeypatch)
    assert main(["delete-account", "ann", "--confirm", "ann"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "Forgot its identity. Delete the person at the sign-in provider too:",
        "  Issuer: https://example.auth0.com/",
        "  Subject: auth0|ann",
        "  Email: ann@example.com",
        "Deleted the account ann and everything it owned. Its login stays reserved.",
    ]
    for folder in ("drafts/ann", "sandbox/apps/ann"):
        assert not (settings.data_dir / folder).exists()
    database = db.open_database(settings.data_dir, settings.database_url)
    try:
        assert database.apps("ann") == [] and database.person_by_login("ann") is None
        account = database.account("ann")
        assert account is not None and account.deleted_at is not None
    finally:
        database.close()
    # Run again, as after a stop, it finishes what is left, and forgets nothing more.
    (settings.data_dir / "apps" / "ann" / "notes").mkdir(parents=True)
    assert main(["delete-account", "ann", "--confirm", "ann"]) == 0
    assert capsys.readouterr().out.splitlines() == [
        "The account ann was deleted already: finishing what is left of it.",
        "It has no identity to forget: it had none, or an earlier run forgot it.",
        "Deleted the account ann and everything it owned. Its login stays reserved.",
    ]
    assert not (settings.data_dir / "apps" / "ann").exists()


@pytest.mark.parametrize(
    ("args", "said"),
    [
        (
            ["delete-account", "ann", "--confirm", "an"],
            "cliquet-server: to delete the account ann, pass --confirm ann: nothing was deleted.",
        ),
        (
            ["delete-account", "nobody", "--confirm", "nobody"],
            "cliquet-server: nobody has or had the login 'nobody' here.",
        ),
    ],
)
def test_the_command_deletes_nothing_without_the_login_twice(
    monkeypatch: pytest.MonkeyPatch,
    tmp_path: Path,
    capsys: pytest.CaptureFixture[str],
    args: list[str],
    said: str,
) -> None:
    settings = _an_account_to_delete(tmp_path, monkeypatch)
    assert main(args) == 1
    assert capsys.readouterr().err.splitlines() == [said]
    assert (settings.data_dir / "drafts" / "ann" / "notes").is_dir()
    database = db.open_database(settings.data_dir, settings.database_url)
    try:
        assert database.person_by_login("ann") is not None
    finally:
        database.close()


def test_a_deletion_the_sandbox_stops_says_to_run_it_again(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    _an_account_to_delete(tmp_path, monkeypatch)

    def away(executor: object, owner: str) -> None:
        raise SandboxAway("can't reach Sprites. Error e-0123456789ab has the details.")

    monkeypatch.setattr(LocalExecutor, "destroy", away)
    assert main(["delete-account", "ann", "--confirm", "ann"]) == 1
    captured = capsys.readouterr()
    assert "  Email: ann@example.com" in captured.out
    assert captured.err.splitlines()[-1] == (
        "cliquet-server: the deletion stopped: can't reach Sprites. Error e-0123456789ab has "
        "the details. The account is closed: run the same command again to finish it."
    )
    monkeypatch.undo()
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    assert main(["delete-account", "ann", "--confirm", "ann"]) == 0


def test_import_needs_an_email_for_a_new_owner(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    assert main(["import", str(APPS / "stock"), "--owner", "new", "--name", "shop"]) == 1
    error = capsys.readouterr().err
    assert error.startswith("cliquet-server:")
    assert "--email" in error


def test_the_server_refuses_to_serve_a_database_it_doesn_t_know(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    data = tmp_path / "data"
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(data))
    assert main(["forget-sandbox", "sam"]) == 0
    with contextlib.closing(sqlite3.connect(data / "server.db")) as raw, raw:
        raw.execute("update alembic_version set version_num = 'f00dfeedbeef'")
    capsys.readouterr()
    monkeypatch.setattr(serving.uvicorn, "run", lambda app, **options: pytest.fail("it served"))
    assert main(["run"]) == 1
    assert capsys.readouterr().err.splitlines() == [
        "cliquet-server: the database is at revision f00dfeedbeef, which this server doesn't "
        "know: a newer server migrated it. Run that newer server, or restore the database "
        "from the volume's snapshot taken before it ran."
    ]


def test_a_failed_migration_is_logged_as_unexpected(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    def fail(url: str) -> None:
        try:
            raise RuntimeError("the revision broke")
        except RuntimeError as error:
            raise DatabaseRefused("the database can't be migrated") from error

    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setattr(db.database, "migrate", fail)
    monkeypatch.setattr(serving.uvicorn, "run", lambda app, **options: pytest.fail("it served"))
    assert main(["run"]) == 1
    error = capsys.readouterr().err
    # One search finds it with the server's other failures, with the revision's traceback.
    assert error.startswith("cliquet-server: unexpected: the database can't be migrated\n")
    assert "Traceback" in error and "RuntimeError: the revision broke" in error


@pytest.fixture
def first_try(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    """An environment with none of the server's settings, a home of its own, and a user name."""
    for name in list(os.environ):
        if name.startswith("CLIQUET_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("XDG_DATA_HOME", str(tmp_path / "home"))
    monkeypatch.setattr(getpass, "getuser", lambda: "Sam.Smith")


# The command an agent runs to reach the server `start` serves, starting it if it must.
BRIDGE = (
    "uvx --refresh "
    '--from "git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server" '
    "cliquet-server mcp"
)


@pytest.mark.usefixtures("first_try")
def test_start_serves_a_first_try_and_says_how_to_connect_an_agent(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    made: list[Settings] = []
    served: list[tuple[object, dict[str, object]]] = []

    def create_app(settings: Settings, *, first_try: bool) -> str:
        # A server that `start` serves, which the commands below reach.
        assert first_try
        made.append(settings)
        return "app"

    monkeypatch.setattr(serving, "create_app", create_app)
    monkeypatch.setattr(
        serving.uvicorn, "run", lambda app, **options: served.append((app, options))
    )
    port = free_port()
    assert main(["start", "--port", str(port), "--no-browser"]) == 0

    [settings] = made
    # A folder in the person's home, the development login as their user name, and the
    # local executor, at the port's address only.
    assert settings.data_dir == Path(platformdirs.user_data_dir("cliquet")).resolve()
    assert settings.data_dir.is_relative_to(Path(os.environ["XDG_DATA_HOME"]))
    assert (settings.auth, settings.dev_login) == ("dev", "sam-smith")
    assert settings.executor == "local"
    base = f"http://127.0.0.1:{port}"
    assert settings.base_url == base
    [(app, options)] = served
    assert isinstance(app, LocalHosts) and app.app == "app"
    assert (options["host"], options["port"]) == ("127.0.0.1", port)
    assert capsys.readouterr().out == (
        f"Cliquet starts at {base}/, where you're signed in as sam-smith.\n"
        "Dev preview, not for production: the local executor runs app code as you, with your "
        "files and network. Docker Compose runs it in a sandbox: "
        "https://cliquet.dev/docs/guides/self-hosting/compose/\n"
        f"Data: {settings.data_dir}\n"
        "\n"
        "To connect Claude Code, run:\n"
        f"  claude mcp add cliquet -- {BRIDGE} --port {port}\n"
        "To connect Codex, run:\n"
        f"  codex mcp add cliquet -- {BRIDGE} --port {port}\n"
        "\n"
        # Its output isn't a terminal, as with a server that `mcp` starts: no Ctrl+C to press.
        f"Run cliquet-server stop --port {port} to stop it.\n"
    )


@pytest.mark.usefixtures("first_try")
def test_start_in_a_terminal_says_to_press_ctrl_c(monkeypatch: pytest.MonkeyPatch) -> None:
    settings = serving._start_settings(8800)
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    assert serving._start_text(settings, 8800).endswith("\n\nPress Ctrl+C to stop.")
    monkeypatch.setattr(sys.stdout, "isatty", lambda: False)
    assert serving._start_text(settings, 8800).endswith("\n\nRun cliquet-server stop to stop it.")


@pytest.mark.usefixtures("first_try")
def test_start_without_web_sign_in_says_how_the_server_is_used(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr(sys.stdout, "isatty", lambda: True)
    monkeypatch.setenv("CLIQUET_AUTH", "none")
    plain = serving._start_text(serving._start_settings(8800), 8800)
    monkeypatch.setenv("CLIQUET_SECRET_KEY", "a-secret-key-that-is-at-least-32-characters")
    monkeypatch.setenv("CLIQUET_EMBED_TOKEN", "an-embed-token-that-is-at-least-32-characters")
    monkeypatch.delenv("CLIQUET_AUTH")
    embedded = serving._start_text(serving._start_settings(8800), 8800)
    # No console to name: the address alone, and how the server is used, as its one page says.
    assert plain.splitlines()[0] == (
        "Cliquet starts at http://127.0.0.1:8800. This server is used from an assistant or an "
        "agent, with an API token. It has no web pages."
    )
    assert embedded.splitlines()[0] == (
        "Cliquet starts at http://127.0.0.1:8800. This server is used through the app it is "
        "embedded in. Open your apps there."
    )
    for said in (plain, embedded):
        assert "signed in" not in said
        assert "Connect your agent to http://127.0.0.1:8800/me/mcp" in said


@pytest.mark.usefixtures("first_try")
def test_start_takes_the_environment_s_settings_over_its_own(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CLIQUET_DEV_LOGIN", "ann")
    monkeypatch.setenv("CLIQUET_BASE_URL", "http://localhost:8800")
    # An empty one is unset, as everywhere else.
    monkeypatch.setenv("CLIQUET_EXECUTOR", "")
    made: list[Settings] = []
    monkeypatch.setattr(serving, "create_app", lambda settings, **_: made.append(settings))
    monkeypatch.setattr(serving.uvicorn, "run", lambda app, **options: None)
    assert main(["start", "--port", str(free_port()), "--no-browser"]) == 0
    [settings] = made
    assert settings.data_dir == (tmp_path / "data").resolve()
    assert settings.dev_login == "ann"
    assert settings.base_url == "http://localhost:8800"
    assert settings.executor == "local"


@pytest.mark.usefixtures("first_try")
def test_start_gives_no_development_login_beside_another_sign_in(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    assert serving._start_settings(8800).dev_login == "sam-smith"
    secret = "a-secret-key-that-is-at-least-32-characters"
    monkeypatch.setenv("CLIQUET_SECRET_KEY", secret)
    monkeypatch.setenv("CLIQUET_EMBED_TOKEN", "an-embed-token-that-is-at-least-32-characters")
    embedded = serving._start_settings(8800)
    assert (embedded.auth, embedded.dev_login) == ("embed", None)
    monkeypatch.delenv("CLIQUET_EMBED_TOKEN")
    monkeypatch.setenv("CLIQUET_OIDC_ISSUER", "https://example.eu.auth0.com/")
    monkeypatch.setenv("CLIQUET_OIDC_CLIENT_ID", "id")
    monkeypatch.setenv("CLIQUET_OIDC_CLIENT_SECRET", "the-client-secret")
    signed = serving._start_settings(8800)
    assert (signed.auth, signed.dev_login) == ("oidc", None)


@pytest.mark.usefixtures("first_try")
@pytest.mark.parametrize("user", ["root", "ab", "李", None])
def test_start_needs_a_login_when_the_user_name_makes_none(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], user: str | None
) -> None:
    def getuser() -> str:
        if user is None:
            raise OSError("no user name")
        return user

    monkeypatch.setattr(getpass, "getuser", getuser)
    monkeypatch.setattr(serving, "create_app", lambda settings, **_: pytest.fail("it started"))
    assert main(["start", "--no-browser"]) == 1
    said = repr(user or "")
    assert capsys.readouterr().err == (
        f"cliquet-server: your user name, {said}, can't be a login: set CLIQUET_DEV_LOGIN to "
        "the login to sign in as, such as sam\n"
    )


@pytest.mark.usefixtures("first_try")
def test_start_says_plainly_that_its_port_is_in_use(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.setattr(serving, "create_app", lambda settings, **_: pytest.fail("it started"))
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        port = taken.getsockname()[1]
        assert main(["start", "--port", str(port), "--no-browser"]) == 1
    assert capsys.readouterr().err == (
        f"cliquet-server: port {port} is in use, maybe by a Cliquet server started already: "
        "stop it, or pass --port with another port.\n"
    )


@pytest.mark.usefixtures("first_try")
@pytest.mark.parametrize(
    ("platform", "display", "args", "opened"),
    [
        ("linux", {"DISPLAY": ":0"}, [], True),
        ("linux", {"WAYLAND_DISPLAY": "wayland-0"}, [], True),
        ("linux", {}, [], False),
        ("darwin", {}, [], True),
        ("darwin", {}, ["--no-browser"], False),
    ],
)
def test_start_opens_the_console_only_where_a_browser_can_show(
    monkeypatch: pytest.MonkeyPatch,
    platform: str,
    display: dict[str, str],
    args: list[str],
    opened: bool,
) -> None:
    for name in ("DISPLAY", "WAYLAND_DISPLAY"):
        monkeypatch.delenv(name, raising=False)
    for name, value in display.items():
        monkeypatch.setenv(name, value)
    monkeypatch.setattr(sys, "platform", platform)
    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(
        serving, "_open_console", lambda address, base: asked.append((address, base))
    )
    monkeypatch.setattr(serving, "create_app", lambda settings, **_: None)
    monkeypatch.setattr(serving.uvicorn, "run", lambda app, **options: None)
    port = free_port()
    assert main(["start", "--port", str(port), *args]) == 0
    base = f"http://127.0.0.1:{port}"
    # The console opens from a thread of its own.
    for thread in threading.enumerate():
        if thread.name == "browser":
            thread.join(timeout=5)
    assert asked == ([(base, base)] if opened else [])


def test_the_console_opens_once_the_server_answers(monkeypatch: pytest.MonkeyPatch) -> None:
    opened: list[str] = []
    monkeypatch.setattr(serving.webbrowser, "open", opened.append)
    healthy = Starlette(
        routes=[Route("/healthz", lambda request: JSONResponse({"ok": False}, 503))]
    )
    port = free_port()
    address = f"http://127.0.0.1:{port}"
    waiting = threading.Thread(target=serving._open_console, args=(address, "http://localhost:1"))
    waiting.start()
    # Nothing answers yet: the browser waits for the server.
    assert opened == []
    server = uvicorn.Server(
        uvicorn.Config(healthy, host="127.0.0.1", port=port, log_level="warning")
    )
    running = threading.Thread(target=server.run, daemon=True)
    running.start()
    waiting.join(timeout=30)
    server.should_exit = True
    running.join(timeout=10)
    # Even a server that says a part fails: its pages say which.
    assert opened == ["http://localhost:1/"]


def test_the_console_doesn_t_open_when_the_server_never_answers(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    opened: list[str] = []
    monkeypatch.setattr(serving.webbrowser, "open", opened.append)
    monkeypatch.setattr(serving, "_BROWSER_WAIT", 0.3)
    serving._open_console(f"http://127.0.0.1:{free_port()}", "http://127.0.0.1:1")
    assert opened == []


@pytest.mark.usefixtures("first_try")
def test_start_names_its_process_in_a_pid_file_while_it_serves(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    port = free_port()
    pid_file = Path(platformdirs.user_data_dir("cliquet")) / "server.pid"
    while_serving: list[object] = []

    def serve(app: object, **options: object) -> None:
        assert serving._running(pid_file) == (os.getpid(), port)
        while_serving.append(serving._holder(pid_file))
        # A second start on the same data waits for this one to stop.
        while_serving.append(main(["start", "--port", str(free_port()), "--no-browser"]))

    monkeypatch.setattr(serving, "create_app", lambda settings, **_: "app")
    monkeypatch.setattr(serving.uvicorn, "run", serve)
    assert main(["start", "--port", str(port), "--no-browser"]) == 0
    assert while_serving[1:] == [1]
    # Started in a terminal: nothing says an agent's `mcp` started it.
    assert while_serving[0] == {"pid": os.getpid(), "port": port, "build": this_build().id}
    assert capsys.readouterr().err.endswith(
        f"cliquet-server: a Cliquet server runs already with its data in {pid_file.parent}: "
        f"stop it first, with cliquet-server stop --port {port}.\n"
    )
    assert not pid_file.exists()


@pytest.mark.usefixtures("first_try")
def test_a_start_by_an_agent_s_mcp_says_so_in_its_pid_file(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    port = free_port()
    pid_file = Path(platformdirs.user_data_dir("cliquet")) / "server.pid"
    while_serving: list[object] = []
    monkeypatch.setattr(serving, "create_app", lambda settings, **_: "app")
    monkeypatch.setattr(
        serving.uvicorn,
        "run",
        lambda app, **options: while_serving.append(serving._holder(pid_file)),
    )
    assert main(["start", "--port", str(port), "--no-browser", "--by-mcp"]) == 0
    assert while_serving == [
        {"pid": os.getpid(), "port": port, "build": this_build().id, "by": "mcp"}
    ]


@contextlib.contextmanager
def _held(pid_file: Path, port: int, *, by_mcp: bool) -> Generator[None]:
    """Hold the pid file, as a `start` on the port does while it serves."""
    handle = serving._claim(pid_file, port, by_mcp=by_mcp)
    assert handle is not None
    with handle:
        yield


def test_the_bridge_stops_only_a_server_that_an_agent_s_mcp_started_here(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    stopped: list[int] = []

    def stop(pid_file: Path, pid: int) -> bool:
        stopped.append(pid)
        return True

    monkeypatch.setattr(serving, "_stopped", stop)
    # What answers on the port: the server whose build the bridge saw, until it stops.
    answering: list[dict[str, object]] = []
    monkeypatch.setattr(serving, "health", lambda address: answering[0] if answering else None)
    pid_file = serving._pid_file(settings)
    replace = serving._replacer(settings, 8800)
    own = this_build().id
    refused = f"{pid_file} doesn't say that cliquet-server mcp started it"
    # None holds the pid file, but it still answers: a server that `run` serves, say, or one
    # of another data folder.
    answering.append({"ok": True, "version": "0.0.1", "build": own})
    assert replace(own) == refused
    # One that `start` serves in a terminal.
    with _held(pid_file, 8800, by_mcp=False):
        assert replace(own) == refused
    # One that an agent's `mcp` started, on another port.
    with _held(pid_file, 8900, by_mcp=True):
        assert replace(own) == refused
    # A server from before builds had ids: no pid file names its build.
    answering[0] = {"ok": True, "version": "0.0.1"}
    with _held(pid_file, 8800, by_mcp=True):
        assert replace("") == refused
    with _held(pid_file, 8800, by_mcp=True):
        # Of another build than the one that answered: another agent's bridge replaced it.
        answering[0] = {"ok": True, "version": "0.0.1", "build": own}
        assert replace("0123456789ab") is None
        assert stopped == []
        assert replace(own) is None
        assert stopped == [os.getpid()]
        monkeypatch.setattr(serving, "_stopped", lambda pid_file, pid: False)
        with pytest.raises(
            TimeoutError, match=f"^it didn't stop within {serving._STOP_WAIT} seconds$"
        ):
            replace(own)
    # Gone already, as another agent's bridge stopped it.
    answering.clear()
    assert replace(own) is None
    assert stopped == [os.getpid()]


def _bridge(port: int, log: Path) -> Client:
    """An MCP client of `cliquet-server mcp` on the port, over stdio, in this environment,
    with its stderr in `log`. It opens no browser."""
    command = ["-m", "cliquet_server.cli", "mcp", "--port", str(port), "--no-browser"]
    transport = StdioTransport(sys.executable, command, env=dict(os.environ), log_file=log)
    # As Claude Code and Codex connect.
    return Client(transport, mode="legacy")


async def _listed(client: Client) -> set[str]:
    """The names of the tools the client lists."""
    return {tool.name for tool in await client.list_tools()}


@pytest.mark.usefixtures("first_try")
def test_the_bridge_passes_an_agent_s_requests_on_to_the_server(
    settings: Settings, tmp_path: Path
) -> None:
    log = tmp_path / "bridge.log"
    with running(create_app(settings)) as address:
        port = int(address.rsplit(":", 1)[1])

        async def connect() -> tuple[str, set[str]]:
            async with _bridge(port, log) as client:
                assert client.initialize_result is not None
                return client.initialize_result.instructions or "", await _listed(client)

        instructions, names = anyio.run(connect)
    # The person's own tools, and the builder's, under the development login.
    assert {"list_apps", "describe_app", "docs", "build_app"} <= names
    # The server's instructions, the builder's, then how to find the console, in words true
    # of a server without one too: list_apps gives its address only where there is one.
    assert instructions.startswith(ME_INSTRUCTIONS)
    assert BUILDER_INSTRUCTIONS in instructions
    assert instructions.endswith(
        "When the person asks where their apps are, call list_apps: on a server with web "
        "pages, it gives the address of Cliquet's console, where they see and manage them."
    )
    assert f"127.0.0.1:{port}" not in instructions
    # A server of this version, which the bridge didn't start: it says nothing of either.
    said = log.read_text()
    assert "version" not in said and "starting the server" not in said
    assert not (Path(platformdirs.user_data_dir("cliquet")) / "server.log").exists()


@pytest.mark.slow
@pytest.mark.usefixtures("first_try")
def test_the_bridge_starts_one_server_for_two_agents_and_stop_stops_it(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], tmp_path: Path
) -> None:
    monkeypatch.setenv("CLIQUET_DEV_LOGIN", "sam")
    port = free_port()
    data = Path(platformdirs.user_data_dir("cliquet"))

    async def listed(log: Path) -> set[str]:
        async with _bridge(port, log) as client:
            return await _listed(client)

    async def two_agents() -> list[set[str]]:
        found: list[set[str]] = []

        async def one(log: Path) -> None:
            found.append(await listed(log))

        async with anyio.create_task_group() as agents:
            agents.start_soon(one, tmp_path / "first.log")
            agents.start_soon(one, tmp_path / "second.log")
        return found

    try:
        found = anyio.run(two_agents)
        running_now = serving._running(data / "server.pid")
    finally:
        assert main(["stop", "--port", str(port)]) == 0
    # Each agent lists the builder's tools, from the one server that took the port.
    assert all({"list_apps", "docs"} <= names for names in found) and len(found) == 2
    assert running_now is not None and running_now[1] == port
    log = (data / "server.log").read_text()
    assert log.count("Cliquet starts at") == 1
    assert capsys.readouterr().out == f"Stopped the Cliquet server on port {port}.\n"
    assert serving.health(f"http://127.0.0.1:{port}") is None
    assert not (data / "server.pid").exists()


@pytest.mark.usefixtures("first_try")
def test_stop_says_when_no_server_runs_or_one_it_didn_t_start(
    settings: Settings, capsys: pytest.CaptureFixture[str]
) -> None:
    port = free_port()
    assert main(["stop", "--port", str(port)]) == 0
    assert capsys.readouterr().out == f"No Cliquet server runs on port {port}.\n"
    with running(create_app(settings)) as address:
        port = int(address.rsplit(":", 1)[1])
        assert main(["stop", "--port", str(port)]) == 1
        data = platformdirs.user_data_dir("cliquet")
        assert capsys.readouterr().err == (
            f"cliquet-server: the Cliquet server on port {port} isn't one that start runs with "
            f"its data in {Path(data).resolve()}: stop it where it runs.\n"
        )
        # It still answers.
        assert serving.health(address) is not None


def test_the_bridge_says_once_that_a_server_from_before_builds_is_older(
    caplog: pytest.LogCaptureFixture,
) -> None:
    # As a server answered before it named its build.
    other = Starlette(
        routes=[Route("/healthz", lambda request: JSONResponse({"ok": True, "version": "0.0.1"}))]
    )
    with running(other) as address:
        server = Server(address, 5)
        anyio.run(server.ready)
        anyio.run(server.ready)
    own = this_build().id
    assert [record.getMessage() for record in caplog.records] == [
        f"the server at {address} runs build with no id, older than this command's {own}, and "
        "this command doesn't stop servers: it uses that server all the same. To use "
        f"{own}, stop that server, then reconnect your agent."
    ]


def test_the_bridge_says_why_the_server_it_started_didn_t() -> None:
    address = f"http://127.0.0.1:{free_port()}"
    started: list[str] = []

    def start() -> Callable[[], str | None]:
        started.append(address)
        return lambda: "The Cliquet server didn't start: it broke."

    server = Server(address, 30, start)
    with pytest.raises(ToolError, match=r"^The Cliquet server didn't start: it broke\.$"):
        anyio.run(server.ready)
    # The next request starts it again.
    with pytest.raises(ToolError, match="it broke"):
        anyio.run(server.ready)
    assert started == [address, address]
    # And one that never answers, once its time is up.
    with pytest.raises(
        ToolError, match=f"^The Cliquet server at {re.escape(address)} didn't answer in time"
    ):
        anyio.run(Server(address, 0).ready)


def test_the_bridge_answers_a_ping_without_the_server() -> None:
    address = f"http://127.0.0.1:{free_port()}"
    server = Server(address, 30, lambda: pytest.fail("it started the server"))

    async def ping() -> bool:
        async with Client(bridge(server), mode="legacy") as client:
            return await client.ping()

    assert anyio.run(ping)


def test_the_bridge_moves_a_large_log_aside_before_it_starts_the_server(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr(serving.subprocess, "Popen", lambda command, **_: started.append(command))
    log = settings.data_dir / "server.log"
    log.parent.mkdir(parents=True, exist_ok=True)
    log.write_text("small\n")
    serving._start_in_background(settings, 8800, browser=False)
    assert log.read_text() == "small\n"

    large = "x" * serving._LOG_LIMIT + "\n"
    log.write_text(large)
    (settings.data_dir / "server.log.1").write_text("older\n")
    serving._start_in_background(settings, 8800, browser=False)
    assert (settings.data_dir / "server.log.1").read_text() == large
    assert log.read_text() == ""
    assert len(started) == 2
    # Each says it is a server that an agent's `mcp` started.
    assert all("--by-mcp" in command for command in started)


def test_only_the_bridge_s_first_start_opens_the_console(
    monkeypatch: pytest.MonkeyPatch, settings: Settings
) -> None:
    started: list[list[str]] = []
    monkeypatch.setattr(serving.subprocess, "Popen", lambda command, **_: started.append(command))
    start = serving._starter(settings, 8800, browser=True)
    start()
    start()
    assert ["--no-browser" in command for command in started] == [False, True]


@pytest.mark.slow
@pytest.mark.usefixtures("first_try")
def test_the_bridge_starts_the_server_again_once_it_stopped(
    monkeypatch: pytest.MonkeyPatch, tmp_path: Path
) -> None:
    monkeypatch.setenv("CLIQUET_DEV_LOGIN", "sam")
    port = free_port()
    data = Path(platformdirs.user_data_dir("cliquet"))

    async def stopped_and_listed() -> tuple[set[str], set[str]]:
        async with _bridge(port, tmp_path / "bridge.log") as client:
            first = await _listed(client)
            assert await anyio.to_thread.run_sync(main, ["stop", "--port", str(port)]) == 0
            return first, await _listed(client)

    try:
        first, again = anyio.run(stopped_and_listed)
    finally:
        assert main(["stop", "--port", str(port)]) == 0
    assert {"list_apps", "docs"} <= first and again == first
    log = (data / "server.log").read_text()
    assert log.count("Cliquet starts at") == 2
    # Its output is the log: it says how to stop it, as nobody presses Ctrl+C there.
    assert f"Run cliquet-server stop --port {port} to stop it." in log
    assert "Ctrl+C" not in log
