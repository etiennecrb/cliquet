"""The server's database on PostgreSQL, which `CLIQUET_DATABASE_URL` may name.

The other tests keep their database in SQLite, which takes what PostgreSQL refuses, such as two
keys of one name. These need a PostgreSQL server whose user may make databases, and a driver,
which the project doesn't install, so they run by hand:

    docker run --rm -d --name cliquet-postgres -p 5432:5432 -e POSTGRES_PASSWORD=test postgres:18
    export CLIQUET_TEST_POSTGRES=postgresql+psycopg://postgres:test@127.0.0.1/postgres
    uv run --with "psycopg[binary]" pytest packages/server/tests/test_server_postgres.py
"""

import os
import secrets
from collections.abc import Iterator
from functools import partial

import pytest
from alembic import command
from alembic.autogenerate import compare_metadata
from alembic.runtime.migration import MigrationContext
from sqlalchemy import create_engine, make_url, text

from cliquet.tools import MAX_APP_NAME
from cliquet_server.db import Base, Database, EmailTaken, Right, TokenLimit
from cliquet_server.migrations import BASELINE, SCRIPTS, _config, migration_engine

from .server_helpers import NOW, Meanwhile, at_once

ADDRESS = os.environ.get("CLIQUET_TEST_POSTGRES", "")

pytestmark = pytest.mark.skipif(
    not ADDRESS, reason="needs a PostgreSQL server: set CLIQUET_TEST_POSTGRES to its address"
)

# Someone with an app and two tokens, one of them limited to it, in the baseline's tables.
BASELINE_ROWS = (
    "people (id, login, created_at) values (1, 'sam', now())",
    "apps (id, owner_id, name, description, created_at) values (1, 1, 'shop', '', now())",
    "tokens (id, person_id, name, hash, created_at) "
    "values (1, 1, 'Routine', 'a', now()), (2, 1, 'Laptop', 'b', now())",
    "token_limits (token_id, app_id, role) values (1, 1, 'owner')",
)


@pytest.fixture
def url() -> Iterator[str]:
    """The address of an empty database on the server, dropped as the test ends."""
    name = f"cliquet_test_{secrets.token_hex(4)}"
    server = create_engine(ADDRESS, isolation_level="AUTOCOMMIT")
    try:
        with server.connect() as connection:
            connection.execute(text(f"create database {name}"))
            try:
                yield make_url(ADDRESS).set(database=name).render_as_string(hide_password=False)
            finally:
                connection.execute(text(f"drop database {name} with (force)"))
    finally:
        server.dispose()


@pytest.fixture
def database(url: str) -> Iterator[Database]:
    """The server's database, on PostgreSQL."""
    database = Database(url)
    yield database
    database.close()


def test_the_revisions_make_exactly_the_models_tables(url: str) -> None:
    Database(url).close()
    engine = create_engine(url)
    try:
        with engine.connect() as connection:
            assert compare_metadata(MigrationContext.configure(connection), Base.metadata) == []
    finally:
        engine.dispose()


def test_a_token_limited_at_the_baseline_keeps_its_limit(url: str) -> None:
    engine = migration_engine(url)
    try:
        with engine.begin() as connection:
            command.upgrade(_config(SCRIPTS, connection), BASELINE)
            for row in BASELINE_ROWS:
                connection.execute(text(f"insert into {row}"))
        Database(url).close()
        with engine.connect() as connection:
            limits = connection.execute(text("select token_id, app_id, role from token_limits"))
            assert limits.all() == [(1, 1, "owner")]
            tokens = connection.execute(text("select name, limited from tokens order by id"))
            assert tokens.all() == [("Routine", True), ("Laptop", False)]
    finally:
        engine.dispose()


def test_a_name_taken_at_once_goes_to_a_login_or_to_a_group(database: Database) -> None:
    for n in range(20):
        name = f"name-{n}"
        sign_up = partial(database.person_for, "issuer", name, f"{name}@example.com", name, NOW)
        assert at_once(sign_up, partial(database.make_group, name, NOW)).count(None) == 1, name
        assert (database.person_by_login(name) is None) != (database.group(name) is None), name


@pytest.mark.parametrize("embedded", [False, True])
def test_an_email_a_sign_in_verifies_meanwhile_is_taken(
    database: Database, meanwhile: Meanwhile, embedded: bool
) -> None:
    # SQLite lets nothing in between: the one write it allows is the new account's.
    database.person_for("issuer", "sam", None, "sam", NOW)
    signed_in = meanwhile(lambda: database.known_person("issuer", "sam", "one@example.com", NOW))
    with pytest.raises(EmailTaken, match=r"already (uses|has) the email 'one@example\.com'"):
        if embedded:
            database.embedded_person("kim", "one@example.com", NOW, builds=False)
        else:
            database.person_for("issuer", "kim", "one@example.com", "kim", NOW)
    assert [one.email for one in signed_in] == ["one@example.com"]
    assert database.person_by_login("kim") is None


def test_the_longest_app_s_name_and_any_role_fit(database: Database) -> None:
    # SQLite ignores a column's width. An app may name its roles with as many letters as it likes.
    name, role = "a" * MAX_APP_NAME, "r" * 200
    sam = database.person_for("issuer", "sam", "sam@example.com", "sam", NOW)
    kim = database.person_for("issuer", "kim", "kim@example.com", "kim", NOW)
    database.create_app("sam", name, NOW)
    database.mark_published("sam", name, NOW)
    database.make_group("family", NOW, by=sam.id)
    database.share_with_group("sam", name, "family", role, NOW)
    for email in ("kim@example.com", "new@example.com"):
        database.share("sam", name, email, role, NOW)
    assert database.accept_share(kim.id, "sam", name, NOW) == [role]
    database.create_token(sam.id, "routine", NOW, [TokenLimit("sam", name, role)])
    database.add_webhook("sam", name, role, "https://runner.example.com", NOW)
    assert database.keep_error("sam", name, "err_1", NOW, "kim", role, "sell", "ValueError: no")


def test_a_server_started_again_finds_what_it_kept(url: str, database: Database) -> None:
    limit = TokenLimit("sam", "shop", "owner")
    sam = database.person_for("issuer", "sam", "sam@example.com", "sam", NOW)
    database.grant("sam", Right.BUILD)
    database.create_app("sam", "shop", NOW)
    database.mark_published("sam", "shop", NOW)
    database.make_group("family", NOW, by=sam.id)
    database.share_with_group("sam", "shop", "family", "owner", NOW)
    _, routine = database.create_token(sam.id, "routine", NOW, [limit])
    webhook = database.add_webhook("sam", "shop", "owner", "https://runner.example.com", NOW)
    database.close()

    database = Database(url)
    try:
        found = database.token_access(routine, NOW)
        assert found is not None and (found[0].login, found[1]) == ("sam", (limit,))
        assert [app.name for app in database.apps("sam")] == ["shop"]
        assert [group.name for group in database.groups(sam.id)] == ["family"]
        assert database.webhooks("sam", "shop") == [webhook]
        # And lets all of it go with the app.
        database.delete_app("sam", "shop")
        assert database.apps("sam") == [] and database.all_webhooks() == []
    finally:
        database.close()
