"""Two requests at once: what another one changes once this one has read, before its first
write. On SQLite nothing comes between them later, as that write takes the file's lock."""

from functools import partial

import pytest
from sqlalchemy import delete

from cliquet_server import sharing
from cliquet_server.db import (
    AppExists,
    Database,
    GroupRefused,
    LoginTaken,
    PersonInfo,
    Right,
    TokenLimit,
)
from cliquet_server.db.tables import Person

from .server_helpers import NOW, Meanwhile

ISSUER = "https://example.eu.auth0.com/"


@pytest.fixture
def database(database: Database) -> Database:
    """A database with four people, who may all build apps."""
    for login in ("ann", "bob", "kim", "sam"):
        database.person_for(ISSUER, login, f"{login}@example.com", login, NOW, builds=True)
    return database


def id_of(database: Database, login: str) -> int:
    found = database.person_by_login(login)
    assert found is not None
    return found.id


def sign_up(database: Database, login: str, subject: str | None = None) -> PersonInfo:
    """Someone new, who chooses `login`."""
    subject = subject or login
    return database.person_for(ISSUER, subject, f"{subject}@example.com", login, NOW)


def test_only_one_of_two_people_who_sign_up_first_may_build(
    database: Database, meanwhile: Meanwhile
) -> None:
    # As on a server where nobody has signed up yet.
    with database._sessions.begin() as session:
        session.execute(delete(Person))
    others = meanwhile(lambda: sign_up(database, "lou"))
    assert sign_up(database, "sam").rights == set()
    assert [one.rights for one in others] == [{Right.BUILD}]


@pytest.mark.parametrize("way", ["sign-up", "embedding app", "app of a new owner"])
def test_a_name_a_group_takes_meanwhile_is_no_login(
    database: Database, meanwhile: Meanwhile, way: str
) -> None:
    meanwhile(lambda: database.make_group("family", NOW))
    with pytest.raises(LoginTaken, match="A group is named 'family', and no login may be"):
        if way == "sign-up":
            sign_up(database, "family")
        elif way == "embedding app":
            database.embedded_person("family", "family@example.com", NOW, builds=False)
        else:
            database.create_app("family", "shop", NOW)
    assert database.person_by_login("family") is None


@pytest.mark.parametrize("taken_by", ["a login", "a group"])
def test_a_name_taken_meanwhile_is_no_group_s(
    database: Database, meanwhile: Meanwhile, taken_by: str
) -> None:
    take = sign_up if taken_by == "a login" else partial(Database.make_group, now=NOW)
    meanwhile(lambda: take(database, "family"))
    with pytest.raises(GroupRefused, match="The name 'family' is taken"):
        database.make_group("family", NOW, by=id_of(database, "ann"))
    assert (database.group("family") is None) == (taken_by == "a login")


def test_a_login_someone_else_takes_meanwhile_is_refused(
    database: Database, meanwhile: Meanwhile
) -> None:
    meanwhile(lambda: sign_up(database, "lou", "another"))
    with pytest.raises(LoginTaken, match="Someone already has the login 'lou'"):
        sign_up(database, "lou")


def test_someone_made_twice_at_once_is_one_person(database: Database, meanwhile: Meanwhile) -> None:
    others = meanwhile(lambda: sign_up(database, "lou"))
    assert [sign_up(database, "lou")] == others
    make = partial(database.embedded_person, "kid", "kid@example.com", NOW, builds=False)
    others = meanwhile(make)
    kid, made = make()
    # Only one of the two answers says that it was made.
    assert others[-1] == (kid, True) and not made


def test_a_group_s_members_set_twice_at_once_are_the_last_ones(
    database: Database, meanwhile: Meanwhile
) -> None:
    others = meanwhile(lambda: database.set_group_members("family", ["bob"], NOW))
    made = database.set_group_members("family", ["sam"], NOW)
    assert (others, made) == ([True], False)
    found = database.group("family")
    assert found is not None and [one.login for one in found.members] == ["sam"]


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


def shared_with_sam(database: Database) -> int:
    """ann's published app shop, shared with sam, who hasn't accepted it: sam's id."""
    published(database, "ann", "shop")
    database.share("ann", "shop", "sam@example.com", "-", NOW)
    return id_of(database, "sam")


def test_a_share_taken_back_as_it_is_accepted_gives_nothing(
    database: Database, meanwhile: Meanwhile
) -> None:
    sam = shared_with_sam(database)
    shop = database.app("ann", "shop")
    assert shop is not None
    taken = meanwhile(lambda: sharing.revoke(database, shop, "sam@example.com", None))
    assert database.accept_share(sam, "ann", "shop", NOW) == []
    assert taken == [["-"]]
    assert not database.may_use("sam", "ann", "shop", "-")


def test_two_accepts_of_one_share_at_once_hold_it_once(
    database: Database, meanwhile: Meanwhile
) -> None:
    sam = shared_with_sam(database)
    other = meanwhile(lambda: database.accept_share(sam, "ann", "shop", NOW))
    assert database.accept_share(sam, "ann", "shop", NOW) == []
    assert other == [["-"]]
    assert database.may_use("sam", "ann", "shop", "-")


def test_a_share_accepted_as_its_app_is_deleted_gives_no_other_app(
    database: Database, meanwhile: Meanwhile
) -> None:
    sam = shared_with_sam(database)
    meanwhile(lambda: database.delete_app("ann", "shop"))
    assert database.accept_share(sam, "ann", "shop", NOW) == []
    # SQLite gives the next app the number of the one deleted, when that was the newest.
    published(database, "bob", "ledger")
    assert not database.may_open("sam", "bob", "ledger")


def test_a_role_accepted_as_its_holder_is_removed_goes_too(
    database: Database, meanwhile: Meanwhile
) -> None:
    sam = shared_with_sam(database)
    database.accept_share(sam, "ann", "shop", NOW)
    database.share("ann", "shop", "sam@example.com", "staff", NOW)
    accepted = meanwhile(lambda: database.accept_share(sam, "ann", "shop", NOW))
    database.remove_member("ann", "shop", sam)
    assert accepted == [["staff"]]
    assert not database.may_open("sam", "ann", "shop")
    assert database.pending_shares(sam) == []


def family(database: Database) -> tuple[int, int]:
    """The group family, which ann manages and bob accepted: their ids."""
    ann, bob = id_of(database, "ann"), id_of(database, "bob")
    database.make_group("family", NOW, by=ann)
    database.invite_to_group("family", "bob@example.com", NOW, by=ann)
    assert database.accept_group(bob, "family", NOW)
    return ann, bob


@pytest.mark.parametrize("write", ["share", "group share", "webhook", "error"])
def test_what_is_kept_of_an_app_deleted_meanwhile_is_no_other_app_s(
    database: Database, meanwhile: Meanwhile, write: str
) -> None:
    published(database, "ann", "shop")
    family(database)
    meanwhile(lambda: database.delete_app("ann", "shop"))
    if write == "error":
        text = "ValueError: what ann's code said"
        assert not database.keep_error("ann", "shop", "err_1", NOW, "sam", None, "sell", text)
    else:
        with pytest.raises(ValueError, match="there is no app ann/shop"):
            if write == "share":
                database.share("ann", "shop", "sam@example.com", "-", NOW)
            elif write == "group share":
                database.share_with_group("ann", "shop", "family", "-", NOW)
            else:
                database.add_webhook("ann", "shop", None, "https://runner.example.com/hook", NOW)
    # SQLite gives the next app the number of the one deleted, when that was the newest.
    published(database, "kim", "ledger")
    assert database.pending_shares(id_of(database, "sam")) == []
    assert not database.may_open("bob", "kim", "ledger")
    assert database.webhooks("kim", "ledger") == []
    assert database.errors("kim", "ledger", NOW) == []


@pytest.mark.parametrize("invited", [True, False])
def test_who_joins_a_group_deleted_meanwhile_is_in_no_other_group(
    database: Database, meanwhile: Meanwhile, invited: bool
) -> None:
    ann, _ = family(database)
    meanwhile(lambda: database.delete_group("family", by=ann))
    if invited:
        with pytest.raises(GroupRefused, match="You aren't a member of a group named family"):
            database.invite_to_group("family", "new@example.com", NOW, by=ann)
    else:
        with pytest.raises(GroupRefused, match="There is no group family here"):
            database.add_to_group("family", "sam", NOW)
    others = database.make_group("others", NOW, by=id_of(database, "kim"))
    assert [one.login for one in others.members] == ["kim"] and others.waiting == ()


def test_a_group_deleted_as_its_members_are_set_is_made_again(
    database: Database, meanwhile: Meanwhile
) -> None:
    family(database)
    meanwhile(lambda: database.delete_group("family"))
    assert database.set_group_members("family", ["sam"], NOW)
    found = database.group("family")
    assert found is not None and [one.login for one in found.members] == ["sam"]


def test_only_a_member_shares_with_a_group_even_as_they_leave(
    database: Database, meanwhile: Meanwhile
) -> None:
    ann, _ = family(database)
    published(database, "bob", "diary")
    meanwhile(lambda: database.remove_from_group("family", "bob", by=ann))
    with pytest.raises(GroupRefused, match="You aren't a member of a group named family"):
        database.share_with_group("bob", "diary", "family", "-", NOW)
    assert not database.may_use("ann", "bob", "diary", "-")


def test_two_managers_who_step_down_at_once_leave_one(
    database: Database, meanwhile: Meanwhile
) -> None:
    ann, bob = family(database)
    database.set_manager("family", "bob", True, by=ann)
    meanwhile(lambda: database.set_manager("family", "bob", False, by=bob))
    with pytest.raises(GroupRefused, match="ann is the only manager of family"):
        database.set_manager("family", "ann", False, by=ann)


def test_a_manager_who_steps_down_as_another_ends_their_role_is_one_no_more(
    database: Database, meanwhile: Meanwhile
) -> None:
    ann, bob = family(database)
    database.set_manager("family", "bob", True, by=ann)
    meanwhile(lambda: database.set_manager("family", "ann", False, by=bob))
    with pytest.raises(GroupRefused, match="Only a manager of family may do that"):
        database.set_manager("family", "ann", False, by=ann)


def test_an_app_made_twice_at_once_is_refused_as_one_that_exists(
    database: Database, meanwhile: Meanwhile
) -> None:
    meanwhile(lambda: database.create_app("ann", "shop", NOW))
    with pytest.raises(AppExists, match="ann already has an app called shop"):
        database.create_app("ann", "shop", NOW)


def test_a_token_revoked_as_it_is_used_is_no_token(
    database: Database, meanwhile: Meanwhile
) -> None:
    sam = id_of(database, "sam")
    agent, token = database.create_token(sam, "agent", NOW)
    meanwhile(lambda: database.revoke_token(sam, agent.id))
    assert database.token_access(token, NOW) is None


def test_a_webhook_deleted_while_it_is_called_is_gone(
    database: Database, meanwhile: Meanwhile
) -> None:
    published(database, "ann", "shop")
    hook = database.add_webhook("ann", "shop", None, "https://runner.example.com/hook", NOW)
    meanwhile(lambda: database.delete_webhook("ann", "shop", hook.id))
    assert database.record_webhook_call("ann", "shop", hook.id, NOW, "200", ok=True) is None


def test_a_group_deleted_as_it_is_accepted_waits_no_more(
    database: Database, meanwhile: Meanwhile
) -> None:
    ann, _ = family(database)
    database.invite_to_group("family", "sam@example.com", NOW, by=ann)
    meanwhile(lambda: database.delete_group("family", by=ann))
    assert database.accept_group(id_of(database, "sam"), "family", NOW) is False


def test_a_sandbox_dropped_as_it_is_forgotten_is_nobody_s(
    database: Database, meanwhile: Meanwhile
) -> None:
    assign(database, "ann")
    shard = database.shard("ann")
    assert shard is not None
    meanwhile(lambda: database.drop_shard(shard.id, with_owners=True))
    assert database.forget_shard("ann", NOW) is None


def test_a_right_granted_as_another_is_withdrawn_keeps_both_changes(
    database: Database, meanwhile: Meanwhile
) -> None:
    meanwhile(lambda: database.withdraw("sam", Right.BUILD))
    assert database.grant("sam", Right.PLUS).rights == {Right.PLUS}
