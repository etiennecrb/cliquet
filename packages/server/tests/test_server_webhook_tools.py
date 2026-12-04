"""The webhook tools on the person's endpoint, an app owner's alone: create_webhook shows the
secret once, with how to give it to Hermes, list_webhooks never shows one, and delete_webhook
stops the calls. A member, or anyone else, is refused."""

import json
from collections.abc import Iterator
from pathlib import Path

import pytest
from starlette.applications import Starlette

from cliquet.scaffold import write_template
from cliquet_server.access_tools import CREATE_WEBHOOK, DELETE_WEBHOOK, LIST_WEBHOOKS
from cliquet_server.app import create_app
from cliquet_server.builder.server import NOT_A_BUILDER
from cliquet_server.db import MAX_WEBHOOKS, Right
from cliquet_server.executor import LocalExecutor
from cliquet_server.settings import Settings
from cliquet_server.webhooks import webhook_secret

from .server_helpers import APPS, NOW, member, running, text, tools
from .test_server_token_tools import calls
from .test_server_webhook_calls import KEY, RUNNER, resolve

STAFF = {"app": "shop", "role": "staff", "url": RUNNER}


@pytest.fixture
def settings(tmp_path: Path) -> Settings:
    """Settings with a secret key, which a webhook's secret is derived from."""
    return Settings.from_env(
        {
            "CLIQUET_DATA_DIR": str(tmp_path / "cliquet-data"),
            "CLIQUET_DEV_LOGIN": "etienne",
            "CLIQUET_SECRET_KEY": KEY,
        }
    )


@pytest.fixture
def server(settings: Settings, executor: LocalExecutor) -> Starlette:
    """The server, with etienne's shop, and the fake network's names."""
    app = create_app(settings, executor=executor, clock=lambda: NOW, webhook_resolve=resolve)
    app.state.apps.import_folder(APPS / "stock", "etienne", "shop", email="etienne@example.com")
    return app


@pytest.fixture
def address(server: Starlette) -> Iterator[str]:
    with running(server) as where:
        yield where


def test_the_owner_makes_a_webhook_and_sees_its_secret_once(server: Starlette) -> None:
    made, listed = tools(server, (CREATE_WEBHOOK, STAFF), (LIST_WEBHOOKS, {"app": "shop"}))

    assert not made.is_error, text(made)
    data = made.structured_content
    assert data is not None
    (kept,) = server.state.apps.database.webhooks("etienne", "shop")
    secret = webhook_secret(KEY.encode(), kept.id, 1)
    assert data == {
        "webhook_id": kept.id,
        "app": "etienne/shop",
        "role": "staff",
        "url": RUNNER,
        "secret": secret,
    }
    said = text(made)
    assert said.startswith(
        f"Made the webhook {kept.id}: etienne/shop calls {RUNNER} when it has work for staff. "
        f"This is the only time its secret is shown: {secret}"
    )
    assert f"`hermes webhook subscribe <route> --secret {secret}`" in said
    assert "Standard Webhooks" in said
    assert (kept.role, kept.made_by, kept.created_at) == ("staff", None, NOW)

    # Listed, never with its secret.
    assert not listed.is_error
    assert secret not in text(listed)
    assert secret not in json.dumps(listed.structured_content)
    assert listed.structured_content == {
        "app": "etienne/shop",
        "webhooks": [
            {
                "webhook_id": kept.id,
                "role": "staff",
                "url": RUNNER,
                "made_by": None,
                "created_at": NOW.isoformat(),
                "last_called_at": None,
                "last_status": None,
                "failing_since": None,
            }
        ],
    }


def test_a_deleted_webhook_is_gone(server: Starlette) -> None:
    (made,) = tools(server, (CREATE_WEBHOOK, STAFF))
    assert made.structured_content is not None
    id, secret = made.structured_content["webhook_id"], made.structured_content["secret"]

    deleted, again, pasted, listed = tools(
        server,
        (DELETE_WEBHOOK, {"app": "etienne/shop", "webhook_id": id}),
        (DELETE_WEBHOOK, {"app": "shop", "webhook_id": id}),
        (DELETE_WEBHOOK, {"app": "shop", "webhook_id": secret}),
        (LIST_WEBHOOKS, {"app": "shop"}),
    )

    assert text(deleted) == (
        f"Deleted the webhook {id}: its runner is called no more about etienne/shop."
    )
    assert again.is_error
    assert text(again) == (
        f"etienne/shop has no webhook with the id {id!r}: call list_webhooks for its webhooks' ids."
    )
    # A secret pasted by mistake is never repeated.
    assert pasted.is_error and secret not in text(pasted)
    assert text(listed) == "etienne/shop has no webhook. create_webhook makes one."
    assert server.state.apps.database.webhooks("etienne", "shop") == []


def test_a_webhook_is_made_only_for_a_role_the_app_declares_and_a_public_address(
    server: Starlette,
) -> None:
    database = server.state.apps.database
    database.create_app("etienne", "notes", NOW)
    database.person_for("https://example.eu.auth0.com/", "auth0|ada", "ada@example.com", "ada", NOW)
    database.create_app("ada", "books", NOW)

    answers = tools(
        server,
        (CREATE_WEBHOOK, {**STAFF, "role": "boss"}),
        (CREATE_WEBHOOK, {"app": "shop", "url": RUNNER}),
        (CREATE_WEBHOOK, {**STAFF, "url": "http://runner.example.com/hook"}),
        (CREATE_WEBHOOK, {**STAFF, "url": "https://inside.example.com/hook"}),
        (CREATE_WEBHOOK, {**STAFF, "url": "https://gone.example.com/hook"}),
        (CREATE_WEBHOOK, {**STAFF, "app": "notes"}),
        (CREATE_WEBHOOK, {**STAFF, "app": "ada/books"}),
    )

    said = [text(answer) for answer in answers]
    assert all(answer.is_error for answer in answers), said
    assert said[0] == "You don't hold the role boss in etienne/shop. You hold owner and staff."
    assert said[1] == "Name your role in etienne/shop: you hold owner and staff."
    assert said[2].startswith("A webhook calls only https:// addresses")
    assert said[3] == (
        "inside.example.com is at 10.0.0.5, a private address: a webhook calls only public "
        "addresses. Give the runner's public https:// address."
    )
    assert said[4] == (
        "gone.example.com has no address Cliquet can find: check the runner's address."
    )
    assert said[5] == "etienne/notes isn't published yet: publish it before you add a webhook."
    assert said[6].startswith("Only ada builds ada/books.")
    assert database.webhooks("etienne", "shop") == []


def test_an_app_without_roles_has_a_webhook_for_all_of_its_work(
    server: Starlette, tmp_path: Path
) -> None:
    write_template(tmp_path / "notes", "notes")
    server.state.apps.import_folder(tmp_path / "notes", "etienne", "notes")

    made, named = tools(
        server,
        (CREATE_WEBHOOK, {"app": "notes", "url": RUNNER}),
        (CREATE_WEBHOOK, {"app": "notes", "url": RUNNER, "role": "staff"}),
    )

    assert made.structured_content is not None
    assert made.structured_content["role"] is None
    assert text(made).startswith(
        f"Made the webhook {made.structured_content['webhook_id']}: etienne/notes calls "
        f"{RUNNER} when it has work. "
    )
    assert named.is_error
    (kept,) = server.state.apps.database.webhooks("etienne", "notes")
    assert kept.role is None


def test_an_app_has_at_most_ten_webhooks(server: Starlette) -> None:
    made = tools(
        server,
        *((CREATE_WEBHOOK, {**STAFF, "url": f"{RUNNER}/{n}"}) for n in range(MAX_WEBHOOKS + 1)),
    )

    assert [answer.is_error for answer in made] == [False] * MAX_WEBHOOKS + [True]
    assert text(made[-1]).startswith("etienne/shop has 10 webhooks, the most an app may have.")


def test_without_a_secret_key_no_webhook_is_made(tmp_path: Path, executor: LocalExecutor) -> None:
    settings = Settings.from_env(
        {"CLIQUET_DATA_DIR": str(tmp_path / "data"), "CLIQUET_DEV_LOGIN": "etienne"}
    )
    server = create_app(settings, executor=executor, clock=lambda: NOW, webhook_resolve=resolve)
    server.state.apps.import_folder(APPS / "stock", "etienne", "shop")

    (refused,) = tools(server, (CREATE_WEBHOOK, STAFF))

    assert refused.is_error
    assert text(refused).startswith("This server can't sign webhooks' calls: it needs a ")
    assert server.state.apps.database.webhooks("etienne", "shop") == []


def test_only_the_owner_sets_an_app_s_webhooks(server: Starlette, address: str) -> None:
    database = server.state.apps.database
    (made,) = tools(server, (CREATE_WEBHOOK, STAFF))
    assert made.structured_content is not None
    id = made.structured_content["webhook_id"]
    # sam builds apps of his own, and is a member of etienne's shop; ada builds, and isn't.
    sam = database.person_for(
        "https://example.eu.auth0.com/", "auth0|sam", "sam@example.com", "sam", NOW
    )
    member(database, sam, "etienne", "shop", "staff")
    database.grant("sam", Right.BUILD)
    ada = database.person_for(
        "https://example.eu.auth0.com/", "auth0|ada", "ada@example.com", "ada", NOW
    )
    database.grant("ada", Right.BUILD)
    # And bob, a member who doesn't build.
    bob = database.person_for(
        "https://example.eu.auth0.com/", "auth0|bob", "bob@example.com", "bob", NOW
    )
    member(database, bob, "etienne", "shop", "staff")

    shop = {"app": "etienne/shop"}
    asked = [
        (CREATE_WEBHOOK, {**STAFF, **shop}),
        (LIST_WEBHOOKS, shop),
        (DELETE_WEBHOOK, {**shop, "webhook_id": id}),
    ]
    for person in (sam, ada):
        token = database.create_token(person.id, "Builder", NOW, days=90)[1]
        for answer in calls(address, token, *asked):
            assert answer.is_error
            assert text(answer).startswith("Only etienne builds etienne/shop. Name one of your ")
    token = database.create_token(bob.id, "Laptop", NOW, days=90)[1]
    for answer in calls(address, token, *asked):
        assert answer.is_error and text(answer) == NOT_A_BUILDER
    assert [one.id for one in database.webhooks("etienne", "shop")] == [id]
