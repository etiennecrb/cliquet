"""The server's async handlers never call the database on the event loop, nor what waits for a
lock or removes files: a slow disk or a write's lock would stall every request the process
serves."""

import asyncio
import functools
import inspect
import traceback
from collections.abc import Callable, Generator, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet.mcp_server import AppServer
from cliquet_server.builder.previews import PreviewSession
from cliquet_server.db import Database
from cliquet_server.executor import LocalExecutor
from cliquet_server.inputs import References
from cliquet_server.me import DESCRIBE, LIST
from cliquet_server.web.build import _holding

from .server_helpers import (
    APPS,
    NOW,
    a_shop_member,
    app_client,
    app_token,
    oidc_callback,
    oidc_server,
    signed_in,
    text,
)

# Called only as the server stops, once nothing is served.
_AT_SHUTDOWN = {"close"}


def runs_a_loop() -> bool:
    """Whether this thread runs an event loop."""
    try:
        asyncio.get_running_loop()
    except RuntimeError:
        return False
    return True


@pytest.fixture
def on_the_loop(monkeypatch: pytest.MonkeyPatch) -> Iterator[list[str]]:
    """Make every `Database` method raise when called on an event loop's thread, and give
    the names of those that were: the test checks none was, whatever the handler did with
    the error."""
    called: list[str] = []

    def guarded(name: str, method: Callable[..., Any]) -> Callable[..., Any]:
        @functools.wraps(method)
        def call(*args: Any, **kwargs: Any) -> Any:
            if not runs_a_loop():
                return method(*args, **kwargs)
            # Where the server called it from, for the test's message.
            frames = traceback.extract_stack()[:-1]
            where = next(
                (
                    f"{f.filename.split('/src/')[-1]}:{f.lineno} {f.name}"
                    for f in reversed(frames)
                    if "cliquet_server" in f.filename and not f.filename.endswith("db.py")
                ),
                "?",
            )
            called.append(f"{name} from {where}")
            raise AssertionError(f"Database.{name} was called on the event loop, from {where}")

        return call

    for name, method in inspect.getmembers(Database, inspect.isfunction):
        if not name.startswith("_") and name not in _AT_SHUTDOWN:
            monkeypatch.setattr(Database, name, guarded(name, method))
    yield called
    assert called == []


def test_the_app_s_pages_and_endpoints_call_the_database_off_the_loop(
    server: Starlette, address: str, on_the_loop: list[str]
) -> None:
    sam = a_shop_member(server, None)
    owner_token = app_token(server, "owner")
    # Through the server that serves the MCP endpoints, in its own loop, as in production.
    with httpx.Client(base_url=address) as client, httpx.Client(base_url=address) as other:
        assert client.get("/healthz").status_code == 200
        assert client.get("/login", follow_redirects=False).status_code == 303
        # The console's pages, each with the sidebar's apps.
        manage = "/manage/etienne/shop"
        tabs = ("views", "sharing", "tools", "history", "errors")
        pages = ("/", "/assistants", "/tokens", "/account", manage)
        for page in (*pages, *(f"{manage}/{tab}" for tab in tabs)):
            assert client.get(page).status_code == 200, page
        opened = client.get("/apps/etienne/shop", follow_redirects=False)
        assert opened.headers["location"] == "/apps/etienne/shop/owner"
        # The app's own icon: public, and read from its record, never started.
        assert client.get("/apps/etienne/shop/icon.svg").status_code == 404
        assert client.get("/apps/etienne/shop/icon-192.png").status_code == 200
        assert client.get("/apps/etienne/shop/owner").status_code == 200
        assert client.get("/apps/etienne/shop/owner/manifest.webmanifest").status_code == 200
        assert client.get("/apps/etienne/shop/owner/screen").status_code == 200
        called = client.post(
            "/apps/etienne/shop/owner/rpc",
            json={"method": "tools/call", "params": {"name": "stock", "arguments": {}}},
            headers={"Origin": address},
        )
        assert called.status_code == 200, called.text
        # Each refusal too: an app that isn't yours, a share that waits, and a role not held.
        other.cookies.set("session", server.state.web_auth.session_cookie(sam))
        assert other.get("/apps/etienne/shop/staff").status_code == 404
        assert other.get("/apps/etienne/shop/staff/manifest.webmanifest").status_code == 404
        database = server.state.apps.database
        database.share("etienne", "shop", "sam@example.com", "staff", NOW)
        assert "/shares/etienne/shop/accept" in other.get("/apps/etienne/shop/staff").text
        database.accept_share(sam.id, "etienne", "shop", NOW)
        assert other.get("/apps/etienne/shop/owner").status_code == 403
        # sam deletes their account, and is signed out.
        csrf = server.state.web_auth.csrf_for_session(other.cookies.get("session"))
        refused = other.post("/account/delete", data={"csrf": csrf, "login": "etienne"})
        assert refused.status_code == 400
        deleted = other.post("/account/delete", data={"csrf": csrf, "login": "sam"})
        assert deleted.status_code == 200, deleted.text

    async def endpoints() -> None:
        async with app_client(address, "/apps/etienne/shop/mcp", owner_token) as shop:
            assert (await shop.list_tools()).tools
        async with app_client(address, "/me/mcp") as me:
            assert "etienne/shop" in text(await me.call_tool(LIST, {}))
            assert '<app_instructions app="etienne/shop">' in text(
                await me.call_tool(DESCRIBE, {"app": "shop", "role": "owner"})
            )

    anyio.run(endpoints)


def test_a_call_from_a_draft_s_page_holds_its_preview_off_the_loop(
    server: Starlette, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Holding it waits for its lock, and the last call to let go of one that closed removes
    # its copy of the data.
    using, seen = PreviewSession.using, []

    @contextmanager
    def watched(self: PreviewSession, role: str | None) -> Generator[AppServer]:
        seen.append(("taken", runs_a_loop()))
        with using(self, role) as held:
            yield held
        seen.append(("left", runs_a_loop()))

    server.state.builder.start_preview("etienne", "shop")
    monkeypatch.setattr(PreviewSession, "using", watched)
    with signed_in(server) as client:
        listed = client.post(
            "/build/shop/preview/staff/rpc",
            json={"method": "tools/list"},
            headers={"Origin": "http://testserver"},
        )
    assert listed.status_code == 200, listed.text
    assert seen == [("taken", False), ("left", False)]


def test_a_cancelled_call_lets_go_of_its_preview(
    server: Starlette, monkeypatch: pytest.MonkeyPatch
) -> None:
    server.state.builder.start_preview("etienne", "shop")
    session = server.state.builder.previews.find("etienne", "shop")
    using, left = session.using, []

    @contextmanager
    def watched(role: str | None) -> Generator[AppServer]:
        with using(role) as held:
            yield held
        left.append(role)

    monkeypatch.setattr(session, "using", watched)

    async def cancelled() -> None:
        with anyio.CancelScope() as scope:
            async with _holding(session, "staff"):
                scope.cancel()
                await anyio.sleep_forever()

    anyio.run(cancelled)
    assert left == ["staff"]


def test_an_upload_page_finds_its_reference_off_the_loop(
    server: Starlette, monkeypatch: pytest.MonkeyPatch
) -> None:
    # Finding one ends the others past their time, and removes their files.
    find, seen = References.find, []

    def watched(self: References, person: str, reference: str) -> Any:
        seen.append(runs_a_loop())
        return find(self, person, reference)

    monkeypatch.setattr(References, "find", watched)
    with signed_in(server) as client:
        assert client.get("/uploads/nothing").status_code == 404
    assert seen == [False]


@pytest.fixture
def oidc_running(tmp_path: Path, executor: LocalExecutor) -> Iterator[Starlette]:
    """The server signing in through a faked provider."""
    app = oidc_server(tmp_path, executor)
    app.state.apps.import_folder(APPS / "stock", "etienne", "shop", email="etienne@example.com")
    yield app


def test_signing_in_calls_the_database_off_the_loop(
    oidc_running: Starlette, on_the_loop: list[str]
) -> None:
    with TestClient(oidc_running) as client:

        def back_from_the_provider() -> str:
            return oidc_callback(oidc_running, client, "kim")

        # A new person chooses a login, then comes back as a known one.
        chosen = client.get(back_from_the_provider())
        assert chosen.status_code == 200
        csrf = oidc_running.state.web_auth.csrf_for_session(client.cookies.get("new_person"))
        taken = client.post(
            "/auth/choose-login",
            data={"login": "kim", "csrf": csrf or ""},
            follow_redirects=False,
        )
        assert taken.status_code == 303, taken.text
        assert back_from_the_provider() == "/"
