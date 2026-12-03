"""The inbox in `cliquet.testing`: a test adds, lists and reads items as a caller does, and
reaches a kind's handler only through the inbox."""

from collections.abc import Callable
from typing import Any

import pytest
from conftest import WriteApp, module_name
from inbox_app import DATA, DESK
from tally_app import tally
from test_runtime import NOW

from cliquet.errors import Denied
from cliquet.manifest import load_app
from cliquet.testing import World, given


@pytest.fixture
def desk(write_app: WriteApp) -> tuple[Any, World]:
    """The desk app, and a world of it whose owner is sam."""
    path = write_app(DESK, header="")
    m = load_app(path, module_name(path)).module
    return m, given(m.desk, dict(DATA), now=NOW, owner="sam")


def test_a_test_adds_claims_and_completes_an_item(desk: tuple[Any, World]) -> None:
    m, world = desk
    collector = world.connect("collector", id="cron", token_id="tok-col", token_name="helpdesk")
    intake = world.connect("intake", id="ida", token_id="tok-in")
    added = collector.inbox_add(m.TICKET, "helpdesk", "4471", subject="Link expired")
    assert added == {"key": "ticket:i-1", "status": "waiting", "new": True, "handler": None}
    again = collector.inbox_add("ticket", "helpdesk", "4471", text="Other")
    assert (again["key"], again["new"]) == ("ticket:i-1", False)
    assert [one["subject"] for one in intake.inbox(m.TICKET)] == ["Link expired"]
    claimed = intake.take_claim(["ticket:i-1"])
    claimed.call(
        m.open_request, item="i-1", ticket="4471", customer="Acme", summary="Expired"
    ).expect_ok()
    assert intake.inbox_item("ticket:i-1")["status"] == "done"
    with pytest.raises(Denied):
        collector.inbox_item("ticket:i-1")


def test_a_handler_is_reached_through_the_inbox_alone(desk: tuple[Any, World]) -> None:
    m, world = desk
    collector = world.connect("collector", id="cron")
    intake = world.connect("intake", id="ida")
    intake.call(
        m.open_request, item="i-9", ticket="4471", customer="Acme", summary="Expired"
    ).expect_ok()
    with pytest.raises(TypeError, match="the handler of the kind status: only the inbox"):
        collector.call(m.copy_status, item={})
    added = collector.inbox_add(m.STATUS, "helpdesk", "4471", fields={"status": "solved"})
    assert added["handler"]["kept"] and added["status"] == "done"
    assert intake.query(m.requests)["r-1"]["status"] == "solved"


def test_an_item_s_file_goes_to_an_action(desk: tuple[Any, World]) -> None:
    m, world = desk
    owner = world.connect("account_owner", id="ann")
    intake = world.connect("intake", id="ida")
    owner.inbox_add(m.TICKET, "page", "c-1", files={"contract.txt": b"Signed."})
    intake.call(
        m.open_request,
        item="i-1",
        ticket="c-1",
        customer="Acme",
        summary="Contract",
        document="inbox:ticket:i-1/contract.txt",
    ).expect_ok()
    assert intake.query(m.requests)["r-1"]["document"] == "Signed."


def test_advancing_the_clock_moves_an_item_past_its_wait(desk: tuple[Any, World]) -> None:
    m, world = desk
    collector = world.connect("collector", id="cron")
    intake = world.connect("intake", id="ida")
    collector.inbox_add(m.TICKET, "helpdesk", "4471", subject="Link expired")
    assert intake.needs_you()["items"] == []
    world.advance(days=1)
    (item,) = intake.needs_you()["items"]
    assert (item["source"], item["key"], item["what"]) == ("inbox", "ticket:i-1", "Link expired")


def test_an_app_with_no_inbox_has_no_inbox_methods() -> None:
    world = given(tally, {}, now=NOW)
    caller = world.connect()
    calls: list[Callable[[], object]] = [
        lambda: caller.inbox_add("ticket", "helpdesk", "1"),
        caller.inbox,
        lambda: caller.inbox_item("ticket:i-1"),
    ]
    for call in calls:
        with pytest.raises(TypeError, match="no kind of item, so it has no inbox"):
            call()
