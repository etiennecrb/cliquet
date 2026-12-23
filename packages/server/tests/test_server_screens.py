import json
import re
import subprocess
from pathlib import Path
from typing import Any

from starlette.testclient import TestClient

from cliquet import views
from cliquet.host import host_page
from cliquet.mcp_server import AppServer
from cliquet_server.app import create_app
from cliquet_server.db import PersonInfo
from cliquet_server.executor import LocalExecutor
from cliquet_server.pages import TEMPLATES
from cliquet_server.settings import Settings

from .server_helpers import (
    APPS,
    ERROR_ID,
    NOW,
    a_shop_member,
    act_as,
    example_code,
    member,
    signed_in,
    template_code,
)


def git(folder: Path, *args: str) -> str:
    return subprocess.run(
        ["git", *args], cwd=folder, capture_output=True, text=True, check=True
    ).stdout


def bar_in(page: str) -> dict[str, Any] | None:
    """The app's bar a screen's host page hands the renderer, or None for a screen alone."""
    found = re.search(r"^const bar = (.+);$", page, re.MULTILINE)
    assert found is not None
    return json.loads(found[1])


def test_a_role_s_page_is_its_screen_which_draws_the_app_s_bar(server) -> None:
    with signed_in(server) as client:
        response = client.get("/apps/etienne/shop/staff")
        screen = client.get("/apps/etienne/shop/staff/screen?view=till&width=full&embed&bar")
    assert response.status_code == 200
    # The first view opens first, in a frame that asks for the app's bar: the page has no
    # header, no tabs and no inbox form of its own.
    frame = 'data-src="/apps/etienne/shop/staff/screen?view=till&width=full&embed&bar"'
    assert frame in response.text
    assert 'class="app-page app-fill"' in response.text
    assert '<a class="tab"' not in response.text and "<header" not in response.text
    assert "inbox-form" not in response.text
    # The page shows, along the top of its window, that a click on the screen works, and opens
    # the dialog the bar's menu asks for.
    assert '"progress progress-primary working-bar"' in response.text
    assert '<dialog id="connect"' in response.text

    bar = bar_in(screen.text)
    assert screen.text == host_page(bar=bar)
    assert bar is not None
    assert bar["host"] == "browser" and bar["role"] == "staff" and bar["title"] == "Shop"
    assert [view["name"] for view in bar["views"]] == ["till", "shelves", "delivery"]
    # Its links are the site's own paths, which the page opens in place.
    assert bar["links"] == {
        "page": "/apps/etienne/shop/staff",
        "manage": "/manage/etienne/shop",
        "inbox": None,
        "roles": {"owner": "/apps/etienne/shop/owner", "staff": "/apps/etienne/shop/staff"},
    }


def test_a_tab_reads_as_the_view_s_title_in_the_order_the_views_are_written(server) -> None:
    code = example_code()
    plain = '@shop.view(roles=["owner", "staff"])\ndef shelves('
    titled = '@shop.view(roles=["owner", "staff"], title="En rayon")\ndef shelves('
    source = code["app.py"].decode()
    assert plain in source
    code["app.py"] = source.replace(plain, titled).encode()
    server.state.apps.publish("etienne", "shop", code, note="a title")

    with signed_in(server) as client:
        screen = client.get("/apps/etienne/shop/staff/screen?view=shelves&embed&bar").text
        opened = client.get("/apps/etienne/shop/staff?view=shelves").text
        manage = client.get("/manage/etienne/shop/views?role=staff&view=shelves").text

    # A view without a title reads as its name, and the tabs follow app.py's order. The
    # address still names the view by its function.
    bar = bar_in(screen)
    assert bar is not None
    assert bar["views"] == [
        {"name": "till", "label": "Till"},
        {"name": "shelves", "label": "En rayon"},
        {"name": "delivery", "label": "Delivery"},
    ]
    assert "<title>Shop - En rayon</title>" in opened and 'title="En rayon"' in opened
    assert "screen?view=shelves&width=full&embed&bar" in opened
    assert 'aria-current="page">En rayon</a>' in manage and "Shelves" not in manage


def test_the_screen_is_the_sdk_s_host_page(server) -> None:
    # Without `bar`, as the console's Screens tab frames it, the screen alone.
    with signed_in(server) as client:
        response = client.get("/apps/etienne/shop/staff/screen?view=shelves&embed")
    assert response.status_code == 200
    assert response.text == host_page()


def test_rpc_lists_and_calls_as_person(server) -> None:
    with signed_in(server) as client:
        listed = client.post("/apps/etienne/shop/staff/rpc", json={"method": "tools/list"}).json()
        names = {tool["name"] for tool in listed["tools"]}
        assert {"shelves", "screen_call"} <= names
        assert "takings" not in names
        shown = client.post(
            "/apps/etienne/shop/staff/rpc",
            json={"method": "tools/call", "params": {"name": "shelves", "arguments": {}}},
        ).json()
        assert "structuredContent" in shown
        done = client.post(
            "/apps/etienne/shop/staff/rpc",
            json={
                "method": "tools/call",
                "params": {
                    "name": "screen_call",
                    "arguments": {
                        "kind": "action",
                        "name": "record_sale",
                        "arguments": {"sku": "TEA-SEN", "quantity": 2, "receipt": "R-0400"},
                    },
                },
            },
        ).json()
        assert not done.get("isError")
    folder = server.state.apps.repo("etienne", "shop").folder
    assert git(folder, "log", "-1", "--format=%an").strip() == "etienne"


def test_rpc_reads_the_renderer(server) -> None:
    with signed_in(server) as client:
        tools = client.post("/apps/etienne/shop/staff/rpc", json={"method": "tools/list"}).json()[
            "tools"
        ]
        uri = next(
            tool["_meta"]["ui"]["resourceUri"] for tool in tools if tool["name"] == "shelves"
        )
        page = client.post(
            "/apps/etienne/shop/staff/rpc",
            json={"method": "resources/read", "params": {"uri": uri}},
        ).json()["contents"][0]
    assert page["mimeType"] == "text/html;profile=mcp-app"
    # Cliquet's own page, which loads nothing from the network.
    assert page["text"] == views.renderer_html()
    assert "<script src" not in page["text"] and "<link" not in page["text"]


def test_a_fault_in_a_member_s_call_reads_cliquet_s_fixed_words(server, monkeypatch) -> None:
    # A fault around the app's code, met in answering a screen's call: a member reads
    # Cliquet's fixed words and an id, never the exception's text. The owner reads the text,
    # there and under that id in the app's console.
    def broken(self, uri: str):
        raise RuntimeError(f"no resource at {uri}")

    monkeypatch.setattr(AppServer, "read_resource", broken)
    asked_for = {"method": "resources/read", "params": {"uri": "ui://secret"}}
    sam = a_shop_member(server, "staff")
    with TestClient(server) as client:
        act_as(server, client, sam)
        asked = client.post("/apps/etienne/shop/staff/rpc", json=asked_for)
    assert asked.status_code == 500
    told = re.fullmatch(
        rf"Cliquet couldn't answer this call\. Error ({ERROR_ID}) has the details: the app's "
        r"owner can read it in the app's console\.",
        asked.json()["error"],
    )
    assert told is not None and "secret" not in told.group(0)
    error = server.state.apps.database.error("etienne", "shop", told.group(1), NOW)
    assert error is not None and error.text.startswith("RuntimeError: no resource at ui://secret")
    assert (error.caller, error.role, error.tool) == ("sam", "staff", "resources/read")
    with signed_in(server) as client:
        own = client.post("/apps/etienne/shop/staff/rpc", json=asked_for).json()
    assert own["error"] == "RuntimeError: no resource at ui://secret"


def test_a_call_of_the_wrong_shape_is_refused_and_kept_nowhere(server) -> None:
    # A call a member can send at will is refused in Cliquet's words, and fills no error log.
    sam = a_shop_member(server, "staff")
    wrong = [
        ({"method": "tools/call", "params": {"arguments": {}}}, "a tools/call names its tool"),
        ({"method": "tools/call", "params": "x"}, "a screen's call names its method"),
        ({"method": "resources/read", "params": {}}, "a resources/read names its"),
        ({"method": "prompts/list"}, "Cliquet doesn't handle prompts/list"),
    ]
    with TestClient(server) as client:
        act_as(server, client, sam)
        for body, said in wrong:
            asked = client.post("/apps/etienne/shop/staff/rpc", json=body)
            assert asked.status_code == 400, body
            assert asked.json()["error"].startswith(said)
    assert server.state.apps.database.errors("etienne", "shop", NOW) == []


def test_a_call_that_isn_t_a_json_object_is_refused(server) -> None:
    # A body that isn't JSON, or JSON that isn't an object, is refused in Cliquet's words: also
    # one nested so deep that it can't be read.
    headers = {"content-type": "application/json"}
    with signed_in(server) as client:
        broken = client.post("/apps/etienne/shop/staff/rpc", content=b"{", headers=headers)
        listed = client.post("/apps/etienne/shop/staff/rpc", json=["tools/list"])
        deep = b"[" * 50_000
        nested = client.post("/apps/etienne/shop/staff/rpc", content=deep, headers=headers)
    for asked in (broken, listed, nested):
        assert asked.status_code == 400
        assert asked.json()["error"].startswith("a screen's call is a JSON object")


def test_an_unknown_role_or_view(server) -> None:
    with signed_in(server) as client:
        role = client.get("/apps/etienne/shop/boss")
        view = client.get("/apps/etienne/shop/staff?view=nope")
        rpc = client.post("/apps/etienne/shop/boss/rpc", json={"method": "tools/list"})
    assert role.status_code == 404
    assert "owner, staff" in role.text
    assert view.status_code == 404
    assert rpc.status_code == 404
    assert rpc.json()["error"]


def test_an_app_without_views_shows_its_tools(server, tmp_path: Path) -> None:
    code = template_code(tmp_path / "list")
    server.state.apps.database.create_app("etienne", "list", NOW)
    server.state.apps.publish("etienne", "list", code, note="test", data={})
    with signed_in(server) as client:
        text = client.get("/apps/etienne/list/-").text
    assert "has no screen" in text
    assert "/apps/etienne/list/mcp" in text
    # No screen draws the app's bar: a line names the app, with a link to manage it.
    assert '<header class="app-line">' in text and "<iframe" not in text
    assert 'href="/manage/etienne/list">Manage</a>' in text
    # It says what to send an assistant, which lists the app's tools: the page doesn't.
    assert 'data-copy="Open List on Cliquet."' in text
    assert "add_item" not in text


def test_the_app_s_page_still_answers(server) -> None:
    with signed_in(server) as client:
        response = client.get("/apps/etienne/shop")
    assert response.url.path == "/apps/etienne/shop/owner"
    assert "Use Shop from your AI assistant" in response.text


def a_member(server) -> PersonInfo:
    """Sam, who may use etienne/shop as staff."""
    database = server.state.apps.database
    person = database.person_for(
        "https://example.eu.auth0.com/", "auth0|sam", "sam@example.com", "sam", NOW
    )
    return member(database, person, "etienne", "shop", "staff")


def test_an_app_opens_on_the_person_s_role(server, tmp_path: Path) -> None:
    person = a_member(server)
    code = template_code(tmp_path / "list")
    server.state.apps.database.create_app("etienne", "list", NOW)
    server.state.apps.publish("etienne", "list", code, note="test", data={})

    with signed_in(server) as client:
        owner = client.get("/apps/etienne/shop", follow_redirects=False)
        roleless = client.get("/apps/etienne/list", follow_redirects=False)
    with TestClient(server) as client:
        act_as(server, client, person)
        member = client.get("/apps/etienne/shop", follow_redirects=False)

    assert owner.status_code == 303
    assert owner.headers["location"] == "/apps/etienne/shop/owner"
    assert member.status_code == 303
    assert member.headers["location"] == "/apps/etienne/shop/staff"
    assert roleless.headers["location"] == "/apps/etienne/list/-"


def test_a_member_sees_both_mcp_addresses(server) -> None:
    person = a_member(server)
    address = "http://127.0.0.1:8800/me/mcp"
    agent = "http://127.0.0.1:8800/apps/etienne/shop/mcp"

    with TestClient(server) as client:
        act_as(server, client, person)
        text = client.get("/apps/etienne/shop/staff").text
        bar = bar_in(client.get("/apps/etienne/shop/staff/screen?view=till&bar").text)
    with signed_in(server) as client:
        owner = bar_in(client.get("/apps/etienne/shop/owner/screen?view=till&bar").text)

    # The address and how to add it are in a dialog, opened from the app's bar.
    assert '<dialog id="connect"' in text
    assert "Use Shop from your AI assistant" in text
    # First what to send an assistant, which opens the app by name, as staff.
    assert "It works as you, with the role staff" in text
    assert 'data-copy="Open Shop on Cliquet."' in text
    # Then, step by step, the person's own endpoint for their assistant, and how to add it.
    assert ">Step by step<" in text
    assert "Not connected yet? Add Cliquet once, at your own address." in text
    assert f'data-copy="{address}"' in text
    # On the server's own machine, under the development login, a coding agent there connects
    # with the development token: an assistant in the cloud can't reach the address. This
    # server isn't one that `start` serves, which `cliquet-server mcp` would reach.
    assert "Run this command in a terminal:" in text
    assert (
        f"claude mcp add --transport http cliquet {address} "
        "--header &#34;Authorization: Bearer dev&#34;"
    ) in text
    assert "Add these lines to ~/.codex/config.toml:" in text
    assert f"[mcp_servers.cliquet]\nurl = &#34;{address}&#34;\n" in text
    assert "cliquet-server mcp" not in text
    assert "an assistant in the cloud" in text
    assert "Add custom connector" not in text and "client-tabs" not in text
    # The app's own address, for an agent that runs on its own, with a token for it.
    assert ">For an agent that runs on its own<" in text
    assert f'data-copy="{agent}"' in text
    assert 'href="/tokens?app=etienne/shop"' in text
    assert "/owner/mcp" not in text and "/staff/mcp" not in text
    # No list of tools or rules: the assistant lists them. A member sees nothing of the
    # owner's.
    assert "record_receipt" not in text and "set_price" not in text
    assert "/manage/etienne/shop" not in text
    # The bar's menu: a member with one role has no other to switch to, and doesn't manage
    # the app; the owner may switch role, and manage it.
    assert bar is not None and owner is not None
    assert bar["links"]["roles"] == {"staff": "/apps/etienne/shop/staff"}
    assert bar["links"]["manage"] is None
    assert owner["links"]["roles"]["staff"] == "/apps/etienne/shop/staff"
    assert owner["links"]["manage"] == "/manage/etienne/shop"


def test_the_connection_dialog_follows_the_website_s_panel() -> None:
    me = "https://app.cliquet.dev/me/mcp"
    agent = "https://app.cliquet.dev/apps/etienne/shop/mcp"
    text = (
        TEMPLATES.env.get_template("connect_dialog.html")
        .render(
            title="Shop",
            role="staff",
            me_address=me,
            app_address=agent,
            token_link="/tokens?app=etienne/shop",
            local_agents=None,
        )
        .strip()
    )

    assert text.startswith('<dialog id="connect"') and 'aria-labelledby="connect-title"' in text
    assert 'id="connect-title">Use Shop from your AI assistant</h2>' in text
    assert "It works as you, with the role staff, and every change follows" in text
    assert 'data-copy="Open Shop on Cliquet."' in text
    # Step by step, open: the person's address, then one tab per assistant, Claude's checked.
    assert '<details class="fold" open>' in text and ">Step by step<" in text
    assert f'data-copy="{me}"' in text
    tabs = re.findall(r'name="clients" value="(\w+)"', text)
    assert tabs == ["claude", "chatgpt", "gemini", "other"]
    assert 'value="claude" checked>' in text and text.count(" checked>") == 1
    for label in ("Claude", "ChatGPT", "Gemini", "Other apps"):
        assert f"</svg>{label}</label>" in text
    assert "Name it <code>cliquet.dev</code>, paste the address above" in text
    # Under Other apps, the commands that add the person's address to a coding agent, each
    # with its Copy button and how to sign in.
    commands = re.findall(r'id="(client-command-\d)"[^>]*>([^<]*)</code>', text)
    assert commands == [
        ("client-command-1", f"claude mcp add --transport http --scope user cliquet {me}"),
        ("client-command-2", f"opencode mcp add cliquet --global --url {me}"),
    ]
    for _, command in commands:
        assert f'data-copy="{command}" aria-controls="' in text
    assert "Then run /mcp in Claude Code, and choose cliquet to sign in." in text
    assert "Then run opencode mcp auth cliquet to sign in." in text
    # Folded, the app's own address for an agent that runs on its own, with a token for it.
    assert '<details class="fold">' in text and ">For an agent that runs on its own<" in text
    assert f'data-copy="{agent}"' in text
    token = '<a class="link" href="/tokens?app=etienne/shop">a token for Shop</a>'
    assert f"{token}: it reaches nothing else." in text


def test_a_server_that_start_serves_connects_coding_agents_through_the_bridge(
    settings: Settings, executor: LocalExecutor
) -> None:
    server = create_app(settings, executor=executor, clock=lambda: NOW, first_try=True)
    server.state.apps.import_folder(APPS / "stock", "etienne", "shop", email="etienne@example.com")
    with signed_in(server) as client:
        pages = [client.get("/apps/etienne/shop/owner").text, client.get("/assistants").text]
    bridge = (
        "-- uvx --refresh --from &#34;git+https://github.com/etiennecrb/cliquet#subdirectory=packages/server"
        "&#34; cliquet-server mcp"
    )
    for text in pages:
        # `cliquet-server mcp` reaches this server, and starts it when it doesn't run.
        assert "Run this command in a terminal:" in text
        assert f"claude mcp add cliquet {bridge}" in text
        assert f"codex mcp add cliquet {bridge}" in text
        assert "--port" not in text
        assert "Bearer dev" not in text and "config.toml" not in text


def test_the_hosted_screen_ignores_driver(server) -> None:
    with signed_in(server) as client:
        response = client.get("/apps/etienne/shop/staff/screen?view=till&shot&driver")
    assert response.status_code == 200
    assert "allow-same-origin" not in response.text


def test_rpc_refuses_another_origin(server) -> None:
    rpc = "/apps/etienne/shop/staff/rpc"
    listing = '{"method": "tools/list"}'
    with signed_in(server) as client:
        elsewhere = client.post(
            rpc,
            content=listing,
            headers={"content-type": "application/json", "origin": "https://evil.example"},
        )
        plain = client.post(rpc, content=listing, headers={"content-type": "text/plain"})
        own = client.post(
            rpc,
            content=listing,
            headers={"content-type": "application/json", "origin": "http://127.0.0.1:8800"},
        )
        same_address = client.post(
            rpc,
            content=listing,
            headers={"content-type": "application/json", "origin": "http://testserver"},
        )
        no_origin = client.post(rpc, json={"method": "tools/list"})
    assert elsewhere.status_code == 403
    assert elsewhere.json()["error"]
    assert plain.status_code == 403
    assert plain.json()["error"]
    assert own.status_code == 200
    assert "tools" in own.json()
    assert same_address.status_code == 200
    assert no_origin.status_code == 200
