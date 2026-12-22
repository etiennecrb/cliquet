"""A role's work, the keys a runner of the role could take now, read from an app's files alone:
inbox items waiting and due, effects waiting for someone of the role, and keys a lapsed claim
dropped, each held by no live claim and not dismissed."""

from collections.abc import Iterator
from datetime import datetime, timedelta
from pathlib import Path

import pytest
from effects_app import KEY, OWNER, RUN_A, Office, office_at
from inbox_app import COLLECTOR, INTAKE, Desk, desk_at
from test_needs_you import COMMITMENTS, OPEN, PRODUCT, RUN_B, Counted, stored
from test_needs_you import RUN_A as INVESTIGATOR
from test_needs_you import Office as Requests
from test_runtime import NOW, make_app

from cliquet import Caller
from cliquet import claims as cl
from cliquet import effects as fx
from cliquet.runtime import Runtime, role_work
from cliquet.store import GitStore

DAY = 24 * 60
TICKET = "ticket:i-1"
R12 = "investigation:r-12"


def work(rt: Runtime, clock: list[datetime], role: str | None) -> frozenset[str]:
    """The role's work at the clock's time, from the app's files."""
    return role_work(rt.manifest, rt.store.data_dir, rt.store.git_dir, role=role, now=clock[0])


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    yield from desk_at(tmp_path / "desk")


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    yield from office_at(tmp_path / "commitments")


@pytest.fixture
def requests(tmp_path: Path) -> Iterator[Requests]:
    clock = [NOW]
    folder = tmp_path / "requests"
    rt = make_app(folder, COMMITMENTS, {"log.txt": ""}, owner="sam", clock=lambda: clock[0])
    yield Requests(rt, clock)
    rt.close()


# The inbox


def test_an_item_is_its_kind_s_roles_work_at_once(desk: Desk) -> None:
    desk.add()
    # Work from its first minute, long before it needs anyone.
    assert work(desk.rt, desk.clock, "intake") == {TICKET}
    assert desk.rt.needs_you_count(INTAKE) == 0
    for role in ("owner", "collector", "account_owner", "reader"):
        assert work(desk.rt, desk.clock, role) == set()


def test_each_role_has_the_items_of_the_kinds_it_handles(desk: Desk) -> None:
    desk.add()
    # The status kind's handler finds no request: its item waits, refused.
    desk.add("status", fields={"status": "solved"})
    rt = desk.rt
    # As a version whose readers handle the statuses.
    kinds = [
        {**kind, "roles": ["reader"]} if kind["name"] == "status" else kind
        for kind in rt.manifest["inbox"]
    ]
    manifest = {**rt.manifest, "inbox": kinds}

    def of(role: str) -> frozenset[str]:
        files = (rt.store.data_dir, rt.store.git_dir)
        return role_work(manifest, *files, role=role, now=desk.clock[0])

    assert of("intake") == {TICKET}
    assert of("reader") == {"status:i-1"}
    assert work(rt, desk.clock, "intake") == {TICKET, "status:i-1"}


def test_an_item_claimed_or_done_is_nobody_s_work(desk: Desk) -> None:
    desk.add()
    desk.add(id="4472")
    claim = desk.rt.take_claim(INTAKE, [TICKET])
    assert isinstance(claim, cl.Record)
    assert work(desk.rt, desk.clock, "intake") == {"ticket:i-2"}
    desk.rt.call(INTAKE, "ignore_ticket", {"item": "i-2", "reason": "spam"})
    assert work(desk.rt, desk.clock, "intake") == set()
    desk.rt.release_claim(INTAKE, claim.id)
    assert work(desk.rt, desk.clock, "intake") == {TICKET}


def test_an_item_not_due_is_no_work_yet(desk: Desk) -> None:
    desk.rt.inbox.add(
        "ticket", "helpdesk", "9", "Later", "", {}, {}, COLLECTOR, NOW, NOW + timedelta(2)
    )
    desk.at(2 * DAY - 1)
    assert work(desk.rt, desk.clock, "intake") == set()
    desk.at(2 * DAY)
    assert work(desk.rt, desk.clock, "intake") == {TICKET}


def test_an_item_dismissed_is_no_work_until_claimed_and_dropped(desk: Desk) -> None:
    desk.add()
    desk.at(DAY)
    assert desk.rt.dismiss(OWNER, TICKET)
    assert work(desk.rt, desk.clock, "intake") == set()
    claim = desk.rt.take_claim(INTAKE, [TICKET], 30)
    assert isinstance(claim, cl.Record)
    # Its claim lapsed: back, until the owner dismisses it, dropped, again.
    desk.at(DAY + 31)
    assert work(desk.rt, desk.clock, "intake") == {TICKET}
    assert desk.rt.dismiss(OWNER, TICKET)
    assert work(desk.rt, desk.clock, "intake") == set()


# Effects


def test_an_effect_asked_from_a_screen_is_its_roles_work(office: Office) -> None:
    # As from a screen: nobody performs it for the person who clicked.
    office.rt.call(RUN_A, "tell_customer", {"decision": "d-7", "draft": "m-12"})
    assert work(office.rt, office.clock, "communication") == {KEY}
    for role in ("owner", "account_owner", "reader"):
        assert work(office.rt, office.clock, role) == set()


def test_a_claimed_effect_is_no_work_until_it_turns_ambiguous(office: Office) -> None:
    office.tell()
    assert work(office.rt, office.clock, "communication") == set()
    office.at(16)
    assert work(office.rt, office.clock, "communication") == {KEY}
    office.rt.report(RUN_A, fx.DONE, key=KEY, result={"checked": "sent mail"})
    assert work(office.rt, office.clock, "communication") == set()


def test_a_failed_effect_is_work_until_dismissed(office: Office) -> None:
    claim = office.claimed()
    office.rt.report(RUN_A, fx.FAILED, claim, reason="mailbox full")
    assert work(office.rt, office.clock, "communication") == {KEY}
    assert office.rt.dismiss(OWNER, KEY)
    assert work(office.rt, office.clock, "communication") == set()


def test_a_failed_effect_claimed_again_is_no_work(office: Office) -> None:
    claim = office.claimed()
    office.rt.report(RUN_A, fx.FAILED, claim, reason="mailbox full")
    office.at(5)
    assert isinstance(office.rt.take_claim(RUN_A, [KEY]), cl.Record)
    assert work(office.rt, office.clock, "communication") == set()


def test_an_effect_waiting_on_disk_while_a_claim_holds_it_is_no_work(office: Office) -> None:
    office.tell()
    path = office.rt.outbox.path(KEY)
    assert path is not None
    # Cut off before its state was written: waiting, though the claim the write took holds it.
    path.unlink()
    office.tell()
    assert office.state().status == fx.WAITING
    assert work(office.rt, office.clock, "communication") == set()
    office.at(16)
    assert work(office.rt, office.clock, "communication") == {KEY}


# Keys a lapsed claim dropped


def test_a_key_a_lapsed_claim_dropped_is_work_for_its_roles(requests: Requests) -> None:
    requests.take(INVESTIGATOR, R12)
    requests.at(31)
    # Not swept yet, then swept: the same.
    for _ in range(2):
        assert work(requests.rt, requests.clock, "investigator") == {R12}
        assert work(requests.rt, requests.clock, "product_owner") == set()
        requests.sweep()
    # Claimed again, it is no work; dropped again, it is.
    taken = requests.take(RUN_B, R12)
    assert work(requests.rt, requests.clock, "investigator") == set()
    requests.rt.release_claim(RUN_B, taken.id)
    assert work(requests.rt, requests.clock, "investigator") == {R12}
    requests.call(RUN_B, "record_findings", "r-12")
    assert work(requests.rt, requests.clock, "investigator") == set()


def test_a_dropped_key_dismissed_is_no_work(requests: Requests) -> None:
    requests.take(INVESTIGATOR, R12)
    requests.take(PRODUCT, "decision:r-13")
    requests.at(31)
    assert work(requests.rt, requests.clock, "product_owner") == {"decision:r-13"}
    assert work(requests.rt, requests.clock, "investigator") == {R12}
    assert requests.rt.dismiss(OWNER, R12)
    assert work(requests.rt, requests.clock, "investigator") == set()


def test_a_plain_lock_drops_no_work(requests: Requests) -> None:
    requests.take(Caller("eli", "editor"), "document:report")
    requests.at(31)
    assert work(requests.rt, requests.clock, "editor") == set()


def test_an_app_with_no_roles_has_every_key_as_work_for_no_role(tmp_path: Path) -> None:
    clock = [NOW]
    rt = make_app(tmp_path / "requests", OPEN, {"log.txt": ""}, owner="sam", clock=lambda: clock[0])
    try:
        rt.take_claim(Caller("robin", None), [R12])
        clock[0] = NOW + timedelta(minutes=31)
        assert work(rt, clock, None) == {R12}
        # A role it doesn't declare has none.
        assert work(rt, clock, "investigator") == set()
    finally:
        rt.close()


def test_a_role_the_app_does_not_declare_has_no_work(requests: Requests) -> None:
    requests.take(INVESTIGATOR, R12)
    requests.at(31)
    assert work(requests.rt, requests.clock, None) == set()
    assert work(requests.rt, requests.clock, "auditor") == set()


# Files only


def test_reading_a_role_s_work_runs_no_app_code_takes_no_lock_and_writes_nothing(
    requests: Requests, monkeypatch: pytest.MonkeyPatch
) -> None:
    requests.take(INVESTIGATOR, R12)
    # A claim taken in a transaction, still open, asks when it ended: it hasn't.
    transaction = requests.rt.begin(RUN_B)
    requests.take(RUN_B, "investigation:r-14", transaction=transaction)
    requests.at(31)
    counted = Counted(requests.rt.engine)
    requests.rt.app.engine = counted  # ty: ignore[invalid-assignment]
    before = stored(requests.rt)

    def locked(store: GitStore) -> None:
        raise AssertionError("role_work took the app's write lock")

    monkeypatch.setattr(GitStore, "write_lock", locked)
    found = work(requests.rt, requests.clock, "investigator")
    assert found == {R12, "investigation:r-14"}
    assert counted.calls == 0
    assert stored(requests.rt) == before
