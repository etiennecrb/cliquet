import threading
from concurrent.futures import ThreadPoolExecutor
from datetime import UTC, datetime, timedelta, timezone
from typing import Any

import pytest
from sqlalchemy import Boolean, Column, Integer, String, Text, func, insert, select, text
from sqlalchemy.exc import IntegrityError

from cliquet_server.db import (
    AccountDeleted,
    AppExists,
    AppInfo,
    Base,
    Database,
    LoginRefused,
    LoginTaken,
    PersonInfo,
    Right,
    SandboxInfo,
    TokenLimit,
    may,
)
from cliquet_server.db.tables import Membership, UtcDateTime
from cliquet_server.settings import Settings

NOW = datetime(2026, 11, 11, 9, 0, tzinfo=UTC)


def test_an_app_belongs_to_an_owner(database: Database) -> None:
    info = database.create_app("etienne", "shop", NOW)
    assert isinstance(info, AppInfo)
    assert info.published_at is None
    assert database.app("etienne", "shop") == info
    assert database.app("etienne", "other") is None


def test_a_name_is_unique_for_its_owner(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    with pytest.raises(AppExists):
        database.create_app("etienne", "shop", NOW)
    database.create_app("sam", "shop", NOW)


def test_a_row_never_names_one_that_is_gone(database: Database) -> None:
    sam = make_person(database)
    # As when an app is deleted while another request shares it.
    gone = insert(Membership).values(person_id=sam.id, app_id=7, role="reader", created_at=NOW)
    with (
        pytest.raises(IntegrityError, match="FOREIGN KEY constraint failed"),
        database._sessions.begin() as session,
    ):
        session.execute(gone)


def test_names_are_checked(database: Database) -> None:
    for name in ("Shop", "1shop", "a/b", ""):
        with pytest.raises(ValueError):
            database.create_app("etienne", name, NOW)
    with pytest.raises(ValueError):
        database.create_app("Sam_1", "shop", NOW)


def test_apps_are_listed_in_order(database: Database) -> None:
    database.create_app("sam", "b", NOW)
    database.create_app("sam", "a", NOW)
    database.create_app("etienne", "c", NOW)
    assert [(i.login, i.name) for i in database.apps()] == [
        ("etienne", "c"),
        ("sam", "a"),
        ("sam", "b"),
    ]
    assert [i.name for i in database.apps("sam")] == ["a", "b"]
    database.mark_published("sam", "a", NOW)
    assert [i.name for i in database.apps(published=True)] == ["a"]


def test_times_keep_their_offset(database: Database) -> None:
    database.create_app("sam", "a", NOW)
    published = datetime(2026, 11, 11, 12, 0, tzinfo=timezone(timedelta(hours=2)))
    database.mark_published("sam", "a", published, description="first")
    info = database.app("sam", "a")
    assert info is not None and info.published_at == published
    assert info.published_at is not None
    assert info.published_at.tzinfo is not None
    database.mark_published("sam", "a", published + timedelta(hours=1), description="x" * 600)
    again = database.app("sam", "a")
    assert again is not None
    assert again.published_at == published
    assert again.description == "x" * 500


def test_the_look_is_kept_at_publish(database: Database) -> None:
    def look() -> tuple[str | None, str | None]:
        info = database.app("sam", "a")
        assert info is not None
        return info.accent, info.icon

    database.create_app("sam", "a", NOW)
    assert look() == (None, None)
    database.mark_published("sam", "a", NOW, accent="#1e3a8a", icon="calculator")
    assert look() == ("#1e3a8a", "calculator")
    assert [info.icon for info in database.visible_apps("sam")] == ["calculator"]
    database.mark_published("sam", "a", NOW)
    assert look() == (None, None)
    database.set_look("sam", "a", "#be123c", "clapperboard", None)
    assert look() == ("#be123c", "clapperboard")
    # It is written into a page's style: nothing but #rrggbb is kept.
    with pytest.raises(ValueError, match="#rrggbb"):
        database.set_look("sam", "a", "red; background: url(x)", None, None)
    # The app's name as people read it is kept with the look, and goes with it.
    database.mark_published("sam", "a", NOW, title="FoodBank HQ")
    info = database.app("sam", "a")
    assert info is not None and info.title == "FoodBank HQ"
    database.set_look("sam", "a", None, None, "Food Bank")
    assert [one.title for one in database.visible_apps("sam")] == ["Food Bank"]
    database.mark_published("sam", "a", NOW)
    info = database.app("sam", "a")
    assert info is not None and info.title is None
    with pytest.raises(ValueError, match="title"):
        database.set_look("sam", "a", None, None, "x" * 41)
    database.delete_app("sam", "a")
    assert database.apps() == []


def test_a_time_without_an_offset_is_refused(database: Database) -> None:
    with pytest.raises(ValueError):
        database.create_app("sam", "a", datetime(2026, 11, 11))


def test_one_sandbox_per_owner(database: Database) -> None:
    first = SandboxInfo("sam", "cliquet-sam", "http://one", "t1", "a" * 64, NOW)
    database.save_sandbox(first)
    assert database.sandbox("sam") == first
    assert database.sandbox_logins() == ["sam"]
    second = SandboxInfo("sam", "cliquet-sam", "http://two", "t2", "b" * 64, None)
    database.save_sandbox(second)
    assert database.sandbox("sam") == second
    assert database.sandbox("etienne") is None
    database.delete_sandbox("sam")
    assert database.sandbox("sam") is None
    database.delete_sandbox("sam")


def _people(database: Database, *logins: str) -> dict[str, int]:
    """Make a person for each login, and give their IDs."""
    return {
        login: database.person_for("issuer", login, f"{login}@example.com", login, NOW).id
        for login in logins
    }


def test_an_owner_is_assigned_to_a_sandbox_of_their_own_by_default(database: Database) -> None:
    ids = _people(database, "ann", "bob")
    ann = database.assign_shard("ann", "cliquet-ann", "t-ann")
    assert (ann.name, ann.token, ann.url, ann.sdk, ann.ready_at) == (
        "cliquet-ann",
        "t-ann",
        "",
        "",
        None,
    )
    assert (ann.shared, ann.forgotten_at, ann.owners) == (False, None, ((ids["ann"], "ann"),))
    assert ann.owner_id("ann") == ids["ann"] and ann.owner_id("bob") is None
    # Asked again, they keep the one they have: the name and token offered are left.
    assert database.assign_shard("ann", "another", "another") == ann
    bob = database.assign_shard("bob", "cliquet-bob", "t-bob")
    assert bob.id != ann.id and bob.logins == ("bob",)
    assert database.sandbox_logins() == ["ann", "bob"]
    # The same rows an executor with one sandbox per owner reads.
    assert database.sandbox("ann") == SandboxInfo("ann", "cliquet-ann", "", "t-ann", "", None)


def test_owners_fill_a_shared_sandbox_before_another_is_made(database: Database) -> None:
    ids = _people(database, "ann", "bob", "cyd", "dee")
    first = database.assign_shard("ann", "shard-1", "t1", shared_by=2)
    assert first.shared and first.logins == ("ann",)
    second = database.assign_shard("bob", "shard-2", "t2", shared_by=2)
    assert second.id == first.id and second.name == "shard-1" and second.token == "t1"
    assert second.owners == ((ids["ann"], "ann"), (ids["bob"], "bob"))
    # It is full: the next owner gets a new one, which the one after joins.
    third = database.assign_shard("cyd", "shard-3", "t3", shared_by=2)
    assert third.id != first.id and third.name == "shard-3"
    assert database.assign_shard("dee", "shard-4", "t4", shared_by=2).id == third.id
    assert [shard.logins for shard in database.shards()] == [("ann", "bob"), ("cyd", "dee")]
    assert database.shard("bob") == second
    assert database.shard("nobody") is None


def test_owners_assigned_at_once_by_two_processes_fill_one_sandbox(
    database: Database, settings: Settings
) -> None:
    # The command line opens the database beside the server, and each assigns owners.
    logins = ["ann", "bob", "cyd", "dee", "eve", "fay"]
    _people(database, *logins)
    beside = Database(settings.database_url)
    ready = threading.Barrier(len(logins))

    def assign(number: int) -> None:
        ready.wait(timeout=30)
        one = database if number % 2 else beside
        one.assign_shard(logins[number], f"shard-{number}", "token", shared_by=3)

    try:
        with ThreadPoolExecutor(len(logins)) as pool:
            list(pool.map(assign, range(len(logins))))
    finally:
        beside.close()
    # Everyone is assigned, and no sandbox holds more than its seats. Each process fills one
    # before it makes another, but two may each make one at the same moment.
    shards = database.shards()
    assert sorted(login for shard in shards for login in shard.logins) == logins
    assert all(1 <= len(shard.owners) <= 3 for shard in shards)
    assert all(shard.shared for shard in shards)


def test_a_seat_taken_meanwhile_by_another_process_is_looked_for_again(
    database: Database, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cliquet_server.db import sandboxes

    _people(database, "ann", "bob", "cyd")
    shard = database.assign_shard("ann", "shard-1", "t1", shared_by=3)
    beside = Database(settings.database_url)
    real = sandboxes._free_seat
    given: list[int | None] = []

    def taken_meanwhile(session: Any, sandbox_id: int, shared_by: int) -> int | None:
        seat = real(session, sandbox_id, shared_by)
        given.append(seat)
        if len(given) == 1:
            # The command line assigns cyd between bob's read and his write: to that seat.
            assert beside.assign_shard("cyd", "unused", "unused", shared_by=3).id == shard.id
        return seat

    monkeypatch.setattr(sandboxes, "_free_seat", taken_meanwhile)
    try:
        bob = database.assign_shard("bob", "unused", "unused", shared_by=3)
    finally:
        beside.close()
    # Bob was given the seat cyd took, then the next one, in the same sandbox.
    assert given == [1, 1, 2]
    assert bob.id == shard.id and sorted(bob.logins) == ["ann", "bob", "cyd"]
    assert database.assign_shard("dee", "shard-2", "t2", shared_by=3).id != shard.id


def test_a_sandbox_of_one_s_own_is_never_shared(database: Database) -> None:
    _people(database, "ann", "bob", "cyd")
    own = database.assign_shard("ann", "cliquet-ann", "t-ann")
    # Sharing is on: a new owner joins no sandbox made for one owner, however much room.
    shared = database.assign_shard("bob", "shard-1", "t1", shared_by=20)
    assert shared.id != own.id and shared.shared
    # Sharing is off again: a new owner joins no shared one, however much room.
    alone = database.assign_shard("cyd", "cliquet-cydd", "t-cyd")
    assert alone.id not in (own.id, shared.id) and not alone.shared


def test_an_owner_leaves_a_sandbox_which_goes_once_nobody_is_left(database: Database) -> None:
    ids = _people(database, "ann", "bob")
    shard = database.assign_shard("ann", "shard-1", "t1", shared_by=2)
    database.assign_shard("bob", "unused", "unused", shared_by=2)
    left = database.unassign_shard("ann")
    assert left is not None and left.id == shard.id and left.owners == ((ids["bob"], "bob"),)
    assert database.shard("ann") is None and database.unassign_shard("ann") is None
    # Someone is assigned to it: it stays.
    database.drop_shard(shard.id)
    assert [one.id for one in database.shards()] == [shard.id]
    left = database.unassign_shard("bob")
    assert left is not None and left.owners == ()
    # Nobody is: its record stays until its sandbox was destroyed, then goes.
    assert [one.id for one in database.shards()] == [shard.id]
    database.drop_shard(shard.id)
    assert database.shards() == []
    database.drop_shard(shard.id)


def test_a_sandbox_nobody_is_left_on_is_taken_again_by_its_name(database: Database) -> None:
    _people(database, "ann")
    first = database.assign_shard("ann", "cliquet-ann", "t1")
    database.unassign_shard("ann")
    # A removal that stopped before its sandbox was destroyed: the record still names it.
    again = database.assign_shard("ann", "cliquet-ann", "t2")
    assert again.id == first.id and again.token == "t1" and again.logins == ("ann",)


def test_a_sandbox_is_dropped_with_its_owners_when_it_is_folded(database: Database) -> None:
    _people(database, "ann", "bob")
    shard = database.assign_shard("ann", "shard-1", "t1", shared_by=2)
    database.assign_shard("bob", "unused", "unused", shared_by=2)
    database.drop_shard(shard.id, with_owners=True)
    assert database.shards() == [] and database.sandbox_logins() == []
    # Each is assigned again at their next call.
    assert database.assign_shard("bob", "shard-2", "t2", shared_by=2).logins == ("bob",)


def test_a_sandbox_is_ready_once_set_up_until_it_is_asked_again(database: Database) -> None:
    _people(database, "ann", "bob")
    shard = database.assign_shard("ann", "shard-1", "t1", shared_by=2)
    database.assign_shard("bob", "unused", "unused", shared_by=2)
    ready = database.shard_set_up(shard.id, "https://shard-1", "sdk-1", NOW)
    assert ready is not None and ready.logins == ("ann", "bob")
    assert (ready.url, ready.sdk, ready.ready_at) == ("https://shard-1", "sdk-1", NOW)
    assert database.forgotten_shards() == []
    # Asked for through either owner, it is the one sandbox that is marked.
    marked = database.forget_shard("bob", NOW + timedelta(minutes=1))
    assert marked is not None and marked.id == shard.id and marked.logins == ("ann", "bob")
    assert marked.forgotten_at == NOW + timedelta(minutes=1) and marked.ready_at == NOW
    assert database.forgotten_shards() == [marked]
    assert database.forget_shard("nobody", NOW) is None
    # Being set up again, it is neither ready nor asked for; set up, it is ready.
    database.shard_torn_down(shard.id, "t2")
    torn = database.shard("ann")
    assert torn is not None and (torn.ready_at, torn.forgotten_at, torn.token) == (None, None, "t2")
    assert database.forgotten_shards() == []
    database.forget_shard("ann", NOW)
    again = database.shard_set_up(shard.id, "https://new", "sdk-2", NOW)
    assert again is not None and (again.url, again.forgotten_at) == ("https://new", None)
    # One removed meanwhile is said to be gone.
    database.drop_shard(shard.id, with_owners=True)
    assert database.shard_set_up(shard.id, "https://new", "sdk-2", NOW) is None
    database.shard_torn_down(shard.id, "t3")


def test_a_sandbox_of_one_s_own_goes_with_its_owner(database: Database) -> None:
    _people(database, "ann", "bob")
    database.save_sandbox(SandboxInfo("ann", "cliquet-ann", "u", "t", "sdk", NOW))
    database.forget_shard("ann", NOW)
    # Written anew, it is the one that was asked for.
    database.save_sandbox(SandboxInfo("ann", "cliquet-ann", "u2", "t", "sdk", NOW))
    assert database.forgotten_shards() == []
    database.delete_sandbox("ann")
    assert database.shards() == []
    # A shared one stays for those left on it.
    shard = database.assign_shard("ann", "shard-1", "t1", shared_by=2)
    database.assign_shard("bob", "unused", "unused", shared_by=2)
    database.delete_sandbox("ann")
    assert [one.logins for one in database.shards()] == [("bob",)]
    database.delete_sandbox("bob")
    assert database.shards() == []
    assert database.shard_at(shard.id) is None


def test_an_owner_s_sandbox_of_their_own_leaves_a_shared_one_to_the_others(
    database: Database,
) -> None:
    # As after an operator moved from shared Sprites to Docker: each owner's own container is
    # kept apart from the row the others are still assigned to, which nobody rewrites.
    ids = _people(database, "ann", "bob")
    shared = database.assign_shard("ann", "cliquet-shard-1", "t1", shared_by=2)
    database.assign_shard("bob", "unused", "unused", shared_by=2)
    database.shard_set_up(shared.id, "https://shard-1", "sdk", NOW)
    own = database.save_sandbox(SandboxInfo("ann", "cliquet-ann", "/sock/ann", "t2", "sdk", NOW))
    assert own.id != shared.id and not own.shared and own.owners == ((ids["ann"], "ann"),)
    assert database.sandbox("ann") == SandboxInfo(
        "ann", "cliquet-ann", "/sock/ann", "t2", "sdk", NOW
    )
    left = database.shard("bob")
    assert left is not None and left.id == shared.id and left.logins == ("bob",)
    assert (left.name, left.url, left.token) == ("cliquet-shard-1", "https://shard-1", "t1")
    # Its own is written again in place; the last one off a shared row leaves no record.
    database.save_sandbox(SandboxInfo("ann", "cliquet-ann", "/sock/ann", "t3", "sdk", NOW))
    assert database.shard("ann") == database.shard_at(own.id)
    database.save_sandbox(SandboxInfo("bob", "cliquet-bob", "/sock/bob", "t4", "sdk", NOW))
    assert database.shard_at(shared.id) is None
    assert [one.name for one in database.shards()] == ["cliquet-ann", "cliquet-bob"]


def test_a_deleted_account_is_assigned_to_no_sandbox_and_keeps_the_one_it_had(
    database: Database,
) -> None:
    ids = _people(database, "ann", "bob")
    database.assign_shard("ann", "shard-1", "t1", shared_by=2)
    database.close_account("ann", NOW)
    database.close_account("bob", NOW)
    # ann's stays until it confirms she was removed from it: a deletion that stopped finds it.
    kept = database.shard("ann")
    assert kept is not None and kept.owner_id("ann") == ids["ann"]
    assert database.deleted_logins_with_rows() == ["ann"]
    with pytest.raises(AccountDeleted, match="use another login"):
        database.assign_shard("bob", "shard-2", "t2", shared_by=2)
    assert database.shard("bob") is None


def test_owners_are_listed_by_their_last_use(database: Database) -> None:
    for login in ("sam", "etienne", "camille", "dana"):
        database.create_app(login, "shop", NOW)
    database.note_apps_used("sam", NOW - timedelta(days=3))
    database.note_apps_used("etienne", NOW - timedelta(hours=1))
    database.note_apps_used("camille", NOW - timedelta(days=9))
    database.note_apps_used("nobody", NOW)
    # The most recent first; one never used, or used before `since`, isn't listed.
    assert database.apps_used_since(NOW - timedelta(days=7)) == ["etienne", "sam"]
    assert database.person_by_login("nobody") is None


def test_deleting_an_app(database: Database) -> None:
    database.create_app("sam", "shop", NOW)
    database.delete_app("sam", "shop")
    assert database.app("sam", "shop") is None
    database.create_app("sam", "shop", NOW)


def row_naming(column: Column[Any], row_id: int, others: dict[str, int]) -> dict[str, Any]:
    """A row of `column`'s table whose `column` names the row `row_id`, with a value for each
    other column it needs: `others` gives the rows it may name, by their table."""
    examples: dict[type, Any] = {
        String: "x",
        Text: "x",
        Integer: 1,
        Boolean: False,
        UtcDateTime: NOW,
    }
    values: dict[str, Any] = {}
    for one in column.table.columns:
        if one.nullable or one.default is not None:
            continue
        if one.foreign_keys:
            values[one.name] = others[next(iter(one.foreign_keys)).column.table.name]
        elif not one.primary_key:
            values[one.name] = examples[type(one.type)]
    return {**values, column.name: row_id}


@pytest.mark.parametrize("table", ["apps", "groups", "tokens"])
def test_nothing_names_an_app_a_group_or_a_token_once_it_is_deleted(
    database: Database, table: str
) -> None:
    ann = database.person_for("https://example.auth0.com", "ann", "ann@example.com", "ann", NOW)
    database.create_app("ann", "notes", NOW)
    database.make_group("family", NOW)
    token, _ = database.create_token(ann.id, "laptop", NOW)
    with database._sessions.begin() as session:
        ids = {
            name: session.scalars(text(f"select id from {name}")).one()
            for name in ("people", "apps", "groups", "tokens")
        }
        # In every table that may name it, as the schema says: one added later too.
        naming = [
            key.parent
            for one in Base.metadata.sorted_tables
            for key in one.foreign_keys
            if key.column.table.name == table
        ]
        for column in naming:
            session.execute(insert(column.table).values(row_naming(column, ids[table], ids)))
    assert naming

    if table == "apps":
        database.delete_app("ann", "notes")
    elif table == "groups":
        assert database.delete_group("family", by=None)
    else:
        assert database.revoke_token(ann.id, token.id)

    with database._sessions.begin() as session:
        for column in naming:
            left = select(func.count()).select_from(column.table).where(column == ids[table])
            assert session.scalar(left) == 0, column


def test_an_app_s_manifest_and_its_roles_are_kept_until_it_is_deleted(
    database: Database,
) -> None:
    database.create_app("sam", "shop", NOW)
    assert database.kept_manifest("sam", "shop") is None
    assert database.kept_roles("sam", "shop") is None
    shop = {"name": "shop", "roles": ["owner", "staff"], "actions": [{"name": "sell"}]}
    database.keep_manifest("sam", "shop", shop)
    assert database.kept_manifest("sam", "shop") == shop
    # The roles are the kept manifest's.
    assert database.kept_roles("sam", "shop") == ["owner", "staff"]
    # A later publish replaces it.
    database.keep_manifest("sam", "shop", {"name": "shop", "roles": ["staff", "buyer"]})
    assert database.kept_manifest("sam", "shop") == {"name": "shop", "roles": ["staff", "buyer"]}
    assert database.kept_roles("sam", "shop") == ["staff", "buyer"]
    database.keep_manifest("sam", "notes", {"roles": []})
    assert database.kept_manifest("sam", "notes") is None
    database.delete_app("sam", "shop")
    database.create_app("sam", "shop", NOW)
    assert database.kept_manifest("sam", "shop") is None
    database.keep_manifest("sam", "shop", {"roles": []})
    assert database.kept_roles("sam", "shop") == []


def test_roles_kept_before_manifests_were_are_read_until_one_is_kept(database: Database) -> None:
    database.create_app("sam", "shop", NOW)
    with database._engine.begin() as connection:
        connection.execute(
            text("insert into app_roles (app_id, roles) select id, :roles from apps"),
            {"roles": '["owner", "staff"]'},
        )
    assert database.kept_manifest("sam", "shop") is None
    assert database.kept_roles("sam", "shop") == ["owner", "staff"]
    database.keep_manifest("sam", "shop", {"roles": ["staff"]})
    assert database.kept_roles("sam", "shop") == ["staff"]
    database.delete_app("sam", "shop")
    database.create_app("sam", "shop", NOW)
    assert database.kept_roles("sam", "shop") is None


def make_person(
    database: Database,
    email: str = "sam@example.com",
    login: str = "sam",
    subject: str = "subject-sam",
) -> PersonInfo:
    return database.person_for(
        "https://example.auth0.com",
        subject,
        email,
        login,
        NOW,
    )


def test_a_person_is_unique_by_issuer_and_subject(database: Database) -> None:
    first = make_person(database, "Sam@Example.com", "sam")
    assert first.email == "sam@example.com"
    again = database.person_for(
        "https://example.auth0.com",
        "subject-sam",
        "sam.new@example.com",
        "sam-new",
        NOW,
    )
    assert again.id == first.id
    assert again.login == "sam"
    assert again.email == "sam.new@example.com"
    assert database.person_by_login("sam") == again
    assert database.person_by_email("SAM.NEW@EXAMPLE.COM") == again


def test_the_first_person_a_server_has_may_build_and_nobody_after(database: Database) -> None:
    ann = make_person(database, "ann@example.com", "ann", "subject-ann")
    assert may(ann, Right.BUILD)
    assert not may(make_person(database), Right.BUILD)
    # Not even once nobody may build: the server isn't new any more.
    database.withdraw("ann", Right.BUILD)
    assert not may(make_person(database, "kim@example.com", "kim", "subject-kim"), Right.BUILD)


def test_a_person_builds_once_granted_until_it_is_withdrawn(database: Database) -> None:
    make_person(database, "ann@example.com", "ann", "subject-ann")  # the first, who may build
    sam = make_person(database)
    assert not may(sam, Right.BUILD)
    assert may(database.grant("sam", Right.BUILD), Right.BUILD)
    # Granting again changes nothing, and the right is kept with the person.
    database.grant("sam", Right.BUILD)
    found = database.person_by_login("sam")
    assert found is not None and found.rights == {Right.BUILD}
    assert not may(database.withdraw("sam", Right.BUILD), Right.BUILD)
    assert not may(database.withdraw("sam", Right.BUILD), Right.BUILD)
    assert database.person_by_id(sam.id) == sam


def test_a_right_needs_a_person(database: Database) -> None:
    with pytest.raises(ValueError, match="Nobody has the login 'sam'"):
        database.grant("sam", Right.BUILD)


def test_two_identities_cannot_share_a_login(database: Database) -> None:
    make_person(database, "sam@example.com", "sam", "subject-sam")
    with pytest.raises(ValueError, match="login"):
        database.person_for(
            "https://example.auth0.com",
            "subject-other",
            "sam.other@example.com",
            "sam",
            NOW,
        )


def test_members_can_use_only_their_roles(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.mark_published("etienne", "shop", NOW)
    sam = make_person(database)
    assert sam.email is not None
    database.share("etienne", "shop", sam.email, "reader", NOW)
    # A share gives nothing until its person accepts it.
    assert database.may_use("sam", "etienne", "shop", "reader") is False
    assert database.may_open("sam", "etienne", "shop") is False
    assert database.accept_share(sam.id, "etienne", "shop", NOW) == ["reader"]

    assert database.may_use("etienne", "etienne", "shop", "owner") is True
    assert database.may_use("etienne", "etienne", "shop", "reader") is True
    assert database.may_use("sam", "etienne", "shop", "reader") is True
    assert database.may_use("sam", "etienne", "shop", "owner") is False
    assert database.may_use("sam", "etienne", "shop", "other") is False
    assert database.may_use("nobody", "etienne", "shop", "reader") is False
    assert database.may_use("sam", "etienne", "missing", "reader") is False


def test_visible_apps_include_owned_and_member_apps(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.mark_published("etienne", "shop", NOW)
    database.create_app("other", "hidden", NOW)
    sam = make_person(database)
    assert sam.email is not None
    database.share("etienne", "shop", sam.email, "reader", NOW)
    assert database.visible_apps("sam") == []
    database.accept_share(sam.id, "etienne", "shop", NOW)

    assert [app.name for app in database.visible_apps("etienne")] == ["shop"]
    assert [app.name for app in database.visible_apps("sam")] == ["shop"]
    assert [app.name for app in database.visible_apps("other")] == ["hidden"]
    assert database.visible_apps("nobody") == []


def test_an_invitation_waits_for_the_person(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.share("etienne", "shop", "Sam@Example.com", "reader", NOW)
    assert database.may_use("sam", "etienne", "shop", "reader") is False
    pending = database.pending_invitations("etienne", "shop")
    assert [(item.email, item.role) for item in pending] == [("sam@example.com", "reader")]


def test_an_invitation_is_claimed_once(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.mark_published("etienne", "shop", NOW)
    database.share("etienne", "shop", "sam@example.com", "reader", NOW)
    sam = make_person(database)

    claimed = database.claim_invitations(sam, NOW)
    assert [(item.login, item.name, item.role) for item in claimed] == [
        ("etienne", "shop", "reader")
    ]
    # A claimed invitation is a share to accept, like any other.
    assert database.may_use("sam", "etienne", "shop", "reader") is False
    assert database.pending_invitations("etienne", "shop") == []
    assert database.claim_invitations(sam, NOW) == []
    assert [share.role for share in database.waiting_shares("etienne", "shop")] == ["reader"]
    assert database.accept_share(sam.id, "etienne", "shop", NOW) == ["reader"]
    assert database.may_use("sam", "etienne", "shop", "reader") is True


def test_two_sign_ins_at_once_claim_an_invitation_once(database: Database) -> None:
    invited = [("shop", "clerk"), ("shop", "reader"), ("stock", "reader")]
    for name in ("shop", "stock"):
        database.create_app("etienne", name, NOW)
        database.mark_published("etienne", name, NOW)

    def claim(kid: PersonInfo, start: threading.Barrier) -> None:
        start.wait(timeout=10)
        database.claim_invitations(kid, NOW)

    for n in range(20):
        login = f"kid-{n}"
        for name, role in invited:
            database.share("etienne", name, f"{login}@example.com", role, NOW)
        kid = make_person(database, f"{login}@example.com", login, f"subject-{login}")
        # Both must succeed: list() raises what either one raised.
        with ThreadPoolExecutor(2) as pool:
            list(pool.map(claim, [kid] * 2, [threading.Barrier(2)] * 2))
        shares = database.pending_shares(kid.id)
        assert [(share.name, share.role) for share in shares] == invited, login
    assert database.pending_invitations("etienne", "shop") == []
    assert database.pending_invitations("etienne", "stock") == []


def test_an_invitation_withdrawn_while_a_sign_in_waits_gives_nothing(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    from cliquet_server.db import sharing

    database.create_app("etienne", "shop", NOW)
    database.mark_published("etienne", "shop", NOW)
    database.share("etienne", "shop", "sam@example.com", "reader", NOW)
    sam = make_person(database)
    real = sharing.hold

    def withdrawn_meanwhile(session: Any, table: Any, row_id: int) -> None:
        # The owner withdraws it after the sign-in read it, while it waits for the app.
        database.remove_invitation("etienne", "shop", "sam@example.com", "reader")
        real(session, table, row_id)

    monkeypatch.setattr(sharing, "hold", withdrawn_meanwhile)
    assert database.claim_invitations(sam, NOW) == []
    assert database.pending_shares(sam.id) == []


def test_members_are_listed_with_their_roles(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.mark_published("etienne", "shop", NOW)
    sam = make_person(database)
    assert sam.email is not None
    database.share("etienne", "shop", sam.email, "reader", NOW)
    assert database.members("etienne", "shop") == []
    database.accept_share(sam.id, "etienne", "shop", NOW)
    members = database.members("etienne", "shop")
    assert [(item.person.login, item.role) for item in members] == [("sam", "reader")]


def test_only_the_owner_can_share(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    sam = make_person(database)
    with pytest.raises(ValueError, match="owner"):
        database.share("sam", "shop", "other@example.com", "reader", NOW)
    with pytest.raises(ValueError, match="owner"):
        database.remove_member("sam", "shop", sam.id)
    with pytest.raises(ValueError, match="owner"):
        database.remove_share("sam", "shop", sam.id, "reader")
    with pytest.raises(ValueError, match="owner"):
        database.remove_invitation("sam", "shop", "other@example.com", "reader")


def test_removing_a_member_removes_access(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.mark_published("etienne", "shop", NOW)
    sam = make_person(database)
    assert sam.email is not None
    database.share("etienne", "shop", sam.email, "reader", NOW)
    database.accept_share(sam.id, "etienne", "shop", NOW)
    database.share("etienne", "shop", sam.email, "writer", NOW)
    database.remove_member("etienne", "shop", sam.id)
    assert database.waiting_shares("etienne", "shop") == []
    assert database.may_use("sam", "etienne", "shop", "reader") is False
    assert database.may_use("etienne", "etienne", "shop", "owner") is True


def test_a_no_role_app_uses_the_dash_role(database: Database) -> None:
    database.create_app("etienne", "notes", NOW)
    database.mark_published("etienne", "notes", NOW)
    sam = make_person(database)
    assert sam.email is not None
    database.share("etienne", "notes", sam.email, "-", NOW)
    database.accept_share(sam.id, "etienne", "notes", NOW)
    assert database.may_use("sam", "etienne", "notes", "-") is True
    assert database.may_use("sam", "etienne", "notes", "reader") is False


def test_a_share_shows_only_what_cliquet_knows(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.mark_published("etienne", "shop", NOW, "The author's own words.")
    database.create_app("etienne", "draft", NOW)
    sam = make_person(database)
    assert sam.email is not None
    for app in ("shop", "draft"):
        database.share("etienne", app, sam.email, "reader", NOW)
    database.share("etienne", "shop", sam.email, "writer", NOW)
    # Sharing again changes nothing; a draft that was never published isn't listed. Whether
    # an email has an account, or a share waits already, is never said.
    assert database.share("etienne", "shop", sam.email, "reader", NOW) == "shared"
    assert database.share("etienne", "shop", "new@example.com", "reader", NOW) == "shared"
    (first, second) = database.pending_shares(sam.id)
    assert (first.login, first.name, first.role) == ("etienne", "shop", "reader")
    assert second.role == "writer"
    assert not hasattr(first, "description")
    assert database.accept_share(sam.id, "etienne", "shop", NOW) == ["reader", "writer"]
    assert database.pending_shares(sam.id) == []
    # Accepted is accepted: sharing a held role again waits for nothing.
    database.share("etienne", "shop", sam.email, "reader", NOW)
    assert database.waiting_shares("etienne", "shop") == []
    assert database.accept_share(sam.id, "etienne", "missing", NOW) == []
    # A share of an app not published yet isn't shown, so it can't be accepted either.
    assert database.accept_share(sam.id, "etienne", "draft", NOW) == []
    assert database.may_open("sam", "etienne", "draft") is False


def test_a_declined_share_gives_nothing(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.mark_published("etienne", "shop", NOW)
    sam = make_person(database)
    assert sam.email is not None
    database.share("etienne", "shop", sam.email, "reader", NOW)
    assert database.decline_share(sam.id, "etienne", "shop") is True
    assert database.decline_share(sam.id, "etienne", "shop") is False
    assert database.accept_share(sam.id, "etienne", "shop", NOW) == []
    assert database.may_open("sam", "etienne", "shop") is False
    database.share("etienne", "shop", sam.email, "reader", NOW)
    database.remove_share("etienne", "shop", sam.id, "reader")
    assert database.waiting_shares("etienne", "shop") == []


def test_a_share_keeps_the_email_typed_last(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    sam = make_person(database)
    database.share("etienne", "shop", "Sam@Example.com ", "reader", NOW)
    # Sam signs in with a new email: the share keeps the one typed.
    assert database.known_person("https://example.auth0.com", "subject-sam", "sam@new.example", NOW)
    (waiting,) = database.waiting_shares("etienne", "shop")
    assert (waiting.email, waiting.person.id, waiting.person.email) == (
        "sam@example.com",
        sam.id,
        "sam@new.example",
    )
    # Shared again, with the new email: one share still waits, by the email typed last.
    database.share("etienne", "shop", "sam@new.example", "reader", NOW)
    assert [one.email for one in database.waiting_shares("etienne", "shop")] == ["sam@new.example"]


def test_removing_an_invitation(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    database.share("etienne", "shop", "sam@example.com", "reader", NOW)
    database.remove_invitation("etienne", "shop", "SAM@example.com", "reader")
    assert database.pending_invitations("etienne", "shop") == []


def test_invalid_people_and_roles_are_refused(database: Database) -> None:
    database.create_app("etienne", "shop", NOW)
    with pytest.raises(ValueError, match="email"):
        database.person_for("issuer", "subject", "not-an-email", "sam", NOW)
    with pytest.raises(ValueError, match="login"):
        database.person_for("issuer", "subject", "sam@example.com", "Not A Login", NOW)
    with pytest.raises(ValueError, match="role"):
        database.share("etienne", "shop", "sam@example.com", "", NOW)


def test_an_owner_gets_a_provider_identity_on_first_sign_in(database: Database) -> None:
    database.create_app("etienne", "shop", NOW, email="etienne@example.com")
    local = database.person_by_login("etienne")
    assert local is not None
    assert local.email == "etienne@example.com" and local.issuer is None

    person = database.person_for(
        "https://example.auth0.com",
        "subject-etienne",
        "Etienne@Example.com",
        "etienne",
        NOW,
    )
    assert person.id == local.id
    assert person.email == "etienne@example.com"
    assert database.may_use("etienne", "etienne", "shop", "owner") is True
    assert [app.name for app in database.visible_apps("etienne")] == ["shop"]


def test_a_new_identity_has_no_person_until_it_chooses_a_login(database: Database) -> None:
    database.create_app("the-shop", "shop", NOW, email="pat@example.com")
    assert database.known_person("issuer", "subject-new", "new@example.com", NOW) is None
    claimed = database.known_person("issuer", "subject-pat", "Pat@Example.com", NOW)
    assert claimed is not None and claimed.login == "the-shop"
    with pytest.raises(LoginTaken, match="Choose another one"):
        database.person_for("issuer", "subject-new", "new@example.com", "the-shop", NOW)
    made = database.person_for("issuer", "subject-new", "new@example.com", "newcomer", NOW)
    assert database.known_person("issuer", "subject-new", "new@example.com", NOW) == made


def test_an_account_that_holds_nothing_joins_the_one_waiting_for_its_email(
    database: Database,
) -> None:
    database.create_app("pat", "shop", NOW, email="pat@example.com")
    waiting = database.person_by_login("pat")
    assert waiting is not None
    # pat2 chose a login with no verified email, and may build.
    database.person_for("issuer", "subject-pat", None, "pat2", NOW)
    pat2 = database.grant("pat2", Right.BUILD)
    later = NOW + timedelta(days=1)
    joined = database.known_person("issuer", "subject-pat", "pat@example.com", later)
    assert joined is not None and joined.id == waiting.id and joined.login == "pat"
    assert (joined.issuer, joined.subject) == ("issuer", "subject-pat")
    assert joined.email_verified and may(joined, Right.BUILD)
    # pat2 is closed as a deleted account is: its login stays, and its id finds nobody.
    retired = database.account("pat2")
    assert retired is not None and retired.deleted_at == later and retired.subject is None
    assert database.person_by_id(pat2.id) is None
    assert database.deleted_logins() == ["pat2"]


def test_an_account_that_holds_something_stays_apart_from_the_waiting_one(
    database: Database,
) -> None:
    database.create_app("pat", "shop", NOW, email="pat@example.com")
    pat2 = database.person_for("issuer", "subject-pat", None, "pat2", NOW)
    database.create_token(pat2.id, "till", NOW)
    kept = database.known_person("issuer", "subject-pat", "pat@example.com", NOW)
    assert kept is not None and kept.id == pat2.id
    assert kept.email is None and kept.email_verified
    waiting = database.person_by_login("pat")
    assert waiting is not None and waiting.subject is None and waiting.email == "pat@example.com"
    assert database.deleted_logins() == []


def test_a_new_person_s_login_follows_the_rules(database: Database) -> None:
    with pytest.raises(LoginRefused, match="kept for Cliquet's own pages"):
        database.person_for("issuer", "subject-me", "me@example.com", "me", NOW)
    assert database.known_person("issuer", "subject-me", "me@example.com", NOW) is None


def test_an_imported_login_follows_the_rules(database: Database) -> None:
    with pytest.raises(LoginRefused, match="kept for Cliquet's own pages"):
        database.create_app("tokens", "shop", NOW, email="pat@example.com")
    assert database.person_by_login("tokens") is None


def _closing(database: Database) -> tuple[PersonInfo, PersonInfo]:
    """ann, who owns a shared app, holds a role in sam's, a share and a token; and sam."""
    sam = database.person_for("issuer", "subject-sam", "sam@example.com", "sam", NOW)
    for name in ("shop", "till"):
        database.create_app("sam", name, NOW)
        database.mark_published("sam", name, NOW)
    # An invitation: nobody has the email yet.
    database.share("sam", "till", "ann@example.com", "owner", NOW)
    ann = database.person_for("issuer", "subject-ann", "ann@example.com", "ann", NOW)
    database.grant("ann", Right.BUILD)
    database.create_app("ann", "notes", NOW)
    database.mark_published("ann", "notes", NOW)
    database.share("ann", "notes", "sam@example.com", "reader", NOW)
    database.accept_share(sam.id, "ann", "notes", NOW)
    database.share("ann", "notes", "kim@example.com", "reader", NOW)
    database.share("sam", "shop", "ann@example.com", "staff", NOW)
    database.accept_share(ann.id, "sam", "shop", NOW)
    database.share("sam", "till", "ann@example.com", "staff", NOW)
    database.create_token(ann.id, "laptop", NOW)
    # sam's token reaches ann's app too: its limit there goes, its other one stays.
    limits = [TokenLimit("ann", "notes", "reader"), TokenLimit("sam", "shop", "owner")]
    database.create_token(sam.id, "routine", NOW, limits)
    database.note_apps_used("ann", NOW)
    return ann, sam


def test_closing_an_account_removes_every_access_and_forgets_the_identity(
    database: Database,
) -> None:
    ann, sam = _closing(database)
    forgotten = database.close_account("ann", NOW)
    assert forgotten is not None
    assert (forgotten.issuer, forgotten.subject, forgotten.email) == (
        "issuer",
        "subject-ann",
        "ann@example.com",
    )
    # Nobody reaches ann's app any more, and ann reaches nothing.
    assert database.members("ann", "notes") == []
    assert database.pending_invitations("ann", "notes") == []
    assert database.roles(ann.id) == []
    assert database.pending_shares(ann.id) == []
    assert database.pending_invitations("sam", "till") == []
    assert database.tokens(ann.id) == []
    (routine,) = database.tokens(sam.id)
    assert routine.limits == (TokenLimit("sam", "shop", "owner"),)
    assert [app.name for app in database.visible_apps("sam")] == ["shop", "till"]
    # Their apps stay, for the deletion's next steps to remove.
    assert [app.name for app in database.apps("ann")] == ["notes"]
    # Nothing finds them, but their login is kept.
    assert database.person_by_login("ann") is None
    assert database.person_by_id(ann.id) is None
    assert database.person_by_identity("issuer", "subject-ann") is None
    assert database.person_by_email("ann@example.com") is None
    assert database.apps_used_since(NOW) == []
    kept = database.account("ann")
    assert kept is not None and kept.deleted_at == NOW
    assert (kept.issuer, kept.subject, kept.email, kept.rights) == (None, None, None, frozenset())
    assert database.deleted_logins() == ["ann"]
    assert database.person_by_login("sam") == sam


def test_closing_an_account_again_forgets_nothing_more(database: Database) -> None:
    _closing(database)
    database.close_account("ann", NOW)
    again = database.close_account("ann", NOW + timedelta(days=1))
    assert again is not None and (again.issuer, again.subject, again.email) == (None, None, None)
    kept = database.account("ann")
    assert kept is not None and kept.deleted_at == NOW
    assert database.close_account("nobody", NOW) is None


def test_the_deleted_logins_with_rows_are_those_with_an_app_or_a_sandbox(
    database: Database,
) -> None:
    _closing(database)
    for login in ("bob", "kim"):
        database.person_for("issuer", f"subject-{login}", f"{login}@example.com", login, NOW)
    database.save_sandbox(SandboxInfo("bob", "cliquet-bob", "u", "t", "sdk", NOW))
    database.save_sandbox(SandboxInfo("sam", "cliquet-sam", "u", "t", "sdk", NOW))
    for login in ("ann", "bob", "kim"):
        database.close_account(login, NOW)
    # ann's app and bob's sandbox are left; kim has nothing, and sam wasn't deleted.
    assert database.deleted_logins_with_rows() == ["ann", "bob"]
    assert database.deleted_logins() == ["ann", "bob", "kim"]


def test_a_deleted_account_s_login_is_kept_for_good(database: Database) -> None:
    ann, _sam = _closing(database)
    database.close_account("ann", NOW)
    # The same identity starts afresh, with another login.
    with pytest.raises(AccountDeleted, match="Someone already has the login 'ann'"):
        database.person_for("issuer", "subject-ann", "ann@example.com", "ann", NOW)
    assert database.known_person("issuer", "subject-ann", "ann@example.com", NOW) is None
    again = database.person_for("issuer", "subject-ann", "ann@example.com", "ann-again", NOW)
    # A new id: a session that named the old one finds nobody.
    assert again.id > ann.id and again.rights == frozenset()
    assert database.roles(again.id) == [] and database.tokens(again.id) == []
    # Nobody gives the login a new person, an app or a right.
    for refused in (
        lambda: database.create_app("ann", "notes2", NOW),
        lambda: database.create_app("ann", "other", NOW, email="new@example.com"),
        lambda: database.grant("ann", Right.BUILD),
        lambda: database.save_sandbox(SandboxInfo("ann", "cliquet-ann", "u", "t", "sdk", NOW)),
    ):
        with pytest.raises(AccountDeleted, match="use another login"):
            refused()
    assert database.sandbox("ann") is None


def test_a_deleted_person_s_last_and_highest_id_is_never_reused(database: Database) -> None:
    database.person_for("issuer", "subject-sam", "sam@example.com", "sam", NOW)
    last = database.person_for("issuer", "subject-ann", "ann@example.com", "ann", NOW)
    database.close_account("ann", NOW)
    newcomer = database.person_for("issuer", "subject-kim", "kim@example.com", "kim", NOW)
    assert newcomer.id > last.id
