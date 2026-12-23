"""The whole database, as the parts of this package make it together."""

import threading
from pathlib import Path
from typing import Any

from sqlalchemy import create_engine, event, select
from sqlalchemy.orm import sessionmaker

from cliquet_server.migrations import migrate

from .access import AccessRecords
from .apps import AppRecords
from .errors import ErrorRecords
from .groups import GroupRecords
from .people import PersonRecords
from .sandboxes import SandboxRecords
from .sharing import SharingRecords
from .tables import Person
from .tokens import TokenRecords
from .webhooks import WebhookRecords


class Database(
    AppRecords,
    PersonRecords,
    AccessRecords,
    SharingRecords,
    GroupRecords,
    TokenRecords,
    WebhookRecords,
    ErrorRecords,
    SandboxRecords,
):
    """What the server keeps: the apps, the people and the groups who reach them, their tokens,
    and the apps' webhooks, errors and sandboxes. Each part is a class of this package."""

    def __init__(self, url: str) -> None:
        """Open the database at `url`, migrated to the newest revision. Raises
        `migrations.DatabaseRefused` for one this server can't migrate."""
        migrate(url)
        self._engine = create_engine(url)
        if self._engine.dialect.name == "sqlite":
            event.listen(self._engine, "connect", _check_references)
        self._sessions = sessionmaker(self._engine, expire_on_commit=False)
        self._assigning = threading.Lock()

    def ping(self) -> None:
        """Read one row of a real table, or raise: SQLite's `SELECT 1` never reads the file."""
        with self._sessions.begin() as session:
            session.execute(select(Person.id).limit(1)).all()

    def close(self) -> None:
        """Close the engine."""
        self._engine.dispose()


def _check_references(connection: Any, _record: object) -> None:
    """Have SQLite refuse a row that names one that is gone, as PostgreSQL does by itself: each
    connection asks for it. The migrations' own connection doesn't, as they make some tables
    again, which drops them first."""
    connection.execute("PRAGMA foreign_keys=ON")


def open_database(data_dir: Path, url: str) -> Database:
    """Make the data folder and open the server's database, migrated to the newest
    revision."""
    data_dir.mkdir(parents=True, exist_ok=True)
    return Database(url)
