"""The console's Webhooks tab, an app owner's alone: it lists the app's webhooks with how each
one's last call went, adds one and shows its secret this once, and deletes one. A member,
anyone else and a visitor who isn't signed in are refused, as on the Sharing tab."""

import re
from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet_server.app import create_app
from cliquet_server.app_errors import WEBHOOK_TOOL, summary
from cliquet_server.db import MAX_WEBHOOKS
from cliquet_server.executor import LocalExecutor
from cliquet_server.settings import Settings
from cliquet_server.webhooks import SECRET_PREFIX, webhook_secret

from .server_helpers import APPS, NOW, act_as, csrf_for, member, signed_in
from .test_server_webhook_calls import KEY, RUNNER, resolve

TAB = "/manage/etienne/shop/webhooks"


def _settings(tmp_path: Path, **extra: str) -> Settings:
    return Settings.from_env(
        {"CLIQUET_DATA_DIR": str(tmp_path / "cliquet-data"), "CLIQUET_DEV_LOGIN": "etienne"} | extra
    )


def _server(settings: Settings, executor: LocalExecutor) -> Starlette:
    app = create_app(settings, executor=executor, clock=lambda: NOW, webhook_resolve=resolve)
    app.state.apps.import_folder(APPS / "stock", "etienne", "shop", email="etienne@example.com")
    app.state.apps.page_wait = app.state.apps.start_wait
    return app


@pytest.fixture
def server(tmp_path: Path, executor: LocalExecutor) -> Starlette:
    """The server with a secret key, which a webhook's secret is derived from, etienne's shop
    and the fake network's names."""
    return _server(_settings(tmp_path, CLIQUET_SECRET_KEY=KEY), executor)


@pytest.fixture
def refreshed(server: Starlette, monkeypatch: pytest.MonkeyPatch) -> list[tuple[str, str]]:
    """The apps whose webhooks the tab told the calls to read again, in order."""
    told: list[tuple[str, str]] = []
    calls = server.state.webhook_calls
    monkeypatch.setattr(calls, "refresh", lambda login, name: told.append((login, name)))
    return told


@pytest.fixture
def owner(server: Starlette) -> Iterator[TestClient]:
    with signed_in(server) as client:
        yield client


def add(server: Starlette, client: TestClient, url: str = RUNNER, role: str = "staff"):
    data = {"role": role, "url": url, "csrf": csrf_for(server, client)}
    return client.post(TAB, data=data, follow_redirects=False)


def delete(server: Starlette, client: TestClient, webhook_id: str):
    data = {"csrf": csrf_for(server, client)}
    return client.post(f"{TAB}/{webhook_id}/delete", data=data, follow_redirects=False)


def notice(page: Any) -> str:
    (said,) = re.findall(r'role="status"><span>(.*?)</span>', page.text)
    return said


def test_the_owner_adds_a_webhook_and_sees_its_secret_once(
    server: Starlette, owner: TestClient, refreshed: list[tuple[str, str]]
) -> None:
    empty = owner.get(TAB)
    made = add(server, owner)
    listed = owner.get(TAB)

    assert empty.status_code == 200
    assert 'aria-current="page">Webhooks</a>' in empty.text
    assert f'action="{TAB}"' in empty.text
    assert '<option value="staff">staff</option>' in empty.text
    assert "No webhook yet" in empty.text

    assert made.status_code == 200
    (kept,) = server.state.apps.database.webhooks("etienne", "shop")
    secret = webhook_secret(KEY.encode(), kept.id, 1)
    assert (kept.role, kept.url, kept.made_by) == ("staff", RUNNER, None)
    # Its secret, and the command that gives it to Hermes, each with a button that copies it.
    assert made.text.count(secret) == 4
    assert f"hermes webhook subscribe &lt;route&gt; --secret {secret}" in made.text
    assert "Standard Webhooks" in made.text and "<code>waiting</code>" in made.text
    assert refreshed == [("etienne", "shop")]

    # Listed with its role and address, never with its secret.
    assert listed.status_code == 200
    assert SECRET_PREFIX not in listed.text
    assert RUNNER in listed.text and "Not called yet" in listed.text
    assert f"<code>{kept.id}</code>" in listed.text
    assert f'action="{TAB}/{kept.id}/delete"' in listed.text


def test_the_tab_shows_how_each_webhook_s_last_call_went(
    server: Starlette, owner: TestClient
) -> None:
    database = server.state.apps.database
    hook = database.add_webhook("etienne", "shop", "staff", RUNNER, NOW)
    later = NOW + timedelta(minutes=5)
    database.record_webhook_call("etienne", "shop", hook.id, NOW, "503", ok=False)
    database.record_webhook_call("etienne", "shop", hook.id, later, "timeout", ok=False)

    page = owner.get(TAB).text

    row = page.split('id="webhook-list"')[1].split("</li>")[0]
    assert "Last called 11 Nov 2026, 12:05: timeout" in row
    assert "failing since 11 Nov 2026, 12:00" in row
    assert ">staff<" in row and "Failing" in row


def test_the_tab_says_why_a_webhook_isn_t_called(server: Starlette, owner: TestClient) -> None:
    database = server.state.apps.database
    hook = database.add_webhook("etienne", "shop", "staff", RUNNER, NOW)
    database.record_webhook_call("etienne", "shop", hook.id, NOW, "503", ok=False)
    # Its role is gone: nothing is sent, so it isn't failing, and its last call stays.
    later = NOW + timedelta(minutes=5)
    status = "skipped: the app no longer declares staff"
    database.record_webhook_call("etienne", "shop", hook.id, later, status, ok=False, called=False)

    page = owner.get(TAB).text

    row = page.split('id="webhook-list"')[1].split("</li>")[0]
    assert f"{status} · last called 11 Nov 2026, 12:00" in row
    assert "Last called" not in row and "Failing" not in row


def test_the_owner_deletes_a_webhook(
    server: Starlette, owner: TestClient, refreshed: list[tuple[str, str]]
) -> None:
    hook = server.state.apps.database.add_webhook("etienne", "shop", "staff", RUNNER, NOW)

    deleted = delete(server, owner, hook.id)
    again = delete(server, owner, hook.id)

    assert deleted.status_code == 303
    assert deleted.headers["location"] == f"{TAB}?notice=deleted"
    assert notice(owner.get(deleted.headers["location"])) == (
        "Webhook deleted. Its runner is called no more."
    )
    assert again.headers["location"] == f"{TAB}?notice=missing"
    assert server.state.apps.database.webhooks("etienne", "shop") == []
    # Only the delete that took one away.
    assert refreshed == [("etienne", "shop")]


def test_a_refused_webhook_says_why_on_the_page(
    server: Starlette, owner: TestClient, refreshed: list[tuple[str, str]]
) -> None:
    database = server.state.apps.database

    role = add(server, owner, role="boss")
    database.add_webhook("etienne", "shop", "staff", RUNNER, NOW)
    twice = add(server, owner)
    plain = add(server, owner, url="http://runner.example.com/hooks")
    inside = add(server, owner, url="https://inside.example.com/hooks")
    for n in range(MAX_WEBHOOKS - 1):
        database.add_webhook("etienne", "shop", "staff", f"{RUNNER}/{n}", NOW)
    full = add(server, owner, url=f"{RUNNER}/new")

    pages = (role, twice, plain, inside, full)
    assert [page.status_code for page in pages] == [400] * 5
    assert notice(role) == "etienne/shop has no role boss now: choose one of its roles."
    assert notice(twice) == (
        "etienne/shop already calls this address for staff: use the webhook it has."
    )
    assert notice(plain).startswith("A webhook calls only https:// addresses")
    assert notice(inside) == (
        "inside.example.com is at 10.0.0.5, a private address: a webhook calls only public "
        "addresses. Give the runner&#39;s public https:// address."
    )
    assert notice(full) == (
        f"etienne/shop has {MAX_WEBHOOKS} webhooks, the most an app may have. Delete one it "
        "no longer needs first."
    )
    # The form comes back as the owner filled it.
    assert 'value="https://inside.example.com/hooks"' in inside.text
    assert SECRET_PREFIX not in inside.text
    assert len(database.webhooks("etienne", "shop")) == MAX_WEBHOOKS
    assert refreshed == []


def test_a_server_without_a_secret_key_adds_no_webhook(
    tmp_path: Path, executor: LocalExecutor
) -> None:
    server = _server(_settings(tmp_path), executor)

    with signed_in(server) as client:
        page = client.get(TAB)
        added = add(server, client)

    said = "This server can&#39;t sign webhooks&#39; calls: it needs a CLIQUET_SECRET_KEY"
    assert said in page.text and f'action="{TAB}"' not in page.text
    assert added.status_code == 400 and said in notice(added)
    assert server.state.apps.database.webhooks("etienne", "shop") == []


def test_csrf_is_required(server: Starlette, owner: TestClient) -> None:
    hook = server.state.apps.database.add_webhook("etienne", "shop", "staff", RUNNER, NOW)

    made = owner.post(TAB, data={"role": "staff", "url": f"{RUNNER}/2"}, follow_redirects=False)
    gone = owner.post(f"{TAB}/{hook.id}/delete", data={"csrf": "wrong"}, follow_redirects=False)

    assert (made.status_code, gone.status_code) == (403, 403)
    assert server.state.apps.database.webhooks("etienne", "shop") == [hook]


@pytest.mark.parametrize("who", ["member", "stranger", "visitor"])
def test_only_the_owner_sees_or_changes_the_webhooks(
    server: Starlette, who: str, refreshed: list[tuple[str, str]]
) -> None:
    database = server.state.apps.database
    hook = database.add_webhook("etienne", "shop", "staff", RUNNER, NOW)
    sam = database.person_for(
        "https://example.eu.auth0.com/", "auth0|sam", "sam@example.com", "sam", NOW
    )
    if who == "member":
        member(database, sam, "etienne", "shop", "staff")

    with TestClient(server) as client:
        if who != "visitor":
            act_as(server, client, sam)
        csrf = server.state.web_auth.csrf_for_session(client.cookies.get("session")) or ""
        tab = client.get(TAB, follow_redirects=False)
        made = client.post(
            TAB, data={"role": "staff", "url": f"{RUNNER}/2", "csrf": csrf}, follow_redirects=False
        )
        gone = client.post(f"{TAB}/{hook.id}/delete", data={"csrf": csrf}, follow_redirects=False)

    for page in (tab, made, gone):
        if who == "visitor":
            assert page.status_code in (302, 303) and "/login" in page.headers["location"]
        else:
            assert page.status_code == 404
        assert RUNNER not in page.text
    assert database.webhooks("etienne", "shop") == [hook]
    assert refreshed == []


def test_a_webhook_s_call_given_up_is_its_own_kind_of_error(
    server: Starlette, owner: TestClient
) -> None:
    told = (
        "The webhook for staff at runner.example.com gave up after 5 tries: 503. Its runner "
        "still finds its work in the inbox and in what needs you."
    )
    database = server.state.apps.database
    database.keep_error("etienne", "shop", "e-1", NOW, "etienne", "staff", WEBHOOK_TOOL, told)
    (kept,) = database.errors("etienne", "shop", NOW)

    listed = owner.get("/manage/etienne/shop/errors").text
    page = owner.get("/manage/etienne/shop/errors/e-1").text

    assert summary(kept) == {
        "id": "e-1",
        "when": NOW.isoformat(),
        "during": "webhook",
        "role": "staff",
        "line": told,
    }
    row = listed.split("<tbody>")[1].split("</tr>")[0]
    assert 'A webhook for <span class="badge badge-ghost">staff</span>' in row
    assert WEBHOOK_TOOL not in row and told in row
    assert "gave up a call to its runner. The app's code didn't fail" in page
    assert "called <code>" not in page and told in page
