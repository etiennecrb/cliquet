"""A token limited to a group, for a conversation the group reads: it works only at the
person's endpoint, and reaches there only the group's apps, with the roles the group gives,
never as their owner, through the few tools open to it. It builds apps for the group too: it
starts its person's new apps for the group, and changes and shares only those, while an app of
theirs the group has, made elsewhere, it only uses, and every other reads as missing."""

import json
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest
from starlette.applications import Starlette

from cliquet_server.app_auth import PersonAccess
from cliquet_server.app_bar import BAR
from cliquet_server.arguments import no_app
from cliquet_server.builder.errors import made_elsewhere, not_shared_yet
from cliquet_server.builder.server import NOT_A_BUILDER
from cliquet_server.callers import EndpointAuth
from cliquet_server.db import PersonInfo, Right
from cliquet_server.executor import SandboxError
from cliquet_server.me import DESCRIBE, GROUP_TOOLS, LIST, RUN, Me
from cliquet_server.token_words import group_elsewhere, group_refuses
from cliquet_server.tokens import ApiToken

from .server_helpers import APPS, NOW, app_client, member, rpc_refusal, text, texts
from .test_server_caller_owner import READ, REFUSED, WRITE
from .test_server_caller_owner import _publish as publish_owner_queries
from .test_server_groups import an_app, family, joined, person, share

STOCK = "app.stock()"
# The builder's tools open to a group's token, for a person who may build.
BUILDERS = {
    "build_app",
    "docs",
    "preview_app",
    "preview_call",
    "ask_for_data_file",
    "upload_file",
    "share_app",
    "revoke_share",
}

# Every tool of the person's endpoint, each decided for a token limited to a group: a tool
# added without a decision fails `test_every_tool_is_decided_for_a_group_token`.
ALLOWED = {
    "list_apps",
    "describe_app",
    "execute",
    "show_app",
    "screen_call",
    "ask_for_app_file",
    "upload_app_file",
    "build_app",
    "docs",
    "preview_app",
    "preview_call",
    "ask_for_data_file",
    "upload_file",
    "share_app",
    "revoke_share",
}
REFUSED_TOOLS = {
    "accept_share",
    "decline_share",
    "leave_group",
    "create_token",
    "issue_token",
    "list_tokens",
    "revoke_token",
    "create_webhook",
    "list_webhooks",
    "delete_webhook",
    "delete_app",
    # Offered to a newcomer only, who has no token yet.
    "choose_login",
}


def chat(server: Starlette) -> tuple[PersonInfo, str]:
    """etienne, who owns etienne/shop and etienne/cellar and builds, made the group family and
    shared the shop with it as staff: him, and his token limited to the group."""
    database = server.state.apps.database
    etienne = family(database)
    database.grant("etienne", Right.BUILD)
    share(server)
    return etienne, database.create_token(etienne.id, "family chat", NOW, group="family")[1]


def with_cellar(server: Starlette) -> None:
    """A second app of etienne's, which the group doesn't have."""
    server.state.apps.import_folder(APPS / "stock", "etienne", "cellar")


def at_me(
    address: str, token: str, *made: tuple[str, dict[str, Any]]
) -> list[types.CallToolResult]:
    """Call the person's endpoint's tools in turn with `token`: each answer, a refusal too."""

    async def main() -> list[types.CallToolResult]:
        async with app_client(address, "/me/mcp", token) as client:
            return [await client.call_tool(name, arguments) for name, arguments in made]

    return anyio.run(main)


def listed_tools(address: str, token: str) -> set[str]:
    """The tools the person's endpoint lists for `token`."""

    async def main() -> set[str]:
        async with app_client(address, "/me/mcp", token) as client:
            return {tool.name for tool in (await client.list_tools()).tools}

    return anyio.run(main)


def structured(answer: types.CallToolResult) -> dict[str, Any]:
    assert not answer.is_error, text(answer)
    assert isinstance(answer.structured_content, dict)
    return answer.structured_content


def test_a_group_token_reaches_the_group_s_app_and_none_of_its_holder_s_others(
    server: Starlette, address: str
) -> None:
    etienne, token = chat(server)
    with_cellar(server)
    database = server.state.apps.database
    ann = joined(database, "ann", "family", etienne.id)
    database.grant("ann", Right.BUILD)
    an_app(database, "ann", "diary")
    ann_token = database.create_token(ann.id, "family chat", NOW, group="family")[1]

    listing, stock, cellar, alone = at_me(
        address,
        token,
        (LIST, {}),
        (RUN, {"app": "etienne/shop", "code": STOCK}),
        (RUN, {"app": "etienne/cellar", "code": STOCK}),
        (DESCRIBE, {"app": "cellar"}),
    )
    # Only the group's app, as staff, with no share waiting and no console of all his apps.
    data = structured(listing)
    assert [(row["app"], row["roles"]) for row in data["apps"]] == [("etienne/shop", ["staff"])]
    assert data["waiting"] == [] and "console" not in data
    assert not stock.is_error
    # His other app reads as missing, by its whole name or alone.
    assert cellar.is_error and text(cellar) == no_app("etienne/cellar")
    assert alone.is_error and text(alone) == no_app("cellar")

    # ann, a member, reaches the shop through her token too, and none of her own apps.
    (listing,) = at_me(address, ann_token, (LIST, {}))
    assert [row["app"] for row in structured(listing)["apps"]] == ["etienne/shop"]
    # A token for everywhere still reaches all of etienne's.
    everywhere = database.create_token(etienne.id, "laptop", NOW)[1]
    (listing,) = at_me(address, everywhere, (LIST, {}))
    apps = [row["app"] for row in structured(listing)["apps"]]
    assert apps == ["etienne/cellar", "etienne/shop"]


def test_every_tool_is_decided_for_a_group_token(server: Starlette, address: str) -> None:
    etienne, token = chat(server)
    everywhere = server.state.apps.database.create_token(etienne.id, "laptop", NOW)[1]
    offered = listed_tools(address, everywhere)
    # A builder is offered every tool: each is open to a group's token or refused to it.
    assert {"build_app", "create_token", "share_app"} <= offered
    assert offered | {"choose_login"} == ALLOWED | REFUSED_TOOLS
    assert GROUP_TOOLS == ALLOWED
    assert listed_tools(address, token) == ALLOWED

    every = sorted(ALLOWED | REFUSED_TOOLS)
    answers = at_me(address, token, *((name, {}) for name in every))
    for name, answer in zip(every, answers, strict=True):
        refused = answer.is_error and texts(answer) == [group_refuses("family", name)]
        assert refused == (name in REFUSED_TOOLS), (name, texts(answer))
    assert group_refuses("family", "create_token") == (
        "This token is limited to the group family: it uses the apps the group shares, builds "
        "apps for the group and shares them with it, nothing else. create_token isn't open to "
        "it: the person calls it from an assistant with a token for everywhere."
    )


def test_a_group_token_builds_only_for_a_person_who_may_build(
    server: Starlette, address: str
) -> None:
    etienne, _ = chat(server)
    database = server.state.apps.database
    ann = joined(database, "ann", "family", etienne.id)
    token = database.create_token(ann.id, "family chat", NOW, group="family")[1]
    assert listed_tools(address, token) == ALLOWED - BUILDERS
    (refused,) = at_me(address, token, ("build_app", {"app": "chores", "code": "1"}))
    assert refused.is_error and texts(refused) == [NOT_A_BUILDER]


def test_a_group_token_holds_the_group_s_role_and_is_never_the_owner(
    server: Starlette, address: str
) -> None:
    publish_owner_queries(server)
    _, token = chat(server)
    shop = {"app": "etienne/shop"}
    described, owner, read, write = at_me(
        address,
        token,
        (DESCRIBE, shop),
        (DESCRIBE, {**shop, "role": "owner"}),
        (RUN, {**shop, "code": READ}),
        (RUN, {**shop, "code": WRITE}),
    )
    # In his own app, the token holds only staff, the group's role.
    assert (structured(described)["role"], structured(described)["roles"]) == (
        "staff",
        ["staff"],
    )
    assert owner.is_error and "owner" in text(owner)
    # And the app's code never reads it as the owner.
    assert structured(read)["result"] is False
    assert write.is_error and REFUSED in " ".join(texts(write))


def test_a_group_token_s_screens_offer_no_manage(server: Starlette) -> None:
    etienne, _ = chat(server)
    state = server.state
    me = Me(state.apps, state.registry, state.settings.base_url, state.builder)
    agent = ApiToken("family chat", "t-1", True, "family")

    async def shown(agent: ApiToken | None) -> dict[str, Any]:
        role = "staff" if agent else "owner"
        answer = await me.show_app(
            etienne, "etienne/shop", role=role, draws_screens=True, agent=agent
        )
        assert not answer.is_error, text(answer)
        assert answer.meta is not None
        return answer.meta[BAR]

    bar = anyio.run(shown, agent)
    assert bar["links"]["manage"] is None
    assert [one["name"] for one in bar["roles"]] == ["staff"]
    assert anyio.run(shown, None)["links"]["manage"] is not None


def test_a_group_token_works_at_the_person_s_endpoint_only(server: Starlette, address: str) -> None:
    _, token = chat(server)
    base = server.state.settings.base_url
    said = group_elsewhere(server.state.settings, "family")
    assert said == (
        f"This token is limited to the group family, at {base}/me/mcp only: connect an "
        f"assistant at {base}/me/mcp, or make another token at {base}/tokens, to reach the rest."
    )
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    refused = httpx.post(f"{address}/apps/etienne/shop/mcp", json={}, headers=headers)
    assert rpc_refusal(refused, 403) == said
    # The person's endpoint takes it, as its person.
    access = anyio.run(EndpointAuth(server.state.app_auth, "/me").verify_token, token)
    assert isinstance(access, PersonAccess) and access.refused is None
    assert access.person is not None and access.person.login == "etienne"
    assert access.group == "family"


def test_a_removed_member_s_group_token_is_revoked_and_refused(
    server: Starlette, address: str
) -> None:
    etienne, _ = chat(server)
    database = server.state.apps.database
    ann = joined(database, "ann", "family", etienne.id)
    token = database.create_token(ann.id, "family chat", NOW, group="family")[1]
    (stock,) = at_me(address, token, (RUN, {"app": "etienne/shop", "code": STOCK}))
    assert not stock.is_error

    assert database.remove_from_group("family", "ann", by=etienne.id)
    assert database.token_access(token, NOW) is None
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    assert httpx.post(f"{address}/me/mcp", json={}, headers=headers).status_code == 401


@pytest.mark.sandbox
@pytest.mark.slow
def started_for_family(address: str, token: str) -> None:
    """etienne/chores, an app without roles the token started for the group and published."""
    code = 'builder.create()\nbuilder.publish("First version")["app"]'
    (made,) = at_me(address, token, ("build_app", {"app": "chores", "code": code}))
    assert not made.is_error, texts(made)


def test_a_group_token_s_overview_names_none_of_the_app_s_people(
    server: Starlette, address: str
) -> None:
    etienne, token = chat(server)
    database = server.state.apps.database
    started_for_family(address, token)
    # Its owner shares it with sam too, and it waits for zoe's email.
    member(database, person(database, "sam"), "etienne", "chores", "-")
    database.share("etienne", "chores", "zoe@example.com", "-", NOW)
    laptop = database.create_token(etienne.id, "laptop", NOW)[1]
    people = {
        "app": "chores",
        "code": '[builder.overview().get(k) for k in ("members", "waiting")]',
    }

    (grouped,) = at_me(address, token, ("build_app", people))
    (whole,) = at_me(address, laptop, ("build_app", people))

    # The whole group reads the conversation: no login, no email of the app's people.
    assert not grouped.is_error, texts(grouped)
    assert json.loads(texts(grouped)[0]) == [None, None]
    # Any other token sees them all.
    assert json.loads(texts(whole)[0]) == [[{"login": "sam"}], [{"email": "zoe@example.com"}]]


def test_a_group_token_s_list_keeps_why_an_app_can_t_start(
    server: Starlette, address: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    _, token = chat(server)
    apps = server.state.apps
    # Started for the group and published, but not shared with it, and its start failed.
    apps.database.create_app("etienne", "chores", NOW, made_for_group="family")
    apps.database.mark_published("etienne", "chores", NOW)

    def failed(login: str, name: str) -> SandboxError | None:
        return SandboxError("the sandbox is away") if name == "chores" else None

    monkeypatch.setattr(apps, "failed", failed)
    (listing,) = at_me(address, token, (LIST, {}))

    rows = {row["app"]: row for row in structured(listing)["apps"]}
    assert rows["etienne/chores"]["problem"] == "It can't be started: the sandbox is away"


def test_a_group_token_builds_for_the_group_only(server: Starlette, address: str) -> None:
    etienne, token = chat(server)
    with_cellar(server)
    database = server.state.apps.database
    joined(database, "ann", "family", etienne.id)
    database.grant("ann", Right.BUILD)
    server.state.apps.import_folder(APPS / "stock", "ann", "notes")
    database.share_with_group("ann", "notes", "family", "staff", NOW)
    missing = (
        "You have no app named {} for the group family. Call list_apps to see the group's "
        "apps, or start one for it with build_app and builder.create()."
    )
    taken = (
        "The name cellar can't be used for an app of the group family. Call list_apps to see "
        "the group's apps, or choose another name."
    )

    answers = at_me(
        address,
        token,
        ("build_app", {"app": "chores", "code": 'builder.create()["app"]'}),
        ("build_app", {"app": "chores", "code": "builder.overview()"}),
        ("build_app", {"app": "shop", "code": 'builder.overview()["app"]'}),
        ("preview_app", {"app": "shop"}),
        ("ask_for_data_file", {"app": "etienne/shop", "path": "data/stock.csv"}),
        ("build_app", {"app": "cellar", "code": "builder.overview()"}),
        ("build_app", {"app": "cellar", "code": "builder.create()"}),
        ("preview_app", {"app": "etienne/cellar"}),
        ("ask_for_data_file", {"app": "cellar", "path": "data/stock.csv"}),
        ("preview_app", {"app": "garden"}),
        ("ask_for_data_file", {"app": "garden", "path": "data/stock.csv"}),
        ("build_app", {"app": "ann/notes", "code": "builder.overview()"}),
        (LIST, {}),
    )
    made, chores, shop, previewed_shop, asked_shop, cellar, create_cellar = answers[:7]
    previewed, asked, *nowhere, theirs, listing = answers[7:]
    # A new app is started for the group, owned by etienne, and stays buildable with the token.
    assert not made.is_error and texts(made)[0] == '"chores"'
    assert [one.name for one in database.built_for_group("etienne", "family")] == ["chores"]
    assert not chores.is_error
    assert "isn't shared with the group family yet" in texts(chores)[0]
    # His app the group has, made elsewhere, it only uses: never as missing, since the group
    # has it.
    for refused in (shop, previewed_shop, asked_shop):
        assert refused.is_error and texts(refused) == [made_elsewhere("etienne/shop", "family")]
    # His other app reads as missing, in the same words as a name none of his apps has, to
    # every builder's tool that needs an app. build_app, which may start one, says only that
    # its name can't be used.
    for refused in (previewed, asked):
        assert refused.is_error and texts(refused) == [missing.format("cellar")]
    for refused in nowhere:
        assert refused.is_error and texts(refused) == [missing.format("garden")]
    for refused in (cellar, create_cellar):
        assert refused.is_error and texts(refused) == [taken]
    # Another member's app the group has is theirs to build, not his.
    assert theirs.is_error and texts(theirs)[0].startswith("Only ann builds ann/notes.")
    # The list holds the group's apps and his draft for it, and none of his others.
    rows = {row["app"]: row for row in structured(listing)["apps"]}
    assert sorted(rows) == ["ann/notes", "etienne/chores", "etienne/shop"]
    assert rows["etienne/chores"]["published"] is False
    # The shop it only uses, with the group's role: nothing of its draft is said.
    assert rows["etienne/shop"]["roles"] == ["staff"]
    assert "published" not in rows["etienne/shop"] and "changed" not in rows["etienne/shop"]

    # Published, it is his to build still, and the group doesn't have it: the list says so.
    published, listing, described = at_me(
        address,
        token,
        ("build_app", {"app": "chores", "code": 'builder.publish("First version")'}),
        (LIST, {}),
        (DESCRIBE, {"app": "etienne/chores"}),
    )
    assert not published.is_error, texts(published)
    rows = {row["app"]: row for row in structured(listing)["apps"]}
    assert rows["etienne/chores"]["problem"] == not_shared_yet("chores", "family", True)
    assert rows["etienne/chores"]["roles"] == []
    assert described.is_error and text(described) == no_app("etienne/chores")

    # The token shares it with its group, as it started it there: the group then has it.
    shared, described = at_me(
        address,
        token,
        ("share_app", {"app": "chores", "group": "family"}),
        (DESCRIBE, {"app": "etienne/chores"}),
    )
    assert not shared.is_error, texts(shared)
    assert not described.is_error, texts(described)
