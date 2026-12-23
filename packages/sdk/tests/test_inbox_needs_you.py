"""What needs you lists inbox items: waiting past their kind's wait, for its roles and the
owner, until they are claimed or done, or the owner dismisses them."""

from collections.abc import Iterator
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest
from inbox_app import ACCOUNT_OWNER, COLLECTOR, INTAKE, OWNER, READER, Desk, desk_at
from test_runtime import NOW

from cliquet import claims as cl
from cliquet import tools
from cliquet.errors import Denied
from cliquet.roles import Access
from cliquet.runtime import Caller, Committed, count_needs_you

DAY = 24 * 60
TICKET = "ticket:i-1"
ENTRY = {
    "source": "inbox",
    "key": TICKET,
    "roles": ["intake"],
    "since": "2026-11-10T18:30:00+01:00",
    "what": "Ticket 4471",
}


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    yield from desk_at(tmp_path / "desk")


def items(desk: Desk, caller: Caller = OWNER) -> list[dict[str, Any]]:
    """What needs the caller now, checked against its count, from the runtime and the files."""
    found = desk.rt.needs_you(caller)
    count = desk.rt.needs_you_count(caller)
    assert count == len(found["items"]) + found["more"] + found["not_kept"]
    owner = desk.rt.is_owner(caller)
    roles = [] if owner or caller.role is None else [caller.role]
    files = (desk.rt.manifest, desk.rt.store.data_dir, desk.rt.store.git_dir)
    assert count_needs_you(*files, owner=owner, roles=roles, now=desk.clock[0]) == count
    return found["items"]


def test_an_item_waiting_past_its_kind_s_wait_needs_its_roles_and_the_owner(desk: Desk) -> None:
    desk.add()
    desk.at(DAY - 1)
    assert items(desk, INTAKE) == []
    desk.at(DAY)
    assert items(desk, INTAKE) == items(desk, OWNER) == [ENTRY]
    for caller in (COLLECTOR, ACCOUNT_OWNER, READER):
        assert items(desk, caller) == []
    # As a query of the intake agent's sees it, in ctx.needs_you.
    assert desk.rt.query_json(INTAKE, "waiting", {}) == [f"inbox {TICKET} Ticket 4471"]
    assert desk.rt.query_json(READER, "waiting", {}) == []


def test_each_kind_waits_its_own_wait(desk: Desk) -> None:
    desk.add("status", fields={"status": "solved"}, subject="", text="x" * 150)
    desk.at(4 * 60)
    (entry,) = items(desk, INTAKE)
    # No subject: the start of its text.
    assert (entry["key"], entry["what"]) == ("status:i-1", "x" * 100)


def test_a_claimed_or_done_item_needs_nobody(desk: Desk) -> None:
    desk.add()
    desk.add(id="4472")
    desk.at(DAY)
    claim = desk.rt.take_claim(INTAKE, [TICKET])
    assert isinstance(claim, cl.Record)
    assert [one["key"] for one in items(desk)] == ["ticket:i-2"]
    desk.rt.call(INTAKE, "ignore_ticket", {"item": "i-2", "reason": "spam"})
    assert items(desk) == []
    desk.rt.release_claim(INTAKE, claim.id)
    assert [one["key"] for one in items(desk)] == [TICKET]


def test_an_item_a_claim_dropped_is_listed_once(desk: Desk) -> None:
    desk.add()
    claim = desk.rt.take_claim(INTAKE, [TICKET], 30)
    assert isinstance(claim, cl.Record)
    # Its claim ended, not swept yet, then swept: dropped, listed as such, once.
    desk.at(DAY)
    for _ in range(2):
        (entry,) = items(desk, INTAKE)
        assert (entry["source"], entry["key"]) == ("claim", TICKET)
        desk.rt.claims.sweep(desk.clock[0])
    # Dismissed, it is forgotten as dropped, and hidden as an item.
    assert desk.rt.dismiss(OWNER, TICKET)
    assert items(desk) == []


def test_an_item_dismissed_as_dropped_before_its_wait_stays_hidden(desk: Desk) -> None:
    desk.add()
    claim = desk.rt.take_claim(INTAKE, [TICKET], 30)
    assert isinstance(claim, cl.Record)
    desk.at(60)
    (entry,) = items(desk)
    assert (entry["source"], entry["key"]) == ("claim", TICKET)
    assert desk.rt.dismiss(OWNER, TICKET)
    assert items(desk) == []
    # Past its kind's wait, it isn't listed again as an inbox item.
    desk.at(2 * DAY)
    assert items(desk) == []


def test_the_owner_dismisses_an_item_until_it_is_claimed(desk: Desk) -> None:
    desk.add()
    desk.at(DAY)
    with pytest.raises(Denied):
        desk.rt.dismiss(INTAKE, TICKET)
    assert desk.rt.dismiss(OWNER, TICKET)
    assert not desk.rt.dismiss(OWNER, TICKET)
    assert items(desk) == items(desk, INTAKE) == []
    assert [one["key"] for one in desk.rt.inbox_list(INTAKE)] == [TICKET]
    claim = desk.rt.take_claim(INTAKE, [TICKET])
    assert isinstance(claim, cl.Record)
    item = desk.rt.inbox.load(TICKET)
    assert item is not None and not item.dismissed
    # Released, it was dropped before it was completed: listed as such.
    desk.rt.release_claim(INTAKE, claim.id)
    assert [(one["source"], one["key"]) for one in items(desk)] == [("claim", TICKET)]


def test_an_item_back_to_waiting_needs_you_again_once_dismissed(desk: Desk) -> None:
    desk.add()
    kept = desk.rt.call(INTAKE, "ignore_ticket", {"item": "i-1", "reason": "spam"})
    desk.at(DAY)
    assert not desk.rt.dismiss(OWNER, TICKET)
    assert isinstance(kept, Committed) and kept.commit is not None
    desk.rt.revert(INTAKE, kept.commit)
    assert desk.rt.dismiss(OWNER, TICKET)
    assert items(desk) == []
    desk.rt.call(INTAKE, "ignore_ticket", {"item": "i-1", "reason": "spam"})
    last = desk.rt.history(INTAKE, limit=1)[0].commit
    desk.rt.revert(INTAKE, last)
    assert items(desk) == [ENTRY]


def test_an_item_not_due_yet_needs_nobody(desk: Desk) -> None:
    desk.rt.inbox.add(
        "ticket", "helpdesk", "9", "Later", "", {}, {}, COLLECTOR, NOW, NOW + timedelta(2)
    )
    desk.at(2 * DAY)
    assert items(desk) == []
    desk.at(3 * DAY)
    (entry,) = items(desk, INTAKE)
    # Waiting since it fell due.
    assert entry["since"] == "2026-11-12T18:30:00+01:00"


def test_only_an_item_listed_is_dismissed(desk: Desk) -> None:
    desk.add()
    desk.at(DAY - 1)
    assert not desk.rt.dismiss(OWNER, TICKET)
    desk.at(DAY)
    assert items(desk) == [ENTRY]


@pytest.mark.parametrize("completes", [False, True])
@pytest.mark.parametrize("effects", [False, True])
def test_the_instructions_name_every_source_of_what_needs_you(
    completes: bool, effects: bool
) -> None:
    access = Access({}, {}, {}, completes=completes, effects=effects, inbox=True)
    told = tools.BUILT_IN["needs_you"].instructions(access)
    assert "the inbox items" in told
    assert ("the effects" in told) is effects
    assert ("what was dropped before it was completed" in told) is completes
    assert told.endswith("that need someone with `cliquet.needs_you()`.")
