"""The inbox, as the runtime serves it: adding items, applying them with their kind's handler,
and listing and reading them."""

import base64
import re
from collections.abc import Iterator
from pathlib import Path

import pytest
from conftest import unexpected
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

from cliquet.errors import Denied, Refused, SafeError
from cliquet.limits import MAX_INBOX_ADD, MAX_INBOX_CONTENT
from cliquet.outcomes import InvalidArguments
from cliquet.roles import access
from cliquet.runtime import Handling, Refusal, inbox_files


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


def test_a_handler_that_fails_leaves_its_item_waiting(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    source = DESK.replace('item.fields["status"]', 'item.fields["missing"]')
    kept: list[tuple[str, str]] = []
    handling = Handling(failed=lambda error_id, text: kept.append((error_id, text)))
    for desk in desk_at(tmp_path / "desk", source):
        desk.rt.call(INTAKE, "open_request", {"item": "i-9", "ticket": "4471", "customer": "Acme",
                                              "summary": "Link expired"})  # fmt: skip
        added = desk.add("status", "4471", fields={"status": "solved"}, handling=handling)
        refusal = added["handler"]["refusal"]
        # Every reader of the item reads it: the type of what the app raised, not its text.
        failed = "copy_status failed on this item: its code raised a KeyError, logged as error"
        assert re.fullmatch(rf"{failed} e-[0-9a-f]{{12}}\.", refusal)
        handled = {"kept": False, "commit": None, "refusal": refusal}
        assert added == {"key": added["key"], "status": "waiting", "new": True, "handler": handled}
        (item,) = desk.rt.inbox_list(INTAKE, kind="status")
        assert (item["key"], item["refusal"], item["status"]) == (added["key"], refusal, "waiting")
        # The log has the whole of it, as the app's error, not Cliquet's, and the owner too.
        assert "KeyError: 'missing'" in caplog.text and not unexpected(caplog)
        ((error_id, text),) = kept
        assert refusal.endswith(f"{error_id}.") and "KeyError: 'missing'" in text
        assert "Traceback" in text


class _Unreachable(SafeError):
    passes = True


@pytest.mark.parametrize(
    ("error", "why"),
    [
        (_Unreachable("The sandbox can't be reached."), "The sandbox can't be reached"),
        (RuntimeError("disk"), "Cliquet failed, logged as error e-"),
    ],
)
def test_a_handler_that_can_t_run_leaves_its_item_waiting(
    desk: Desk, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture,
    error: Exception, why: str,
) -> None:  # fmt: skip
    def fail(*args: object, **kwargs: object) -> None:
        raise error

    monkeypatch.setattr(desk.rt.engine, "run_action", fail)
    added = desk.add("status", "4471", fields={"status": "solved"})
    assert added["handler"]["refusal"].startswith(f"copy_status failed on this item: {why}")
    assert added["status"] == "waiting" and added["new"]
    assert len(unexpected(caplog)) == (not isinstance(error, SafeError))


def test_an_owner_whose_role_may_not_call_the_handler_leaves_it_to_an_agent(desk: Desk) -> None:
    added = desk.add("status", "4471", caller=OWNER, fields={"status": "solved"})
    refusal = added["handler"]["refusal"]
    assert refusal.startswith("Denied: ") and "copy_status" in refusal
    assert added["status"] == "waiting"


def test_a_handler_is_a_function_of_no_role(desk: Desk) -> None:
    manifest = desk.rt.manifest
    for role in ("owner", "collector", "intake", "account_owner", "reader"):
        usable = access(manifest, role, owner=role == "owner")
        assert "copy_status" not in usable.actions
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


def test_a_repeat_grown_past_the_limits_is_answered(desk: Desk) -> None:
    first = desk.add()
    grown = {"a.bin": b"x" * (MAX_INBOX_ADD + 1)}
    again = desk.add(text="x" * (MAX_INBOX_CONTENT + 1), files=grown, fields={"a": 1})
    assert again == {**first, "new": False}
    # Only what makes the item is checked first: its kind, source and id.
    with pytest.raises(Refused, match="An item's id is"):
        desk.add(id="", text="x" * (MAX_INBOX_CONTENT + 1))
    # Its files aren't even read: a program's, in base64, may be past what decodes.
    tool = {"kind": "ticket", "source": "helpdesk", "id": "4471", "files": {"a": "not base64!"}}
    assert desk.rt.inbox_add_tool(COLLECTOR, tool, None)["new"] is False
    with pytest.raises(InvalidArguments, match="base64"):
        desk.rt.inbox_add_tool(COLLECTOR, {**tool, "id": "4472"}, None)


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
