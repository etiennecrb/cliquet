"""A server with no web sign-in, `none` or `embed`: it has no console and no app pages, so each
of their addresses answers how the server is used, and nothing sends anyone to sign in."""

import base64
import contextlib
import json
import os
import re
import shutil
import sys
import threading
from collections.abc import AsyncGenerator, Iterator
from contextlib import closing
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import mcp_types as types
import pytest
from mcp import Client
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet import screenshot
from cliquet.mcp_server import NO_UPLOAD_PAGE
from cliquet.tools import ASK_FOR_FILE
from cliquet_server import cli, serving
from cliquet_server.app import create_app
from cliquet_server.builder.core import Builder
from cliquet_server.builder.describing import SHOW_MCP_ADDRESSES
from cliquet_server.builder.docs import GUIDES
from cliquet_server.builder.panel import NOWHERE_TO_UPLOAD, file_panel_html
from cliquet_server.db import Database, TokenLimit
from cliquet_server.embed import WRONG_SECRET
from cliquet_server.executor import LocalExecutor
from cliquet_server.me import ASK_FILE, DESCRIBE, LIST, RUN, SCREEN, SHOW, UPLOAD_FILE
from cliquet_server.repos import AppRepo
from cliquet_server.sandbox_time import SandboxTime
from cliquet_server.settings import Settings, has_web_sign_in, how_used
from cliquet_server.token_words import token_giver

from .server_helpers import (
    APPS,
    ERROR_ID,
    NOW,
    PANEL,
    SAID,
    SECRET_KEY,
    act_as,
    app_client,
    app_token,
    at_app,
    built,
    call,
    free_port,
    member,
    needs_browser,
    panel_host,
    program,
    publish_failing,
    published_with_icon,
    rpc_refusal,
    running,
    text,
    wait_for,
)
from .test_server_app_bar import bar_of
from .test_server_embed import EMBED_TOKEN, embed_settings, person
from .test_server_file_arguments import CSV, FILES_APP, me
from .test_server_protocol_versions import DRAWS
from .test_server_sandbox_time import Clock, spend
from .test_server_token_tools import STAFF, calls, everywhere
from .test_server_upload_panel import PATH

# How a server with `none` is used, as its one page says it.
NONE_USE = (
    "This server is used from an assistant or an agent, with an API token. It has no web pages."
)
EMBED_USE = "This server is used through the app it is embedded in. Open your apps there."

# Who gives a new token on each kind of server with no web sign-in.
NONE_GIVER = "whoever gives you your tokens"
EMBED_GIVER = "the app this server is embedded in"
BASE = "http://127.0.0.1:8800"

# The bar's links on a server with no web pages: none.
NO_LINKS = {"page": None, "manage": None, "inbox": None, "roles": {}}
# What the builder's answers give only on a server with web pages: the app's pages, the API
# tokens page and the download.
PAGE_FIELDS = {"web_url", "web_urls", "tokens_url", "download_url"}

# Every page of the console and of an app, the sign-in's too, with what each takes filled in.
PAGES = (
    "/",
    "/login",
    "/login?next=/manage/etienne/shop",
    "/signup",
    "/auth/callback?code=a-code&state=a-state",
    "/auth/choose-login",
    "/build",
    "/assistants",
    "/tokens",
    "/tokens?app=etienne/shop",
    "/groups",
    "/groups/family",
    "/account",
    "/build/shop/preview",
    "/build/shop/preview/owner",
    "/build/shop/preview/owner/screen",
    "/manage/etienne/shop",
    "/manage/etienne/shop/views",
    "/manage/etienne/shop/preview",
    "/manage/etienne/shop/sharing",
    "/manage/etienne/shop/webhooks",
    "/manage/etienne/shop/tools",
    "/manage/etienne/shop/history",
    "/manage/etienne/shop/history/0123abcd",
    "/manage/etienne/shop/errors",
    "/manage/etienne/shop/errors/e-1a2b3c4d5e6f",
    "/manage/etienne/shop/download",
    "/manage/etienne/shop/delete",
    "/manage/etienne/shop/data/stock.json",
    "/uploads/a-reference",
    "/apps/etienne/shop",
    "/apps/etienne/shop/owner",
    "/apps/etienne/shop/owner/screen?bar",
    "/apps/etienne/shop/owner/inbox",
)
# Addresses that are no page at all, which answer the same: no page to go back to.
NO_PAGES = ("/no-such-page", "/static/no-such-file.css", "/apps/etienne/shop/owner/nothing")
# Every form those pages send.
FORMS = (
    "/auth/choose-login",
    "/logout",
    "/tokens",
    "/tokens/1/revoke",
    "/groups",
    *(
        f"/groups/family/{action}"
        for action in ("accept", "decline", "leave", "invite", "remove", "manager", "delete")
    ),
    "/account/delete",
    "/account/verification-email",
    "/manage/etienne/shop/webhooks",
    "/manage/etienne/shop/webhooks/w-1/delete",
    "/manage/etienne/shop/history/0123abcd/undo",
    "/manage/etienne/shop/versions/0123abcd/restore",
    "/manage/etienne/shop/delete",
    "/manage/etienne/shop/share",
    "/manage/etienne/shop/share-group",
    "/manage/etienne/shop/groups/family/staff/remove",
    "/manage/etienne/shop/members/1/staff/remove",
    "/manage/etienne/shop/shares/ana@example.com/staff/remove",
    "/shares/etienne/shop/accept",
    "/shares/etienne/shop/decline",
    "/uploads/a-reference",
    "/apps/etienne/shop/owner/inbox",
)


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Settings for a server with no web sign-in: `CLIQUET_AUTH=none`, with a secret key, so
    that a session cookie made on it would be valid."""
    return Settings.from_env(
        {
            "CLIQUET_DATA_DIR": str(tmp_path / "cliquet-data"),
            "CLIQUET_AUTH": "none",
            "CLIQUET_SECRET_KEY": SECRET_KEY,
        }
    )


@pytest.fixture
def builds(tmp_path: Path, executor: LocalExecutor) -> Iterator[tuple[Starlette, str]]:
    """An embedded server with etienne/shop, whose owner the embedding app made and lets build,
    and its address."""
    server = create_app(embed_settings(tmp_path / "embed"), executor=executor, clock=lambda: NOW)
    server.state.apps.import_folder(APPS / "stock", "etienne", "shop", email="etienne@example.com")
    server.state.database.embedded_person("etienne", "etienne@example.com", NOW, builds=True)
    with running(server) as address:
        yield server, address


def is_how_used(answer, sentence: str = NONE_USE) -> bool:
    """Whether an answer is the one page of a server with no web sign-in, saying `sentence`:
    no redirect, and nothing to sign in with."""
    return (
        answer.status_code == 404
        and "location" not in answer.headers
        and sentence in answer.text
        and "No web pages here" in answer.text
        and "/login" not in answer.text
        and "Sign in" not in answer.text
    )


def test_only_the_development_login_and_a_provider_sign_in_on_the_web(
    settings: Settings, tmp_path: Path
) -> None:
    dev = Settings.from_env(
        {"CLIQUET_DATA_DIR": str(tmp_path / "dev"), "CLIQUET_DEV_LOGIN": "etienne"}
    )
    embedded = embed_settings(tmp_path / "embed")
    assert has_web_sign_in(dev)
    assert not has_web_sign_in(settings)
    assert not has_web_sign_in(embedded)
    assert how_used(settings) == NONE_USE
    assert how_used(embedded) == EMBED_USE
    assert token_giver(dev) is None
    assert token_giver(settings) == NONE_GIVER
    assert token_giver(embedded) == EMBED_GIVER


def test_every_page_and_form_says_how_the_server_is_used(server: Starlette) -> None:
    with TestClient(server) as client:
        for path in (*PAGES, *NO_PAGES):
            assert is_how_used(client.get(path, follow_redirects=False)), path
        for path in FORMS:
            answer = client.post(path, data={"csrf": "a-token"}, follow_redirects=False)
            assert is_how_used(answer), path


def test_start_opens_no_console(monkeypatch: pytest.MonkeyPatch, tmp_path: Path) -> None:
    for name in list(os.environ):
        if name.startswith("CLIQUET_"):
            monkeypatch.delenv(name)
    monkeypatch.setenv("CLIQUET_DATA_DIR", str(tmp_path / "data"))
    monkeypatch.setenv("CLIQUET_AUTH", "none")
    # Where a browser always shows, as `start` sees it.
    monkeypatch.setattr(sys, "platform", "darwin")
    asked: list[tuple[str, str]] = []
    monkeypatch.setattr(
        serving, "_open_console", lambda address, base: asked.append((address, base))
    )
    monkeypatch.setattr(serving, "create_app", lambda settings, **_: None)
    monkeypatch.setattr(serving.uvicorn, "run", lambda app, **options: None)
    assert cli.main(["start", "--port", str(free_port())]) == 0
    for thread in threading.enumerate():
        if thread.name == "browser":
            thread.join(timeout=5)
    assert asked == []


def test_a_session_left_from_an_earlier_sign_in_opens_nothing(server: Starlette) -> None:
    etienne = server.state.apps.database.person_by_login("etienne")
    with TestClient(server) as client:
        act_as(server, client, etienne)
        assert is_how_used(client.get("/", follow_redirects=False))
        assert is_how_used(client.get("/apps/etienne/shop/owner", follow_redirects=False))
        # A screen's call keeps its JSON: it is nobody's.
        called = client.post(
            "/apps/etienne/shop/owner/rpc",
            json={"jsonrpc": "2.0", "id": 1, "method": "tools/list"},
            headers={"Origin": "http://testserver"},
        )
        assert called.status_code == 401
        assert called.json() == {"error": "sign in to use this app"}
        manifest = client.get("/apps/etienne/shop/owner/manifest.webmanifest")
        assert manifest.status_code == 404
        assert manifest.headers["content-type"] == "application/json"


def test_the_public_files_stay(server: Starlette) -> None:
    published_with_icon(server)
    with TestClient(server) as client:
        assert client.get("/healthz").status_code == 200
        assert client.get("/static/tokens.css").status_code == 200
        assert client.get("/favicon.ico").status_code == 200
        icon = client.get("/apps/etienne/shop/icon.svg")
        assert icon.status_code == 200
        assert icon.headers["content-type"].startswith("image/svg+xml")


def test_an_embedded_server_sends_people_to_the_app_it_is_embedded_in(
    tmp_path: Path, executor: LocalExecutor
) -> None:
    server = create_app(embed_settings(tmp_path / "embed"), executor=executor, clock=lambda: NOW)
    server.state.apps.import_folder(APPS / "stock", "etienne", "shop", email="etienne@example.com")
    with TestClient(server) as client:
        for path in ("/", "/login", "/manage/etienne/shop", "/apps/etienne/shop/owner"):
            assert is_how_used(client.get(path, follow_redirects=False), EMBED_USE), path
        # The page leaves the embed API alone: its secret reaches it, the API tells an address
        # it doesn't have, and a wrong secret.
        client.headers["Authorization"] = f"Bearer {EMBED_TOKEN}"
        made = person(client, "ada", "ada@example.com")
        assert made.status_code == 201 and made.json()["login"] == "ada"
        nothing = client.get("/embed/nothing")
        assert nothing.status_code == 404 and nothing.json() == {
            "error": "There is nothing at /embed/nothing: the API is under /embed/people/<login>, "
            "/embed/groups/<name> and /embed/apps/<owner>/<app>."
        }
        wrong = client.get("/embed/people/ada", headers={"Authorization": "Bearer wrong"})
        assert wrong.status_code == 401 and wrong.json() == {"error": WRONG_SECRET}


def test_a_server_with_web_sign_in_still_sends_people_to_sign_in(
    tmp_path: Path, executor: LocalExecutor
) -> None:
    dev = Settings.from_env(
        {"CLIQUET_DATA_DIR": str(tmp_path / "dev"), "CLIQUET_DEV_LOGIN": "etienne"}
    )
    server = create_app(dev, executor=executor, clock=lambda: NOW)
    server.state.apps.import_folder(APPS / "stock", "etienne", "shop", email="etienne@example.com")
    with TestClient(server) as client:
        home = client.get("/apps/etienne/shop/owner", follow_redirects=False)
        assert home.status_code == 303
        assert home.headers["location"] == "/login?next=%2Fapps%2Fetienne%2Fshop%2Fowner"
        assert client.get("/login", follow_redirects=False).status_code == 303


def test_an_assistant_s_bar_links_to_no_page(server: Starlette) -> None:
    shop = {"app": "etienne/shop", "role": "owner"}
    bar = bar_of(call(server, "etienne", SHOW, shop, draws=True))
    # No Manage and no Open in browser: the menu only switches role, in place.
    assert bar["links"] == NO_LINKS
    assert bar["roles"] == [
        {"name": "owner", "first_view": "till"},
        {"name": "staff", "first_view": "till"},
    ]
    switched = {**shop, "role": "staff", "kind": "view", "name": "till"}
    staff = bar_of(call(server, "etienne", SCREEN, switched, draws=True))
    assert (staff["role"], staff["links"]) == ("staff", NO_LINKS)


def test_the_bar_at_an_app_s_own_address_links_to_no_page(server: Starlette, address: str) -> None:
    token = app_token(server, "owner")

    async def scenario() -> dict[str, Any]:
        async with app_client(address, "/apps/etienne/shop/mcp", token, extensions=[DRAWS]) as app:
            return bar_of(await app.call_tool("till"))

    bar = anyio.run(scenario)
    assert (bar["role"], bar["links"]) == ("owner", NO_LINKS)


def test_a_refused_token_is_told_who_gives_tokens_and_no_page(
    server: Starlette, address: str
) -> None:
    database = server.state.apps.database
    etienne = database.person_by_login("etienne")
    staff = [TokenLimit("etienne", "shop", "staff")]
    # Made 8 days before the server's clock, for 7 days.
    made = NOW - timedelta(days=8)
    _, expired = database.create_token(etienne.id, "Till", made, staff, days=7)
    _, limited = database.create_token(etienne.id, "Stock bot", NOW, staff)
    _, wide = database.create_token(etienne.id, "Laptop", NOW)

    def sent(path: str, token: str | None) -> httpx.Response:
        headers = {"Accept": "application/json"}
        if token is not None:
            headers["Authorization"] = f"Bearer {token}"
        return httpx.post(f"{address}{path}", json={}, headers=headers)

    shop, me = "/apps/etienne/shop/mcp", "/me/mcp"
    old = f"This token expired on 10 Nov 2026, 12:00 UTC: ask {NONE_GIVER} for another."
    assert sent(me, expired).json() == {"error": old}
    assert rpc_refusal(sent(shop, expired), 401) == old
    elsewhere = sent(me, limited)
    assert elsewhere.status_code == 403
    assert elsewhere.json() == {
        "error": f"This token is limited to etienne/shop as staff, at {BASE}{shop}: ask "
        f"{NONE_GIVER} for a token for everywhere, which works at {BASE}{me}, to reach the rest."
    }
    needs = (
        f"This address takes only a token limited to etienne/shop: ask {NONE_GIVER} for one, "
        f"or connect an assistant at {BASE}{me} with a token for everywhere."
    )
    assert rpc_refusal(sent(shop, wide), 403) == needs
    assert rpc_refusal(sent(shop, None), 401) == needs
    moved = rpc_refusal(sent("/apps/etienne/shop/staff/mcp", None), 410)
    assert moved == (
        f"This address is gone: connect an assistant at {BASE}{me}, or give an agent that runs "
        f"on its own {BASE}{shop} with a token limited to the app, from {NONE_GIVER}."
    )
    # The app's owner sees the expired token among the app's errors, with whom to ask.
    (error,) = database.errors("etienne", "shop", NOW)
    assert error.text.endswith(
        "If an agent still uses it, give it a new token, from whoever gives you your tokens."
    )


@pytest.mark.parametrize(("mode", "giver"), [("none", NONE_GIVER), ("embed", EMBED_GIVER)])
def test_the_person_s_endpoint_names_no_authorization_server(
    settings: Settings, tmp_path: Path, executor: LocalExecutor, mode: str, giver: str
) -> None:
    if mode == "embed":
        settings = embed_settings(tmp_path / "embed")
    server = create_app(settings, executor=executor, clock=lambda: NOW)
    database = server.state.apps.database
    server.state.apps.import_folder(APPS / "stock", "etienne", "shop", email="etienne@example.com")
    etienne = database.person_by_login("etienne")
    revoked, gone = database.create_token(etienne.id, "Old laptop", NOW)
    database.revoke_token(etienne.id, revoked.id)
    _, wide = database.create_token(etienne.id, "Laptop", NOW)
    needs = f"This address takes a Cliquet API token: ask {giver} for one."
    invalid = f"The token is invalid or was revoked. {needs}"

    def sent(token: str | None) -> httpx.Response:
        headers = {} if token is None else {"Authorization": f"Bearer {token}"}
        return httpx.post(f"{address}/me/mcp", json={}, headers=headers)

    with running(server) as address:
        metadata = [
            httpx.get(f"{address}{path}")
            for path in (
                "/.well-known/oauth-protected-resource/me/mcp",
                "/.well-known/oauth-protected-resource",
                "/me/.well-known/oauth-protected-resource/me/mcp",
            )
        ]
        missing, provider, revoked_one, valid = (
            sent(token) for token in (None, "a-provider-token", gone, wide)
        )

    # No metadata, so no client tries to sign in at an authorization server there is none of.
    assert [answer.status_code for answer in metadata] == [404, 404, 401]
    assert all("authorization_servers" not in answer.text for answer in metadata)
    assert missing.status_code == 401
    assert missing.headers["www-authenticate"] == "Bearer"
    assert missing.json() == {"error": needs}
    for refused in (provider, revoked_one):
        assert refused.status_code == 401
        challenge = refused.headers["www-authenticate"]
        assert challenge == f'Bearer error="invalid_token", error_description="{invalid}"'
        assert refused.json() == {"error": invalid}
    # A token for everywhere gets past: an empty body is then a bad request.
    assert valid.status_code == 400


def test_the_token_tools_send_no_one_to_the_tokens_page(builds: tuple[Starlette, str]) -> None:
    server, address = builds
    _, wide = everywhere(server, "Laptop", days=30)
    # Made 25 days before the server's clock: 5 days left.
    _, ending = everywhere(server, "Ending", days=30, made=NOW - timedelta(days=25))

    for_everywhere, never, made = calls(
        address,
        wide,
        ("create_token", {"name": "Wide", "apps": []}),
        ("create_token", {"name": "Never", "apps": STAFF, "days": 0}),
        ("create_token", {"name": "Worker", "apps": STAFF}),
    )
    (late,) = calls(address, ending, ("create_token", {"name": "Late", "apps": STAFF}))
    (blind,) = calls(address, wide, ("issue_token", {"name": "Panel", "apps": STAFF}))

    assert for_everywhere.is_error and text(for_everywhere) == (
        "A token made here is limited to apps, one role in each, or to a group: name at least "
        f"one app in apps, or the group. A token for everywhere comes from {EMBED_GIVER}."
    )
    assert never.is_error and text(never) == (
        "A token made here works for 7, 30, 90 or 365 days, 90 by default: choose one in days. "
        f"A token that never expires comes from {EMBED_GIVER}."
    )
    assert late.is_error and text(late) == (
        "The token you call with expires on 16 Nov 2026, 12:00 UTC, sooner than the shortest "
        f"lifetime of 7 days: ask {EMBED_GIVER} for a new one, and call with it."
    )
    # A token for everywhere makes the token itself: no page to make it on.
    assert not made.is_error, text(made)
    assert "/tokens" not in text(made) and "link" not in made.structured_content
    assert blind.is_error and text(blind) == (
        "issue_token is for the panel create_token shows. With a token, create_token makes the "
        "token itself."
    )


def test_the_person_s_tools_give_no_page_and_no_console(server: Starlette, address: str) -> None:
    listed = [call(server, "etienne", LIST, {}, draws=draws) for draws in (False, True)]
    shop = {"app": "etienne/shop", "role": "owner"}
    shown = call(server, "etienne", SHOW, shop)
    described_app = call(server, "etienne", DESCRIBE, shop)
    _, wide = everywhere(server, "Laptop")

    async def described() -> dict[str, str]:
        async with app_client(address, "/me/mcp", wide) as client:
            listed = (await client.list_tools()).tools
            return {tool.name: tool.description or "" for tool in listed}

    for answer in listed:
        assert "console" not in answer.structured_content
        (shop,) = answer.structured_content["apps"]
        assert shop["app"] == "etienne/shop" and "page" not in shop
    plain, drawn = (text(answer) for answer in listed)
    assert plain.startswith(
        f"Call {DESCRIBE} on an app before you use it. This server has no web pages: {SHOW} "
        f"says what an app's view shows, and you answer the person with {RUN}.\n\n"
    )
    assert drawn.startswith(
        f"Call {DESCRIBE} on an app before you use it. Show the person the app they mean with "
        f"{SHOW}.\n\n"
    )
    assert not described_app.is_error and described_app.structured_content["app"] == "etienne/shop"
    assert "/apps/etienne/shop" not in text(described_app)
    assert "page" not in described_app.structured_content
    # A view's words, for a host that draws none, without the view's page.
    assert not shown.is_error
    assert "/apps/etienne/shop" not in text(shown) and "its page" not in text(shown)
    descriptions = anyio.run(described)
    for name in (LIST, SHOW):
        assert "web page" not in descriptions[name], name
        assert "console" not in descriptions[name], name


def with_rows(server: Starlette, folder: Path) -> None:
    """Import etienne's rows app, whose action takes a file, from a copy in `folder`."""
    (folder / "data").mkdir(parents=True)
    shutil.copy(FILES_APP, folder / "app.py")
    (folder / "data" / "rows.csv").write_text("start,1\n")
    server.state.apps.import_folder(folder, "etienne", "rows")


def test_a_file_is_asked_for_with_no_upload_page(
    server: Starlette, address: str, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    with_rows(server, tmp_path / "rows")
    asks = {"app": "etienne/rows", "action": "import_rows"}
    drawn = me(server, "etienne", ASK_FILE, **asks, draws_screens=True)
    plain = me(server, "etienne", ASK_FILE, **asks)
    # At the app's own address, a reference could never get its file: none is made.
    references = server.state.registry.inputs
    made, asked = references.ask, []

    def counted(*given: Any) -> Any:
        asked.append(given)
        return made(*given)

    monkeypatch.setattr(references, "ask", counted)
    token = app_token(server, "owner", "rows")

    async def at_its_address(draws: bool) -> tuple[types.CallToolResult, str]:
        extensions = [DRAWS] if draws else []
        async with app_client(
            address, "/apps/etienne/rows/mcp", token, extensions=extensions
        ) as app:
            asked = await app.call_tool(ASK_FOR_FILE, {"action": "import_rows"})
            return asked, app.instructions or ""

    for draws in (True, False):
        own, instructions = anyio.run(at_its_address, draws)
        assert own.is_error and text(own) == f"Refused: {NO_UPLOAD_PAGE}"
        # Nor do its instructions tell the agent to ask.
        assert ASK_FOR_FILE not in instructions
    assert asked == []
    assert NO_UPLOAD_PAGE == (
        "This server has no upload page, so no file can be asked for at this address. The "
        "person sends it from their own assistant, connected to all their apps, which shows "
        "them an upload panel and calls the action itself."
    )

    for answer in (drawn, plain):
        assert not answer.is_error, text(answer)
        assert answer.structured_content["link"] is None
        assert "/uploads/" not in text(answer) and "link" not in text(answer)
    # The panel still takes the file.
    reference = drawn.structured_content["reference"]
    assert text(drawn).startswith(
        "The person now sees a panel in the conversation where they choose the file and upload "
        "it. Once it is in, the panel sends you the reference, the file's name and its size, or "
        "asks the person to tell you.\n\nOnce the file is in, call app.import_rows(...)"
    )
    assert text(plain) == (
        "This assistant shows no upload panel, and this server has no upload page, so the "
        "person can't upload the file here."
    )
    data = base64.b64encode(CSV).decode()
    sent = me(server, "etienne", UPLOAD_FILE, reference=reference, name="mars.csv",
              size=len(CSV), offset=0, data=data)  # fmt: skip
    imports = f'app.import_rows(statement="{reference}")'
    done = me(server, "etienne", RUN, app="etienne/rows", code=imports, remark="March")
    assert not sent.is_error and not done.is_error, text(done)


def test_an_app_s_own_address_sends_no_agent_to_ask_for_a_file(
    server: Starlette, address: str, tmp_path: Path
) -> None:
    with_rows(server, tmp_path / "rows")
    token = app_token(server, "owner", "rows")

    async def read() -> tuple[str, list[types.Tool]]:
        async with app_client(address, "/apps/etienne/rows/mcp", token) as app:
            return app.instructions or "", (await app.list_tools()).tools

    instructions, listed = anyio.run(read)
    # Nothing the agent reads there tells it to call the tool, which is refused there: not the
    # instructions, nor a tool's description, nor a file argument's, in execute's.
    said = "\n".join([instructions, *(tool.description or "" for tool in listed)])
    assert "import_rows" in said and ASK_FOR_FILE in said
    assert re.search(rf"\bcall (the tool )?{ASK_FOR_FILE}\b", said, re.IGNORECASE) is None
    # The docs say so too.
    docs = (Path(__file__).parents[3] / "website/docs/guides/mcp-tools.md").read_text()
    assert f"refuses `{ASK_FOR_FILE}` at an app's own URL" in docs


def test_a_host_that_draws_no_panel_is_given_no_link_to_upload(
    server: Starlette, address: str, tmp_path: Path
) -> None:
    with_rows(server, tmp_path / "rows")
    _, wide = everywhere(server, "Laptop")
    data = base64.b64encode(CSV).decode()
    sent = {"reference": "a-reference", "name": "x.csv", "size": len(CSV), "offset": 0}
    (refused,) = calls(address, wide, (UPLOAD_FILE, {**sent, "data": data}))
    assert refused.is_error
    assert text(refused) == f"{UPLOAD_FILE} is for the panel {ASK_FILE} shows."


def failed_secret(address: str, token: str) -> types.CallToolResult:
    """A call of the shop's failing query at its own address, with `token`."""

    async def main() -> types.CallToolResult:
        async with app_client(address, "/apps/etienne/shop/mcp", token) as client:
            return await at_app(client, "app.secret()")

    return anyio.run(main)


def test_an_embedded_app_s_member_is_told_its_owner_reads_an_error_with_the_builder(
    builds: tuple[Starlette, str], monkeypatch: pytest.MonkeyPatch
) -> None:
    server, address = builds
    database = server.state.database
    sam, _ = database.embedded_person("sam", "sam@example.com", NOW, builds=False)
    member(database, sam, "etienne", "shop", "staff")
    publish_failing(server)
    _, wide = everywhere(server, "Laptop")

    answer = failed_secret(address, app_token(server, "staff", person=sam))
    told = re.fullmatch(
        rf"The app failed with a KeyError\. Nothing was changed\. Error ({ERROR_ID}) has the "
        r"details: the app's owner can read it with builder\.read_error\(error='\1'\)\.",
        text(answer),
    )
    assert answer.is_error and told is not None, text(answer)
    # The owner reads it so, from their own assistant.
    code = f"builder.read_error(error={told.group(1)!r})"
    (read,) = calls(address, wide, ("build_app", {"app": "shop", "code": code}))
    assert "Sencha costs 4.20" in json.dumps(built(read))

    # A failed start is said so too.
    apps = server.state.apps
    apps.forget("etienne", "shop")
    loaded = AppRepo.code

    def unloadable(self: AppRepo, at: str | None = None) -> dict[str, bytes]:
        files = loaded(self, at)
        return {**files, "app.py": files["app.py"] + b'\nraise KeyError("Sencha costs 4.20")\n'}

    monkeypatch.setattr(AppRepo, "code", unloadable)
    asked = program(server, "sam", "app.stock()")
    start = re.fullmatch(
        rf"etienne/shop can't be started: Error ({ERROR_ID}) has the details: the app's owner "
        r"can read it with builder\.read_error\(error='\1'\)\.",
        text(asked),
    )
    assert asked.is_error and start is not None, text(asked)
    record = server.state.builder.read_error("etienne", "shop", start.group(1))
    assert "Sencha costs 4.20" in json.dumps(record)


def test_a_member_is_told_the_server_s_log_has_an_error(
    server: Starlette, address: str, caplog: pytest.LogCaptureFixture
) -> None:
    database = server.state.apps.database
    sam = database.person_for("cliquet://test", "sam", "sam@example.com", "sam", NOW)
    member(database, sam, "etienne", "shop", "staff")
    publish_failing(server)

    answer = failed_secret(address, app_token(server, "staff", person=sam))
    told = re.fullmatch(
        rf"The app failed with a KeyError\. Nothing was changed\. Error ({ERROR_ID}) has the "
        r"details: the server's operator finds it in the server's log\.",
        text(answer),
    )
    assert answer.is_error and told is not None, text(answer)
    assert f"Error {told.group(1)}: " in caplog.text and "Sencha costs 4.20" in caplog.text


def test_an_owner_over_budget_is_sent_to_no_account_page(
    settings: Settings, database: Database
) -> None:
    database.create_app("etienne", "shop", NOW)
    clock = Clock()
    budgeted = settings.model_copy(update={"sandbox_minutes_per_owner_month": 10})
    meter = SandboxTime.of(budgeted, database, clock)
    assert meter is not None
    spend(meter, clock, "etienne", 600)
    refused = meter.refused("etienne")
    assert refused is not None
    assert str(refused) == (
        "Your apps and programs have used this month's sandbox time, 10 minutes, so none of "
        "them runs until it resets on 1 December 2026 at 00:00 UTC."
    )


@pytest.mark.browser
@pytest.mark.slow
@needs_browser
def test_the_file_panel_takes_the_file_with_no_upload_page(
    server: Starlette, address: str, tmp_path: Path
) -> None:
    with_rows(server, tmp_path / "rows")
    _, wide = everywhere(server, "Laptop")

    @contextlib.asynccontextmanager
    async def person_s() -> AsyncGenerator[Client]:
        async with app_client(address, "/me/mcp", wide, extensions=[DRAWS]) as opened:
            yield opened

    asked = json.dumps({"app": "etienne/rows", "action": "import_rows"})
    start = f"window.start({asked}, true, {json.dumps(ASK_FILE)}, 'file.html')"
    elsewhere = f"{PANEL}.getElementById('elsewhere').hidden"
    content = "bread,3\n"
    path = screenshot.find_browser()
    assert path is not None
    pages = {"/file.html": file_panel_html().encode()}
    with panel_host(person_s, pages) as url, closing(screenshot.Browser(path)) as browser:
        browser.visit(url, 768)
        browser.evaluate(start)
        wait_for(browser, f"{PANEL}.getElementById('title')?.textContent.includes('import_rows')")
        # No link to an upload page, but the panel takes the file.
        assert browser.evaluate(elsewhere) is True
        browser.evaluate(f"window.choose({len(content)}, {json.dumps(content)})")
        said = wait_for(browser, f"!{SAID}.hidden && {SAID}.textContent")

        # A host that lets the panel call no tool: nowhere to upload the file.
        browser.visit(url, 768)
        browser.evaluate("window.noTools = true")
        browser.evaluate(start)
        lead = wait_for(
            browser,
            f"{PANEL}.getElementById('lead')?.textContent.includes('upload page')"
            f" && {PANEL}.getElementById('lead').textContent",
        )
        hidden = browser.evaluate(f"[{elsewhere}, {PANEL}.getElementById('choose').hidden]")

    assert said == f"ledger.beancount is uploaded: {len(content)} bytes."
    assert lead == "This assistant can't send a file from here, and this server has no upload page."
    assert hidden == [True, True]


def test_the_builder_gives_only_the_app_s_mcp_addresses(builder: Builder, shop: object) -> None:
    builder.create_app("etienne", "tasks")
    asked = builder.ask_for_file("etienne", "tasks", PATH)
    published = builder.publish_app("etienne", "tasks", "First version")
    overview = builder.read_app_overview("etienne", "tasks")
    shown = builder.read_app_overview("etienne", "shop")
    preview = builder.start_preview("etienne", "shop")

    assert "link" not in asked and "link" not in preview
    assert preview["next"] == (
        "Call the draft's functions on it with app.<name>(...), click through a view with "
        "builder.click, take pictures with builder.screenshot, or show a view to the person "
        "with preview_app."
    )
    for answer in (published, overview, shown):
        assert PAGE_FIELDS.isdisjoint(answer)
    assert published["assistant_url"] == f"{BASE}/me/mcp"
    assert published["agent_url"] == f"{BASE}/apps/etienne/tasks/mcp"
    # An app with no view is used by asking; one with views is shown, or said in words.
    assert overview["next"] == (
        "The app has no screen: the person uses it by asking you, in this chat. "
        f"{SHOW_MCP_ADDRESSES}"
    )
    assert shown["next"] == (
        "If this chat draws views, show the person the app with show_app. Otherwise, show_app "
        f"says what a view shows, and you answer them with execute. {SHOW_MCP_ADDRESSES}"
    )
    assert published["next"].startswith(f"{overview['next']} Only when the person asks")
    assert "with a token limited to this app, which create_token makes." in published["next"]
    assert "tokens_url" not in published["next"] and "web page" not in published["next"]


def test_the_guides_say_when_an_answer_gives_a_page(builder: Builder) -> None:
    # Each sentence that names what a server with no web pages leaves out of an answer, a
    # page's address or the link of a preview or an upload, says when there is one.
    named = re.compile(rf"`({'|'.join(PAGE_FIELDS)})`|\b(preview's|its) link\b")
    said = [
        (topic, sentence)
        for topic in GUIDES
        for sentence in re.split(r"(?<=\.)\s+", builder.docs(topic))
        if named.search(sentence)
    ]
    fields = {found[0] for _, sentence in said for found in named.findall(sentence)}
    assert {"tokens_url", "download_url"} <= fields
    for topic, sentence in said:
        assert re.search(r"\b(if|when|where)\b", sentence), (topic, sentence)


def test_the_builder_s_tools_give_no_page(builds: tuple[Starlette, str]) -> None:
    server, address = builds
    server.state.builder.create_app("etienne", "books")
    _, wide = everywhere(server, "Laptop")
    asks = ("ask_for_data_file", {"app": "books", "path": PATH})
    sent = {"app": "books", "path": PATH, "size": 4, "offset": 0, "data": "YSxiCg=="}
    plain, blind, preview = calls(
        address,
        wide,
        asks,
        ("upload_file", sent),
        ("preview_app", {"app": "shop", "role": "owner"}),
    )
    (drawn,) = calls(address, wide, asks, draws=True)

    async def described() -> dict[str, str]:
        async with app_client(address, "/me/mcp", wide) as client:
            listed = (await client.list_tools()).tools
            return {tool.name: tool.description or "" for tool in listed}

    descriptions = anyio.run(described)

    for answer in (plain, drawn):
        assert "link" not in answer.structured_content
    assert plain.structured_content["next"] == NOWHERE_TO_UPLOAD
    assert drawn.structured_content["next"].startswith(
        "The person now sees a panel in the conversation where they choose the file and upload "
        "it. Once it is in, the panel sends you its path and size, or asks the person to tell "
        "you. Once the person says the file is uploaded"
    )
    assert blind.is_error and text(blind) == "upload_file is for the panel ask_for_data_file shows."
    assert not preview.is_error and text(preview).startswith(
        "This assistant can't draw views. Look at the view yourself with builder.screenshot, "
        "and click through it with builder.click.\n\nA preview of shop started"
    )
    assert descriptions["ask_for_data_file"] == (
        "Let the person upload a data file to the draft, without you copying it: in the "
        "conversation."
    )
    assert descriptions["delete_app"] == (
        "Delete an app for good, with its data, history, draft and shares. Only when the "
        "person asks."
    )
    assert descriptions["preview_app"] == (
        "Show a draft's view to the person in the conversation, on the preview."
    )
