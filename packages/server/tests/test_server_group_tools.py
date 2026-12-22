"""What a person's agent does with groups through the tools: list_apps says which groups an
app comes through and which invitations wait, accept_share and decline_share take a group,
leave_group leaves one, share_app and revoke_share share with a group, and create_token makes
a token limited to one. Making a group and choosing its members stay on a page and in the embed
API: here, the database does it."""

import json

import anyio
import httpx
import mcp_types as types
from starlette.applications import Starlette

from cliquet_server import sharing
from cliquet_server.access_tools import NOT_EVERYWHERE
from cliquet_server.arguments import no_app
from cliquet_server.builder.errors import made_elsewhere
from cliquet_server.db import Database, PersonInfo, Right
from cliquet_server.me import ACCEPT, DECLINE, LEAVE, LIST

from .server_helpers import APPS, NOW, call, member, program, signed_in, text, texts, tools
from .test_server_group_tokens import (
    STOCK,
    at_me,
    chat,
    started_for_family,
    structured,
    with_cellar,
)
from .test_server_groups import family, joined, person, share
from .test_server_token_tools import calls

FAMILY = {"group": "family"}
# What a share with a group the owner isn't a member of answers, whether or not it exists.
NOT_A_MEMBER = "You aren't a member of a group named {}: only its members share with it."


def reaches(server: Starlette, login: str, app: str = "etienne/shop") -> bool:
    """Whether `login` runs a program over `app`, or is told there is no such app."""
    answer = program(server, login, STOCK, app=app)
    if answer.is_error:
        assert text(answer) == no_app(app)
        return False
    return True


def with_office(database: Database) -> None:
    """A group etienne is in, made by the embedding app: office."""
    database.make_group("office", NOW)
    database.add_to_group("office", "etienne", NOW)


def everywhere(database: Database, someone: PersonInfo) -> str:
    """A token for everywhere of `someone`'s."""
    return database.create_token(someone.id, "laptop", NOW)[1]


def test_list_apps_says_which_groups_an_app_comes_through_and_which_wait(
    server: Starlette, address: str
) -> None:
    database = server.state.apps.database
    etienne = family(database)
    with_cellar(server)
    with_office(database)
    ann = joined(database, "ann", "family", etienne.id)
    database.add_to_group("office", "ann", NOW)
    share(server)
    share(server, group="office")
    # Shared with ann herself too, and the cellar only with her.
    member(database, ann, "etienne", "shop", "owner")
    member(database, ann, "etienne", "cellar", "staff")
    database.share("etienne", "cellar", "ann@example.com", "owner", NOW)
    bob = person(database, "bob")
    database.invite_to_group("family", "bob@example.com", NOW, by=etienne.id)
    database.share("etienne", "cellar", "bob@example.com", "staff", NOW)

    listing = structured(call(server, "ann", LIST, {}))
    rows = {row["app"]: row for row in listing["apps"]}
    assert rows["etienne/shop"]["roles"] == ["owner", "staff"]
    assert rows["etienne/shop"]["groups"] == ["family", "office"]
    # Reached only directly: no groups, as an app with no problem has no problem.
    assert "groups" not in rows["etienne/cellar"]
    assert listing["waiting"] == [{"app": "etienne/cellar", "owner": "etienne", "role": "owner"}]

    # bob waits for an app's share and a group's invitation, with who invited him.
    answer = call(server, "bob", LIST, {})
    assert structured(answer)["apps"] == []
    assert structured(answer)["waiting"] == [
        {"app": "etienne/cellar", "owner": "etienne", "role": "staff"},
        {"group": "family", "invited_by": "etienne"},
    ]
    assert "Some apps or groups wait for the person to accept them" in text(answer)
    assert database.decline_group(bob.id, "family")
    assert structured(call(server, "bob", LIST, {}))["waiting"] == [
        {"app": "etienne/cellar", "owner": "etienne", "role": "staff"}
    ]

    # A token limited to a group lists its apps, through that group, and nothing waiting.
    token = database.create_token(ann.id, "family chat", NOW, group="family")[1]
    (listed,) = at_me(address, token, (LIST, {}))
    assert [(row["app"], row["groups"]) for row in structured(listed)["apps"]] == [
        ("etienne/shop", ["family"])
    ]
    assert structured(listed)["waiting"] == []


def test_a_person_accepts_declines_and_leaves_a_group_through_the_tools(
    server: Starlette,
) -> None:
    database = server.state.apps.database
    etienne = family(database)
    share(server)
    for login in ("bob", "carol"):
        person(database, login)
        database.invite_to_group("family", f"{login}@example.com", NOW, by=etienne.id)
    assert not reaches(server, "bob")

    accepted = call(server, "bob", ACCEPT, {"group": " Family "})
    assert not accepted.is_error, text(accepted)
    assert text(accepted) == (
        "You accepted the group family. It gives the person etienne/shop, and each app shared "
        "with it later. Call describe_app to see how to use one."
    )
    assert accepted.structured_content == {"group": "family", "apps": ["etienne/shop"]}
    assert reaches(server, "bob")
    again = call(server, "bob", ACCEPT, FAMILY)
    assert again.is_error and text(again) == (
        "No invitation to the group family waits for you. Call list_apps to see what does."
    )

    declined = call(server, "carol", DECLINE, FAMILY)
    assert text(declined) == "You declined the group family. It gives the person nothing."
    assert declined.structured_content == FAMILY
    assert structured(call(server, "carol", LIST, {}))["waiting"] == []
    assert call(server, "carol", DECLINE, FAMILY).is_error
    assert call(server, "carol", ACCEPT, FAMILY).is_error
    assert not reaches(server, "carol")

    # An app or a group, never both nor neither.
    both = call(server, "bob", ACCEPT, {"app": "etienne/shop", **FAMILY})
    neither = call(server, "bob", DECLINE, {})
    assert text(both) == "Give app or group, not both."
    assert text(neither) == "Give app, or group for a group."
    # A blank one is left out, as a model may send it.
    blank = call(server, "carol", ACCEPT, {"app": " ", "group": ""})
    assert text(blank) == "Give app, or group for a group."

    left = call(server, "bob", LEAVE, FAMILY)
    assert not left.is_error, text(left)
    assert text(left) == (
        "You left the group family. Its apps no longer reach the person through it, their own "
        "apps are no longer shared with it, and their tokens limited to it are revoked."
    )
    assert not reaches(server, "bob")
    gone = call(server, "bob", LEAVE, FAMILY)
    assert gone.is_error and text(gone) == "You aren't in a group named family: check its name."
    nameless = call(server, "bob", LEAVE, {"group": " "})
    assert text(nameless) == "Give the group's name, as list_apps names it."


def test_an_accepted_group_with_no_app_says_so(server: Starlette) -> None:
    database = server.state.apps.database
    etienne = family(database)
    person(database, "bob")
    database.invite_to_group("family", "bob@example.com", NOW, by=etienne.id)

    accepted = call(server, "bob", ACCEPT, FAMILY)

    assert text(accepted) == (
        "You accepted the group family. No app is shared with it yet: each one shared with it "
        "later reaches them."
    )


def test_an_owner_shares_with_a_group_and_takes_it_back(server: Starlette) -> None:
    database = server.state.apps.database
    etienne = family(database)
    joined(database, "ann", "family", etienne.id)
    database.make_group("club", NOW)
    shop = {"app": "shop", "role": "staff"}

    shared, again, club, nowhere, both, neither, blank = tools(
        server,
        ("share_app", {**shop, "group": "Family", "email": ""}),
        ("share_app", {**shop, **FAMILY}),
        ("share_app", {**shop, "group": "club"}),
        ("share_app", {**shop, "group": "nowhere"}),
        ("share_app", {**shop, **FAMILY, "email": "ann@example.com"}),
        ("share_app", shop),
        ("share_app", {**shop, "group": " "}),
    )

    assert not shared.is_error, text(shared)
    assert text(shared) == (
        "Shared with the group family as staff: each member who accepted the group holds it, "
        "and each who joins later."
    )
    assert shared.structured_content == {"app": "etienne/shop", **FAMILY, "done": "shared"}
    assert text(again) == text(shared)
    assert reaches(server, "ann")
    # Only a member shares with a group: one they aren't in reads as one that doesn't exist.
    assert text(club) == NOT_A_MEMBER.format("club")
    assert text(nowhere) == NOT_A_MEMBER.format("nowhere")
    assert text(both) == "Give email or group, not both."
    assert text(neither) == text(blank) == "Give email, or group for a group."

    revoked, nothing, missing = tools(
        server,
        ("revoke_share", {"app": "shop", **FAMILY}),
        ("revoke_share", {"app": "shop", **FAMILY}),
        ("revoke_share", {"app": "shop", "group": "nowhere", "role": "staff"}),
    )

    assert text(revoked) == (
        "The group family no longer holds etienne/shop as staff: its members lose it from now "
        "on, unless they hold it otherwise."
    )
    assert revoked.structured_content == {"app": "etienne/shop", **FAMILY, "roles": ["staff"]}
    assert not reaches(server, "ann")
    assert nothing.is_error and text(nothing) == (
        "etienne/shop isn't shared with the group family: nothing was taken back."
    )
    assert text(missing) == (
        "etienne/shop isn't shared with the group nowhere as staff: nothing was taken back."
    )


def test_revoking_a_share_says_when_a_group_still_gives_the_app(server: Starlette) -> None:
    database = server.state.apps.database
    etienne = family(database)
    with_office(database)
    # Shares of their own: bob holds staff, which the group gives too, and sam is in no group.
    for login, roles in (("bob", ["staff"]), ("ann", ["owner"]), ("sam", ["owner", "staff"])):
        for role in roles:
            member(database, person(database, login), "etienne", "shop", role)
    for login in ("bob", "ann", "kim"):
        joined(database, login, "family", etienne.id)
    for login in ("kim", "etienne"):
        database.add_to_group("office", login, NOW)
    for group in ("family", "office"):
        share(server, group=group)

    def revoke(who: str, **more: str) -> types.CallToolResult:
        (answer,) = tools(server, ("revoke_share", {"app": "shop", "who": who, **more}))
        return answer

    taken = revoke("Bob", role="staff")
    assert not taken.is_error and text(taken) == (
        "bob no longer holds etienne/shop as staff by a share of their own, but still holds it "
        "as staff through the group family."
    )
    assert taken.structured_content == {"app": "etienne/shop", "who": "bob", "roles": ["staff"]}
    assert reaches(server, "bob")
    # Nothing of theirs is left: only the group gives it.
    for more in ({}, {"role": "staff"}):
        nothing = revoke("bob", **more)
        assert nothing.is_error and text(nothing) == (
            "bob holds etienne/shop as staff through the group family, not by a share of their "
            "own: nothing was taken back. Give group to take it back from the whole group."
        )
    assert "through the groups family and office, not by" in text(revoke("kim"))
    # The group gives another role than the one taken back: that one is gone for good.
    assert text(revoke("ann", role="owner")) == (
        "ann no longer holds etienne/shop as owner, from now on."
    )
    assert text(revoke("ann", role="owner")).startswith("Nothing of etienne/shop is held by ann")
    # No group gives sam anything, though another share of theirs does.
    assert text(revoke("sam", role="staff")) == (
        "sam no longer holds etienne/shop as staff, from now on."
    )
    assert text(revoke("sam", role="staff")).startswith("Nothing of etienne/shop is held by sam")
    # The owner holds every role through nothing, an unknown login nothing at all, and an
    # email is looked up by nobody: it would say whether it has an account.
    for who in ("etienne", "nobody", "bob@example.com"):
        assert text(revoke(who)) == (
            f"Nothing of etienne/shop is held by {who}, or waits for them: builder.overview() "
            "in build_app lists its members and the shares not yet accepted."
        )


def test_an_owner_with_no_email_shares_with_a_group(server: Starlette, address: str) -> None:
    apps = server.state.apps
    database = apps.database
    # An account made with no email, as `cliquet-server import --owner` alone makes.
    apps.import_folder(APPS / "stock", "zoe", "garden")
    zoe = database.person_by_login("zoe")
    assert zoe is not None and zoe.email is None
    database.make_group("allotment", NOW)
    for login in ("zoe", "ann"):
        database.person_by_login(login) or person(database, login)
        database.add_to_group("allotment", login, NOW)
    garden = {"app": "garden", "role": "staff", "group": "allotment"}

    shared, revoked = at_me(
        address,
        everywhere(database, zoe),
        ("share_app", garden),
        ("revoke_share", garden),
    )

    assert not shared.is_error, text(shared)
    assert text(shared) == anyio.run(
        sharing.share_with_group, apps, database.app("zoe", "garden"), "allotment", "staff"
    )
    assert not revoked.is_error, text(revoked)
    assert text(revoked).startswith("The group allotment no longer holds zoe/garden as staff")


def test_a_group_token_shares_only_what_it_started_and_with_its_own_group(
    server: Starlette, address: str
) -> None:
    etienne, token = chat(server)
    with_cellar(server)
    database = server.state.apps.database
    with_office(database)
    joined(database, "ann", "family", etienne.id)
    database.grant("ann", Right.BUILD)
    server.state.apps.import_folder(APPS / "stock", "ann", "notes")
    database.share_with_group("ann", "notes", "family", "staff", NOW)
    started_for_family(address, token)
    chores = {"app": "chores"}

    answers = at_me(
        address,
        token,
        ("share_app", {**chores, **FAMILY}),
        ("share_app", {**chores, "group": "office"}),
        ("share_app", {**chores, "email": "ann@example.com"}),
        ("share_app", {"app": "shop", "role": "owner", **FAMILY}),
        ("revoke_share", {"app": "shop", "role": "staff", **FAMILY}),
        ("share_app", {"app": "cellar", "role": "staff", **FAMILY}),
        ("share_app", {"app": "garden", "role": "staff", **FAMILY}),
        ("share_app", {"app": "ann/notes", "role": "owner", **FAMILY}),
        ("revoke_share", {**chores, "group": "office"}),
        ("revoke_share", {**chores, "who": "ann"}),
        ("revoke_share", {**chores, **FAMILY}),
    )
    shared, office, email, raised, taken_back, cellar, garden, notes = answers[:8]
    other, member_of, revoked = answers[8:]

    # The app it started, with its own group: allowed.
    assert not shared.is_error, text(shared)
    assert text(shared).startswith("Shared with the group family")
    assert not revoked.is_error, text(revoked)
    assert text(revoked).startswith("The group family no longer holds etienne/chores")
    # Any other group reads as missing, as one he isn't in, though he is in the office.
    assert text(office) == NOT_A_MEMBER.format("office")
    assert text(other) == (
        "etienne/chores isn't shared with the group office: nothing was taken back."
    )
    # Never with an email or a member.
    for refused in (email, member_of):
        assert refused.is_error
    assert text(email) == (
        "This token is limited to the group family: it shares only with that group. Give group "
        "instead of email."
    )
    assert text(member_of) == (
        "This token is limited to the group family: it shares only with that group. Give group "
        "instead of who."
    )
    # His app the group has, made elsewhere, it only uses: no role raised, none taken back.
    for refused in (raised, taken_back):
        assert refused.is_error and text(refused) == made_elsewhere("etienne/shop", "family")
    # His other app reads as missing, in the same words as a name none of his apps has.
    missing = (
        "You have no app named {} for the group family. Call list_apps to see the group's "
        "apps, or start one for it with build_app and builder.create()."
    )
    assert text(cellar) == missing.format("cellar")
    assert text(garden) == missing.format("garden")
    # Another member's app the group has is theirs.
    assert text(notes).startswith("Only ann builds ann/notes.")
    family_group = database.group("family")
    assert family_group is not None
    assert [(one.name, one.role) for one in family_group.shares] == [
        ("notes", "staff"),
        ("shop", "staff"),
    ]
    office_group = database.group("office")
    assert office_group is not None and office_group.shares == ()
    for app in ("shop", "chores"):
        assert database.pending_invitations("etienne", app) == []
        assert database.waiting_shares("etienne", app) == []


def test_the_overview_lists_the_groups_that_hold_an_app(server: Starlette, address: str) -> None:
    etienne, token = chat(server)
    database = server.state.apps.database
    with_office(database)
    started_for_family(address, token)
    # Its owner shares it with both his groups, from a private conversation.
    for group in ("family", "office"):
        database.share_with_group("etienne", "chores", group, "-", NOW)
    groups = {"app": "chores", "code": 'builder.overview()["groups"]'}

    (whole,) = at_me(address, everywhere(database, etienne), ("build_app", groups))
    (grouped,) = at_me(address, token, ("build_app", groups))

    # Each group, as revoke_share takes it back.
    assert json.loads(texts(whole)[0]) == [{"group": "family"}, {"group": "office"}]
    # A token limited to a group names only that group: the whole group reads it.
    assert json.loads(texts(grouped)[0]) == [{"group": "family"}]


def test_create_token_makes_a_token_limited_to_a_group(server: Starlette, address: str) -> None:
    database = server.state.apps.database
    etienne = family(database)
    database.make_group("club", NOW)
    builder = everywhere(database, etienne)
    named = {"name": "Family chat", **FAMILY}

    made, club, both, blank, listed = calls(
        address,
        builder,
        ("create_token", named),
        ("create_token", {"name": "Club chat", "group": "club"}),
        ("create_token", {**named, "apps": [{"app": "shop", "role": "staff"}]}),
        ("create_token", {"name": "Blank", "group": " "}),
        ("list_tokens", {}),
    )

    assert not made.is_error, text(made)
    data = made.structured_content
    assert isinstance(data, dict)
    base = server.state.settings.base_url
    assert data["where"] == {"label": "Limited to the group family", "addresses": []}
    assert f"Limited to the group family, at {base}/me/mcp, until " in text(made)
    access = database.token_access(data["token"], NOW)
    assert access is not None and access[2].group == "family"
    assert text(club) == (
        "You aren't a member of a group named club: limit the token to one of yours."
    )
    assert text(both) == "A token is limited to apps or to a group, never both: choose one of them."
    # A blank group is left out: the token then needs apps.
    assert blank.is_error and text(blank) == NOT_EVERYWHERE
    rows = {row["name"]: row for row in structured(listed)["tokens"]}
    assert (rows["Family chat"]["group"], rows["laptop"]["group"]) == ("family", None)
    assert rows["Family chat"]["where"]["label"] == "Limited to the group family"


def test_a_sign_in_makes_a_group_s_token_on_the_page_or_in_the_panel(
    server: Starlette, address: str
) -> None:
    database = server.state.apps.database
    family(database)
    database.make_group("club", NOW)
    named = {"name": "Family chat", **FAMILY}

    (asked,) = calls(address, "dev", ("create_token", named))
    (club,) = calls(address, "dev", ("create_token", {"name": "Club", "group": "club"}))
    (panel,) = calls(address, "dev", ("create_token", named), draws=True)
    (made,) = calls(address, "dev", ("issue_token", {**named, "days": 30}), draws=True)

    assert not asked.is_error, text(asked)
    link = structured(asked)["link"]
    assert link == "http://127.0.0.1:8800/tokens?name=Family+chat&group=family&days=90"
    assert "Limited to the group family, for 90 days." in text(asked)
    # Checked as it would be made: a group the person isn't in is refused at once.
    assert club.is_error and text(club).startswith("You aren't a member of a group named club")
    with signed_in(server) as client:
        page = client.get(link.removeprefix("http://127.0.0.1:8800")).text
    assert 'value="Family chat">' in page
    assert '<option value="family" selected>family</option>' in page
    # The panel gets the group, and its tool makes the token.
    assert structured(panel)["group"] == "family" and structured(panel)["apps"] == []
    assert not made.is_error, text(made)
    (token,) = database.tokens(database.person_by_login("etienne").id)
    assert (token.name, token.group) == ("Family chat", "family")


def test_the_issue_s_done_when_through_the_tools(server: Starlette, address: str) -> None:
    """etienne makes the family and shares his shop with it; ann and bob accept and reach it,
    carol accepts later and reaches it; ann's group token reaches it and none of her other
    apps; and once she leaves, she reaches it no more."""
    apps = server.state.apps
    database = apps.database
    etienne = family(database)
    people = {login: person(database, login) for login in ("ann", "bob", "carol")}
    tokens = {login: everywhere(database, one) for login, one in people.items()}
    for login in ("ann", "bob"):
        database.invite_to_group("family", f"{login}@example.com", NOW, by=etienne.id)
    # ann owns an app of her own, and holds one of etienne's directly.
    apps.import_folder(APPS / "stock", "ann", "notes")
    with_cellar(server)
    member(database, people["ann"], "etienne", "cellar", "staff")

    (shared,) = at_me(
        address,
        everywhere(database, etienne),
        ("share_app", {"app": "shop", "role": "staff", **FAMILY}),
    )
    assert not shared.is_error, text(shared)

    def run(login: str, app: str = "etienne/shop") -> types.CallToolResult:
        (answer,) = at_me(address, tokens[login], ("execute", {"app": app, "code": STOCK}))
        return answer

    for login in ("ann", "bob"):
        (accepted,) = at_me(address, tokens[login], (ACCEPT, FAMILY))
        assert not accepted.is_error, text(accepted)
        assert not run(login).is_error
    assert run("carol").is_error

    database.invite_to_group("family", "carol@example.com", NOW, by=etienne.id)
    (accepted,) = at_me(address, tokens["carol"], (ACCEPT, FAMILY))
    assert not accepted.is_error and not run("carol").is_error

    chat_token = database.create_token(people["ann"].id, "family chat", NOW, group="family")[1]
    listing, shop, notes, cellar = at_me(
        address,
        chat_token,
        (LIST, {}),
        ("execute", {"app": "etienne/shop", "code": STOCK}),
        ("execute", {"app": "ann/notes", "code": STOCK}),
        ("execute", {"app": "etienne/cellar", "code": STOCK}),
    )
    assert [row["app"] for row in structured(listing)["apps"]] == ["etienne/shop"]
    assert not shop.is_error
    assert text(notes) == no_app("ann/notes") and text(cellar) == no_app("etienne/cellar")

    (left,) = at_me(address, tokens["ann"], (LEAVE, FAMILY))
    assert not left.is_error, text(left)
    assert run("ann").is_error and text(run("ann")) == no_app("etienne/shop")
    assert not run("ann", "etienne/cellar").is_error
    assert not run("bob").is_error and not run("carol").is_error
    headers = {"Authorization": f"Bearer {chat_token}", "Accept": "application/json"}
    assert httpx.post(f"{address}/me/mcp", json={}, headers=headers).status_code == 401
