"""Groups in the console: the Groups page, each group's page and their forms, the home page's
invitations, the Sharing tab's group form, and the Tokens page's group choice."""

import contextlib
import re
from collections.abc import Generator

import httpx2
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet_server.db import Database, PersonInfo, Right

from .server_helpers import NOW, act_as, csrf_for, member

ISSUER = "https://example.eu.auth0.com/"
TOKEN = re.compile(r'data-copy="(cliquet_[A-Za-z0-9_-]+)"')


def person(database: Database, login: str, *, builds: bool = False) -> PersonInfo:
    """Someone who signed in with `<login>@example.com`."""
    return database.person_for(
        ISSUER, f"auth0|{login}", f"{login}@example.com", login, NOW, builds=builds
    )


def etienne(database: Database) -> PersonInfo:
    """etienne, who owns etienne/shop and may build."""
    found = database.person_by_login("etienne")
    assert found is not None and Right.BUILD in found.rights
    return found


@contextlib.contextmanager
def as_person(server: Starlette, who: PersonInfo) -> Generator[TestClient]:
    """A client signed in as `who`."""
    with TestClient(server) as client:
        act_as(server, client, who)
        yield client


def post(server: Starlette, client: TestClient, path: str, **data: str) -> httpx2.Response:
    """Send a form with the client's own form token."""
    form = {"csrf": csrf_for(server, client), **data}
    return client.post(path, data=form, follow_redirects=False)


def family(database: Database, *members: PersonInfo) -> None:
    """etienne's group family, with `members` in it, each accepted."""
    owner = etienne(database)
    database.make_group("family", NOW, by=owner.id)
    for one in members:
        assert one.email is not None
        database.invite_to_group("family", one.email, NOW, by=owner.id)
        assert database.accept_group(one.id, "family", NOW)


def test_the_groups_page_makes_a_group_for_someone_who_may_build(server: Starlette) -> None:
    database = server.state.apps.database
    ann = person(database, "ann")
    with as_person(server, etienne(database)) as client:
        page = client.get("/groups")
        expired = client.post("/groups", data={"name": "family", "csrf": "x"})
        made = post(server, client, "/groups", name="Family")
        shown = client.get(made.headers["location"])
        taken = post(server, client, "/groups", name="family")
        bad = post(server, client, "/groups", name="a b")
        listed = client.get("/groups")
    with as_person(server, ann) as client:
        refused_page = client.get("/groups")
        refused = post(server, client, "/groups", name="friends")

    assert page.status_code == 200
    assert 'href="/groups" aria-current="page"' in page.text
    assert 'action="/groups"' in page.text and "Make a group" in page.text
    assert expired.status_code == 403
    assert made.status_code == 303 and made.headers["location"] == "/groups/family?notice=made"
    assert "Group made. You manage it" in shown.text
    # A refused name comes back as typed, with why.
    assert taken.status_code == 400
    assert "The name &#39;family&#39; is taken: choose another one." in taken.text
    assert bad.status_code == 400 and 'value="a b"' in bad.text
    assert 'href="/groups/family"' in listed.text and "Manager" in listed.text
    # Someone who may not build is offered no form, and refused one sent by hand.
    assert "Make a group" not in refused_page.text
    assert refused.status_code == 400
    assert "Making a group isn&#39;t open to you on this server" in refused.text
    assert database.group("friends") is None


def test_a_group_s_page_is_its_members_alone(server: Starlette) -> None:
    database = server.state.apps.database
    ann, bob, noa = (person(database, login) for login in ("ann", "bob", "noa"))
    family(database, ann)
    database.invite_to_group("family", "bob@example.com", NOW, by=etienne(database).id)
    database.invite_to_group("family", "nobody@example.com", NOW, by=etienne(database).id)

    with as_person(server, noa) as client:
        missing = client.get("/groups/family")
        nothing = client.get("/groups/nothing")
        forms = [
            post(server, client, f"/groups/family/{action}", who="ann", email="x@example.com")
            for action in ("leave", "invite", "remove", "manager", "delete", "accept", "decline")
        ]
    with as_person(server, bob) as client:
        waiting = client.get("/groups/family")
        # Who waits changes nothing: the group's forms treat them as anyone else.
        invite = post(server, client, "/groups/family/invite", email="x@example.com")
    with as_person(server, ann) as client:
        member = client.get("/groups/family")
        invites = post(server, client, "/groups/family/invite", email="zed@example.com")
        removes = post(server, client, "/groups/family/remove", who="etienne")
        makes = post(server, client, "/groups/family/manager", login="ann", manager="yes")
        deletes = post(server, client, "/groups/family/delete", confirm="family")
    with as_person(server, etienne(database)) as client:
        manager = client.get("/groups/family")

    # Not theirs reads as missing, as a group that doesn't exist does.
    assert missing.status_code == nothing.status_code == 404
    assert "There is no group family here." in missing.text
    assert [one.status_code for one in forms] == [404] * 7
    # Someone invited sees the name, who invited them, and the two answers: nothing else.
    assert waiting.status_code == 200
    assert "<strong>etienne</strong> invited you to this group." in waiting.text
    assert 'action="/groups/family/accept"' in waiting.text
    assert 'action="/groups/family/decline"' in waiting.text
    assert ">ann<" not in waiting.text and "group-members" not in waiting.text
    assert invite.status_code == 404
    # A member sees the managers and members by login, never who is invited, and no
    # manager's form.
    assert member.status_code == 200
    assert "<span>etienne</span>" in member.text and "<span>ann <span" in member.text
    assert "nobody@example.com" not in member.text and "bob@example.com" not in member.text
    assert 'action="/groups/family/invite"' not in member.text
    assert 'action="/groups/family/delete"' not in member.text
    assert 'action="/groups/family/leave"' in member.text
    # Only a manager manages: a member's forms are refused, and change nothing.
    for refused in (invites, removes, makes, deletes):
        assert refused.status_code == 400
        assert "Only a manager of family may do that: ask one of them." in refused.text
    assert [one.login for one in database.group("family").members] == ["ann", "etienne"]
    assert not any(one.manager for one in database.group("family").members if one.login == "ann")
    # A manager sees who is invited, by email, and every form.
    for shown in ("bob@example.com", "nobody@example.com", "/invite", "/delete", "/manager"):
        assert shown in manager.text


def test_an_invitation_reads_the_same_for_a_known_and_an_unknown_email(server: Starlette) -> None:
    database = server.state.apps.database
    person(database, "zed")
    family(database)

    with as_person(server, etienne(database)) as client:
        known = post(server, client, "/groups/family/invite", email="zed@example.com")
        unknown = post(server, client, "/groups/family/invite", email="ann@example.com")
        page = client.get(known.headers["location"])

    assert (known.status_code, known.headers["location"]) == (
        unknown.status_code,
        unknown.headers["location"],
    )
    assert known.headers["location"] == "/groups/family?notice=invited"
    assert "Invited. They join once they sign in with this email" in page.text
    # Both wait as an email, in the order of their emails, whichever has an account.
    rows = re.findall(r"<span>([a-z]+@example\.com)</span>", page.text)
    assert rows == ["ann@example.com", "zed@example.com"]


def test_managers_remove_members_and_invitations_make_managers_and_delete(
    server: Starlette,
) -> None:
    database = server.state.apps.database
    ann, bob = person(database, "ann"), person(database, "bob")
    family(database, ann, bob)
    database.invite_to_group("family", "nobody@example.com", NOW, by=etienne(database).id)

    with as_person(server, etienne(database)) as client:
        makes = post(server, client, "/groups/family/manager", login="ann", manager="yes")
        unmakes = post(server, client, "/groups/family/manager", login="ann", manager="no")
        removed = post(server, client, "/groups/family/remove", who="bob")
        cancelled = post(server, client, "/groups/family/remove", who="nobody@example.com")
        again = post(server, client, "/groups/family/remove", who="bob")
        wrong = post(server, client, "/groups/family/delete", confirm="famly")
        deleted = post(server, client, "/groups/family/delete", confirm="family")
        listed = client.get(deleted.headers["location"])

    assert makes.headers["location"] == "/groups/family?notice=manager"
    assert unmakes.headers["location"] == "/groups/family?notice=not-manager"
    assert removed.headers["location"] == cancelled.headers["location"]
    assert removed.headers["location"] == "/groups/family?notice=removed"
    assert again.status_code == 400 and "Nobody named bob is in family" in again.text
    # A delete needs the group's name typed.
    assert wrong.status_code == 400
    assert "Nothing was deleted: type the group&#39;s name, family, exactly." in wrong.text
    assert deleted.headers["location"] == "/groups?notice=deleted"
    assert "The group is deleted" in listed.text
    assert database.group("family") is None


def test_an_invited_person_accepts_or_declines_from_home_and_from_groups(
    server: Starlette,
) -> None:
    database = server.state.apps.database
    ann, bob = person(database, "ann"), person(database, "bob")
    family(database)
    owner = etienne(database)
    database.invite_to_group("family", "ann@example.com", NOW, by=owner.id)
    database.invite_to_group("family", "bob@example.com", NOW, by=owner.id)

    with as_person(server, ann) as client:
        home = client.get("/").text
        groups = client.get("/groups").text
        expired = client.post("/groups/family/accept", data={"csrf": "x", "home": "1"})
        accepted = post(server, client, "/groups/family/accept", home="1")
        home_after = client.get(accepted.headers["location"]).text
        again = post(server, client, "/groups/family/accept")
        left = post(server, client, "/groups/family/leave")
    with as_person(server, bob) as client:
        declined = post(server, client, "/groups/family/decline")
        page = client.get("/groups/family")

    waiting = home.split('id="pending-shares"')[1]
    assert "<strong>etienne</strong> invited you to the group <strong>family</strong>" in waiting
    assert 'action="/groups/family/accept"' in waiting
    assert 'action="/groups/family/decline"' in waiting
    assert 'action="/groups/family/accept"' in groups
    assert expired.status_code == 403
    assert accepted.headers["location"] == "/?notice=group-accepted"
    assert "You joined the group." in home_after
    assert 'action="/groups/family/accept"' not in home_after
    assert again.status_code == 404
    assert left.headers["location"] == "/groups?notice=left"
    assert database.groups(ann.id) == []
    assert declined.headers["location"] == "/groups?notice=declined"
    assert page.status_code == 404


def test_the_sharing_tab_shares_with_a_group_its_owner_is_in(server: Starlette) -> None:
    database = server.state.apps.database
    owner = etienne(database)
    ann = person(database, "ann", builds=True)
    family(database, ann)
    database.make_group("friends", NOW, by=ann.id)

    with as_person(server, owner) as client:
        tab = client.get("/manage/etienne/shop/sharing").text
        shared = post(
            server, client, "/manage/etienne/shop/share-group", group="family", role="staff"
        )
        shown = client.get(shared.headers["location"]).text
        partial = client.post(
            "/manage/etienne/shop/share-group",
            data={"group": "family", "role": "owner", "csrf": csrf_for(server, client)},
            headers={"HX-Request": "true"},
        )
        refused = post(
            server, client, "/manage/etienne/shop/share-group", group="friends", role="staff"
        )
        removed = post(server, client, "/manage/etienne/shop/groups/family/staff/remove")
        gone = post(server, client, "/manage/etienne/shop/groups/family/staff/remove")

    # The form lists the groups the owner accepted, and no other.
    form = tab.split('id="share-group-title"')[1].split('id="people-title"')[0]
    assert '<option value="family" selected>family</option>' in form
    assert "friends" not in form
    assert shared.headers["location"] == "/manage/etienne/shop/sharing?notice=group-shared"
    # Each share with a group is one row, not one per member.
    rows = shown.split('id="group-shares"')[1].split("</ul>")[0]
    assert rows.count('class="list-row"') == 1 and "family" in rows and "ann" not in rows
    assert 'action="/manage/etienne/shop/groups/family/staff/remove"' in rows
    assert "Shared with the group: each member who accepted it holds it" in shown
    assert partial.status_code == 200
    assert "Shared with the group family as owner" in partial.text
    # A group the owner isn't in is refused, in the tab's own words.
    assert refused.status_code == 400
    assert "You aren&#39;t a member of a group named friends" in refused.text
    assert removed.headers["location"].endswith("notice=group-share-removed")
    assert gone.status_code == 400
    assert [(one.role) for one in database.group("family").shares] == ["owner"]


def test_removing_a_member_says_when_a_group_may_still_give_the_role(server: Starlette) -> None:
    database = server.state.apps.database
    ann, bob = person(database, "ann"), person(database, "bob")
    family(database, ann)
    database.share_with_group("etienne", "shop", "family", "staff", NOW)
    member(database, ann, "etienne", "shop", "staff")
    member(database, bob, "etienne", "shop", "owner")

    with as_person(server, etienne(database)) as client:
        tab = client.get("/manage/etienne/shop/sharing").text

    asked = re.findall(r'data-confirm="(Remove [^"]*)"', tab)
    assert asked == [
        "Remove ann from Shop? They lose this role at once, unless a group gives it to them too.",
        "Remove bob from Shop? They lose this role at once.",
    ]


def test_the_tokens_page_makes_a_token_for_a_group(server: Starlette) -> None:
    database = server.state.apps.database
    owner = etienne(database)
    database.make_group("family", NOW, by=owner.id)
    ann = person(database, "ann", builds=True)
    database.make_group("friends", NOW, by=ann.id)
    database.invite_to_group("friends", "etienne@example.com", NOW, by=ann.id)

    with as_person(server, owner) as client:
        page = client.get("/tokens").text
        app_page = client.get("/tokens?app=etienne/shop").text
        both = post(server, client, "/tokens", name="Both", group="family", limit="everywhere")
        waiting = post(server, client, "/tokens", name="Waiting", group="friends")
        made = post(server, client, "/tokens", name="Family", group="family")
        listed = client.get("/tokens").text

    # The groups the person accepted, and never from an app's page.
    choice = page.split('id="token-group"')[1].split("</select>")[0]
    assert '<option value="family">family</option>' in choice and "friends" not in choice
    assert 'id="token-group"' not in app_page
    assert both.status_code == 400 and 'value="family" selected' in both.text
    assert "A token works for one group, or for the apps you choose" in both.text
    assert waiting.status_code == 400
    assert "You aren&#39;t a member of a group named friends" in waiting.text
    assert made.status_code == 200
    (token,) = TOKEN.findall(made.text)
    assert "Limited to the group family" in made.text
    assert "Limited to the group family" in listed and token not in listed
    access = database.token_access(token, NOW)
    assert access is not None and access[2].group == "family"


def test_a_group_reaches_its_members_through_the_console(server: Starlette) -> None:
    database = server.state.apps.database
    owner = etienne(database)
    ann, bob = person(database, "ann"), person(database, "bob")

    def opens(who: PersonInfo) -> bool:
        """Whether `who` opens etienne/shop's page, on one of their roles."""
        with as_person(server, who) as client:
            answer = client.get("/apps/etienne/shop", follow_redirects=False)
            assert answer.status_code in (303, 403, 404), answer.text
            if answer.status_code != 303:
                return False
            assert client.get(answer.headers["location"]).status_code == 200
        return True

    # etienne makes a group of two, and shares his app with it.
    with as_person(server, owner) as client:
        assert post(server, client, "/groups", name="family").status_code == 303
        invited = post(server, client, "/groups/family/invite", email="ann@example.com")
        assert invited.status_code == 303
    assert not opens(ann)
    with as_person(server, ann) as client:
        assert post(server, client, "/groups/family/accept").status_code == 303
    with as_person(server, owner) as client:
        path = "/manage/etienne/shop/share-group"
        assert post(server, client, path, group="family", role="staff").status_code == 303
    assert opens(owner) and opens(ann)
    with as_person(server, ann) as client:
        home = client.get("/").text
        group = client.get("/groups/family").text
    assert "Shared by etienne, through family" in home
    assert 'href="/apps/etienne/shop"' in group and ">staff<" in group

    # bob, invited and accepted later, reaches it with no share of his own.
    with as_person(server, owner) as client:
        invited = post(server, client, "/groups/family/invite", email="bob@example.com")
        assert invited.status_code == 303
    assert not opens(bob)
    with as_person(server, bob) as client:
        assert post(server, client, "/groups/family/accept").status_code == 303
    assert opens(bob)
    assert database.members("etienne", "shop") == []

    # Shared with ann directly too, she reaches it both ways, and the home page says so.
    database.share("etienne", "shop", "ann@example.com", "staff", NOW)
    database.accept_share(ann.id, "etienne", "shop", NOW)
    with as_person(server, ann) as client:
        assert "Shared by etienne with you and through family" in client.get("/").text

    # Removed, bob reaches it no more, and ann still does.
    with as_person(server, owner) as client:
        assert post(server, client, "/groups/family/remove", who="bob").status_code == 303
    assert not opens(bob) and opens(ann)
