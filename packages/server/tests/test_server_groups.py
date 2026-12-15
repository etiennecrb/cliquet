"""Groups: an app shared with a group reaches every member who accepted it, now and later,
through the one rule that says who reaches what. A member who leaves loses it, and the shares
of their own apps with it go. A token limited to a group is kept, and refused everywhere until
the person's endpoint takes it."""

import threading
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from functools import partial
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest
from sqlalchemy import text as sql
from starlette.applications import Starlette

from cliquet_server import db, sharing, tokens
from cliquet_server.app_auth import PersonAccess, group_elsewhere
from cliquet_server.arguments import Refusal, no_app
from cliquet_server.callers import EndpointAuth
from cliquet_server.db import (
    AccountDeleted,
    Database,
    GroupInfo,
    GroupRefused,
    GroupShareInfo,
    LoginTaken,
    PersonGroup,
    PersonInfo,
    Right,
    TokenLimit,
    WaitingMember,
)
from cliquet_server.me import DESCRIBE, LIST
from cliquet_server.sign_in import free_login

from .server_helpers import (
    NOW,
    app_client,
    app_token,
    at_app,
    call,
    member,
    program,
    rpc_refusal,
    text,
)

ISSUER = "https://example.eu.auth0.com/"
STOCK = "app.stock()"


def person(database: Database, login: str) -> PersonInfo:
    """Someone who signed in with `<login>@example.com`."""
    return database.person_for(ISSUER, f"auth0|{login}", f"{login}@example.com", login, NOW)


def joined(database: Database, login: str, group: str, by: int) -> PersonInfo:
    """`login`, invited to the group by email, who accepted it."""
    one = database.person_by_login(login) or person(database, login)
    database.invite_to_group(group, f"{login}@example.com", NOW, by=by)
    assert database.accept_group(one.id, group, NOW)
    return one


def group(database: Database, name: str) -> GroupInfo:
    """The group with this name, which exists."""
    found = database.group(name)
    assert found is not None
    return found


def listed(server: Starlette, login: str) -> dict[str, Any]:
    """The apps `login` lists on their endpoint, with their roles, and those waiting."""
    answer = call(server, login, LIST, {})
    assert not answer.is_error, text(answer)
    assert isinstance(answer.structured_content, dict)
    apps = {row["app"]: row["roles"] for row in answer.structured_content["apps"]}
    return {"apps": apps, "waiting": answer.structured_content["waiting"]}


def reaches(server: Starlette, login: str, role: str | None = None) -> bool:
    """Whether `login` runs a program over etienne/shop, or is told there is no such app."""
    answer = program(server, login, STOCK, role=role)
    if answer.is_error:
        assert text(answer) == no_app("etienne/shop")
        return False
    return True


def family(database: Database) -> PersonInfo:
    """etienne, who owns etienne/shop, made the group family, and manages it alone."""
    etienne = database.person_by_login("etienne")
    assert etienne is not None
    database.make_group("family", NOW, by=etienne.id)
    return etienne


def share(server: Starlette, role: str | None = "staff", group: str = "family") -> str:
    """Share etienne/shop with the group, as the console and the tools will."""
    apps = server.state.apps
    info = apps.database.app("etienne", "shop")
    return anyio.run(sharing.share_with_group, apps, info, group, role)


def an_app(database: Database, login: str, name: str) -> None:
    database.create_app(login, name, NOW)
    database.mark_published(login, name, NOW)


def test_an_app_shared_with_a_group_reaches_each_member_now_and_later(server: Starlette) -> None:
    database = server.state.apps.database
    etienne = family(database)
    joined(database, "ann", "family", etienne.id)
    said = share(server)
    assert said == (
        "Shared with the group family as staff: each member who accepted the group holds it, "
        "and each who joins later."
    )

    # Both reach it: its owner, as ever, and ann through the group, with no share of her own.
    assert listed(server, "ann") == {"apps": {"etienne/shop": ["staff"]}, "waiting": []}
    assert reaches(server, "etienne", "owner") and reaches(server, "ann")
    assert database.members("etienne", "shop") == []
    described = call(server, "ann", DESCRIBE, {"app": "etienne/shop"})
    assert isinstance(described.structured_content, dict)
    assert described.structured_content["role"] == "staff"

    # bob, invited later, reaches nothing until he accepts, then reaches it, with no share.
    bob = person(database, "bob")
    database.invite_to_group("family", "bob@example.com", NOW, by=etienne.id)
    assert listed(server, "bob") == {"apps": {}, "waiting": []}
    assert not reaches(server, "bob")
    assert database.accept_group(bob.id, "family", NOW)
    assert listed(server, "bob")["apps"] == {"etienne/shop": ["staff"]}
    assert reaches(server, "bob")
    assert database.pending_shares(bob.id) == []

    # Removed, ann reaches it no more, and bob still does.
    assert database.remove_from_group("family", "ann", by=etienne.id)
    assert listed(server, "ann")["apps"] == {}
    assert not reaches(server, "ann")
    assert database.may_open("ann", "etienne", "shop") is False
    assert reaches(server, "bob")
    assert [one.login for one in group(database, "family").members] == ["bob", "etienne"]


def test_own_and_group_roles_add_up_and_are_taken_back_alone(server: Starlette) -> None:
    database = server.state.apps.database
    etienne = family(database)
    sam = joined(database, "sam", "family", etienne.id)
    member(database, sam, "etienne", "shop", "staff")
    share(server, "staff")
    share(server, "owner")
    held = database.roles(sam.id)
    assert [(one.role, one.own, one.groups) for one in held] == [
        ("owner", False, ("family",)),
        ("staff", True, ("family",)),
    ]
    assert listed(server, "sam")["apps"] == {"etienne/shop": ["owner", "staff"]}

    # Revoking sam's own role leaves the group's.
    info = database.app("etienne", "shop")
    assert sharing.revoke(database, info, "sam", None) == ["staff"]
    assert database.may_use("sam", "etienne", "shop", "staff")
    # Taking the app back from the group leaves sam's own role, shared again.
    member(database, sam, "etienne", "shop", "staff")
    assert database.unshare_from_group("etienne", "shop", "family") == ["owner", "staff"]
    assert [(one.role, one.own, one.groups) for one in database.roles(sam.id)] == [
        ("staff", True, ())
    ]
    # And leaving the group leaves it too.
    share(server, "owner")
    assert database.leave_group(sam.id, "family")
    assert database.may_use("sam", "etienne", "shop", "staff")
    assert not database.may_use("sam", "etienne", "shop", "owner")


def test_a_member_waiting_reaches_nothing_through_the_group(database: Database) -> None:
    owner = person(database, "ann")
    database.grant("ann", Right.BUILD)
    an_app(database, "ann", "notes")
    database.make_group("family", NOW, by=owner.id)
    database.share_with_group("ann", "notes", "family", "reader", NOW)
    sam = person(database, "sam")
    database.invite_to_group("family", "sam@example.com", NOW, by=owner.id)
    assert database.groups(sam.id) == [PersonGroup("family", False, False, NOW)]
    assert database.roles(sam.id) == []
    assert database.visible_apps("sam") == []
    assert not database.may_open("sam", "ann", "notes")
    assert not database.may_use("sam", "ann", "notes", "reader")
    # A waiting member shares nothing with it either, nor makes a token for it.
    an_app(database, "sam", "diary")
    with pytest.raises(GroupRefused, match="only its members share with it"):
        database.share_with_group("sam", "diary", "family", "reader", NOW)
    with pytest.raises(ValueError, match="aren't a member of a group named family"):
        database.create_token(sam.id, "chat", NOW, group="family")
    # Declined, nothing is left.
    assert database.decline_group(sam.id, "family")
    assert not database.decline_group(sam.id, "family")
    assert database.groups(sam.id) == []


def test_the_owner_holds_every_role_and_a_group_token_none_of_its_own(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    an_app(database, "ann", "notes")
    an_app(database, "ann", "diary")
    database.make_group("family", NOW, by=ann.id)
    database.share_with_group("ann", "notes", "family", "reader", NOW)
    # The owner gains nothing: they hold every role already.
    assert database.roles(ann.id) == []
    assert database.may_use("ann", "ann", "diary", "anything")
    # A group token, never the owner, holds only what the group gives, in her own app too.
    only = database.roles(ann.id, only_group="family")
    assert [(one.app.name, one.role, one.own, one.groups) for one in only] == [
        ("notes", "reader", False, ("family",))
    ]
    assert database.may_use("ann", "ann", "notes", "reader", only_group="family")
    assert not database.may_use("ann", "ann", "notes", "writer", only_group="family")
    assert not database.may_open("ann", "ann", "diary", only_group="family")
    assert [one.name for one in database.visible_apps("ann", only_group="family")] == ["notes"]
    assert [one.name for one in database.visible_apps("ann")] == ["diary", "notes"]


def test_only_a_member_shares_their_own_published_app_with_a_group(server: Starlette) -> None:
    database = server.state.apps.database
    etienne = family(database)
    person(database, "ann")
    database.grant("ann", Right.BUILD)
    an_app(database, "ann", "notes")
    # Not a member: refused, whatever the group.
    for name in ("family", "nobody"):
        with pytest.raises(GroupRefused, match=f"aren't a member of a group named {name}"):
            database.share_with_group("ann", "notes", name, "reader", NOW)
    joined(database, "ann", "family", etienne.id)
    database.share_with_group("ann", "notes", "family", "reader", NOW)
    # Only the app's owner shares it.
    with pytest.raises(ValueError, match="ann is not the owner of shop"):
        database.share_with_group("ann", "shop", "family", "staff", NOW)
    # The app is published, and the role one it declares.
    database.create_app("etienne", "draft", NOW)
    with pytest.raises(GroupRefused, match="isn't published yet"):
        database.share_with_group("etienne", "draft", "family", "staff", NOW)
    with pytest.raises(Refusal, match="cook"):
        share(server, "cook")
    share(server, "staff")
    share(server, "staff")
    assert group(database, "family").shares == (
        GroupShareInfo("ann", "notes", "reader", NOW),
        GroupShareInfo("etienne", "shop", "staff", NOW),
    )


def test_leaving_ends_the_leaver_s_shares_and_revokes_their_group_tokens(
    server: Starlette,
) -> None:
    database = server.state.apps.database
    etienne = family(database)
    ann = joined(database, "ann", "family", etienne.id)
    joined(database, "bob", "family", etienne.id)
    share(server)
    _, chat = database.create_token(etienne.id, "family chat", NOW, group="family")
    _, everywhere = database.create_token(etienne.id, "laptop", NOW)
    _, ann_chat = database.create_token(ann.id, "family chat", NOW, group="family")

    assert database.leave_group(etienne.id, "family")
    # The shares of etienne's apps go, as only members share with a group.
    assert group(database, "family").shares == ()
    assert not reaches(server, "ann")
    # etienne's token limited to the group is revoked; his others and ann's stay.
    assert database.token_access(chat, NOW) is None
    assert database.token_access(everywhere, NOW) is not None
    assert database.token_access(ann_chat, NOW) is not None
    # ann, who accepted first, manages it now.
    assert [(one.login, one.manager) for one in group(database, "family").members] == [
        ("ann", True),
        ("bob", False),
    ]
    assert not database.leave_group(etienne.id, "family")


def test_managers_change_the_group_and_nobody_else_does(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    bob = joined(database, "bob", "family", ann.id)
    kim = person(database, "kim")
    for refused in (
        lambda: database.invite_to_group("family", "x@example.com", NOW, by=bob.id),
        lambda: database.set_manager("family", "bob", True, by=bob.id),
        lambda: database.remove_from_group("family", "ann", by=bob.id),
        lambda: database.delete_group("family", by=bob.id),
    ):
        with pytest.raises(GroupRefused, match="Only a manager of family may do that"):
            refused()
    # Someone not in it reads it as missing.
    with pytest.raises(GroupRefused, match="aren't a member of a group named family"):
        database.delete_group("family", by=kim.id)
    with pytest.raises(GroupRefused, match="kim isn't a member of family"):
        database.set_manager("family", "kim", True, by=ann.id)
    with pytest.raises(GroupRefused, match="ann is the only manager of family"):
        database.set_manager("family", "ann", False, by=ann.id)
    database.set_manager("family", "bob", True, by=ann.id)
    database.set_manager("family", "ann", False, by=bob.id)
    assert [(one.login, one.manager) for one in group(database, "family").members] == [
        ("ann", False),
        ("bob", True),
    ]
    assert database.groups(ann.id) == [PersonGroup("family", False, True, NOW)]
    # Only someone who may build makes a group.
    with pytest.raises(GroupRefused, match="Making a group isn't open to you"):
        database.make_group("friends", NOW, by=kim.id)


def test_an_invitation_never_tells_whether_the_email_has_an_account(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    sam = person(database, "sam")
    # Both answer the same, and the group shows both by the email typed: never sam's login.
    assert database.invite_to_group("family", " Sam@Example.com", NOW, by=ann.id) is None
    assert database.invite_to_group("family", "noa@example.com", NOW, by=ann.id) is None
    shown = group(database, "family")
    assert shown.waiting == (
        WaitingMember("noa@example.com", NOW),
        WaitingMember("sam@example.com", NOW),
    )
    assert [one.login for one in shown.members] == ["ann"]
    # A manager names someone waiting by their email, never by their login.
    assert not database.remove_from_group("family", "sam", by=ann.id)
    assert database.groups(sam.id) == [PersonGroup("family", False, False, NOW)]
    # Inviting again changes nothing.
    database.invite_to_group("family", "noa@example.com", NOW, by=ann.id)
    assert group(database, "family").waiting == shown.waiting
    # The unknown email's first sign-in claims it, a place to accept, wherever it signs in.
    noa = person(database, "noa")
    assert database.groups(noa.id) == []
    database.claim_invitations(noa, NOW)
    database.claim_invitations(noa, NOW)
    assert database.groups(noa.id) == [PersonGroup("family", False, False, NOW)]
    assert group(database, "family").waiting == shown.waiting
    # Removed by email, either one goes.
    assert database.remove_from_group("family", "SAM@example.com", by=ann.id)
    assert database.remove_from_group("family", "kim@example.com", by=ann.id) is False
    assert database.groups(sam.id) == []


def test_a_group_holds_at_most_so_many_people_and_a_person_so_many_groups(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "MAX_GROUP_MEMBERS", 3)
    monkeypatch.setattr(db, "MAX_GROUPS", 2)
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    sam = person(database, "sam")
    # Waiting members and invitations count.
    database.invite_to_group("family", "sam@example.com", NOW, by=ann.id)
    database.invite_to_group("family", "noa@example.com", NOW, by=ann.id)
    full = "family has 3 members and invitations, the most a group may have"
    with pytest.raises(GroupRefused, match=full):
        database.invite_to_group("family", "kim@example.com", NOW, by=ann.id)
    person(database, "kim")
    with pytest.raises(GroupRefused, match=full):
        database.add_to_group("family", "kim", NOW)
    # The embedding app adds someone in it already, who is no one more.
    database.add_to_group("family", "sam", NOW)
    assert database.groups(sam.id) == [PersonGroup("family", False, True, NOW)]

    # sam is in 2 groups: he makes no other, and is added to no other.
    database.grant("sam", Right.BUILD)
    database.make_group("friends", NOW, by=sam.id)
    with pytest.raises(GroupRefused, match="You are in 2 groups"):
        database.make_group("chess", NOW, by=sam.id)
    database.make_group("chess", NOW, by=ann.id)
    with pytest.raises(GroupRefused, match="sam is in 2 groups"):
        database.add_to_group("chess", "sam", NOW)
    # Invited by email, he gets an invitation, as an email with no account would: refusing
    # would tell that the email is his. A later sign-in claims it once he has room.
    database.invite_to_group("chess", "sam@example.com", NOW, by=ann.id)
    assert group(database, "chess").waiting == (WaitingMember("sam@example.com", NOW),)
    database.claim_invitations(sam, NOW)
    assert [one.name for one in database.groups(sam.id)] == ["family", "friends"]
    assert database.leave_group(sam.id, "friends")
    database.claim_invitations(sam, NOW)
    assert [one.name for one in database.groups(sam.id)] == ["chess", "family"]
    assert group(database, "chess").waiting == (WaitingMember("sam@example.com", NOW),)


def test_a_full_group_refuses_every_email_alike(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "MAX_GROUP_MEMBERS", 3)
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    joined(database, "sam", "family", ann.id)
    database.invite_to_group("family", "noa@example.com", NOW, by=ann.id)
    person(database, "kim")
    # A member, someone invited, someone with an account and an unknown email: a manager can't
    # tell them apart by the answer.
    emails = ("sam", "noa", "kim", "zoe")
    for email in emails:
        with pytest.raises(GroupRefused) as refused:
            database.invite_to_group("family", f"{email}@example.com", NOW, by=ann.id)
        assert str(refused.value) == (
            "family has 3 members and invitations, the most a group may have: remove one first."
        )


def test_an_invitation_makes_room_for_the_person_it_was_for(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(db, "MAX_GROUP_MEMBERS", 2)
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    database.invite_to_group("family", "noa@example.com", NOW, by=ann.id)
    noa = person(database, "noa")
    # Full with ann and noa's invitation, it takes noa in place of her invitation.
    database.add_to_group("family", "noa", NOW)
    assert [one.login for one in group(database, "family").members] == ["ann", "noa"]
    assert group(database, "family").waiting == ()
    assert database.groups(noa.id) == [PersonGroup("family", False, True, NOW)]


def test_the_embedding_app_sets_a_group_s_members(database: Database) -> None:
    for login in ("ann", "bob", "cat"):
        person(database, login)
    made = database.make_group("family", NOW)
    assert made.made_by is None and made.members == ()
    database.add_to_group("family", "ann", NOW)
    database.add_to_group("family", "ann", NOW)
    assert [(one.login, one.manager) for one in group(database, "family").members] == [
        ("ann", False)
    ]
    database.set_group_members("family", ["bob", "cat"], NOW)
    database.set_group_members("family", ["cat", "bob"], NOW)
    assert [one.login for one in group(database, "family").members] == ["bob", "cat"]
    # An unknown login changes nothing.
    with pytest.raises(GroupRefused, match="Nobody has the login 'dan'"):
        database.set_group_members("family", ["ann", "dan"], NOW)
    assert [one.login for one in group(database, "family").members] == ["bob", "cat"]
    assert database.remove_from_group("family", "bob", by=None)
    # Left with nobody, a group the embedding app made stays, for it to fill again.
    database.set_group_members("family", [], NOW)
    assert group(database, "family").members == ()
    assert database.delete_group("family")
    assert not database.delete_group("family")
    with pytest.raises(GroupRefused, match="There is no group family here"):
        database.add_to_group("family", "ann", NOW)


def at_once(*calls: Callable[[], object]) -> list[Exception | None]:
    """Run the calls in threads that start together, and give what each raised, or None."""
    start = threading.Barrier(len(calls))

    def run(call: Callable[[], object]) -> Exception | None:
        start.wait(timeout=10)
        try:
            call()
        except Exception as error:
            return error
        return None

    with ThreadPoolExecutor(len(calls)) as pool:
        return list(pool.map(run, calls))


def test_two_adds_of_one_person_at_once_both_hold(database: Database) -> None:
    database.make_group("family", NOW)
    for n in range(20):
        login = f"kid-{n}"
        person(database, login)
        adds = [partial(database.add_to_group, "family", login, NOW)] * 2
        assert at_once(*adds) == [None, None], login
    assert len(group(database, "family").members) == 20


def test_two_sign_ins_at_once_claim_a_group_s_invitation_once(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    for n in range(20):
        login = f"kid-{n}"
        database.invite_to_group("family", f"{login}@example.com", NOW, by=ann.id)
        kid = person(database, login)
        claims = [partial(database.claim_invitations, kid, NOW)] * 2
        assert at_once(*claims) == [None, None], login
        assert database.groups(kid.id) == [PersonGroup("family", False, False, NOW)]
    emails = sorted(f"kid-{n}@example.com" for n in range(20))
    assert group(database, "family").waiting == tuple(WaitingMember(one, NOW) for one in emails)


def test_two_shares_of_one_app_at_once_both_hold(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    for n in range(20):
        name = f"notes-{n}"
        an_app(database, "ann", name)
        shares = [partial(database.share_with_group, "ann", name, "family", "reader", NOW)] * 2
        assert at_once(*shares) == [None, None], name
    assert len(group(database, "family").shares) == 20


def test_a_role_is_taken_back_from_a_group_as_people_name_it(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    # An app without roles is shared as `-`, its one role, which people read as member.
    an_app(database, "ann", "notes")
    database.share_with_group("ann", "notes", "family", "-", NOW)
    assert database.unshare_from_group("ann", "notes", "family", "member") == ["-"]
    an_app(database, "ann", "diary")
    database.share_with_group("ann", "diary", "family", "reader", NOW)
    assert database.unshare_from_group("ann", "diary", "family", " reader ") == ["reader"]
    assert group(database, "family").shares == ()


def test_deleting_an_app_or_a_group_takes_away_what_it_held(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    an_app(database, "ann", "notes")
    an_app(database, "ann", "diary")
    database.make_group("family", NOW, by=ann.id)
    sam = joined(database, "sam", "family", ann.id)
    database.invite_to_group("family", "noa@example.com", NOW, by=ann.id)
    database.share_with_group("ann", "notes", "family", "reader", NOW)
    database.share_with_group("ann", "diary", "family", "reader", NOW)
    _, chat = database.create_token(sam.id, "chat", NOW, group="family")

    database.delete_app("ann", "notes")
    assert [one.name for one in group(database, "family").shares] == ["diary"]
    with database._sessions.begin() as session:
        session.execute(sql("update apps set made_for_group_id = (select id from groups)"))

    assert database.delete_group("family", by=ann.id)
    assert database.group("family") is None
    assert database.groups(sam.id) == [] and database.roles(sam.id) == []
    assert database.token_access(chat, NOW) is None
    with database._sessions.begin() as session:
        for table in ("group_members", "group_invitations", "group_shares"):
            assert session.scalar(sql(f"select count(*) from {table}")) == 0
        made_for = session.scalar(sql("select made_for_group_id from apps"))
    assert made_for is None
    # The name is free again.
    database.make_group("family", NOW, by=ann.id)


def test_closing_an_account_takes_it_out_of_every_group(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    an_app(database, "ann", "notes")
    database.make_group("family", NOW, by=ann.id)
    database.make_group("alone", NOW, by=ann.id)
    database.make_group("embedded", NOW)
    database.add_to_group("embedded", "ann", NOW)
    later = NOW.replace(hour=13)
    sam = person(database, "sam")
    database.invite_to_group("family", "sam@example.com", NOW, by=ann.id)
    database.accept_group(sam.id, "family", later)
    bob = joined(database, "bob", "family", ann.id)
    database.share_with_group("ann", "notes", "family", "reader", NOW)
    database.invite_to_group("family", "kim@example.com", NOW, by=ann.id)
    database.close_account("ann", NOW)

    # Her shares go, and bob, who accepted first, manages the group now.
    kept = group(database, "family")
    assert kept.shares == () and kept.made_by == "ann"
    assert [(one.login, one.manager) for one in kept.members] == [
        ("bob", True),
        ("sam", False),
    ]
    assert kept.waiting == (WaitingMember("kim@example.com", NOW),)
    # A group left with nobody is deleted; one the embedding app made stays as it is.
    assert database.group("alone") is None
    assert group(database, "embedded").members == ()
    assert database.roles(bob.id) == []


def test_closing_an_account_drops_the_invitations_for_its_email(database: Database) -> None:
    ann = person(database, "ann")
    database.make_group("family", NOW, by=ann.id)
    database.invite_to_group("family", "kim@example.com", NOW, by=ann.id)
    # kim signs up, and closes her account before any sign-in claims the invitation.
    person(database, "kim")
    assert group(database, "family").waiting == (WaitingMember("kim@example.com", NOW),)
    database.close_account("kim", NOW)
    assert group(database, "family").waiting == ()


def test_a_place_in_a_group_keeps_an_account_from_being_joined(database: Database) -> None:
    database.create_app("pat", "shop", NOW, email="pat@example.com")
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    pat2 = database.person_for("issuer", "subject-pat", None, "pat2", NOW)
    database.add_to_group("family", "pat2", NOW)
    kept = database.known_person("issuer", "subject-pat", "pat@example.com", NOW)
    assert kept is not None and kept.id == pat2.id
    assert database.deleted_logins() == []
    # Out of the group, it holds nothing, and joins the account waiting for its email.
    assert database.leave_group(pat2.id, "family")
    joined_now = database.known_person("issuer", "subject-pat", "pat@example.com", NOW)
    assert joined_now is not None and joined_now.login == "pat"
    assert database.deleted_logins() == ["pat2"]


def test_logins_and_group_names_are_one_namespace(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    # A group's name follows the logins' rules.
    for name, refused in (
        ("ann", "The name 'ann' is taken"),
        ("admin", "'admin' is kept for Cliquet's own pages. Choose another group name."),
        ("app-x", "kept for Cliquet's own pages"),
        ("ab", "A group name is 3 to 39 characters long"),
        ("the_family", "has characters a group name can't hold"),
    ):
        with pytest.raises(GroupRefused, match=refused):
            database.make_group(name, NOW, by=ann.id)
    database.close_account("ann", NOW)
    with pytest.raises(GroupRefused, match="The name 'ann' is taken"):
        database.make_group("ann", NOW)
    database.make_group(" Family ", NOW)
    with pytest.raises(GroupRefused, match="The name 'family' is taken"):
        database.make_group("family", NOW)
    assert database.name_taken("family") and database.name_taken("ann")
    assert not database.name_taken("friends")

    # Every way to a login refuses a group's name.
    group_has_it = "A group is named 'family', and no login may be"
    with pytest.raises(LoginTaken, match=group_has_it):
        database.person_for(ISSUER, "auth0|fam", "fam@example.com", "family", NOW)
    with pytest.raises(LoginTaken, match=group_has_it):
        database.embedded_person("family", "fam@example.com", NOW, builds=False)
    with pytest.raises(LoginTaken, match=group_has_it):
        database.create_app("family", "shop", NOW, email="fam@example.com")
    assert database.person_by_login("family") is None
    with pytest.raises(AccountDeleted):
        database.person_for(ISSUER, "auth0|ann2", "ann2@example.com", "ann", NOW)
    # A suggestion skips it.
    assert free_login(database, "family@example.com", "seed") != "family"


def test_a_group_token_is_kept_with_its_group(database: Database) -> None:
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    an_app(database, "ann", "notes")
    database.make_group("family", NOW, by=ann.id)
    info, token = database.create_token(ann.id, "family chat", NOW, group="family")
    assert (info.limits, info.group) == ((), "family")
    assert [(one.name, one.limits, one.group) for one in database.tokens(ann.id)] == [
        ("family chat", (), "family")
    ]
    # Limited, and not dead: it holds no app of its own, and never everywhere.
    assert database.token_access(token, NOW) == (
        ann,
        (),
        tokens.ApiToken("family chat", info.public_id, True, "family"),
    )
    with pytest.raises(ValueError, match="limited to apps or to a group, never both"):
        database.create_token(
            ann.id, "both", NOW, [TokenLimit("ann", "notes", "reader")], group="family"
        )
    with pytest.raises(ValueError, match="aren't a member of a group named friends"):
        database.create_token(ann.id, "friends", NOW, group="friends")
    # It makes no token, as a limited one makes none.
    with pytest.raises(ValueError, match="A token limited to apps makes no token"):
        database.create_token(ann.id, "worker", NOW, group="family", made_by=info.public_id)
    # A token for everywhere makes one, named and counted as any other.
    maker, _ = database.create_token(ann.id, "laptop", NOW)
    made, _ = database.create_token(ann.id, "chat", NOW, group="family", made_by=maker.public_id)
    assert (made.made_by, made.group) == ("laptop", "family")
    with pytest.raises(ValueError, match="already have a token named 'chat'"):
        database.create_token(ann.id, "chat", NOW, group="family")


def test_a_group_token_counts_among_a_person_s_tokens(
    database: Database, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(tokens, "MAX_TOKENS", 2)
    ann = person(database, "ann")
    database.grant("ann", Right.BUILD)
    database.make_group("family", NOW, by=ann.id)
    database.create_token(ann.id, "laptop", NOW)
    database.create_token(ann.id, "family chat", NOW, group="family")
    with pytest.raises(ValueError, match="You have 2 tokens, the most there may be"):
        database.create_token(ann.id, "phone", NOW, group="family")


def test_a_group_token_is_refused_at_the_person_s_endpoint_and_at_an_app_s_address(
    server: Starlette, address: str
) -> None:
    database = server.state.apps.database
    etienne = family(database)
    share(server)
    _, token = database.create_token(etienne.id, "family chat", NOW, group="family")
    said = group_elsewhere(server.state.settings.base_url, "family")
    assert said.startswith("This token is limited to the group family, and no address")
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}

    refused = httpx.post(f"{address}/me/mcp", json={}, headers=headers)
    assert refused.status_code == 403 and refused.json() == {"error": said}
    refused = httpx.post(f"{address}/apps/etienne/shop/mcp", json={}, headers=headers)
    assert rpc_refusal(refused, 403) == said
    # Behind the gate too, it names no person.
    access = anyio.run(EndpointAuth(server.state.app_auth, "/me").verify_token, token)
    assert isinstance(access, PersonAccess) and access.person is None
    assert access.refused is not None and access.refused.message == said


def test_a_token_limited_to_an_app_the_group_gives_stops_once_the_group_does(
    server: Starlette, address: str
) -> None:
    database = server.state.apps.database
    etienne = family(database)
    ann = joined(database, "ann", "family", etienne.id)
    share(server)
    # ann holds staff through the group alone, and limits a token to it.
    token = app_token(server, "staff", person=ann)

    async def run() -> types.CallToolResult:
        async with app_client(address, "/apps/etienne/shop/mcp", token) as client:
            return await at_app(client, STOCK)

    assert not anyio.run(run).is_error
    assert database.leave_group(ann.id, "family")
    # The token stays, limited to the app, but the app is no longer hers to reach.
    assert database.token_access(token, NOW) is not None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    refused = httpx.post(f"{address}/apps/etienne/shop/mcp", json={}, headers=headers)
    assert rpc_refusal(refused, 404) == "There is no app etienne/shop for you. Check the address."
