"""The bar an app's screens wear: what the server says it holds, for each person and role, and
how it reaches an assistant, in the `_meta` of a view's result, which the model never reads."""

import json
from pathlib import Path
from typing import Any

import anyio
import pytest
from starlette.applications import Starlette

from cliquet.icons import drawings
from cliquet.vocabulary import renderer_file
from cliquet_server.app_bar import BAR, MENU_ICONS, app_bar
from cliquet_server.me import SCREEN, SHOW
from cliquet_server.me import server as me_server_module

from .server_helpers import a_shop_member, app_client, app_token, call, text, tools
from .test_server_inbox_page import DESK as DESK_CODE
from .test_server_inbox_page import HEADER, person
from .test_server_protocol_versions import DRAWS

SHOP = "http://127.0.0.1:8800/apps/etienne/shop"
DESK = "http://127.0.0.1:8800/apps/etienne/desk"
# The desk of the inbox page's tests, with a view for every role.
VIEWS = '''

@desk.view(roles=["clerk", "member", "intake", "reader"])
def log(ctx: QueryContext) -> Screen:
    """The statuses logged."""
    return Screen("<p>{{ logged }}</p>", logged=", ".join(statuses(ctx)))
'''


def bar_of(answer: Any) -> dict[str, Any]:
    """The bar a view's answer carries, after checking the model reads nothing of it."""
    assert not answer.is_error, text(answer)
    assert answer.meta is not None
    bar = answer.meta[BAR]
    shown = json.dumps([part.model_dump() for part in answer.content])
    assert BAR not in shown and "first_view" not in shown
    assert BAR not in json.dumps(answer.structured_content)
    return bar


def test_a_member_s_bar_has_their_role_its_views_and_no_manage(server: Starlette) -> None:
    a_shop_member(server, "staff")
    answer = call(server, "sam", SHOW, {"app": "etienne/shop"}, draws=True)
    assert bar_of(answer) == {
        "host": "assistant",
        "title": "Shop",
        "letter": "S",
        "accent": "#0f766e",
        "icon": None,
        "drawings": {name: drawings()[name] for name in MENU_ICONS},
        "role": "staff",
        "roles": [{"name": "staff", "first_view": "till"}],
        "views": [
            {"name": "till", "label": "Till"},
            {"name": "shelves", "label": "Shelves"},
            {"name": "delivery", "label": "Delivery"},
        ],
        "links": {
            "page": f"{SHOP}/staff",
            "manage": None,
            "inbox": None,
            "roles": {"staff": f"{SHOP}/staff"},
        },
        "inbox_adds": False,
    }


def test_the_owner_switches_role_by_a_screen_s_call_of_a_view(server: Starlette) -> None:
    shop = {"app": "etienne/shop", "role": "owner"}
    owner = bar_of(call(server, "etienne", SHOW, shop, draws=True))
    assert owner["roles"] == [
        {"name": "owner", "first_view": "till"},
        {"name": "staff", "first_view": "till"},
    ]
    assert [view["name"] for view in owner["views"]] == [
        "till",
        "shelves",
        "delivery",
        "takings",
        "catalogue",
    ]
    assert owner["links"]["manage"] == "http://127.0.0.1:8800/manage/etienne/shop"
    assert owner["links"]["roles"] == {"owner": f"{SHOP}/owner", "staff": f"{SHOP}/staff"}

    # The bar's role switch: the other role's first view, as that role. The screen's later
    # calls name the new role, and so does its bar.
    switched = {**shop, "role": "staff", "kind": "view", "name": "till"}
    answer = call(server, "etienne", SCREEN, switched, draws=True)
    assert answer.structured_content["relay"]["fixed"] == {"app": "etienne/shop", "role": "staff"}
    staff = bar_of(answer)
    assert staff["role"] == "staff"
    assert staff["links"]["page"] == f"{SHOP}/staff"
    assert [view["name"] for view in staff["views"]] == ["till", "shelves", "delivery"]

    # A query's answer is the app's own data: no bar.
    query = call(server, "etienne", SCREEN, {**shop, "kind": "query", "name": "stock"})
    assert not query.is_error and not query.meta
    # Nor does a client that draws no screen get one: it has no screen to wear it.
    assert not call(server, "etienne", SHOW, shop).meta


def test_the_app_s_own_address_sends_the_bar_for_the_token_s_one_role(
    server: Starlette, address: str
) -> None:
    owner = app_token(server, "owner")
    staff = app_token(server, "staff", person=a_shop_member(server, "staff"))
    shop = "/apps/etienne/shop/mcp"
    view = {"kind": "view", "name": "shelves", "arguments": {}}
    query = {"kind": "query", "name": "stock", "arguments": {}}

    async def scenario() -> tuple[dict[str, Any], dict[str, Any], Any, dict[str, Any]]:
        async with app_client(address, shop, owner, extensions=[DRAWS]) as client:
            by_tool = bar_of(await client.call_tool("till"))
            by_screen = bar_of(await client.call_tool(SCREEN, view))
            asked = await client.call_tool(SCREEN, query)
        async with app_client(address, shop, staff, extensions=[DRAWS]) as client:
            return by_tool, by_screen, asked, bar_of(await client.call_tool("till"))

    by_tool, by_screen, asked, as_staff = anyio.run(scenario)
    # The owner's token is limited to one of the roles they hold: the bar offers no other,
    # since the address's `screen_call` takes no role. Manage is theirs.
    assert by_tool == by_screen
    assert (by_tool["host"], by_tool["role"]) == ("assistant", "owner")
    assert by_tool["roles"] == [{"name": "owner", "first_view": "till"}]
    assert by_tool["links"] == {
        "page": f"{SHOP}/owner",
        "manage": "http://127.0.0.1:8800/manage/etienne/shop",
        "inbox": None,
        "roles": {"owner": f"{SHOP}/owner"},
    }
    # A query's answer is the app's own data: no bar.
    assert not asked.is_error and BAR not in (asked.meta or {})
    assert as_staff["roles"] == [{"name": "staff", "first_view": "till"}]
    assert as_staff["links"]["manage"] is None
    assert [one["name"] for one in as_staff["views"]] == ["till", "shelves", "delivery"]


def test_the_bar_sends_the_drawings_of_the_icons_the_renderer_draws() -> None:
    drawn = renderer_file("screen.js")
    assert all(f'"{name}"' in drawn for name in MENU_ICONS)


def test_the_bar_reaches_a_client_in_the_result_s_meta(
    server: Starlette, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(me_server_module, "draws_screens", lambda: True)
    (answer,) = tools(server, (SHOW, {"app": "etienne/shop", "role": "owner"}))
    assert bar_of(answer)["host"] == "assistant"


NOTES = (
    HEADER
    + '''\
"""Notes, with no roles."""

from cliquet import App, QueryContext, Screen

notes = App("notes", files=["notes.txt"])


@notes.view()
def board(ctx: QueryContext) -> Screen:
    """The notes."""
    return Screen("<p>Notes</p>")
'''
)


def test_an_app_without_roles_has_its_one_role_named_dash(
    server: Starlette, tmp_path: Path
) -> None:
    folder = tmp_path / "notes"
    (folder / "data").mkdir(parents=True)
    (folder / "app.py").write_text(NOTES)
    (folder / "data" / "notes.txt").write_text("")
    server.state.apps.import_folder(folder, "etienne", "notes")
    found = bar_of(call(server, "etienne", SHOW, {"app": "etienne/notes"}, draws=True))
    notes = "http://127.0.0.1:8800/apps/etienne/notes"
    assert (found["role"], found["roles"]) == ("-", [{"name": "-", "first_view": "board"}])
    assert found["links"] == {
        "page": f"{notes}/-",
        "manage": "http://127.0.0.1:8800/manage/etienne/notes",
        "inbox": None,
        "roles": {"-": f"{notes}/-"},
    }


@pytest.fixture
def desk(server: Starlette, tmp_path: Path) -> Starlette:
    """The server, with etienne's desk, whose clerks and members add notes and the intake team
    handles them, each role with a view."""
    folder = tmp_path / "desk"
    (folder / "data").mkdir(parents=True)
    code = DESK_CODE.replace("Refused\n", "Refused, Screen\n") + VIEWS
    (folder / "app.py").write_text(code)
    (folder / "data" / "log.json").write_text('{"statuses": []}')
    server.state.apps.import_folder(folder, "etienne", "desk")
    return server


@pytest.mark.parametrize(
    ("role", "inbox", "adds"),
    [
        ("clerk", True, True),
        ("member", True, True),
        ("intake", True, False),
        ("reader", False, False),
    ],
)
def test_the_inbox_link_is_for_a_role_that_adds_or_handles_items(
    desk: Starlette, role: str, inbox: bool, adds: bool
) -> None:
    who = person(desk, "ida", role)

    async def bar() -> dict[str, Any]:
        opened = await desk.state.registry.open_for(who, "etienne", "desk", role)
        base = desk.state.settings.base_url
        return app_bar("browser", base, who, opened.live.info, opened.server, role, opened.held)

    found = anyio.run(bar)
    assert found["host"] == "browser"
    assert found["links"]["inbox"] == (f"{DESK}/{role}/inbox" if inbox else None)
    # The intake team only handles items: its inbox page has no form to add one.
    assert found["inbox_adds"] is adds
    assert found["roles"] == [{"name": role, "first_view": "log"}]
