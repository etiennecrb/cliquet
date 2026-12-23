"""The embed API's move: the embedding app gives a person's app to another account, the same
app with its data and its whole history, before the person's account is deleted."""

import contextlib
import dataclasses
import fcntl
import functools
import threading
import time
from collections.abc import Callable, Generator, Iterator
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from sqlalchemy import event, select
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet import Caller
from cliquet.runtime import Committed
from cliquet.store import StoreError
from cliquet_server.accounts import Accounts
from cliquet_server.app import create_app
from cliquet_server.apps import Apps
from cliquet_server.builder.drafts import Drafts
from cliquet_server.builder.errors import BuilderError
from cliquet_server.db import AppInfo, Database, PersonInfo, TokenLimit
from cliquet_server.db.tables import GroupShare
from cliquet_server.executor import LocalExecutor, SandboxError
from cliquet_server.me import LIST, RUN

from .server_helpers import APPS, NOW, Meanwhile, app_client, app_status, git, running, text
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
from .test_server_webhook_calls import CLERK, INTAKE, RUNNER, desk_folder

OLD, NEW = ("ada", "shop"), ("bob", "shop")


@pytest.fixture
def embedded(tmp_path: Path, executor: LocalExecutor) -> Starlette:
    """An embedded server, with nobody on it yet."""
    return create_app(embed_settings(tmp_path), executor=executor, clock=lambda: NOW)


@pytest.fixture
def database(embedded: Starlette) -> Database:
    """The embedded server's own, which `meanwhile` listens to."""
    return embedded.state.database


@pytest.fixture
def api(embedded: Starlette) -> Iterator[TestClient]:
    """A client of the embedded server, where ada's shop is published, and bob and cleo have an
    account."""
    with TestClient(embedded, headers={"Authorization": f"Bearer {EMBED_TOKEN}"}) as client:
        office(embedded, client)
        yield client


def office(server: Starlette, api: Client) -> None:
    """Make ada, bob and cleo's accounts, and publish ada's shop."""
    for login in ("ada", "bob", "cleo"):
        assert person(api, login, f"{login}@example.com", "build").status_code == 201
    server.state.apps.import_folder(APPS / "stock", *OLD)


def move(api: Client, app: str = "ada/shop", **body: Any) -> Answer:
    """Move an app, by default ada's shop to bob."""
    return api.post(f"/embed/apps/{app}/move", json=body or {"owner": "bob"})


def group(api: Client, name: str, *members: str) -> None:
    """Make a group with these members."""
    answer = api.put(f"/embed/groups/{name}", json={"members": list(members)})
    assert answer.status_code == 201, answer.text


def share(api: Client, name: str, role: str = "staff", app: str = "ada/shop") -> None:
    """Share an app with a group."""
    answer = api.put(f"/embed/groups/{name}/apps/{app}", json={"role": role})
    assert answer.status_code == 201, answer.text


def groups_of(api: Client, name: str) -> list[tuple[str, str]]:
    """The apps a group has, each with its role."""
    found = api.get(f"/embed/groups/{name}").json()["apps"]
    return [(one["app"], one["role"]) for one in found]


def sell(apps: Apps, address: tuple[str, str], receipt: str) -> str | None:
    """Record a sale as cleo, a member, through the app as it is served, and give its commit."""
    runtime = apps.live(*address).runtime
    sale = {"sku": "TEA-SEN", "quantity": 1, "receipt": receipt}
    outcome = runtime.call(Caller("cleo", "staff"), "record_sale", sale)
    assert isinstance(outcome, Committed)
    return outcome.commit


def known(database: Database, login: str) -> PersonInfo:
    """The person who has the login."""
    person = database.person_by_login(login)
    assert person is not None
    return person


def the_app(database: Database, address: tuple[str, str]) -> AppInfo:
    """The app at an address."""
    app = database.app(*address)
    assert app is not None
    return app


def head(apps: Apps, address: tuple[str, str]) -> str | None:
    """The app's last commit."""
    return apps.repo(*address).head()


def as_it_was(server: Starlette, commit: str | None) -> None:
    """Check that ada still has the shop, whole and served, at `commit`, with its draft."""
    apps = server.state.apps
    assert apps.database.app(*OLD) is not None
    assert not apps.repo(*NEW).folder.exists()
    assert head(apps, OLD) == commit
    assert server.state.builder.drafts.exists(*OLD)
    assert sell(apps, OLD, "R-after") == head(apps, OLD)


def test_a_moved_app_outlives_its_first_owner_s_account(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        office(embedded, api)
        group(api, "family", "ada", "bob", "cleo")
        share(api, "family")
        tokens = {
            login: mint(api, login, "Assistant").json()["token"] for login in ("ada", "bob", "cleo")
        }

        async def ask(login: str, app: str, code: str, role: str = "staff") -> Any:
            """What the person's program answers in the app, or None when it isn't theirs."""
            async with app_client(address, "/me/mcp", tokens[login]) as client:
                listed = await client.call_tool(LIST, {})
                answer = await client.call_tool(
                    RUN, {"app": app, "role": role, "code": code, "remark": "Asked"}
                )
            assert listed.structured_content is not None, text(listed)
            seen = app in [one["app"] for one in listed.structured_content["apps"]]
            if answer.is_error:
                assert not seen, text(answer)
                return None
            return answer.structured_content["result"]

        read = "[app.stock(), cliquet.history()]"
        anyio.run(ask, "cleo", "ada/shop", SALE.format(receipt="R-1"))
        before = anyio.run(ask, "cleo", "ada/shop", read)
        commit = head(embedded.state.apps, OLD)

        moved = move(api, owner="bob", name="tea-shop")
        assert moved.status_code == 200
        assert moved.json() == {"app": "bob/tea-shop", "owner": "bob"}

        # The same app, at its new address only.
        assert anyio.run(ask, "cleo", "bob/tea-shop", read) == before
        assert anyio.run(ask, "cleo", "ada/shop", read) is None
        assert not embedded.state.apps.repo(*OLD).folder.exists()
        assert head(embedded.state.apps, ("bob", "tea-shop")) == commit
        anyio.run(ask, "cleo", "bob/tea-shop", SALE.format(receipt="R-2"))
        # Its new owner holds every role, and its old one only what the group gives.
        assert anyio.run(ask, "bob", "bob/tea-shop", "app.stock()", "owner")
        assert anyio.run(ask, "ada", "bob/tea-shop", "app.stock()")
        assert api.delete("/embed/groups/family/members/ada").status_code == 204
        assert anyio.run(ask, "ada", "bob/tea-shop", "app.stock()") is None

        assert api.delete("/embed/people/ada").status_code == 204
        stock, history = anyio.run(ask, "cleo", "bob/tea-shop", read)
        assert stock != before[0]
        # Her two sales, the first as it was.
        assert len(history) == 2 and history[1:] == before[1]
    # Who published it stays in its history.
    folder = embedded.state.apps.repo("bob", "tea-shop").folder
    assert "ada" in git(folder, "log", "--format=%an").split()


def test_what_hangs_on_the_app_moves_but_what_is_only_its_owners(
    embedded: Starlette, api: TestClient
) -> None:
    apps, builder = embedded.state.apps, embedded.state.builder
    database: Database = apps.database
    ada, bob, cleo = (known(database, login) for login in ("ada", "bob", "cleo"))
    # One group has both, one only ada, and one waits for bob to accept it.
    group(api, "family", "ada", "bob")
    group(api, "chess", "ada", "cleo")
    group(api, "book-club", "ada")
    database.make_group("cooks", NOW, by=ada.id)
    database.invite_to_group("cooks", "bob@example.com", NOW, by=ada.id)
    for name in ("family", "chess", "book-club", "cooks"):
        share(api, name)
    share(api, "family", "owner")
    # Members and shares: cleo's, bob's own, and an email's nobody has yet.
    for who in (bob, cleo):
        database.share("ada", "shop", f"{who.login}@example.com", "staff", NOW)
        database.accept_share(who.id, "ada", "shop", NOW)
        database.share("ada", "shop", f"{who.login}@example.com", "owner", NOW)
    database.share("ada", "shop", "dora@example.com", "staff", NOW)
    limit = [{"app": "ada/shop", "role": "staff"}]
    hers, theirs = (mint(api, login, "Till", apps=limit).json() for login in ("ada", "cleo"))
    database.add_webhook("ada", "shop", "owner", RUNNER, NOW)
    assert database.keep_error("ada", "shop", "e-1", NOW, "cleo", "staff", "stock", "It failed")
    builder.list_files("ada", "shop")
    builder.start_preview("ada", "shop")
    # What an app bob deleted may have left where this one goes.
    builder.drafts.start("bob", "shop", {"app.py": b"old"})
    was, manifest = the_app(database, OLD), database.kept_manifest(*OLD)

    assert move(api).status_code == 200

    assert the_app(database, NEW) == dataclasses.replace(was, login="bob")
    assert database.kept_manifest(*NEW) == manifest is not None
    assert [one.id for one in database.errors("bob", "shop", NOW, 9)] == ["e-1"]
    assert [(one.person.login, one.role) for one in database.members(*NEW)] == [("cleo", "staff")]
    assert [(one.email, one.role) for one in database.waiting_shares(*NEW)] == [
        ("cleo@example.com", "owner")
    ]
    assert [one.email for one in database.pending_invitations(*NEW)] == ["dora@example.com"]
    # Only a group's members share with it, and only their own apps.
    assert groups_of(api, "family") == [("bob/shop", "owner"), ("bob/shop", "staff")]
    with database._sessions.begin() as session:
        assert set(session.scalars(select(GroupShare.shared_by_id))) == {bob.id}
    for name in ("chess", "book-club", "cooks"):
        assert groups_of(api, name) == [], name
    # So the shares go when their new owner leaves, as any owner's.
    api.delete("/embed/groups/family/members/bob")
    assert groups_of(api, "family") == []

    assert database.webhooks(*NEW) == [] == database.all_webhooks()
    for address in (OLD, NEW):
        assert not builder.drafts.exists(*address)
        assert builder.previews.find(*address) is None
    # cleo's token follows the app, and ada's works nowhere.
    (kept,) = api.get("/embed/people/cleo/tokens").json()["tokens"]
    assert kept["apps"] == [{"app": "bob/shop", "role": "staff"}]
    assert database.token_access(theirs["token"], NOW) is not None
    assert database.token_access(hers["token"], NOW) is None
    assert database.roles(ada.id) == [] and database.visible_apps("ada") == []


def test_a_member_s_limited_token_works_at_the_new_address(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        office(embedded, api)
        group(api, "family", "ada", "bob", "cleo")
        share(api, "family")
        limit = [{"app": "ada/shop", "role": "staff"}]
        token = mint(api, "cleo", "Till", apps=limit).json()["token"]
        assert app_status(address, token, "ada/shop") not in (401, 403, 404)
        assert move(api).status_code == 200
        assert app_status(address, token, "bob/shop") not in (401, 403, 404)
        assert app_status(address, token, "ada/shop") in (403, 404)


def test_an_app_a_group_s_token_started_is_built_by_its_owner_only(
    embedded: Starlette, api: TestClient
) -> None:
    apps, database = embedded.state.apps, embedded.state.database
    group(api, "family", "ada", "bob")
    code = apps.repo(*OLD).code()
    database.create_app("ada", "list", NOW, made_for_group="family")
    apps.publish("ada", "list", code, note="First", data=apps.repo(*OLD).data(["products.csv"]))
    assert [one.name for one in database.built_for_group("ada", "family")] == ["list"]
    assert move(api, "ada/list").status_code == 200
    for login in ("ada", "bob"):
        assert database.built_for_group(login, "family") == []


def test_an_app_moves_back(embedded: Starlette, api: TestClient) -> None:
    apps = embedded.state.apps
    first = sell(apps, OLD, "R-1")
    assert move(api).status_code == 200
    # An app made at the old address later starts afresh.
    assert apps.current(*OLD) is None
    second = sell(apps, NEW, "R-2")
    # The new owner's runtime counts them as the owner, and no longer the old one.
    owner = apps.live(*NEW).runtime
    assert owner.is_owner(Caller("bob", None)) and not owner.is_owner(Caller("ada", None))
    assert move(api, "bob/shop", owner="ada").status_code == 200
    third = sell(apps, OLD, "R-3")
    commits = git(apps.repo(*OLD).folder, "log", "--format=%H").split()
    assert commits[:3] == [third, second, first]
    assert not apps.repo(*NEW).folder.exists()


def test_a_refused_move_changes_nothing(embedded: Starlette, api: TestClient) -> None:
    apps, builder = embedded.state.apps, embedded.state.builder
    commit = sell(apps, OLD, "R-1")
    builder.list_files(*OLD)
    apps.database.create_app("ada", "draft", NOW)
    apps.database.create_app("bob", "taken", NOW)
    apps.import_folder(APPS / "stock", "bob", "cellar")
    api.delete("/embed/people/cleo")
    refused = {
        "Nobody has the login 'nobody'": (404, move(api, "nobody/shop")),
        "ada has no app 'nope'": (404, move(api, "ada/nope")),
        "ada has no app 'No such'": (404, move(api, "ada/No such")),
        "Nobody has the login 'cleo' here: make": (409, move(api, owner="cleo")),
        "Nobody has the login '../bob' here": (409, move(api, owner="../bob")),
        "ada/shop is ada's already": (409, move(api, owner="ada")),
        "is ada's already: name": (409, move(api, owner="ada", name="other")),
        "publish it before you move it": (409, move(api, "ada/draft")),
        "an app named 'taken': give another name": (409, move(api, owner="bob", name="taken")),
        "an app named 'cellar': give": (409, move(api, owner="bob", name="cellar")),
        "'../cellar' isn't an app's name": (400, move(api, owner="bob", name="../cellar")),
        "'' isn't an app's name": (400, move(api, owner="bob", name="")),
        "The body is wrong: owner: Field required": (400, move(api, name="shop")),
        "The body is wrong: role: Extra": (400, move(api, owner="bob", role="staff")),
    }
    for reason, (status, answer) in refused.items():
        assert answer.status_code == status, reason
        assert reason in error(answer)
    assert api.get("/embed/apps/ada/shop/move").status_code == 405
    assert apps.database.app("ada", "draft") is not None
    assert head(apps, ("bob", "cellar")) is not None
    as_it_was(embedded, commit)


def test_the_embedding_app_alone_moves_an_app(embedded: Starlette) -> None:
    with TestClient(embedded) as client:
        assert move(client).status_code == 401


def test_a_move_ignores_the_new_owner_s_most_apps(tmp_path: Path, executor: LocalExecutor) -> None:
    settings = embed_settings(tmp_path).model_copy(update={"apps_per_owner": 1})
    server = create_app(settings, executor=executor, clock=lambda: NOW)
    with TestClient(server, headers={"Authorization": f"Bearer {EMBED_TOKEN}"}) as api:
        office(server, api)
        server.state.builder.create_app("bob", "list")
        with pytest.raises(BuilderError, match="You have 1 apps"):
            server.state.builder.create_app("bob", "shop")
        assert move(api).status_code == 200


def test_a_move_needs_no_sandbox_nor_builder(
    embedded: Starlette, api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps, builder = embedded.state.apps, embedded.state.builder
    commit = sell(apps, OLD, "R-1")
    builder.list_files(*OLD)

    def away(login: str) -> Any:
        raise SandboxError("the sandbox is away")

    with monkeypatch.context() as patched:
        patched.setattr(apps.executor, "sandbox", away)
        assert move(api).status_code == 200
        # On a server whose builder is off now, a draft left behind goes too.
        builder.drafts.start("bob", "shop", {"app.py": b"new"})
        Accounts(apps).move_app(*NEW, *OLD)
    assert not builder.drafts.exists(*NEW)
    assert head(apps, OLD) == commit


def test_a_move_never_overwrites_a_folder(embedded: Starlette, api: TestClient) -> None:
    apps = embedded.state.apps
    commit = sell(apps, OLD, "R-1")
    embedded.state.builder.list_files(*OLD)
    for left in ("a file", None):
        folder = apps.repo(*NEW).folder
        folder.mkdir(parents=True)
        if left is not None:
            (folder / "left").write_text(left)
        refused = move(api)
        assert refused.status_code == 409
        assert error(refused) == "Files are left where bob/shop would go: give another name."
        assert [one.name for one in folder.iterdir()] == ([] if left is None else ["left"])
        for one in folder.iterdir():
            one.unlink()
        folder.rmdir()
    as_it_was(embedded, commit)


def test_a_folder_that_can_t_move_changes_nothing(embedded: Starlette, api: TestClient) -> None:
    apps = embedded.state.apps
    commit = sell(apps, OLD, "R-1")
    embedded.state.builder.list_files(*OLD)
    # A file stands where bob's folder would be made.
    apps.owner_folder("bob").write_text("")
    assert move(api).status_code == 500
    apps.owner_folder("bob").unlink()
    as_it_was(embedded, commit)
    assert move(api).status_code == 200


def failing_commits(database: Database, monkeypatch: pytest.MonkeyPatch) -> Callable[[], None]:
    """Make the commits of the transactions that move an app fail, until the function it gives
    is called."""
    real, moving, broken = database.move_app, threading.local(), [True]

    def move_app(*args: Any) -> Any:
        moving.now = True
        try:
            return real(*args)
        finally:
            moving.now = False

    def commit(connection: Any) -> None:
        if broken and getattr(moving, "now", False):
            raise OSError("the database is away")

    monkeypatch.setattr(database, "move_app", move_app)
    event.listen(database._engine, "commit", commit)
    return broken.clear


def test_a_commit_that_fails_puts_everything_back(
    embedded: Starlette, api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = embedded.state.apps
    commit = sell(apps, OLD, "R-1")
    embedded.state.builder.list_files(*OLD)
    group(api, "chess", "ada")
    share(api, "chess")
    works = failing_commits(apps.database, monkeypatch)
    assert move(api).status_code == 500
    as_it_was(embedded, commit)
    assert groups_of(api, "chess") == [("ada/shop", "staff")]
    works()
    assert move(api).status_code == 200


def test_a_commit_whose_outcome_can_t_be_read_is_finished_by_the_same_request(
    embedded: Starlette, api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = embedded.state.apps
    commit = sell(apps, OLD, "R-1")
    works = failing_commits(apps.database, monkeypatch)
    real, after = apps.database.app, [False]

    def app(*address: str) -> Any:
        if after[0] and not apps.repo(*OLD).folder.exists():
            raise OSError("the database is away")
        after[0] = True
        return real(*address)

    with monkeypatch.context() as patched:
        patched.setattr(apps.database, "app", app)
        assert move(api).status_code == 500
    # Rows or folder, nothing is lost: the folder waits where it goes.
    assert head(apps, NEW) == commit
    works()
    assert move(api).status_code == 200
    assert sell(apps, NEW, "R-2") == head(apps, NEW)


def test_a_change_lands_before_the_move_or_not_at_all(embedded: Starlette, api: TestClient) -> None:
    apps = embedded.state.apps
    sell(apps, OLD, "R-0")
    runtime = apps.live(*OLD).runtime
    begun = threading.Barrier(4)

    def sales(seller: int) -> list[str]:
        """Sell until the app is gone, on the runtime a request had found: what it kept."""
        kept = []
        begun.wait(timeout=30)
        for number in range(1000):
            sale = {"sku": "TEA-SEN", "quantity": 1, "receipt": f"R-{seller}-{number}"}
            try:
                sold = runtime.call(Caller("cleo", "staff"), "record_sale", sale)
            except StoreError as gone:
                assert "moved to another address" in str(gone)
                return kept
            if isinstance(sold, Committed):
                kept.append(sold.commit)
        pytest.fail("the app never moved")

    with ThreadPoolExecutor(4) as pool:
        selling = [pool.submit(sales, seller) for seller in range(3)]
        begun.wait(timeout=30)
        moved = pool.submit(move, api).result(timeout=60)
        kept = [commit for one in selling for commit in one.result(timeout=60)]

    assert moved.status_code == 200
    history = git(apps.repo(*NEW).folder, "log", "--format=%H", "--grep=^App-Action: record_sale")
    assert len(history.split()) == len(kept) + 1
    assert set(kept) <= set(history.split())
    assert git(apps.repo(*NEW).folder, "status", "--porcelain") == ""
    assert not apps.repo(*OLD).folder.exists()


def test_a_move_waits_for_the_change_under_way(
    embedded: Starlette, api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = embedded.state.apps
    waiting = threading.Event()
    real = fcntl.flock

    def flock(handle: int, operation: int) -> None:
        waiting.set()
        real(handle, operation)

    with ThreadPoolExecutor(1) as pool:
        with apps.repo(*OLD).data_store().write_lock():
            monkeypatch.setattr("cliquet.store.fcntl.flock", flock)
            moving = pool.submit(move, api)
            # It waits for the app's write lock, or, without it, is soon done.
            waiting.wait(timeout=60)
            time.sleep(0.5)
            assert not moving.done()
            assert apps.repo(*OLD).exists() and not apps.repo(*NEW).folder.exists()
        assert moving.result(timeout=60).status_code == 200


def test_an_item_that_waited_for_the_move_is_refused_never_lost(
    embedded: Starlette, api: TestClient, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apps = embedded.state.apps
    apps.import_folder(desk_folder(tmp_path), "ada", "desk")
    runtime = apps.live("ada", "desk").runtime
    ticket = ("ticket", "helpdesk")
    first = runtime.inbox_add(CLERK, *ticket, "1", "Refund", "Please.")["key"]
    waiting, moved = threading.Event(), threading.Event()
    real = fcntl.flock

    def flock(handle: int, operation: int) -> None:
        # The writer has opened the lock's file, and waits for whoever holds it.
        if threading.current_thread().name.startswith("writer"):
            waiting.set()
            assert moved.wait(timeout=60)
        real(handle, operation)

    monkeypatch.setattr("cliquet.store.fcntl.flock", flock)
    with ThreadPoolExecutor(1, thread_name_prefix="writer") as pool:
        # An item is files outside git, which would be written where the app was.
        adding = pool.submit(runtime.inbox_add, CLERK, *ticket, "2", "Refund", "Me too.")
        try:
            assert waiting.wait(timeout=60)
            assert move(api, "ada/desk").status_code == 200
        finally:
            moved.set()
        with pytest.raises(StoreError, match="this call changed nothing"):
            adding.result(timeout=60)

    assert not apps.repo("ada", "desk").folder.exists()
    # The items it has came with it, and the one refused is added there.
    runtime = apps.live("bob", "desk").runtime
    assert runtime.inbox_item(INTAKE, first)["subject"] == "Refund"
    assert runtime.inbox_add(CLERK, *ticket, "2", "Refund", "Me too.")["new"]


def test_two_moves_that_cross_never_wait_for_each_other(
    embedded: Starlette, api: TestClient
) -> None:
    apps = embedded.state.apps
    apps.import_folder(APPS / "stock", "bob", "cellar")
    for _ in range(3):
        with ThreadPoolExecutor(2) as pool:
            there = pool.submit(move, api, "ada/shop", owner="bob")
            here = pool.submit(move, api, "bob/cellar", owner="ada")
            assert there.result(timeout=60).status_code == here.result(timeout=60).status_code
            back = pool.submit(move, api, "bob/shop", owner="ada")
            away = pool.submit(move, api, "ada/cellar", owner="bob")
            assert back.result(timeout=60).status_code == away.result(timeout=60).status_code
    assert head(apps, OLD) is not None and head(apps, ("bob", "cellar")) is not None


def test_two_apps_that_would_change_places_never_wait_for_each_other(
    embedded: Starlette, api: TestClient, monkeypatch: pytest.MonkeyPatch
) -> None:
    embedded.state.apps.import_folder(APPS / "stock", *NEW)
    first, real = threading.Barrier(2), Drafts.locked

    @contextlib.contextmanager
    def locked(self: Drafts, login: str, app: str) -> Generator[None]:
        with real(self, login, app):
            # Time for the other move to hold its first one too, if it is another.
            with contextlib.suppress(threading.BrokenBarrierError):
                first.wait(timeout=1)
            yield

    monkeypatch.setattr(Drafts, "locked", locked)
    with ThreadPoolExecutor(2) as pool:
        moves = [pool.submit(move, api), pool.submit(move, api, "bob/shop", owner="ada")]
        assert [one.result(timeout=60).status_code for one in moves] == [409, 409]


def test_the_same_move_sent_twice_at_once_moves_once(embedded: Starlette, api: TestClient) -> None:
    commit = sell(embedded.state.apps, OLD, "R-1")
    with ThreadPoolExecutor(2) as pool:
        answers = list(pool.map(lambda _: move(api), range(2)))
    assert sorted(one.status_code for one in answers) == [200, 404]
    assert head(embedded.state.apps, NEW) == commit


def test_an_owner_s_share_or_webhook_begun_before_the_move_isn_t_made_after(
    embedded: Starlette, api: TestClient, database: Database, meanwhile: Meanwhile
) -> None:
    group(api, "chess", "ada", "cleo")
    begun: dict[str, Callable[[], object]] = {
        "a": lambda: database.share("ada", "shop-a", "cleo@example.com", "staff", NOW),
        "b": lambda: database.share_with_group("ada", "shop-b", "chess", "staff", NOW),
        "c": lambda: database.add_webhook("ada", "shop-c", "owner", RUNNER, NOW),
    }
    for one, begin in begun.items():
        embedded.state.apps.import_folder(APPS / "stock", "ada", f"shop-{one}")
        # It has read the app as ada's, and the move comes first.
        moved = meanwhile(functools.partial(move, api, f"ada/shop-{one}"))
        with pytest.raises(ValueError, match=f"shop-{one}"):
            begin()
        assert moved.pop().status_code == 200
    assert database.waiting_shares("bob", "shop-a") == []
    assert groups_of(api, "chess") == []
    assert database.webhooks("bob", "shop-c") == []


def test_an_account_closed_first_gets_no_app(
    embedded: Starlette, api: TestClient, database: Database, meanwhile: Meanwhile
) -> None:
    commit = sell(embedded.state.apps, OLD, "R-1")

    def closing(login: str) -> Answer:
        """Move ada's shop to bob, while `login`'s account closes once the move began."""
        meanwhile(functools.partial(database.close_account, login, NOW))
        return move(api)

    refused = closing("bob")
    assert refused.status_code == 409 and "Nobody has the login 'bob'" in error(refused)
    assert head(embedded.state.apps, OLD) == commit
    # Once its owner's account closes, all it owns goes with it.
    api.put("/embed/people/dora", json={"email": "dora@example.com", "rights": []})
    closed = closing("ada")
    assert closed.status_code == 404
    assert head(embedded.state.apps, OLD) == commit


def test_a_token_limited_to_several_apps_keeps_the_others(
    embedded: Starlette, api: TestClient
) -> None:
    database: Database = embedded.state.database
    embedded.state.apps.import_folder(APPS / "stock", "ada", "cellar")
    limits = [{"app": f"ada/{name}", "role": "staff"} for name in ("shop", "cellar")]
    token = mint(api, "ada", "Till", apps=limits).json()["token"]
    assert move(api).status_code == 200
    access = database.token_access(token, NOW)
    assert access is not None and access[1] == (TokenLimit("ada", "cellar", "staff"),)
