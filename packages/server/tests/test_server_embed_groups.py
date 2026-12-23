"""The embed API's groups: the embedding app makes a family's group, adds each person as they
join, already accepted, shares an app with it for its owner, and mints a token limited to it,
with its secret, as anyone on the server."""

from collections.abc import Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path

import anyio
import httpx
import mcp_types as types
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet_server.app import create_app
from cliquet_server.arguments import no_app
from cliquet_server.db import groups
from cliquet_server.executor import LocalExecutor
from cliquet_server.me import DESCRIBE, LIST, RUN
from cliquet_server.token_words import group_refuses

from .server_helpers import APPS, NOW, app_client, running, text
from .test_server_embed import (
    EMBED_TOKEN,
    SALE,
    Answer,
    Client,
    embed_settings,
    error,
    mint,
    person,
)

SINCE = NOW.isoformat()


@pytest.fixture
def embedded(tmp_path: Path, executor: LocalExecutor) -> Starlette:
    """An embedded server, with nobody on it yet."""
    return create_app(embed_settings(tmp_path), executor=executor, clock=lambda: NOW)


@pytest.fixture
def api(embedded: Starlette) -> Iterator[TestClient]:
    """A client of the embedded server that sends the embed secret."""
    with TestClient(embedded, headers={"Authorization": f"Bearer {EMBED_TOKEN}"}) as client:
        yield client


def family(api: Client, *members: str) -> Answer:
    """Set the family group's members, making it first if it is missing."""
    return api.put("/embed/groups/family", json={"members": list(members)})


def shared(api: Client, role: str | None = "staff", app: str = "ada/shop") -> Answer:
    """Share an app with the family group, under `role`."""
    body = {} if role is None else {"role": role}
    return api.put(f"/embed/groups/family/apps/{app}", json=body)


def logins(api: Client, group: str = "family") -> list[str]:
    """The logins of the group's members, as the API lists them."""
    return [one["login"] for one in api.get(f"/embed/groups/{group}").json()["members"]]


def test_a_family_shares_an_app_with_its_group(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        person(api, "ada", "ada@example.com", "build")
        for login in ("bob", "cleo"):
            person(api, login, f"{login}@example.com")
        embedded.state.apps.import_folder(APPS / "stock", "ada", "shop")
        tokens = {
            login: mint(api, login, "Own assistant").json()["token"]
            for login in ("ada", "bob", "cleo")
        }
        assert family(api, "ada", "bob").status_code == 201
        assert shared(api).status_code == 201

        async def reaches(login: str, receipt: str) -> bool:
            """Whether the person's own token lists ada/shop and sells in it."""
            async with app_client(address, "/me/mcp", tokens[login]) as client:
                listed = await client.call_tool(LIST, {})
                code = SALE.format(receipt=receipt)
                sold = await client.call_tool(
                    RUN, {"app": "ada/shop", "role": "staff", "code": code, "remark": "Sold"}
                )
            assert listed.structured_content is not None, text(listed)
            apps = [one["app"] for one in listed.structured_content["apps"]]
            assert ("ada/shop" in apps) is not sold.is_error, text(sold)
            return not sold.is_error

        assert anyio.run(reaches, "ada", "R-1") and anyio.run(reaches, "bob", "R-2")
        assert not anyio.run(reaches, "cleo", "R-3")
        # Cleo joins later, with no share of her own.
        assert api.put("/embed/groups/family/members/cleo").status_code == 201
        assert anyio.run(reaches, "cleo", "R-4")
        assert api.delete("/embed/groups/family/members/bob").status_code == 204
        assert not anyio.run(reaches, "bob", "R-5")
        assert logins(api) == ["ada", "cleo"]


def test_a_group_token_reaches_the_group_s_app_and_none_of_its_person_s_others(
    embedded: Starlette,
) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        # The embedding app does it all through its API.
        for login in ("ada", "bob"):
            assert person(api, login, f"{login}@example.com", "build").status_code == 201
        assert family(api, "ada", "bob").status_code == 201
        # ada's published apps: the shop, for the family, and the cellar, for herself.
        for app in ("shop", "cellar"):
            embedded.state.apps.import_folder(APPS / "stock", "ada", app)
        assert shared(api).status_code == 201
        tokens = {}
        for login in ("ada", "bob"):
            made = mint(api, login, "Family chat", group="family")
            assert made.status_code == 201, made.text
            tokens[login] = made.json()["token"]

        async def calls(login: str) -> list[types.CallToolResult]:
            """What the person's group token is answered at their own endpoint."""
            async with app_client(address, "/me/mcp", tokens[login]) as client:
                return [
                    await client.call_tool(name, arguments)
                    for name, arguments in (
                        (LIST, {}),
                        (DESCRIBE, {"app": "ada/shop"}),
                        (RUN, {"app": "ada/shop", "code": "app.stock()", "read_only": True}),
                        (RUN, {"app": "ada/cellar", "code": "app.stock()", "read_only": True}),
                        ("create_token", {"name": "More"}),
                    )
                ]

        for login in ("ada", "bob"):
            listed, described, stock, cellar, token = anyio.run(calls, login)
            assert listed.structured_content is not None, text(listed)
            apps = [(row["app"], row["roles"]) for row in listed.structured_content["apps"]]
            # The group's role, even for the app's owner, and none of her other apps.
            assert apps == [("ada/shop", ["staff"])], login
            assert described.structured_content is not None, text(described)
            assert described.structured_content["role"] == "staff"
            assert not stock.is_error, text(stock)
            assert cellar.is_error and text(cellar) == no_app("ada/cellar")
            assert token.is_error and text(token) == group_refuses("family", "create_token")


def test_a_group_is_made_then_its_members_set(api: TestClient) -> None:
    for login in ("ada", "bob", "cleo"):
        person(api, login, f"{login}@example.com")
    made = family(api, "ada", "Bob ")
    assert made.status_code == 201
    assert made.json() == {
        "name": "family",
        "members": [{"login": "ada", "since": SINCE}, {"login": "bob", "since": SINCE}],
        "apps": [],
    }
    assert api.get("/embed/groups/family").json() == made.json()
    # The same list again changes nothing, and a new one replaces it.
    assert family(api, "ada", "bob").status_code == 200
    again = family(api, "cleo", "bob")
    assert again.status_code == 200
    assert [one["login"] for one in again.json()["members"]] == ["bob", "cleo"]
    assert family(api).json()["members"] == []


def test_a_refused_member_list_changes_nothing(
    api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    for login in ("ada", "bob", "cleo"):
        person(api, login, f"{login}@example.com")
    family(api, "ada")
    nobody = family(api, "ada", "nobody")
    assert nobody.status_code == 409
    assert error(nobody) == "Nobody has the login 'nobody' here: make the account first."
    assert logins(api) == ["ada"]
    # A group the refusal would have made isn't left behind.
    assert api.put("/embed/groups/team", json={"members": ["nobody"]}).status_code == 409
    assert api.get("/embed/groups/team").status_code == 404

    monkeypatch.setattr(groups, "MAX_GROUP_MEMBERS", 2)
    full = family(api, "ada", "bob", "cleo")
    assert full.status_code == 409
    assert error(full).startswith("family has 2 members and invitations, the most")
    assert api.put("/embed/groups/team", json={"members": ["bob"]}).status_code == 201
    monkeypatch.setattr(groups, "MAX_GROUPS", 1)
    busy = family(api, "ada", "bob")
    assert busy.status_code == 409
    assert error(busy).startswith("bob is in 1 groups, the most a person may be in")
    assert logins(api) == ["ada"]
    assert api.put("/embed/groups/family/members/bob").status_code == 409
    assert logins(api) == ["ada"]


def test_two_requests_make_one_group(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        for login in ("ada", "bob"):
            person(api, login, f"{login}@example.com")
        lists = [["ada"], ["bob"]]
        with ThreadPoolExecutor(2) as pool:
            answers = list(pool.map(lambda members: family(api, *members), lists))
        # One made it, and the other set the members of the one it found.
        assert sorted(one.status_code for one in answers) == [200, 201]
        assert logins(api) in lists


def test_a_group_s_name_is_a_login_s(api: TestClient) -> None:
    person(api, "ada", "ada@example.com")
    family(api)
    taken = api.put("/embed/groups/ada", json={"members": []})
    assert taken.status_code == 409
    assert error(taken) == "The name 'ada' is taken: choose another one."
    assert person(api, "family", "family@example.com").status_code == 409
    refused = {
        "/embed/groups/Family": {"members": []},
        "/embed/groups/embed": {"members": []},
        "/embed/groups/kin": {"members": "ada"},
        "/embed/groups/kith": {"members": [], "managers": []},
    }
    reasons = [error(api.put(path, json=body)) for path, body in refused.items()]
    assert "characters a group name can't hold" in reasons[0]
    assert reasons[1] == "'embed' is kept for Cliquet's own pages. Choose another group name."
    assert reasons[2].startswith("The body is wrong: members:")
    assert reasons[3].startswith("The body is wrong: managers:")
    for path in refused:
        assert api.get(path).status_code == 404


def test_members_are_added_and_removed_one_at_a_time(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        for login in ("ada", "bob", "cleo"):
            person(api, login, f"{login}@example.com")
        family(api, "ada")
        # Two people joining at once both stay, as neither sends the whole list.
        with ThreadPoolExecutor(2) as pool:
            paths = [f"/embed/groups/family/members/{login}" for login in ("bob", "cleo")]
            added = list(pool.map(api.put, paths))
        assert [one.status_code for one in added] == [201, 201]
        assert logins(api) == ["ada", "bob", "cleo"]
        again = api.put("/embed/groups/family/members/bob")
        assert again.status_code == 200
        assert [one["login"] for one in again.json()["members"]] == ["ada", "bob", "cleo"]

        assert api.delete("/embed/groups/family/members/bob").status_code == 204
        assert api.delete("/embed/groups/family/members/bob").status_code == 204
        assert logins(api) == ["ada", "cleo"]
        for missing in (
            api.put("/embed/groups/kin/members/bob"),
            api.delete("/embed/groups/kin/members/bob"),
        ):
            assert missing.status_code == 404
            assert error(missing) == "There is no group 'kin' here: make it first."
        for nobody in (
            api.put("/embed/groups/family/members/nobody"),
            api.delete("/embed/groups/family/members/nobody"),
            api.delete("/embed/groups/family/members/bob@example.com"),
        ):
            assert nobody.status_code == 404
            assert "make the account first" in error(nobody)


def test_an_app_is_shared_with_a_group_by_its_member_owner(
    embedded: Starlette, api: TestClient
) -> None:
    apps = embedded.state.apps
    for login in ("ada", "bob"):
        person(api, login, f"{login}@example.com", "build")
    apps.import_folder(APPS / "stock", "ada", "shop")
    apps.import_folder(APPS / "stock", "bob", "shop")
    apps.database.create_app("ada", "draft", NOW)
    family(api, "ada")

    first = shared(api)
    assert first.status_code == 201
    assert first.json()["apps"] == [{"app": "ada/shop", "owner": "ada", "role": "staff"}]
    assert shared(api).status_code == 200
    # Another role adds to the one shared.
    assert shared(api, "owner").status_code == 201
    staff, owner = (
        {"app": "ada/shop", "owner": "ada", "role": role} for role in ("staff", "owner")
    )
    assert api.get("/embed/groups/family").json()["apps"] == [owner, staff]
    refused = {
        "bob isn't a member": shared(api, app="bob/shop"),
        "isn't published yet": shared(api, app="ada/draft"),
        "cook": shared(api, "cook"),
        "Name your role": shared(api, None),
    }
    for reason, answer in refused.items():
        assert answer.status_code == (400 if reason == "Name your role" else 409), reason
        assert reason in error(answer)
    assert error(refused["bob isn't a member"]) == (
        "bob isn't a member of family: add them to it first."
    )
    assert error(refused["Name your role"]).startswith("For ada: Name your role in ada/shop")
    for missing, reason in {
        shared(api, app="ada/nope"): "ada has no app 'nope'",
        shared(api, app="nobody/shop"): "Nobody has the login 'nobody'",
        api.put("/embed/groups/kin/apps/ada/shop", json={"role": "staff"}): "no group 'kin'",
        api.delete("/embed/groups/family/apps/ada/nope"): "ada has no app 'nope'",
        api.delete("/embed/groups/kin/apps/ada/shop"): "no group 'kin'",
    }.items():
        assert missing.status_code == 404 and reason in error(missing)

    # One role, then every one; nothing shared is answered the same.
    assert api.delete("/embed/groups/family/apps/ada/shop?role=").status_code == 204
    assert api.get("/embed/groups/family").json()["apps"] == []
    shared(api, "owner")
    shared(api)
    assert api.delete("/embed/groups/family/apps/ada/shop?role=owner").status_code == 204
    assert api.get("/embed/groups/family").json()["apps"] == [staff]
    for _ in range(2):
        assert api.delete("/embed/groups/family/apps/ada/shop").status_code == 204
    assert api.get("/embed/groups/family").json()["apps"] == []


def test_a_token_is_limited_to_a_group(api: TestClient) -> None:
    for login in ("ada", "bob"):
        person(api, login, f"{login}@example.com")
    family(api, "ada")
    made = mint(api, "ada", "Family chat", group="family")
    assert made.status_code == 201, made.text
    assert made.json()["group"] == "family" and made.json()["apps"] is None
    own = mint(api, "ada", "Own assistant").json()
    assert own["group"] is None and own["apps"] is None
    listed = api.get("/embed/people/ada/tokens").json()["tokens"]
    assert [(one["name"], one["group"], one["apps"]) for one in listed] == [
        ("embed: Own assistant", None, None),
        ("embed: Family chat", "family", None),
    ]

    elsewhere = mint(api, "bob", "Family chat", group="family")
    assert elsewhere.status_code == 409
    assert error(elsewhere) == "bob isn't a member of family: add them to it first."
    elsewhere = mint(api, "ada", "Family chat", group="kin")
    assert elsewhere.status_code == 409
    assert error(elsewhere) == "There is no group 'kin' here: make it first."
    both = mint(api, "ada", "Family chat", group="family", apps=[{"app": "ada/shop"}])
    assert both.status_code == 400
    assert error(both) == (
        "A token is limited to apps or to a group, never both: send one of them."
    )
    # Minted again, it replaces the one of its name.
    again = mint(api, "ada", "Family chat", group="family").json()
    assert again["revoked"] == [{"id": made.json()["id"], "name": "embed: Family chat"}]
    # Leaving the group takes its tokens.
    api.delete("/embed/groups/family/members/ada")
    assert [one["name"] for one in api.get("/embed/people/ada/tokens").json()["tokens"]] == [
        "embed: Own assistant"
    ]


def test_a_group_is_deleted_with_its_tokens(embedded: Starlette, api: TestClient) -> None:
    person(api, "ada", "ada@example.com", "build")
    embedded.state.apps.import_folder(APPS / "stock", "ada", "shop")
    family(api, "ada")
    shared(api)
    mint(api, "ada", "Family chat", group="family")
    assert api.delete("/embed/groups/family").status_code == 204

    assert api.get("/embed/people/ada/tokens").json() == {"tokens": []}
    assert embedded.state.database.app("ada", "shop") is not None
    for answer in (
        api.get("/embed/groups/family"),
        api.delete("/embed/groups/family"),
        api.delete("/embed/groups/Family"),
    ):
        assert answer.status_code == 404
        assert "make it first" in error(answer)
    # Its name is free again.
    assert family(api, "ada").status_code == 201


def test_a_group_made_on_the_web_is_any_group(embedded: Starlette, api: TestClient) -> None:
    person(api, "ada", "ada@example.com", "build")
    person(api, "bob", "bob@example.com")
    database = embedded.state.database
    database.make_group("family", NOW, by=database.person_by_login("ada").id)
    assert family(api, "ada", "bob").status_code == 200
    assert logins(api) == ["ada", "bob"]
    # With nobody left, it goes, as it would on the web.
    assert family(api).status_code == 204
    assert api.get("/embed/groups/family").status_code == 404


def test_group_routes_need_the_secret(embedded: Starlette) -> None:
    with TestClient(embedded) as client:
        anyone = client.get("/embed/groups/family")
        right = {"Authorization": f"Bearer {EMBED_TOKEN}"}
        missing = client.get("/embed/nothing", headers=right)
        unused = client.post("/embed/groups/family", headers=right)
    assert anyone.status_code == 401
    assert missing.status_code == 404
    assert error(missing) == (
        "There is nothing at /embed/nothing: the API is under /embed/people/<login>, "
        "/embed/groups/<name> and /embed/apps/<owner>/<app>."
    )
    assert unused.status_code == 405
