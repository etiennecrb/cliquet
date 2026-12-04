"""Calling webhooks: when a role of an app has work, its webhook's runner is called, merged over
a minute, called again about work still waiting, and a failed call tried again then given up,
with its owner told. Driven by a clock the tests move, a fake resolver and a fake network."""

import asyncio
import inspect
import json
import threading
from collections.abc import Callable, Iterator, Sequence
from datetime import datetime, timedelta
from pathlib import Path
from typing import Any

import anyio
import httpx
import pytest
from starlette.applications import Starlette
from starlette.testclient import TestClient

from cliquet import Caller
from cliquet import claims as cl
from cliquet_server.app import create_app
from cliquet_server.app_errors import WEBHOOK_TOOL
from cliquet_server.apps import Apps
from cliquet_server.db import Database, WebhookInfo
from cliquet_server.endpoints import Registry
from cliquet_server.executor import LocalExecutor
from cliquet_server.settings import Settings
from cliquet_server.webhook_calls import WebhookCalls, call_body
from cliquet_server.webhooks import webhook_secret

from .server_helpers import NOW, csrf_for, program, program_value, signed_in
from .test_server_webhooks import _hermes_standard, _hermes_v2

KEY = "k" * 40
RUNNER = "https://runner.example.com/hooks/intake"
# The runner's public address, as the fake resolver finds it.
PUBLIC = "93.184.215.14"
HEADER = '# /// script\n# dependencies = ["cliquet-sdk>=0.0.1,<0.1"]\n# ///\n'
DESK = (
    HEADER
    + '''\
"""Tickets from a helpdesk, for the intake team."""

import json

from cliquet import ActionContext, App, QueryContext, Screen

desk = App("desk", files=["log.json"], roles=["clerk", "intake"])

TICKET = desk.inbox_kind("ticket", "A customer's ticket.", add=["clerk"], roles=["intake"])


@desk.effect(roles=["clerk"], key="ticket")
def call_back(ctx: ActionContext, ticket: str) -> None:
    """Phone a ticket's customer back."""
    with open("log.json") as f:
        log = json.load(f)
    log[ticket] = "call back"
    with open("log.json", "w") as f:
        json.dump(log, f)


CALL_BACK = """<form data-call="call_back" data-args='{{ {"ticket": "t-7"} | tojson }}'>
<button>Call back</button></form>"""


@desk.view(roles=["clerk"])
def callbacks(ctx: QueryContext) -> Screen:
    """A clerk's button that asks for a ticket's customer to be called back."""
    return Screen(CALL_BACK)


@desk.query(roles=["clerk", "intake"])
def count(ctx: QueryContext) -> int:
    """Nothing much."""
    return 0
'''
)
CLERK = Caller("cleo", "clerk")
INTAKE = Caller("ida", "intake")
SUBJECT = "Refund for ACME"


async def resolve(host: str, port: int) -> Sequence[str]:
    """The fake network's names: the runner's is public, the inside one's private."""
    found = {"runner.example.com": [PUBLIC], "inside.example.com": ["10.0.0.5"]}
    if host not in found:
        raise OSError(f"unknown host {host}")
    return found[host]


class Runner:
    """A fake runner behind the fake network: every request it was sent, and what it answers
    each in turn, then 200."""

    def __init__(self) -> None:
        self.requests: list[httpx.Request] = []
        self.answers: list[httpx.Response | Exception] = []
        self.called = threading.Event()

    def __call__(self, request: httpx.Request) -> httpx.Response:
        self.requests.append(request)
        self.called.set()
        if self.answers:
            answer = self.answers.pop(0)
            if isinstance(answer, Exception):
                raise answer
            return answer
        return httpx.Response(200)

    @property
    def bodies(self) -> list[dict[str, Any]]:
        """Each call's body, as JSON."""
        return [json.loads(request.content) for request in self.requests]


class Desk:
    """etienne's desk, a webhook for its intake, the clock, the runner and the service."""

    def __init__(self, apps: Apps, clock: list[datetime], runner: Runner) -> None:
        self.apps, self.clock, self.runner = apps, clock, runner
        self.database: Database = apps.database
        self.hook = self.database.add_webhook("etienne", "desk", "intake", RUNNER, NOW)
        self.calls = self.service()

    def service(self) -> WebhookCalls:
        """A service, as the server makes one at each start."""
        transport = httpx.MockTransport(self.runner)
        return WebhookCalls(self.apps, transport=transport, resolve=resolve)

    def at(self, **delta: float) -> None:
        """Set the clock to `NOW` and `delta`."""
        self.clock[0] = NOW + timedelta(**delta)

    def add(self, id: str = "1", subject: str = SUBJECT) -> str:
        """Add a ticket, as the helpdesk's collector does, and give its key."""
        runtime = self.apps.live("etienne", "desk").runtime
        added = runtime.inbox_add(CLERK, "ticket", "helpdesk", id, subject, "Please refund.")
        return added["key"]

    def claim(self, *keys: str, minutes: int = 30) -> None:
        """Claim `keys` as the intake runner does."""
        claim = self.apps.live("etienne", "desk").runtime.take_claim(INTAKE, list(keys), minutes)
        assert isinstance(claim, cl.Record)

    def delete(self) -> None:
        """Delete the webhook, as its owner does."""
        assert self.database.delete_webhook("etienne", "desk", self.hook.id)

    def webhook(self) -> WebhookInfo:
        """The webhook as the database keeps it now."""
        (found,) = self.database.webhooks("etienne", "desk")
        return found

    def run(self, *steps: Callable[[], object]) -> None:
        """Run the service, without its own loop, for the length of `steps`, each a check or
        something done between two."""

        async def main() -> None:
            async with self.calls.running(checking=False):
                for step in steps:
                    done = step()
                    if inspect.isawaitable(done):
                        await done

        anyio.run(main)

    def errors(self) -> list[str]:
        """The texts of the errors kept for the desk's owner, oldest first."""
        kept = self.database.errors("etienne", "desk", self.clock[0], 100)
        assert all(one.tool == WEBHOOK_TOOL for one in kept)
        return [one.text for one in reversed(kept)]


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


def desk_folder(tmp_path: Path) -> Path:
    """The desk's app, as `cliquet new` makes one."""
    folder = tmp_path / "desk"
    (folder / "data").mkdir(parents=True)
    (folder / "app.py").write_text(DESK)
    (folder / "data" / "log.json").write_text("{}")
    return folder


@pytest.fixture
def desk(
    settings: Settings, database: Database, executor: LocalExecutor, tmp_path: Path
) -> Iterator[Desk]:
    clock = [NOW]
    apps = Apps(settings, database, executor, clock=lambda: clock[0])
    apps.import_folder(desk_folder(tmp_path), "etienne", "desk")
    yield Desk(apps, clock, Runner())
    apps.close()


def test_a_new_item_calls_the_runner_once_signed_with_its_secret(desk: Desk) -> None:
    desk.run(desk.calls.check, desk.add, desk.calls.check, desk.calls.check)

    (request,) = desk.runner.requests
    # To the address checked, the runner's name in its Host header.
    assert request.url == httpx.URL(f"https://{PUBLIC}/hooks/intake")
    assert request.headers["Host"] == "runner.example.com"
    assert request.extensions["sni_hostname"] == "runner.example.com"
    assert request.headers["webhook-id"].startswith("msg_")
    assert request.headers["webhook-timestamp"] == str(int(NOW.timestamp()))
    secret = webhook_secret(KEY.encode(), desk.hook.id, 1)
    headers = request.headers
    assert _hermes_standard(
        request.content,
        secret,
        headers["webhook-id"],
        headers["webhook-timestamp"],
        headers["webhook-signature"],
    )
    assert _hermes_v2(
        request.content, secret, headers["X-Webhook-Timestamp"], headers["X-Webhook-Signature-V2"]
    )
    assert desk.runner.bodies == [
        {
            "type": "cliquet.work",
            "app": "etienne/desk",
            "role": "intake",
            "waiting": 1,
            "new": 1,
            "sent_at": NOW.isoformat(),
            "text": "etienne/desk has 1 new item for intake",
        }
    ]
    # A signal, never data: no key, no subject, no text.
    for said in (b"ticket", b"i-1", b"ACME", b"refund"):
        assert said not in request.content.lower()
    called = desk.webhook()
    assert (called.last_called_at, called.last_status, called.failing_since) == (NOW, "200", None)


def test_items_added_within_a_minute_are_merged_into_the_next_call(desk: Desk) -> None:
    def five() -> None:
        desk.add("1")
        desk.calls.nudge("etienne", "desk")

    def four_more() -> None:
        desk.at(seconds=10)
        for id in "2345":
            desk.add(id)

    desk.run(
        five,
        desk.calls.check,
        four_more,
        desk.calls.check,
        lambda: desk.at(seconds=59),
        desk.calls.check,
        lambda: desk.at(seconds=60),
        desk.calls.check,
        lambda: desk.at(seconds=90),
        desk.calls.check,
    )

    assert [(one["waiting"], one["new"]) for one in desk.runner.bodies] == [(1, 1), (5, 4)]
    assert desk.runner.bodies[1]["text"] == "etienne/desk has 4 new items for intake"
    assert desk.runner.bodies[1]["sent_at"] == (NOW + timedelta(seconds=60)).isoformat()
    ids = {request.headers["webhook-id"] for request in desk.runner.requests}
    assert len(ids) == 2


def test_work_taken_within_the_minute_isn_t_called_about_again(desk: Desk) -> None:
    def four_more_taken() -> None:
        desk.at(seconds=10)
        keys = [desk.add(id) for id in "2345"]
        desk.claim(*keys)

    desk.run(
        desk.add,
        desk.calls.check,
        four_more_taken,
        desk.calls.check,
        lambda: desk.at(seconds=60),
        desk.calls.check,
    )

    assert [(one["waiting"], one["new"]) for one in desk.runner.bodies] == [(1, 1)]


def test_work_still_waiting_is_called_about_at_ten_minutes_and_an_hour(desk: Desk) -> None:
    steps: list[Callable[[], object]] = [desk.add, desk.calls.check]
    for minutes in (9, 10, 11, 30, 59, 60, 61, 300):
        steps += [lambda minutes=minutes: desk.at(minutes=minutes), desk.calls.check]
    desk.run(*steps)

    assert [one["sent_at"] for one in desk.runner.bodies] == [
        NOW.isoformat(),
        (NOW + timedelta(minutes=10)).isoformat(),
        (NOW + timedelta(minutes=60)).isoformat(),
    ]
    assert [one["text"] for one in desk.runner.bodies[1:]] == [
        "etienne/desk still has 1 item waiting for intake"
    ] * 2
    assert [one["new"] for one in desk.runner.bodies] == [1, 0, 0]


def test_work_a_lapsed_claim_left_is_new_again(desk: Desk) -> None:
    key = ""

    def added() -> None:
        nonlocal key
        key = desk.add()

    desk.run(
        added,
        desk.calls.check,
        lambda: desk.claim(key),
        desk.calls.check,
        # The claim lapses: the runner crashed before it finished.
        lambda: desk.at(minutes=31),
        desk.calls.check,
        lambda: desk.at(minutes=32),
        desk.calls.check,
    )

    assert [(one["new"], one["sent_at"]) for one in desk.runner.bodies] == [
        (1, NOW.isoformat()),
        (1, (NOW + timedelta(minutes=31)).isoformat()),
    ]


def test_a_failed_call_is_tried_again_under_its_id_then_given_up_and_told(desk: Desk) -> None:
    desk.runner.answers = [httpx.Response(503)] * 5
    # Each try after the one before: 30 s, 2 min, 10 min and an hour.
    tries = [0, 30, 150, 750, 4350]
    steps: list[Callable[[], object]] = [desk.add]
    for at in tries:
        steps += [
            lambda at=at: desk.at(seconds=at - 1),
            desk.calls.check,
            lambda at=at: desk.at(seconds=at),
            desk.calls.check,
        ]
    desk.run(*steps)

    requests = desk.runner.requests
    assert len(requests) == 5
    assert {request.headers["webhook-id"] for request in requests} == {
        requests[0].headers["webhook-id"]
    }
    # The same body each time, signed afresh: a runner refuses an old timestamp.
    assert {request.content for request in requests} == {requests[0].content}
    stamps = [int(request.headers["webhook-timestamp"]) for request in requests]
    assert stamps == [int(NOW.timestamp()) + at for at in tries]
    assert len({request.headers["webhook-signature"] for request in requests}) == 5
    secret = webhook_secret(KEY.encode(), desk.hook.id, 1)
    for request in requests:
        headers = request.headers
        assert _hermes_standard(
            request.content,
            secret,
            headers["webhook-id"],
            headers["webhook-timestamp"],
            headers["webhook-signature"],
        )
    failed = desk.webhook()
    assert (failed.last_status, failed.failing_since) == ("503", NOW)
    (told,) = desk.errors()
    assert told.startswith(
        "The webhook for intake at runner.example.com gave up after 5 tries: 503. "
    )
    assert "ACME" not in told and "ticket" not in told


def test_the_owner_is_told_of_calls_given_up_once_an_hour(desk: Desk) -> None:
    def refused(**at: float) -> Callable[[], None]:
        def step() -> None:
            desk.at(**at)
            desk.runner.answers = [httpx.Response(404)]
            desk.add(str(len(desk.runner.requests) + 1))

        return step

    desk.run(
        refused(minutes=0),
        desk.calls.check,
        refused(minutes=30),
        desk.calls.check,
        refused(minutes=60),
        desk.calls.check,
    )

    # A 404 is given up at once: a call is told of, and the next told within the hour isn't.
    assert len(desk.runner.requests) == 3
    assert len(desk.errors()) == 2
    assert desk.webhook().last_status == "404"


def test_a_client_error_is_given_up_at_once_but_a_timeout_or_408_tried_again(desk: Desk) -> None:
    request = httpx.Request("POST", RUNNER)
    desk.runner.answers = [
        httpx.ReadTimeout("slow", request=request),
        httpx.Response(408),
        httpx.ConnectError("down", request=request),
        httpx.Response(410),
    ]
    tries = [0, 30, 150, 750, 751]
    steps: list[Callable[[], object]] = [desk.add]
    for at in tries:
        steps += [lambda at=at: desk.at(seconds=at), desk.calls.check]
    desk.run(*steps)

    requests = desk.runner.requests
    assert len(requests) == 5
    (told,) = desk.errors()
    assert "gave up after 4 tries: 410." in told
    # Given up: the item passed its 10 minutes meanwhile, so a new call says it still waits.
    ids = [request.headers["webhook-id"] for request in requests]
    assert ids[:4] == [ids[0]] * 4 and ids[4] != ids[0]
    assert desk.runner.bodies[4]["text"] == "etienne/desk still has 1 item waiting for intake"
    assert desk.webhook().last_status == "200"


def test_one_call_is_in_flight_and_what_comes_meanwhile_goes_in_the_next(desk: Desk) -> None:
    desk.runner.answers = [httpx.Response(503)]
    desk.run(
        desk.add,
        desk.calls.check,
        lambda: desk.at(seconds=10),
        lambda: desk.add("2"),
        desk.calls.check,
        lambda: desk.at(seconds=30),
        desk.calls.check,
        lambda: desk.at(seconds=59),
        desk.calls.check,
        lambda: desk.at(seconds=60),
        desk.calls.check,
    )

    requests = desk.runner.requests
    ids = [request.headers["webhook-id"] for request in requests]
    assert ids[0] == ids[1] != ids[2]
    # The try says what the call said: the next one, what came meanwhile.
    assert [(one["waiting"], one["new"]) for one in desk.runner.bodies] == [(1, 1), (1, 1), (2, 1)]
    assert desk.runner.bodies[2]["sent_at"] == (NOW + timedelta(seconds=60)).isoformat()


def test_the_service_checks_every_app_on_its_own(desk: Desk) -> None:
    transport = httpx.MockTransport(desk.runner)
    calls = WebhookCalls(desk.apps, transport=transport, resolve=resolve, every=0.05)

    async def main() -> None:
        async with calls.running():
            # Added with no nudge, as an item that comes due or a claim that lapses.
            desk.add()
            assert await anyio.to_thread.run_sync(desk.runner.called.wait, 30)

    anyio.run(main)
    assert desk.runner.bodies[0]["new"] == 1


def test_retry_after_is_honoured_within_the_schedule(desk: Desk) -> None:
    desk.runner.answers = [
        httpx.Response(429, headers={"Retry-After": "120"}),
        httpx.Response(429, headers={"Retry-After": "99999"}),
    ]
    steps: list[Callable[[], object]] = [desk.add, desk.calls.check]
    # Not after 30 s, but after the 2 minutes asked; then never past an hour.
    for at in (30, 119, 120, 120 + 3599, 120 + 3600):
        steps += [lambda at=at: desk.at(seconds=at), desk.calls.check]
    desk.run(*steps)

    stamps = [int(request.headers["webhook-timestamp"]) for request in desk.runner.requests]
    assert stamps == [int(NOW.timestamp()) + at for at in (0, 120, 3720)]
    assert desk.webhook().failing_since is None


def test_a_retry_after_too_long_for_any_clock_waits_the_last_step(desk: Desk) -> None:
    desk.runner.answers = [httpx.Response(503, headers={"Retry-After": "9" * 30})]
    steps: list[Callable[[], object]] = [desk.add, desk.calls.check]
    for at in (3599, 3600):
        steps += [lambda at=at: desk.at(seconds=at), desk.calls.check]
    desk.run(*steps)

    stamps = [int(request.headers["webhook-timestamp"]) for request in desk.runner.requests]
    assert stamps == [int(NOW.timestamp()) + at for at in (0, 3600)]
    assert desk.webhook().last_status == "200"


def test_a_call_to_a_private_address_is_refused_and_recorded(desk: Desk) -> None:
    desk.database.delete_webhook("etienne", "desk", desk.hook.id)
    inside = desk.database.add_webhook(
        "etienne", "desk", "intake", "https://inside.example.com/hooks", NOW
    )
    desk.run(desk.add, desk.calls.check, lambda: desk.at(minutes=5), desk.calls.check)

    assert desk.runner.requests == []
    (found,) = desk.database.webhooks("etienne", "desk")
    assert (found.id, found.last_status) == (inside.id, "refused: private address")
    (told,) = desk.errors()
    assert told.startswith(
        "The webhook for intake at inside.example.com gave up after 1 try: "
        "refused: private address."
    )
    assert inside.id in told


def test_a_host_unknown_at_call_time_is_tried_again(desk: Desk) -> None:
    desk.database.delete_webhook("etienne", "desk", desk.hook.id)
    desk.database.add_webhook("etienne", "desk", "intake", "https://gone.example.com/hook", NOW)
    desk.run(desk.add, desk.calls.check)

    (found,) = desk.database.webhooks("etienne", "desk")
    assert found.last_status == "refused: unknown host"
    # Not given up yet: the name may come back.
    assert desk.errors() == []


def test_a_webhook_whose_role_is_gone_is_skipped(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    ghost = desk.database.add_webhook("etienne", "desk", "ghost", RUNNER, NOW)
    recorded: list[str] = []
    record = desk.database.record_webhook_call

    def counted(*args: Any, **kwargs: Any) -> WebhookInfo | None:
        recorded.append(args[4])
        return record(*args, **kwargs)

    monkeypatch.setattr(desk.database, "record_webhook_call", counted)
    desk.run(desk.add, desk.calls.check, lambda: desk.at(seconds=15), desk.calls.check)

    assert len(desk.runner.requests) == 1
    found = {one.id: one for one in desk.database.webhooks("etienne", "desk")}
    status = "skipped: the app no longer declares ghost"
    assert found[ghost.id].last_status == status
    # Recorded once, not at every check, and as no call: nothing was sent.
    assert recorded.count(status) == 1
    assert (found[ghost.id].last_called_at, found[ghost.id].failing_since) == (None, None)


def test_a_deleted_webhook_is_called_no_more(desk: Desk) -> None:
    desk.runner.answers = [httpx.Response(503)]
    desk.run(
        desk.add,
        desk.calls.check,
        desk.delete,
        lambda: desk.calls.refresh("etienne", "desk"),
        lambda: desk.at(seconds=30),
        desk.calls.check,
        lambda: desk.at(minutes=10),
        desk.calls.check,
    )

    assert len(desk.runner.requests) == 1
    assert desk.errors() == []


def test_a_deleted_webhook_leaves_nothing_behind(desk: Desk) -> None:
    ghost = desk.database.add_webhook("etienne", "desk", "ghost", RUNNER, NOW)
    desk.runner.answers = [httpx.Response(404)]

    def both_deleted() -> None:
        desk.delete()
        desk.database.delete_webhook("etienne", "desk", ghost.id)
        desk.calls.refresh("etienne", "desk")

    desk.run(desk.add, desk.calls.check, both_deleted, desk.calls.check)

    # The call given up was told of, and the ghost skipped: both forgotten with them.
    assert len(desk.runner.requests) == 1
    assert (desk.calls._states, desk.calls._told, desk.calls._skipped) == ({}, {}, {})


def test_a_reminder_of_work_taken_meanwhile_calls_nothing(desk: Desk) -> None:
    key = ""

    def added() -> None:
        nonlocal key
        key = desk.add()

    # The call is tried again while the item passes its 10 minutes, then taken.
    desk.runner.answers = [httpx.Response(503)] * 3
    steps: list[Callable[[], object]] = [added, desk.calls.check]
    for at in (30, 150, 600):
        steps += [lambda at=at: desk.at(seconds=at), desk.calls.check]
    steps += [lambda: desk.at(seconds=700), lambda: desk.claim(key), desk.calls.check]
    for at in (750, 900, 2400):
        steps += [lambda at=at: desk.at(seconds=at), desk.calls.check]
    desk.run(*steps)

    # The tries of the first call, and no other: nothing waits.
    assert [one["waiting"] for one in desk.runner.bodies] == [1] * 4
    assert len({request.headers["webhook-id"] for request in desk.runner.requests}) == 1


def test_a_call_skipped_mid_try_waits_for_it_before_the_next(
    desk: Desk, settings: Settings
) -> None:
    release = asyncio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        answer = desk.runner(request)
        if len(desk.runner.requests) == 1:
            await release.wait()
        return answer

    desk.calls = WebhookCalls(desk.apps, transport=httpx.MockTransport(held), resolve=resolve)

    async def first_held() -> None:
        desk.add()
        await desk.calls._pass(everything=True)
        await anyio.wait_all_tasks_blocked()

    async def skipped_then_back() -> None:
        # The secret key goes, then comes back, while the first call's try waits.
        desk.apps.settings = settings.model_copy(update={"secret_key": None})
        await desk.calls._pass(everything=True)
        desk.apps.settings = settings
        desk.add("2")
        await desk.calls._pass(everything=True)
        await anyio.wait_all_tasks_blocked()
        assert len(desk.runner.requests) == 1
        release.set()

    desk.run(first_held, skipped_then_back, desk.calls.check, desk.calls.check)

    ids = [request.headers["webhook-id"] for request in desk.runner.requests]
    assert len(ids) == 2 and ids[0] != ids[1]
    assert [(one["waiting"], one["new"]) for one in desk.runner.bodies] == [(1, 1), (2, 2)]


def test_a_try_that_ends_once_skipped_leaves_the_skip_recorded(
    desk: Desk, settings: Settings
) -> None:
    release = asyncio.Event()

    async def held(request: httpx.Request) -> httpx.Response:
        answer = desk.runner(request)
        await release.wait()
        return answer

    desk.calls = WebhookCalls(desk.apps, transport=httpx.MockTransport(held), resolve=resolve)

    async def skipped_mid_try() -> None:
        desk.add()
        await desk.calls._pass(everything=True)
        await anyio.wait_all_tasks_blocked()
        desk.apps.settings = settings.model_copy(update={"secret_key": None})
        await desk.calls._pass(everything=True)
        release.set()

    desk.run(skipped_mid_try, desk.calls.check, desk.calls.check)

    # The try that went is kept, then why the webhook isn't called again.
    hook = desk.webhook()
    assert (hook.last_called_at, hook.last_status) == (NOW, "skipped: no secret key")


def test_an_app_whose_roles_can_t_be_read_keeps_what_was_seen(
    desk: Desk, monkeypatch: pytest.MonkeyPatch
) -> None:
    kept_manifest = desk.apps.kept_manifest

    def unread() -> None:
        # Published, but neither kept nor running, as for a moment after a restart.
        desk.at(minutes=2)
        monkeypatch.setattr(desk.apps, "kept_manifest", lambda login, name: None)

    def read_again() -> None:
        desk.at(minutes=4)
        monkeypatch.setattr(desk.apps, "kept_manifest", kept_manifest)

    desk.run(desk.add, desk.calls.check, unread, desk.calls.check, read_again, desk.calls.check)

    # The item isn't new again.
    assert [one["new"] for one in desk.runner.bodies] == [1]


def test_after_a_restart_the_work_present_is_new_once(desk: Desk) -> None:
    desk.run(desk.add, desk.calls.check)
    desk.calls = desk.service()
    desk.at(seconds=5)
    desk.run(desk.calls.check, lambda: desk.at(seconds=90), desk.calls.check)

    assert [(one["new"], one["waiting"]) for one in desk.runner.bodies] == [(1, 1), (1, 1)]


def test_without_a_secret_key_nothing_is_called(
    desk: Desk, settings: Settings, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(desk.apps, "settings", settings.model_copy(update={"secret_key": None}))
    desk.run(desk.add, desk.calls.check, desk.calls.check)

    assert desk.runner.requests == []
    skipped = desk.webhook()
    assert (skipped.last_status, skipped.last_called_at) == ("skipped: no secret key", None)


def test_nothing_waiting_calls_nothing(desk: Desk) -> None:
    desk.run(desk.calls.check, lambda: desk.at(hours=2), desk.calls.check)

    assert desk.runner.requests == []
    assert desk.webhook().last_status is None


def test_a_call_s_text_says_how_much_is_new_or_still_waiting() -> None:
    def said(role: str | None, waiting: int, new: int) -> str:
        return json.loads(call_body("sam/support", role, waiting, new, NOW))["text"]

    assert said("intake", 3, 3) == "sam/support has 3 new items for intake"
    assert said("intake", 3, 0) == "sam/support still has 3 items waiting for intake"
    # An app without roles: its webhook calls about all of its work.
    assert said(None, 1, 1) == "sam/support has 1 new item"
    assert json.loads(call_body("sam/support", None, 1, 0, NOW))["role"] is None


class Served:
    """The whole server, with etienne's desk, a webhook for each of its roles, the fixed clock
    and the fake runner behind the fake network."""

    def __init__(self, server: Starlette, runner: Runner, hooks: dict[str, WebhookInfo]) -> None:
        self.server, self.runner, self.hooks = server, runner, hooks

    def called(self) -> tuple[str, dict[str, Any]]:
        """The one call made, once it is: the role it is about, as its webhook's signature
        says, and its body."""
        assert self.runner.called.wait(timeout=30)
        (request,) = self.runner.requests
        body = json.loads(request.content)
        secret = webhook_secret(KEY.encode(), self.hooks[body["role"]].id, 1)
        headers = request.headers
        assert _hermes_v2(
            request.content,
            secret,
            headers["X-Webhook-Timestamp"],
            headers["X-Webhook-Signature-V2"],
        )
        return body["role"], body


@pytest.fixture
def served(settings: Settings, executor: LocalExecutor, tmp_path: Path) -> Served:
    runner = Runner()
    server = create_app(
        settings,
        executor=executor,
        clock=lambda: NOW,
        webhook_transport=httpx.MockTransport(runner),
        webhook_resolve=resolve,
    )
    apps = server.state.apps
    apps.import_folder(desk_folder(tmp_path), "etienne", "desk", email="etienne@example.com")
    add = apps.database.add_webhook
    hooks = {role: add("etienne", "desk", role, RUNNER, NOW) for role in ("clerk", "intake")}
    return Served(server, runner, hooks)


def test_an_item_a_program_adds_calls_the_runner(served: Served) -> None:
    with TestClient(served.server):
        added = program(
            served.server,
            "etienne",
            'cliquet.inbox_add(kind="ticket", source="helpdesk", id="7", subject="Hello")',
            app="etienne/desk",
            role="clerk",
        )
        assert program_value(added)["key"] == "ticket:i-1"
        role, body = served.called()

    assert (role, body["new"]) == ("intake", 1)


def test_an_effect_a_screen_asks_for_calls_the_runner_of_its_role(served: Served) -> None:
    called = {"kind": "action", "name": "call_back", "arguments": {"ticket": "t-7"}}
    body = {"method": "tools/call", "params": {"name": "screen_call", "arguments": called}}
    with signed_in(served.server) as client:
        # A person's click, outside a program: the effect waits for an agent to claim it.
        answer = client.post("/apps/etienne/desk/clerk/rpc", json=body).json()
        assert not answer["isError"], answer
        role, said = served.called()

    assert (role, said["new"]) == ("clerk", 1)
    runtime = served.server.state.apps.live("etienne", "desk").runtime
    (effect,) = runtime.effects(Caller("cleo", "clerk"))
    assert (effect["key"], effect["status"]) == ("call_back:t-7", "waiting")


def test_an_item_added_from_the_app_s_page_calls_the_runner(served: Served) -> None:
    with signed_in(served.server) as client:
        form = {"csrf": csrf_for(served.server, client), "kind": "ticket", "subject": SUBJECT}
        added = client.post(
            "/apps/etienne/desk/clerk/inbox?view=", data=form, follow_redirects=False
        )
        assert added.status_code == 303, added.text
        role, said = served.called()

    assert (role, said["new"]) == ("intake", 1)


def test_each_call_of_an_app_s_server_nudges_its_webhooks(desk: Desk) -> None:
    nudged: list[tuple[str, str]] = []
    registry = Registry(desk.apps, nudge=lambda login, name: nudged.append((login, name)))

    async def main() -> None:
        server = await registry.app_server("etienne", "desk", "clerk", "cleo")
        # From the app's page, its inbox panel and the console's undo, and from a program.
        server.inbox_add_from_page("ticket", "From the page", "", {})
        server.call_built_in("history", {})
        server.call("count", {})

    anyio.run(main)
    assert nudged == [("etienne", "desk")] * 3
