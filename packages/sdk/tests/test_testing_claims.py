"""The harness takes, renews and releases claims, so an app's tests can show a second run
refused: the morning of issue #26, an investigation routine every 30 minutes."""

from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from zoneinfo import ZoneInfo

import pytest
from conftest import WriteApp, module_name
from tally_app import add, tally
from test_claims_checked import COMMITMENTS

from cliquet import claims as cl
from cliquet.manifest import load_app
from cliquet.testing import Connection, Denied, InvalidArguments, Refused, World, given

# 07:00 in Paris, where the routine runs; the app's own zone is UTC.
NOW = datetime(2026, 11, 10, 7, 0, tzinfo=ZoneInfo("Europe/Paris"))
HELD = (
    "request:r-12 is claimed by another run until 2026-11-10T07:30:00+01:00.\n"
    "Nothing was claimed: claim again after that."
)


def office(write_app: WriteApp, *, owner: str | None = "sam") -> tuple[Any, World]:
    """The office's app, and a world of it whose owner is sam."""
    path = write_app(COMMITMENTS, header="")
    m = load_app(path, module_name(path)).module
    return m, given(m.office, {"log.txt": ""}, now=NOW, owner=owner)


def run(world: World) -> Connection:
    """A run of the investigation routine: every run shares its person and its token."""
    return world.connect(
        "investigator", id="robin", token_id="tok-1", token_name="investigation agent"
    )


def test_two_runs_with_one_token_one_holds_and_the_other_learns_until_when(
    write_app: WriteApp,
) -> None:
    m, world = office(write_app)
    first, second = run(world), run(world)
    claimed = first.take_claim(["request:r-12"])
    assert cl.is_id(claimed.id) and claimed.keys == ["request:r-12"]
    assert claimed.until == datetime(2026, 11, 10, 6, 30, tzinfo=UTC)
    assert claimed.until.tzinfo == ZoneInfo("UTC")
    with pytest.raises(Refused) as refusal:
        second.take_claim(["request:r-12"])
    assert refusal.value.message == HELD
    # A call that doesn't pass the claim is another run's, though its token is the same.
    second.call(m.record_findings, request="r-12", findings="x").expect_refused(
        message="request:r-12 is claimed by another run until 2026-11-10T07:30:00+01:00. "
        "Nothing was changed: work on something else, or call again once it is free."
    )
    claimed.call(m.record_findings, request="r-12", findings="x").expect_ok()
    # It passes its claim as `app_claim`: a call on a key it doesn't hold is refused.
    claimed.call(m.record_findings, request="r-15", findings="x").expect_refused(
        message=f"Claim {claimed.id} holds request:r-12, not request:r-15: pass the claim that "
        "holds what the call works on. Nothing was changed: take a new claim, then call again "
        "with its id."
    )
    sam = world.connect("owner", id="sam")
    assert world.runtime.history(sam.caller)[0].claim == claimed.id
    # A call that claims nothing runs, and takes no claim.
    claimed.call(m.note, line="r-12").expect_ok()
    # Only the owner is told who holds it.
    with pytest.raises(Refused, match="claimed by robin with the token 'investigation agent'"):
        sam.take_claim(["request:r-12"])


def test_queries_and_views_see_the_claims(write_app: WriteApp) -> None:
    m, world = office(write_app)
    claimed = run(world).take_claim(["request:r-12"])
    line = "request:r-12 robin investigation agent 2026-11-10T06:30:00+00:00"
    # The same person with the same token took it: `mine` says so, for display only.
    assert claimed.query(m.claimed) == run(world).query(m.claimed) == [f"{line} True"]
    assert world.connect("intake", id="ines").query(m.claimed) == [f"{line} False"]
    todo = world.connect("owner", id="sam").view(m.todo)
    assert "request:r-12: investigation agent, until 06:30" in str(todo)
    world.advance(minutes=30)
    assert claimed.query(m.claimed) == []


def test_an_expired_claim_is_taken_over_and_its_id_refused(write_app: WriteApp) -> None:
    m, world = office(write_app)
    a = run(world).take_claim(["request:r-12"])
    assert world.advance(minutes=30) == world.now == NOW + timedelta(minutes=30)
    b = run(world).take_claim(["request:r-12"])
    assert b.until == datetime(2026, 11, 10, 7, 0, tzinfo=UTC)
    world.advance(minutes=10)
    # Run A comes back at 07:40, with the claim it holds or with the id it kept.
    late = (
        f"Claim {a.id} expired at 2026-11-10T07:30:00+01:00, and request:r-12 is claimed by "
        "another run until 2026-11-10T08:00:00+01:00. Nothing was changed: work on something "
        "else, or call again once it is free."
    )
    a.call(m.record_findings, request="r-12", findings="late").expect_refused(message=late)
    kept = b.with_claim(a.id)
    assert type(kept) is Connection
    kept.call(m.record_findings, request="r-12", findings="late").expect_refused(message=late)
    with pytest.raises(InvalidArguments, match=f"Claim {a.id} expired at"):
        a.renew()
    b.call(m.record_findings, request="r-12", findings="found").expect_ok()
    run(world).with_claim(b.id).call(m.record_findings, request="r-12", findings="more").expect_ok()
    b.release()
    b.call(m.record_findings, request="r-12", findings="after").expect_refused(
        message=f"Claim {b.id} was released at 2026-11-10T07:40:00+01:00. Nothing was changed: "
        "take a new claim, then call again with its id."
    )
    # Released, the key is free again.
    run(world).take_claim(["request:r-12"]).release()


def test_the_clock_moves_only_forward(write_app: WriteApp) -> None:
    _, world = office(write_app)
    with pytest.raises(ValueError, match="forward"):
        world.advance(minutes=-1)
    assert world.advance(days=1, hours=2) == NOW + timedelta(days=1, hours=2)


def test_a_claim_is_renewed_within_its_kind_s_longest(write_app: WriteApp) -> None:
    _, world = office(write_app)
    claimed = run(world).take_claim(["request:r-12"], minutes=10)
    assert claimed.until == datetime(2026, 11, 10, 6, 10, tzinfo=UTC)
    world.advance(minutes=5)
    claimed.renew(minutes=60)
    assert claimed.until == datetime(2026, 11, 10, 7, 5, tzinfo=UTC)
    claimed.renew()
    assert claimed.until == datetime(2026, 11, 10, 6, 35, tzinfo=UTC)
    with pytest.raises(InvalidArguments, match="from 1 to 120"):
        claimed.renew(minutes=500)


def test_three_keys_are_claimed_at_once_or_none(write_app: WriteApp) -> None:
    m, world = office(write_app)
    intake = world.connect("intake", id="ines")
    three = intake.take_claim(["request:r-12", "request:r-19", "request:r-20"])
    assert three.keys == ["request:r-12", "request:r-19", "request:r-20"]
    with pytest.raises(Refused, match="request:r-19 is claimed by another run"):
        run(world).take_claim(["request:r-30", "request:r-19"])
    # The refused claim took none of its keys.
    run(world).take_claim(["request:r-30"])
    three.call(m.merge_requests, into="r-12", duplicate="r-19").expect_ok()


def test_who_may_claim_what(write_app: WriteApp) -> None:
    _, world = office(write_app)
    with pytest.raises(Denied, match="not a kind you may claim"):
        world.connect("reader", id="rae").take_claim(["request:r-12"])
    with pytest.raises(InvalidArguments, match="is not a key"):
        run(world).take_claim(["r-12"])
    with pytest.raises(TypeError, match="token_name names a token"):
        world.connect("reader", token_name="nameless")


def test_the_owner_releases_a_stuck_run_s_claim_by_its_key(write_app: WriteApp) -> None:
    m, world = office(write_app)
    stuck = run(world).take_claim(["request:r-12"])
    with pytest.raises(Denied, match="Only the app's owner"):
        world.connect("intake", id="ines").release_claim("request:r-12")
    sam = world.connect("owner", id="sam")
    sam.release_claim("request:r-12")
    stuck.call(m.record_findings, request="r-12", findings="x").expect_refused(
        message=f"Claim {stuck.id} was released by the app's owner at 2026-11-10T07:00:00+01:00. "
        "Nothing was changed: take a new claim, then call again with its id."
    )
    with pytest.raises(InvalidArguments, match="No live claim holds"):
        sam.release_claim("request:r-12")
    # The world's own files still change under a real owner.
    world.change("log.txt", append="by hand\n").expect_ok()


def test_without_an_owner_every_caller_is_told_who_holds_a_key(write_app: WriteApp) -> None:
    _, world = office(write_app, owner=None)
    run(world).take_claim(["request:r-12"])
    intake = world.connect("intake", id="ines")
    with pytest.raises(Refused, match="claimed by robin with the token"):
        intake.take_claim(["request:r-12"])
    intake.release_claim("request:r-12")
    intake.take_claim(["request:r-12"])


def test_a_claim_taken_in_a_transaction_ends_with_it(write_app: WriteApp) -> None:
    m, world = office(write_app)
    transaction = run(world).begin()
    claimed = transaction.take_claim(["request:r-12"])
    claimed.call(m.record_findings, request="r-12", findings="x").expect_ok()
    # Its calls are made in the transaction: the other runs see the claim, not the change.
    assert len(run(world).query(m.claimed)) == 1
    assert world.connect("owner", id="sam").data_version != transaction.data_version
    assert claimed.data_version == transaction.data_version
    with pytest.raises(Refused, match="request:r-12 is claimed"):
        run(world).take_claim(["request:r-12"])
    transaction.commit().expect_ok()
    assert run(world).query(m.claimed) == []
    # So does one taken in a transaction rolled back.
    rolled = run(world).begin()
    rolled.take_claim(["request:r-12"])
    rolled.rollback()
    run(world).take_claim(["request:r-12"])


def test_an_app_without_kinds_of_claim_has_no_claims() -> None:
    owner = given(tally, {"amounts.txt": "1\n"}, now=NOW).connect()
    for claiming in (
        lambda: owner.take_claim(["request:r-12"]),
        lambda: owner.with_claim("c-0123456789abcdef"),
        lambda: owner.release_claim("request:r-12"),
    ):
        with pytest.raises(TypeError, match="tally declares no kind of claim"):
            claiming()
    owner.call(add, amounts=[Decimal("2")]).expect_ok()
