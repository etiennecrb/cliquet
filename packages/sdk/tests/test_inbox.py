"""The inbox, as the runtime serves it: adding items, applying them with their kind's handler,
and listing and reading them."""

import base64
from collections.abc import Iterator
from pathlib import Path

import pytest
from inbox_app import (
    ACCOUNT_OWNER,
    COLLECTOR,
    DESK,
    INTAKE,
    OWNER,
    READER,
    Desk,
    desk_at,
)

from cliquet import tools
from cliquet.errors import Denied, Refused
from cliquet.runtime import HANDLER_FAILED, Refusal, inbox_files
from cliquet.worker import InvalidArguments


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    yield from desk_at(tmp_path / "desk")


def test_a_collector_adds_tickets_and_the_same_one_twice_keeps_one_item(desk: Desk) -> None:
    first = desk.add(text="The signing link expired.", fields={"customer": "Acme"})
    assert first == {"key": "ticket:i-1", "status": "waiting", "new": True, "handler": None}
    assert desk.add(id="4472")["key"] == "ticket:i-2"
    desk.at(5)
    again = desk.add(text="Something else", fields={"customer": "Other"})
    assert again == {"key": "ticket:i-1", "status": "waiting", "new": False, "handler": None}
    item = desk.rt.inbox_item(INTAKE, "ticket:i-1")
    assert (item["text"], item["fields"]) == ("The signing link expired.", {"customer": "Acme"})
    # Added at 18:30 in Paris, the app's zone, as the answer says.
    assert item["added"] == "2026-11-10T18:30:00+01:00"
    assert [one["key"] for one in desk.rt.inbox_list(INTAKE)] == ["ticket:i-1", "ticket:i-2"]


def test_a_handler_applies_its_items_with_no_agent(desk: Desk) -> None:
    desk.rt.call(INTAKE, "open_request", {"item": "i-9", "ticket": "4471", "customer": "Acme",
                                          "summary": "Link expired"})  # fmt: skip
    desk.at(10)
    added = desk.add("status", "4471", fields={"status": "solved"})
    handled = added["handler"]
    assert handled["kept"] and handled["refusal"] is None
    assert (added["new"], added["status"]) == (True, "done")
    (request,) = desk.requests().values()
    assert request["status"] == "solved"
    # In the app's zone, as ctx.now is.
    assert request["status_at"] == "2026-11-10T18:40:00+01:00"
    assert f"App-Completed: {added['key']}" in desk.trailers(handled["commit"])
    item = desk.rt.inbox_item(INTAKE, added["key"])
    assert (item["status"], item["commit"]) == ("done", handled["commit"])
    assert item["done_at"] == "2026-11-10T18:40:00+01:00"
    # A repeat keeps the item, and never runs the handler again.
    head = desk.rt.store.head()
    again = desk.add("status", "4471", fields={"status": "open"})
    assert again == {"key": added["key"], "status": "done", "new": False, "handler": None}
    assert desk.rt.store.head() == head


def test_a_refused_item_waits_with_its_refusal(desk: Desk) -> None:
    nothing = desk.add("status", "4471", fields={"status": "solved"})
    message = "No request comes from ticket 4471 yet."
    assert nothing["handler"] == {"kept": False, "commit": None, "refusal": message}
    assert nothing["status"] == "waiting"
    desk.rt.call(INTAKE, "open_request", {"item": "i-9", "ticket": "4472", "customer": "Acme",
                                          "summary": "Link expired"})  # fmt: skip
    head = desk.rt.store.head()
    broken = desk.add("status", "4472", fields={"status": "lost"})
    refusal = broken["handler"]["refusal"]
    assert refusal == "Refused by A request's status is open, pending or solved: r-1 is lost."
    assert desk.rt.store.head() == head
    listed = desk.rt.inbox_list(INTAKE, kind="status")
    assert [(one["key"], one["refusal"]) for one in listed] == [
        (nothing["key"], message),
        (broken["key"], refusal),
    ]


def test_a_handler_that_fails_leaves_its_item_waiting(tmp_path: Path) -> None:
    source = DESK.replace('item.fields["status"]', 'item.fields["missing"]')
    for desk in desk_at(tmp_path / "desk", source):
        desk.rt.call(INTAKE, "open_request", {"item": "i-9", "ticket": "4471", "customer": "Acme",
                                              "summary": "Link expired"})  # fmt: skip
        with pytest.raises(Exception, match="missing"):
            desk.add("status", "4471", fields={"status": "solved"})
        (item,) = desk.rt.inbox_list(INTAKE, kind="status")
        assert item["refusal"] == HANDLER_FAILED.format(handler="copy_status")
        assert item["status"] == "waiting"


def test_an_owner_whose_role_may_not_call_the_handler_leaves_it_to_an_agent(desk: Desk) -> None:
    added = desk.add("status", "4471", caller=OWNER, fields={"status": "solved"})
    refusal = added["handler"]["refusal"]
    assert refusal.startswith("Denied: ") and "copy_status" in refusal
    assert added["status"] == "waiting"


def test_a_handler_is_a_function_of_no_role(desk: Desk) -> None:
    manifest = desk.rt.manifest
    for role in ("owner", "collector", "intake", "account_owner", "reader"):
        access = tools.access(manifest, role, owner=role == "owner")
        assert "copy_status" not in access.actions
    with pytest.raises(InvalidArguments, match="no action 'copy_status'"):
        desk.rt.call(COLLECTOR, "copy_status", {"item": {}})


def test_who_may_add_list_and_read_items(desk: Desk) -> None:
    desk.add(caller=ACCOUNT_OWNER, id="9")
    for caller in (INTAKE, READER):
        with pytest.raises(Denied, match="not a kind of item you may add"):
            desk.add(caller=caller)
    with pytest.raises(Denied, match="not a kind of item you may add"):
        desk.add("invented")
    for caller in (COLLECTOR, ACCOUNT_OWNER, READER):
        with pytest.raises(Denied, match="not a kind of item you may handle"):
            desk.rt.inbox_list(caller, kind="ticket")
        assert desk.rt.inbox_list(caller) == []
        with pytest.raises(Denied, match="no item of the inbox you may read"):
            desk.rt.inbox_item(caller, "ticket:i-1")
    assert [one["key"] for one in desk.rt.inbox_list(OWNER)] == ["ticket:i-1"]
    assert desk.rt.inbox_item(OWNER, "ticket:i-1")["id"] == "9"
    with pytest.raises(Denied, match="no item of the inbox you may read"):
        desk.rt.inbox_item(INTAKE, "ticket:i-2")


def test_the_lists_take_their_arguments_as_they_are_described(desk: Desk) -> None:
    for number in range(3):
        desk.at(number)
        desk.add(id=str(number), subject="Billing" if number else "Login")
    listed = desk.rt.inbox_list(INTAKE, subject="Billing", limit=1)
    assert [one["id"] for one in listed] == ["1"]
    assert desk.rt.inbox_list(INTAKE, status="claimed") == []
    assert desk.rt.inbox_list(INTAKE, status="done") == []
    for wrong in ({"status": "new"}, {"limit": 0}, {"limit": 101}, {"subject": 3}):
        with pytest.raises(InvalidArguments):
            desk.rt.inbox_list(INTAKE, **wrong)


def test_an_item_takes_at_most_2_5_mb_of_files(desk: Desk) -> None:
    most = 5 * 1024 * 1024 // 2
    files = {"a.pdf": b"%" * (most - 10), "b.txt": b"x" * 10}
    assert desk.add(files=files)["new"]
    item = desk.rt.inbox_item(INTAKE, "ticket:i-1")
    assert item["files"] == [{"name": "a.pdf", "size": most - 10}, {"name": "b.txt", "size": 10}]
    with pytest.raises(Refused, match=r"past the 2\.5 MB one inbox_add brings.*4 MB"):
        desk.add(id="4472", files={**files, "c.txt": b"y"})
    assert [one["key"] for one in desk.rt.inbox_list(INTAKE)] == ["ticket:i-1"]


def test_files_come_in_base64() -> None:
    assert inbox_files({"a.txt": base64.b64encode(b"hello").decode()}) == {"a.txt": b"hello"}
    assert inbox_files(None) == {}
    for wrong in ({"a.txt": "not base64!"}, {"a.txt": b"bytes"}, ["a.txt"]):
        with pytest.raises(InvalidArguments, match="base64"):
            inbox_files(wrong)


def test_an_added_item_is_no_change_of_the_data(desk: Desk) -> None:
    head = desk.rt.store.head()
    desk.add()
    assert desk.rt.store.head() == head
    outcome = desk.rt.call(INTAKE, "note", {"text": "checked"})
    assert not isinstance(outcome, Refusal)
