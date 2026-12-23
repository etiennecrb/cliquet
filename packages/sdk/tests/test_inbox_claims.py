"""An inbox item, as an agent claims it and an action completes it, and as an undo of that
action reopens it: on its own, in a program and in a transaction."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from inbox_app import COLLECTOR, INTAKE, OWNER, Desk, desk_at
from test_runtime import NOW

from cliquet import claims as cl
from cliquet.errors import Denied
from cliquet.outcomes import InvalidArguments
from cliquet.runtime import Committed, Executed, NotKept, Refusal

TICKET = "ticket:i-1"
OPEN = {"item": "i-1", "ticket": "4471", "customer": "Acme", "summary": "Link expired"}


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    yield from desk_at(tmp_path / "desk")


def status(desk: Desk, key: str = TICKET) -> tuple[str, str | None]:
    """An item's status, and the commit that completed it, as the intake agent reads them."""
    item = desk.rt.inbox_item(INTAKE, key)
    return item["status"], item["commit"]


def test_an_agent_claims_an_item_and_an_action_completes_it(desk: Desk) -> None:
    desk.add()
    claim = desk.rt.take_claim(INTAKE, [TICKET])
    assert isinstance(claim, cl.Record)
    assert status(desk) == ("claimed", None)
    assert [one["key"] for one in desk.rt.inbox_list(INTAKE, status="claimed")] == [TICKET]
    assert desk.rt.inbox_list(INTAKE) == []
    kept = desk.rt.call(INTAKE, "open_request", OPEN, claims=[claim.id])
    assert isinstance(kept, Committed) and kept.completed == [TICKET]
    assert f"App-Completed: {TICKET}" in desk.trailers(kept.commit)
    assert status(desk) == ("done", kept.commit)
    assert [one["key"] for one in desk.rt.inbox_list(INTAKE, status="done")] == [TICKET]


def test_an_item_is_claimed_only_while_it_is_due_and_waiting(desk: Desk) -> None:
    def refused(key: str) -> str:
        taken = desk.rt.take_claim(INTAKE, [key])
        assert isinstance(taken, Refusal)
        return str(taken.message)

    assert refused("ticket:i-9") == (
        "ticket:i-9 is no item of the inbox waiting: see those that are with cliquet.inbox(). "
        "Nothing was claimed."
    )
    assert "is no item of the inbox: an item's key is <kind>:i-<number>" in refused("ticket:41")
    # One not due yet, as #33's follow-ups will be, reads as one there isn't.
    desk.rt.inbox.add("ticket", "helpdesk", "9", "", "", {}, {}, COLLECTOR, NOW, NOW + timedelta(1))
    assert refused(TICKET).startswith(f"{TICKET} is no item of the inbox waiting")
    desk.add()
    desk.rt.call(INTAKE, "ignore_ticket", {"item": "i-2", "reason": "spam"})
    assert refused("ticket:i-2") == (
        "ticket:i-2 is done: it is claimed again only once an undo of what completed it reopens "
        "it. Nothing was claimed."
    )
    assert desk.rt.claims.live(desk.clock[0]) == []


def test_an_undo_of_what_completed_an_item_reopens_it(desk: Desk) -> None:
    desk.add()
    kept = desk.rt.call(INTAKE, "ignore_ticket", {"item": "i-1", "reason": "spam"})
    assert isinstance(kept, Committed) and kept.commit is not None
    note = desk.rt.call(INTAKE, "note", {"text": "checked"})
    assert isinstance(note, Committed) and note.commit is not None
    desk.rt.revert(INTAKE, note.commit)
    assert status(desk) == ("done", kept.commit)
    undone = desk.rt.revert(INTAKE, kept.commit)
    assert isinstance(undone, Committed)
    assert status(desk) == ("waiting", None)
    assert isinstance(desk.rt.take_claim(INTAKE, [TICKET]), cl.Record)


def test_an_undo_of_a_handler_s_change_reopens_its_item(desk: Desk) -> None:
    desk.rt.call(INTAKE, "open_request", {**OPEN, "item": "i-9"})
    added = desk.add("status", fields={"status": "solved"})
    commit = added["handler"]["commit"]
    with pytest.raises(Denied, match="only undo your own"):
        desk.rt.revert(INTAKE, commit)
    # The collector has no undo, and the handler is no role's action: the owner undoes it.
    with pytest.raises(Denied):
        desk.rt.revert(COLLECTOR, commit)
    undone = desk.rt.revert(OWNER, commit)
    assert isinstance(undone, Committed)
    assert status(desk, added["key"]) == ("waiting", None)


def test_a_program_claims_completes_and_undoes(desk: Desk) -> None:
    desk.add()

    def take(app: Any, cliquet: Any) -> str:
        (item,) = cliquet.inbox()
        cliquet.take_claim(keys=[item["key"]])
        return app.open_request(**{**OPEN, "item": item["key"].partition(":")[2]})

    kept = desk.execute(take)
    assert isinstance(kept, Executed) and kept.value == "r-1"
    assert status(desk) == ("done", kept.commit)
    assert f"App-Completed: {TICKET}" in desk.trailers(kept.commit)

    def undo(app: Any, cliquet: Any) -> None:
        cliquet.revert(commit=kept.commit)

    undone = desk.execute(undo)
    assert isinstance(undone, Executed) and undone.commit is not None
    assert status(desk) == ("waiting", None)


def test_a_program_undoing_its_own_call_leaves_the_item_waiting(desk: Desk) -> None:
    desk.add()

    def ignore_then_undo(app: Any, cliquet: Any) -> None:
        app.ignore_ticket(item="i-1", reason="spam")
        (last,) = cliquet.history(limit=1)
        cliquet.revert(commit=last["commit"])

    done = desk.execute(ignore_then_undo)
    assert isinstance(done, Executed)
    assert status(desk)[0] == "waiting"


def test_an_undo_of_one_of_two_calls_that_complete_an_item_leaves_it_done(desk: Desk) -> None:
    desk.add()

    def both_then_undo(app: Any, cliquet: Any) -> None:
        app.open_request(**OPEN)
        (made,) = cliquet.history(limit=1)
        app.ignore_ticket(item="i-1", reason="spam")
        cliquet.revert(commit=made["commit"])

    done = desk.execute(both_then_undo)
    assert isinstance(done, Executed) and done.commit is not None
    assert desk.requests() == {}
    assert status(desk) == ("done", done.commit)
    assert f"App-Completed: {TICKET}" in desk.trailers(done.commit)


def test_a_transaction_completes_and_reopens_at_its_commit(desk: Desk) -> None:
    desk.add()
    transaction = desk.rt.begin(INTAKE)
    called = desk.rt.call(
        INTAKE, "ignore_ticket", {"item": "i-1", "reason": "spam"}, transaction=transaction
    )
    assert isinstance(called, Committed)
    assert status(desk)[0] == "waiting"
    committed = desk.rt.commit_transaction(INTAKE, transaction)
    assert isinstance(committed, Committed)
    assert status(desk) == ("done", called.commit)
    transaction = desk.rt.begin(INTAKE)
    desk.rt.revert(INTAKE, str(called.commit), transaction=transaction)
    assert status(desk)[0] == "done"
    desk.rt.commit_transaction(INTAKE, transaction)
    assert status(desk) == ("waiting", None)


def test_an_action_names_an_item_by_its_number(desk: Desk) -> None:
    desk.add()
    with pytest.raises(InvalidArguments, match="by its key's part after the colon: pass i-1"):
        desk.rt.call(INTAKE, "ignore_ticket", {"item": TICKET, "reason": "spam"})
    with pytest.raises(InvalidArguments, match="such as i-41 for ticket:i-41, not 'r-1'"):
        desk.rt.call(INTAKE, "ignore_ticket", {"item": "r-1", "reason": "spam"})

    def whole_key(app: Any, cliquet: Any) -> None:
        app.ignore_ticket(item=TICKET, reason="spam")

    stopped = desk.execute(whole_key)
    assert isinstance(stopped, NotKept) and "pass i-1" in str(stopped.failed)
    assert status(desk)[0] == "waiting"
