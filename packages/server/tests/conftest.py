import logging
from collections.abc import Callable, Iterator
from pathlib import Path
from typing import Any

import pytest
from sqlalchemy import event
from starlette.applications import Starlette

from cliquet_server import executor as executor_module
from cliquet_server.app import create_app
from cliquet_server.apps import Apps, Live
from cliquet_server.builder import Builder
from cliquet_server.db import Database
from cliquet_server.executor import LocalExecutor
from cliquet_server.settings import Settings

from .server_helpers import APPS, NOW, FakeSandboxes, Meanwhile, fake_sandboxes, running


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Settings for a server whose data is in a temporary folder."""
    return Settings.from_env(
        {
            "CLIQUET_DATA_DIR": str(tmp_path / "cliquet-data"),
            "CLIQUET_DEV_LOGIN": "etienne",
        }
    )


@pytest.fixture(autouse=True)
def cliquet_log() -> Iterator[None]:
    """A command run in the test's process, such as `cli.main`, sets up Cliquet's log: it is
    put back as it was after each test, so no later test logs what it set."""
    loggers = [logging.getLogger(name) for name in ("cliquet", "cliquet_server")]
    saved = [(logger.handlers[:], logger.level) for logger in loggers]
    yield
    for logger, (handlers, level) in zip(loggers, saved, strict=True):
        logger.handlers[:] = handlers
        logger.setLevel(level)


@pytest.fixture(autouse=True)
def browser_found(monkeypatch: pytest.MonkeyPatch) -> None:
    """The local sandbox finds a browser, whatever this machine has: the tests of a server
    without one say so."""
    monkeypatch.setattr(executor_module, "no_browser", lambda: None)


@pytest.fixture
def sandboxes(monkeypatch: pytest.MonkeyPatch) -> FakeSandboxes:
    """Fake every Sprite's sandbox, for the tests of the Sprites executor: a test against a
    real Sprite sets `real`."""
    return fake_sandboxes(monkeypatch)


@pytest.fixture
def database(settings: Settings) -> Iterator[Database]:
    """An empty database, in the temporary data folder."""
    settings.data_dir.mkdir(parents=True, exist_ok=True)
    database = Database(settings.database_url)
    yield database
    database.close()


@pytest.fixture
def meanwhile(database: Database) -> Iterator[Meanwhile]:
    """`meanwhile(other)` runs `other`, another request, right before the next write of this
    one, on a connection of its own. The list it gives then holds what `other` returned."""
    waiting: list[Callable[[], Any]] = []
    said: list[Any] = []

    def before(_conn: Any, _cursor: Any, statement: str, *_: Any) -> None:
        if waiting and statement.startswith(("INSERT", "UPDATE", "DELETE")):
            said.append(waiting.pop()())

    def meanwhile(other: Callable[[], Any]) -> list[Any]:
        waiting.append(other)
        return said

    event.listen(database._engine, "before_cursor_execute", before)
    yield meanwhile
    assert not waiting, "nothing was written, so the other request never ran"


@pytest.fixture(scope="session")
def executor(tmp_path_factory: pytest.TempPathFactory) -> Iterator[LocalExecutor]:
    """One local sandbox for the whole run, so that each version is built once."""
    executor = LocalExecutor(tmp_path_factory.mktemp("sandbox"))
    yield executor
    executor.close()


@pytest.fixture
def apps(settings: Settings, database: Database, executor: LocalExecutor) -> Iterator[Apps]:
    """The server's apps, on the shared local sandbox."""
    apps = Apps(settings, database, executor, clock=lambda: NOW)
    yield apps
    apps.close()


@pytest.fixture
def builder(apps: Apps, settings: Settings) -> Builder:
    """The builder's tools as plain methods."""
    return Builder(apps, settings)


@pytest.fixture
def shop(apps: Apps) -> Live:
    """The stock example, imported as etienne/shop."""
    return apps.import_folder(APPS / "stock", "etienne", "shop")


@pytest.fixture
def server(settings: Settings, executor: LocalExecutor) -> Starlette:
    """The server's app, with the stock example imported as etienne/shop."""
    app = create_app(settings, executor=executor, clock=lambda: NOW)
    app.state.apps.import_folder(APPS / "stock", "etienne", "shop", email="etienne@example.com")
    # A page waits for a start as long as a call, so that a test that starts the app sees it
    # started, however busy the machine: the tests of a page's own wait set theirs.
    app.state.apps.page_wait = app.state.apps.start_wait
    return app


@pytest.fixture
def address(server: Starlette) -> Iterator[str]:
    """The address of the server, running for the length of a test."""
    with running(server) as where:
        yield where
