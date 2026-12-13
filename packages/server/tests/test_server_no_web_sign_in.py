"""A server with no web sign-in, `none` or `embed`: it has no console and no app pages, so each
of their addresses answers how the server is used, and nothing sends anyone to sign in."""

import os
import sys
import threading
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet_server import cli
from cliquet_server.app import create_app
from cliquet_server.app_auth import has_web_sign_in, how_used, token_giver
from cliquet_server.db import TokenLimit
from cliquet_server.embed import WRONG_SECRET
from cliquet_server.executor import LocalExecutor
from cliquet_server.me import SCREEN, SHOW
from cliquet_server.settings import Settings

from .server_helpers import (
    APPS,
    NOW,
    SECRET_KEY,
    act_as,
    app_client,
    app_token,
    call,
    free_port,
    published_with_icon,
    rpc_refusal,
    running,
    text,
)
from .test_server_app_bar import bar_of
from .test_server_embed import EMBED_TOKEN, embed_settings, person
from .test_server_protocol_versions import DRAWS
from .test_server_token_tools import STAFF, calls, everywhere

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
    "/account/delete",
    "/account/verification-email",
    "/manage/etienne/shop/webhooks",
    "/manage/etienne/shop/webhooks/w-1/delete",
    "/manage/etienne/shop/history/0123abcd/undo",
    "/manage/etienne/shop/versions/0123abcd/restore",
    "/manage/etienne/shop/delete",
    "/manage/etienne/shop/share",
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
    monkeypatch.setattr(cli, "_open_console", lambda address, base: asked.append((address, base)))
    monkeypatch.setattr(cli, "create_app", lambda settings, **_: None)
    monkeypatch.setattr(cli.uvicorn, "run", lambda app, **options: None)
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
            "error": "There is nothing at /embed/nothing: the API is under /embed/people/<login>."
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

    assert for_everywhere.is_error and text(for_everywhere) == (
        "A token made here is limited to apps, one role in each: name at least one in apps. A "
        f"token for everywhere comes from {EMBED_GIVER}."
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
