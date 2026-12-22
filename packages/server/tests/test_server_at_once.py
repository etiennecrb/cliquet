"""Two requests at once: what another one changes once this one has read, before its first
write. On SQLite nothing comes between them later, as that write takes the file's lock."""

from collections.abc import Callable, Iterator
from typing import Any

import pytest
from sqlalchemy import event

from cliquet_server.db import Database, TokenLimit

from .server_helpers import NOW

ISSUER = "https://example.eu.auth0.com/"
type Meanwhile = Callable[[Callable[[], Any]], list[Any]]


@pytest.fixture
def database(database: Database) -> Database:
    """A database with four people, who may all build apps."""
    for login in ("ann", "bob", "kim", "sam"):
        database.person_for(ISSUER, login, f"{login}@example.com", login, NOW, builds=True)
    return database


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


def id_of(database: Database, login: str) -> int:
    found = database.person_by_login(login)
    assert found is not None
    return found.id


def published(database: Database, login: str, name: str) -> None:
    database.create_app(login, name, NOW)
    database.mark_published(login, name, NOW)


def test_a_token_made_while_its_maker_is_revoked_goes_with_it(
    database: Database, meanwhile: Meanwhile
) -> None:
    published(database, "sam", "shop")
    sam = id_of(database, "sam")
    agent, _ = database.create_token(sam, "agent", NOW)
    limits = [TokenLimit("sam", "shop", "-")]
    made = meanwhile(
        lambda: database.create_token(sam, "spare", NOW, limits, made_by=agent.public_id)
    )
    assert database.revoke_token(sam, agent.id) == ["spare"]
    ((_, spare),) = made
    assert database.token_access(spare, NOW) is None
    assert database.tokens(sam) == []


def assign(database: Database, login: str) -> str:
    """Assign the owner to a shared sandbox, and give its name: `cq-<login>` for a new one."""
    return database.assign_shard(login, f"cq-{login}", login, shared_by=20).name


def test_a_sandbox_someone_joins_as_it_is_dropped_stays(
    database: Database, meanwhile: Meanwhile
) -> None:
    assign(database, "ann")
    left = database.unassign_shard("ann")
    assert left is not None
    joined = meanwhile(lambda: assign(database, "bob"))
    database.drop_shard(left.id)
    assert joined == ["cq-ann"]
    assert assign(database, "bob") == assign(database, "sam") == "cq-ann"


def test_someone_joining_a_sandbox_dropped_meanwhile_gets_another(
    database: Database, meanwhile: Meanwhile
) -> None:
    assign(database, "ann")
    left = database.unassign_shard("ann")
    assert left is not None
    meanwhile(lambda: database.drop_shard(left.id))
    assert assign(database, "bob") == "cq-bob"
    assert assign(database, "bob") == assign(database, "sam") == "cq-bob"
