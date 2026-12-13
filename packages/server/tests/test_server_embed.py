"""The embed API: the app Cliquet is embedded in makes its people's accounts by email, mints
tokens that act as each, revokes them and deletes accounts, over HTTP, with its secret, on a
server started with CLIQUET_AUTH=embed. Nobody signs in on a web page."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import httpx2
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet_server.app import create_app
from cliquet_server.db import EMBED_ISSUER, Right
from cliquet_server.embed import NO_SECRET, WRONG_SECRET
from cliquet_server.executor import LocalExecutor
from cliquet_server.limiter import Limits
from cliquet_server.me import ACCEPT, LIST, RUN
from cliquet_server.settings import Settings

from .server_helpers import APPS, NOW, app_client, app_status, git, running, text, unexpected

EMBED_TOKEN = "an-embed-token-that-is-at-least-32-characters"
SECRET_KEY = "a-secret-key-that-is-at-least-32-characters"
# Where the embedding app reaches Cliquet, on their compose network.
BASE_URL = "http://cliquet:8080"
SALE = 'app.record_sale(sku="TEA-SEN", quantity=1, receipt="{receipt}")'


def embed_settings(folder: Path) -> Settings:
    """An embedded server's settings, as a compose file gives them."""
    return Settings.from_env(
        {
            "CLIQUET_DATA_DIR": str(folder / "cliquet-data"),
            "CLIQUET_AUTH": "embed",
            "CLIQUET_EMBED_TOKEN": EMBED_TOKEN,
            "CLIQUET_SECRET_KEY": SECRET_KEY,
            "CLIQUET_BASE_URL": BASE_URL,
            "CLIQUET_ALLOW_REMOTE_LOCAL_EXECUTOR": "1",
        }
    )


@pytest.fixture
def embedded(tmp_path: Path, executor: LocalExecutor) -> Starlette:
    """An embedded server, with nobody on it yet."""
    return create_app(embed_settings(tmp_path), executor=executor, clock=lambda: NOW)


@pytest.fixture
def api(embedded: Starlette) -> Iterator[TestClient]:
    """A client of the embedded server that sends the embed secret."""
    headers = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with TestClient(embedded, headers=headers) as client:
        yield client


# A client of the embed API, over a socket or in memory, and what it answers.
type Client = httpx.Client | TestClient
type Answer = httpx.Response | httpx2.Response


def person(api: Client, login: str, email: str, *rights: str) -> Answer:
    """Make or find the person's account, and give the answer."""
    return api.put(f"/embed/people/{login}", json={"email": email, "rights": list(rights)})


def mint(api: Client, login: str, name: str, **more: Any) -> Answer:
    """Mint a token for the person."""
    return api.post(f"/embed/people/{login}/tokens", json={"name": name, **more})


def error(answer: Answer) -> str:
    """The reason of a JSON error, checking it is one."""
    assert answer.headers["content-type"] == "application/json"
    (reason,) = answer.json().values()
    return reason


def me_status(address: str, token: str) -> int:
    """The status of a request with `token` at the person's own endpoint."""
    headers = {"Authorization": f"Bearer {token}", "Accept": "application/json"}
    return httpx.post(f"{address}/me/mcp", json={}, headers=headers).status_code


def test_two_people_share_an_app_with_no_web_sign_in(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        ada = person(api, "ada", "ada@example.com", "build")
        bob = person(api, "bob", "bob@example.com")
        assert (ada.status_code, bob.status_code) == (201, 201)
        assert ada.json() == {"login": "ada", "email": "ada@example.com", "rights": ["build"]}
        assert bob.json() == {"login": "bob", "email": "bob@example.com", "rights": []}
        made = {login: mint(api, login, "Family assistant") for login in ("ada", "bob")}
        for answer in made.values():
            assert answer.status_code == 201, answer.text
            assert answer.json()["name"] == "embed: Family assistant"
            assert answer.json()["apps"] is None and answer.json()["expires_at"] is None
        tokens = {login: answer.json()["token"] for login, answer in made.items()}
        # The builder's published app.
        embedded.state.apps.import_folder(APPS / "stock", "ada", "shop")

        async def listed(login: str) -> dict[str, Any]:
            async with app_client(address, "/me/mcp", tokens[login]) as client:
                answer = await client.call_tool(LIST, {})
            assert not answer.is_error, text(answer)
            assert answer.structured_content is not None
            return answer.structured_content

        async def scenario() -> None:
            assert [one["app"] for one in (await listed("ada"))["apps"]] == ["ada/shop"]
            assert (await listed("bob"))["apps"] == []
            # Each person decides in the embedding app, which calls as them.
            async with app_client(address, "/me/mcp", tokens["ada"]) as client:
                shared = await client.call_tool(
                    "share_app", {"app": "shop", "email": "bob@example.com", "role": "staff"}
                )
            assert not shared.is_error, text(shared)
            assert [one["app"] for one in (await listed("bob"))["waiting"]] == ["ada/shop"]
            async with app_client(address, "/me/mcp", tokens["bob"]) as client:
                accepted = await client.call_tool(ACCEPT, {"app": "ada/shop"})
                assert not accepted.is_error, text(accepted)
                sold = await client.call_tool(
                    RUN, {"app": "ada/shop", "code": SALE.format(receipt="R-1"), "remark": "Sold"}
                )
                assert not sold.is_error, text(sold)
                history = await client.call_tool(
                    RUN, {"app": "ada/shop", "code": "cliquet.history(limit=1)", "read_only": True}
                )
            (latest,) = history.structured_content["result"]
            assert (latest["caller"], latest["agent"]) == ("bob", "embed: Family assistant")
            assert [one["app"] for one in (await listed("bob"))["apps"]] == ["ada/shop"]

        anyio.run(scenario)
    # The change the embedding app made as bob says so in its history.
    folder = embedded.state.apps.repo("ada", "shop").folder
    assert "App-Agent: embed: Family assistant" in git(folder, "log", "-1", "--format=%B")


def test_every_request_needs_the_secret(embedded: Starlette) -> None:
    with TestClient(embedded) as client:
        anyone = client.get("/embed/people/ada")
        wrong = client.get("/embed/people/ada", headers={"Authorization": "Bearer guess"})
        odd = client.get("/embed/people/ada", headers=[(b"Authorization", b"Bearer \xc3\xa9")])
        # Even where nothing is.
        nowhere = client.get("/embed/nothing")
        right = {"Authorization": f"Bearer {EMBED_TOKEN}"}
        missing = client.get("/embed/nothing", headers=right)
        unused = client.post("/embed/people/ada", headers=right)

    assert anyone.status_code == wrong.status_code == odd.status_code == nowhere.status_code == 401
    assert error(anyone) == error(nowhere) == NO_SECRET
    assert anyone.headers["www-authenticate"] == "Bearer"
    assert error(wrong) == error(odd) == WRONG_SECRET
    assert wrong.headers["www-authenticate"].startswith('Bearer error="invalid_token"')
    assert missing.status_code == 404
    assert "the API is under /embed/people/<login>" in error(missing)
    assert unused.status_code == 405 and error(unused) == "POST isn't taken at /embed/people/ada."


def test_guesses_and_the_secret_s_calls_count_apart(
    tmp_path: Path, executor: LocalExecutor
) -> None:
    limits = Limits(calls_at_once=8, calls_per_minute=3, sandbox_runs_per_hour=300)
    server = create_app(embed_settings(tmp_path), executor=executor, limits=limits)
    right = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    wrong = {"Authorization": "Bearer guess"}
    # The second client sends its requests to the server the first one started.
    elsewhere = TestClient(server, client=("10.0.0.2", 1))
    with TestClient(server) as client:
        guesses = [client.get("/embed/people/ada", headers=wrong) for _ in range(3)]
        # Over its address's limit, a wrong attempt waits.
        guessed = client.get("/embed/people/ada", headers=wrong)
        # Its address is not the embedding app's: behind a proxy, all requests share one.
        calls = [client.get("/embed/people/ada", headers=right) for _ in range(3)]
        # The calls with the secret have their own limit, which guesses never filled.
        called = client.get("/embed/people/ada", headers=right)
        # Another address guesses within its own.
        other = elsewhere.get("/embed/people/ada", headers=wrong)

    assert [one.status_code for one in guesses] == [401, 401, 401]
    assert [one.status_code for one in calls] == [404, 404, 404]
    assert guessed.status_code == called.status_code == 429
    for over in (guessed, called):
        assert int(over.headers["retry-after"]) >= 1
        assert error(over).startswith("Too many calls to the embed API: at most 3 a minute.")
    assert other.status_code == 401


def test_a_person_is_made_then_found_with_the_rights_given(
    embedded: Starlette, api: TestClient
) -> None:
    # The server's first person doesn't build unless the embedding app says so.
    first = person(api, "ada", "ada@example.com")
    assert first.status_code == 201 and first.json()["rights"] == []
    database = embedded.state.database
    ada = database.person_by_login("ada")
    assert ada is not None and ada.email_verified
    assert (ada.issuer, ada.subject) == (EMBED_ISSUER, "embed:ada")

    # Sent again, it is the same account, with the rights given now.
    again = person(api, "ada", "Ada@Example.com", "build")
    assert again.status_code == 200
    assert again.json() == {"login": "ada", "email": "ada@example.com", "rights": ["build"]}
    assert api.get("/embed/people/ada").json()["rights"] == ["build"]
    # A right the embedding app doesn't give stays.
    database.grant("ada", Right.PLUS)
    assert person(api, "ada", "ada@example.com").json()["rights"] == ["plus"]
    assert database.person_by_login("ada").id == ada.id

    refused = {
        "/embed/people/Ada": {"email": "ada@example.com", "rights": []},
        "/embed/people/embed": {"email": "e@example.com", "rights": []},
        "/embed/people/sam": {"email": "not an email", "rights": []},
        "/embed/people/tom": {"email": "tom@example.com", "rights": ["plus"]},
        "/embed/people/ann": {"email": "ann@example.com"},
    }
    reasons = [error(api.put(path, json=body)) for path, body in refused.items()]
    assert "characters a login can't hold" in reasons[0]
    assert reasons[1] == "'embed' is kept for Cliquet's own pages. Choose another login."
    assert reasons[2] == "'not an email' is not an email address: send the person's email address."
    assert reasons[3].startswith("The body is wrong: rights.0:")
    assert reasons[4] == "The body is wrong: rights: Field required."
    nothing = api.put("/embed/people/sam", content=b"{")
    assert nothing.status_code == 400 and error(nothing).startswith("The body is wrong:")
    assert api.get("/embed/people/sam").status_code == 404


def test_a_login_or_an_email_held_otherwise_is_refused(
    embedded: Starlette, api: TestClient
) -> None:
    database = embedded.state.database
    database.person_for("https://example.eu.auth0.com/", "auth0|sam", "sam@example.com", "sam", NOW)
    assert person(api, "ada", "ada@example.com").status_code == 201
    assert person(api, "gone", "gone@example.com").status_code == 201
    assert api.delete("/embed/people/gone").status_code == 204

    conflicts = {
        "sam": ("sam@example.com", "wasn't made by the embedding app"),
        "ada": ("other@example.com", "has another email, which can't change here"),
        "gone": ("gone@example.com", "was deleted, and its login is kept"),
        "bob": ("ada@example.com", "Another account already has the email 'ada@example.com'"),
        "sammy": ("sam@example.com", "Another account already has the email 'sam@example.com'"),
    }
    for login, (email, reason) in conflicts.items():
        answer = person(api, login, email)
        assert answer.status_code == 409, login
        assert reason in error(answer)
    assert database.person_by_login("bob") is None
    assert database.person_by_login("ada").email == "ada@example.com"


def test_an_account_waiting_for_its_email_is_taken_over(
    embedded: Starlette, api: TestClient
) -> None:
    apps = embedded.state.apps
    apps.import_folder(APPS / "stock", "cleo", "shop", email="cleo@example.com")
    # Under another login, the account waiting for the email is left as it is.
    elsewhere = person(api, "cleopatra", "cleo@example.com")
    assert elsewhere.status_code == 409
    assert error(elsewhere) == (
        "The account cleo already has the email 'cleo@example.com', and waits for it: make the "
        "account with the login cleo to take it over."
    )
    assert apps.database.person_by_login("cleo").issuer is None

    taken = person(api, "cleo", "cleo@example.com", "build")
    assert taken.status_code == 200
    assert taken.json() == {"login": "cleo", "email": "cleo@example.com", "rights": ["build"]}
    cleo = apps.database.person_by_identity(EMBED_ISSUER, "embed:cleo")
    assert cleo is not None and cleo.login == "cleo"
    assert [info.name for info in apps.database.apps("cleo")] == ["shop"]


def test_an_account_waiting_with_no_email_takes_the_one_given(
    embedded: Starlette, api: TestClient
) -> None:
    apps = embedded.state.apps
    # As `cliquet-server import --owner` makes, without --email.
    apps.import_folder(APPS / "stock", "dora", "shop")
    apps.import_folder(APPS / "stock", "cleo", "shop", email="cleo@example.com")
    assert apps.database.person_by_login("dora").email is None

    taken = person(api, "dora", "dora@example.com")
    assert taken.status_code == 200
    assert taken.json() == {"login": "dora", "email": "dora@example.com", "rights": []}
    dora = apps.database.person_by_identity(EMBED_ISSUER, "embed:dora")
    assert dora is not None and dora.email_verified
    assert [info.name for info in apps.database.apps("dora")] == ["shop"]
    # One waiting for another email stays as it is.
    other = person(api, "cleo", "cleopatra@example.com")
    assert other.status_code == 409
    assert "has another email, which can't change here" in error(other)
    assert apps.database.person_by_login("cleo").issuer is None


def test_the_shares_waiting_for_an_email_arrive_with_its_account(
    embedded: Starlette, api: TestClient
) -> None:
    apps = embedded.state.apps
    apps.import_folder(APPS / "stock", "ada", "shop", email="ada@example.com")
    apps.database.share("ada", "shop", "bob@example.com", "staff", NOW)
    assert person(api, "bob", "bob@example.com").status_code == 201
    bob = apps.database.person_by_login("bob")
    pending = apps.database.pending_shares(bob.id)
    assert [(one.login, one.name, one.role) for one in pending] == [("ada", "shop", "staff")]
    assert apps.database.pending_invitations("ada", "shop") == []


def test_a_token_works_everywhere_or_for_its_apps_only(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        assert person(api, "ada", "ada@example.com", "build").status_code == 201
        embedded.state.apps.import_folder(APPS / "stock", "ada", "shop")
        everywhere = mint(api, "ada", "Assistant", days=30)
        till = mint(api, "ada", "Till", apps=[{"app": "ada/shop", "role": "staff"}])
        wrong = {
            "no app": mint(api, "ada", "W", apps=[{"app": "ada/nope"}]),
            "no role": mint(api, "ada", "W", apps=[{"app": "ada/shop"}]),
            "no apps": mint(api, "ada", "W", apps=[]),
            "odd days": mint(api, "ada", "W", days=45),
            "long name": mint(api, "ada", "x" * 54),
            "extra": mint(api, "ada", "W", scope="all"),
        }

        assert everywhere.status_code == till.status_code == 201
        assert everywhere.json()["expires_at"] == (NOW + timedelta(days=30)).isoformat()
        assert till.json()["apps"] == [{"app": "ada/shop", "role": "staff"}]
        assert till.json()["expires_at"] is None
        for name, answer in wrong.items():
            assert answer.status_code == 400, name
        assert error(wrong["no app"]) == (
            "For ada: There is no app ada/nope for you. Call list_apps to see the apps you may use."
        )
        assert "Name your role in ada/shop" in error(wrong["no role"])
        assert error(wrong["odd days"]) == (
            "A token works for 7, 30, 90 or 365 days, or for good with days null: choose one."
        )
        assert "1 to 53 characters" in error(wrong["long name"])
        # The token for everywhere works on the person's endpoint, and the limited one on its
        # app's own address only, each as any token of the person's would.
        assert me_status(address, everywhere.json()["token"]) not in (401, 403)
        assert app_status(address, everywhere.json()["token"], "ada/shop") == 403
        assert me_status(address, till.json()["token"]) == 403
        assert app_status(address, till.json()["token"], "ada/shop") not in (401, 403)

        listed = api.get("/embed/people/ada/tokens").json()["tokens"]
        assert [one["name"] for one in listed] == ["embed: Till", "embed: Assistant"]
        assert "cliquet_" not in str(listed)


def test_minting_a_name_again_replaces_its_token(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        person(api, "ada", "ada@example.com")
        first = mint(api, "ada", "Phone").json()
        second = mint(api, "ada", "Phone").json()

        assert first["revoked"] == []
        assert second["revoked"] == [{"id": first["id"], "name": "embed: Phone"}]
        assert first["id"] != second["id"] and first["token"] != second["token"]
        assert me_status(address, first["token"]) == 401
        assert me_status(address, second["token"]) not in (401, 403)
        listed = api.get("/embed/people/ada/tokens").json()["tokens"]
        assert [(one["id"], one["name"]) for one in listed] == [(second["id"], "embed: Phone")]


def test_a_refused_mint_keeps_the_token_of_its_name(embedded: Starlette) -> None:
    database = embedded.state.database
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        person(api, "ada", "ada@example.com", "build")
        embedded.state.apps.import_folder(APPS / "stock", "ada", "shop")
        kept = mint(api, "ada", "Phone").json()
        staff, owner = ({"app": "ada/shop", "role": role} for role in ("staff", "owner"))
        refused = {
            "no apps": mint(api, "ada", "Phone", apps=[]),
            "two roles in one app": mint(api, "ada", "Phone", apps=[staff, owner]),
            "a lifetime": mint(api, "ada", "Phone", days=2),
        }
        # Someone whose email isn't verified, from a sign-in before the server was embedded.
        una = database.person_for("https://example.eu.auth0.com/", "auth0|una", None, "una", NOW)
        _, before, _ = database.replace_embedded_token(una.id, "embed: Phone", NOW, None, None)
        unverified = mint(api, "una", "Phone")

        for why, answer in refused.items():
            assert answer.status_code == 400, why
        assert "at least one app" in error(refused["no apps"])
        assert "one role in each app" in error(refused["two roles in one app"])
        assert unverified.status_code == 400
        assert "Verify your email address" in error(unverified)
        for token in (kept["token"], before):
            assert me_status(address, token) not in (401, 403)
        listed = api.get("/embed/people/ada/tokens").json()["tokens"]
        assert [one["id"] for one in listed] == [kept["id"]]


def test_a_replaced_token_takes_the_tokens_it_made_with_it(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        person(api, "ada", "ada@example.com", "build")
        embedded.state.apps.import_folder(APPS / "stock", "ada", "shop")
        assistant = mint(api, "ada", "Assistant").json()

        async def make_worker() -> dict[str, Any]:
            async with app_client(address, "/me/mcp", assistant["token"]) as client:
                apps = [{"app": "ada/shop", "role": "staff"}]
                made = await client.call_tool("create_token", {"name": "Worker", "apps": apps})
            assert not made.is_error, text(made)
            assert made.structured_content is not None
            return made.structured_content

        worker = anyio.run(make_worker)
        assert app_status(address, worker["token"], "ada/shop") not in (401, 403)
        again = mint(api, "ada", "Assistant").json()

        assert again["revoked"] == [
            {"id": assistant["id"], "name": "embed: Assistant"},
            {"id": worker["token_id"], "name": "Worker"},
        ]
        assert me_status(address, assistant["token"]) == 401
        assert app_status(address, worker["token"], "ada/shop") == 401
        assert me_status(address, again["token"]) not in (401, 403)


def test_a_token_is_revoked(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        person(api, "ada", "ada@example.com")
        person(api, "bob", "bob@example.com")
        made = mint(api, "ada", "Phone").json()
        # Only the person's own token.
        assert api.delete(f"/embed/people/bob/tokens/{made['id']}").status_code == 404
        assert api.delete(f"/embed/people/ada/tokens/{made['id']}").status_code == 204
        again = api.delete(f"/embed/people/ada/tokens/{made['id']}")
        assert again.status_code == 404
        assert error(again) == f"ada has no token {made['id']!r}: list their tokens for the ids."
        assert me_status(address, made["token"]) == 401
        assert api.get("/embed/people/ada/tokens").json() == {"tokens": []}


def test_an_account_is_deleted(embedded: Starlette) -> None:
    secret = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    with running(embedded) as address, httpx.Client(base_url=address, headers=secret) as api:
        person(api, "ada", "ada@example.com", "build")
        embedded.state.apps.import_folder(APPS / "stock", "ada", "shop")
        token = mint(api, "ada", "Phone").json()["token"]
        assert api.delete("/embed/people/ada").status_code == 204

        assert me_status(address, token) == 401
        assert api.get("/embed/people/ada").status_code == 404
        assert api.delete("/embed/people/ada").status_code == 404
        assert api.get("/embed/people/ada/tokens").status_code == 404
        assert mint(api, "ada", "Phone").status_code == 404
        assert embedded.state.database.apps("ada") == []
        assert not embedded.state.apps.owner_folder("ada").exists()


def test_nobody_has_no_account(api: TestClient) -> None:
    for answer in (
        api.get("/embed/people/nobody"),
        api.get("/embed/people/No-Body"),
        api.delete("/embed/people/nobody"),
        api.get("/embed/people/nobody/tokens"),
        mint(api, "nobody", "Phone"),
        api.delete("/embed/people/nobody/tokens/tok_0000000000000000"),
    ):
        assert answer.status_code == 404
        assert "make the account first" in error(answer)


def test_other_modes_have_no_embed_api(
    server: Starlette, tmp_path: Path, executor: LocalExecutor
) -> None:
    signed_off = Settings.from_env({"CLIQUET_DATA_DIR": str(tmp_path / "none")})
    assert signed_off.auth == "none" and server.state.settings.auth == "dev"
    headers = {"Authorization": f"Bearer {EMBED_TOKEN}"}
    for other in (server, create_app(signed_off, executor=executor)):
        with TestClient(other, headers=headers) as client:
            assert person(client, "ada", "ada@example.com").status_code == 404
            assert client.get("/embed/people/etienne").status_code == 404
        assert other.state.database.person_by_login("ada") is None


def test_an_unexpected_failure_answers_json(
    embedded: Starlette, api: TestClient, monkeypatch: pytest.MonkeyPatch, caplog
) -> None:
    assert person(api, "ada", "ada@example.com").status_code == 201

    def broken(person_id: int) -> list:
        raise RuntimeError("the disk is away")

    monkeypatch.setattr(embedded.state.database, "tokens", broken)
    failed = api.get("/embed/people/ada/tokens")
    assert failed.status_code == 500
    assert error(failed) == "GET /embed/people/ada/tokens failed unexpectedly: try again later."
    (logged,) = unexpected(caplog)
    assert logged.getMessage() == "unexpected: GET /embed/people/ada/tokens failed"
    assert logged.exc_info is not None
