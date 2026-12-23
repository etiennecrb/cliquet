"""Reporting effects: an effect claimed is reported done or failed by its claim, claimed again
once failed, never once done or ambiguous, and listed for those who may see it."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from effects_app import (
    ACCOUNT_OWNER,
    COMMITMENTS,
    KEY,
    OTHER,
    OWNER,
    READER,
    RUN_A,
    RUN_B,
    UNTIL,
    Office,
    office_at,
    serve,
)
from test_runtime import LOG_APP, NOW, make_app

from cliquet import claims as cl
from cliquet import effects as fx
from cliquet import tools
from cliquet.errors import Denied, Refused
from cliquet.mcp_server import AppServer
from cliquet.outcomes import InvalidArguments
from cliquet.roles import access
from cliquet.runtime import Committed, Executed, NotKept, Refusal


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    yield from office_at(tmp_path / "commitments")


def status(office: Office, key: str = KEY) -> str:
    """An effect's status, as `effects` lists it to the owner."""
    (found,) = [one for one in office.rt.effects(OWNER) if one["key"] == key]
    return found["status"]


def test_done_completes_the_effect_and_ends_its_claim(office: Office) -> None:
    claim = office.claimed()
    office.at(2)
    reported = office.rt.report(RUN_A, fx.DONE, claim, result={"message_id": "m-91"})
    assert reported == {
        "effect": "tell_customer",
        "key": KEY,
        "arguments": {"decision": "d-7", "draft": "m-12"},
        "status": "done",
        "until": None,
        "asked": NOW.isoformat(),
        "result": {"message_id": "m-91"},
        "reason": None,
    }
    assert office.record(claim).ended == cl.RELEASED
    assert office.rt.claims.live(office.clock[0]) == []
    refused = office.rt.take_claim(OTHER, [KEY])
    assert isinstance(refused, Refusal)
    assert refused.message == f"{KEY} is done: it is never claimed again. Nothing was claimed."
    # Reported again by its claim, which ended: nothing changes.
    with pytest.raises(Refused, match="was reported done already"):
        office.rt.report(RUN_A, fx.FAILED, claim, reason="mailbox full")
    assert status(office) == fx.DONE


def test_a_failed_effect_is_claimed_again_and_performed_without_its_change(
    office: Office,
) -> None:
    claim = office.claimed()
    office.at(3)
    failed = office.rt.report(RUN_A, fx.FAILED, claim, reason="mailbox full")
    assert (failed["status"], failed["reason"]) == ("failed", "mailbox full")
    assert failed["result"] is None
    assert office.record(claim).ended == cl.RELEASED
    # Anyone its roles may claim it again, and performs it: its change isn't made again.
    office.at(20)
    again = office.rt.take_claim(OTHER, [KEY])
    assert isinstance(again, cl.Record)
    state = office.state()
    assert (state.status, state.claim, state.until) == (fx.CLAIMED, again.id, again.until)
    asked = office.tell(caller=OTHER)
    assert asked.commit is None and office.told() == 1
    assert [one["status"] for one in asked.effects or []] == ["claimed"]
    done = office.rt.report(OTHER, fx.DONE, again.id, result={"message_id": "m-92"})
    assert done["status"] == "done" and office.told() == 1


def test_an_unreported_claim_turns_the_effect_ambiguous_for_good(office: Office) -> None:
    claim = office.claimed()
    office.at(16)
    assert status(office) == fx.AMBIGUOUS
    # Stored as claimed: ambiguous is computed when read.
    assert office.state().status == fx.CLAIMED
    refused = office.rt.take_claim(OTHER, [KEY])
    assert isinstance(refused, Refusal) and str(refused).startswith(
        f"{KEY} is ambiguous: its claim ended without a report, so it is never claimed again."
    )
    with pytest.raises(cl.ClaimEnded) as ended:
        office.rt.report(RUN_A, fx.DONE, claim, result=None)
    assert str(ended.value) == (
        f"Claim {claim} expired at {UNTIL}, so {KEY} is ambiguous: check whether it was "
        f'performed, then report it with key="{KEY}".'
    )
    # Nobody else may tell what happened but its roles and the owner.
    with pytest.raises(Denied):
        office.rt.report(READER, fx.DONE, key=KEY, result=None)
    with pytest.raises(Denied):
        office.rt.report(ACCOUNT_OWNER, fx.DONE, key=KEY, result=None)
    done = office.rt.report(OTHER, fx.DONE, key=KEY, result={"checked": "sent mail"})
    assert done["status"] == "done" and done["result"] == {"checked": "sent mail"}
    assert isinstance(office.rt.take_claim(OTHER, [KEY]), Refusal)


@pytest.mark.parametrize("by", ["owner", "holder"])
def test_a_released_effect_claim_is_ambiguous_too(office: Office, by: str) -> None:
    claim = office.claimed()
    office.at(1)
    if by == "owner":
        office.rt.release_claim(OWNER, key=KEY)
    else:
        office.rt.release_claim(RUN_A, claim)
    assert status(office) == fx.AMBIGUOUS
    refused = office.rt.take_claim(RUN_B, [KEY])
    assert isinstance(refused, Refusal) and "is ambiguous" in str(refused)
    # An effect's claimable is claimed once: its release drops nothing, the effect needs you.
    assert [item["source"] for item in office.rt.needs_you(OWNER)["items"]] == ["effect"]
    failed = office.rt.report(OWNER, fx.FAILED, key=KEY, reason="stopped before sending")
    assert failed["status"] == "failed"
    assert isinstance(office.rt.take_claim(RUN_B, [KEY]), cl.Record)


def test_a_report_by_key_waits_for_the_effect_to_be_ambiguous(office: Office) -> None:
    claim = office.claimed()
    with pytest.raises(Refused) as refused:
        office.rt.report(OTHER, fx.DONE, key=KEY, result=None)
    assert str(refused.value) == (
        f"{KEY} is claimed until {UNTIL}: the run that holds its claim reports it. Nothing changed."
    )
    office.rt.report(RUN_A, fx.FAILED, claim, reason="mailbox full")
    with pytest.raises(Refused, match="was reported failed: claim it again"):
        office.rt.report(OTHER, fx.DONE, key=KEY, result=None)
    with pytest.raises(Denied):
        office.rt.report(OTHER, fx.DONE, key="tell_customer:d-8", result=None)
    # Another run of the same token reports by the claim it holds, not by another's.
    with pytest.raises(cl.NoSuchClaim):
        office.rt.report(OTHER, fx.DONE, claim, result=None)


def test_a_report_is_checked(office: Office) -> None:
    claim = office.claimed()
    for wrong in (
        {"claim": claim, "key": KEY},
        {},
        {"claim": claim, "result": "x" * (fx.MAX_RESULT + 1)},
        {"claim": claim, "result": {1, 2}},
        {"claim": claim, "reason": "sent"},
    ):
        with pytest.raises(InvalidArguments):
            office.rt.report(RUN_A, fx.DONE, **wrong)
    for reason in ("", "mailbox\nfull", "x" * (fx.MAX_REASON + 1)):
        with pytest.raises(InvalidArguments):
            office.rt.report(RUN_A, fx.FAILED, claim, reason=reason)
    with pytest.raises(InvalidArguments):
        office.rt.report(RUN_A, fx.FAILED, claim, result={}, reason="mailbox full")
    assert office.state().status == fx.CLAIMED
    # A key no change asked for can't be claimed.
    other = office.rt.take_claim(OTHER, ["tell_customer:d-70"])
    assert isinstance(other, Refusal) and "was never asked for" in str(other)


def test_an_effect_key_is_claimed_alone_and_only_once_asked(office: Office) -> None:
    refused = office.rt.take_claim(OTHER, [KEY])
    assert isinstance(refused, Refusal)
    assert refused.message == (
        f"{KEY} was never asked for, so it can't be claimed: a change that asks for it claims "
        "it. Nothing was claimed."
    )
    with pytest.raises(InvalidArguments, match="claimed alone"):
        office.rt.take_claim(OTHER, [KEY, "tell_customer:d-8"])
    # While it is claimed, it refuses as any held key.
    office.claimed()
    held = office.rt.take_claim(OTHER, [KEY])
    assert isinstance(held, Refusal) and "is claimed by another run" in str(held)
    transaction = office.rt.begin(OTHER)
    with pytest.raises(InvalidArguments, match="outlives any transaction"):
        office.rt.take_claim(OTHER, [KEY], transaction=transaction)


def test_renewing_the_claim_moves_the_effect_s_end(office: Office) -> None:
    claim = office.claimed()
    office.at(10)
    renewed = office.rt.renew_claim(RUN_A, claim, 30)
    assert isinstance(renewed, cl.Record)
    assert office.state().until == renewed.until
    office.at(30)
    assert status(office) == fx.CLAIMED
    listed = office.rt.effects(RUN_A)
    assert listed[0]["until"] == "2026-11-10T19:10:00+01:00"


def test_an_action_completing_the_key_marks_the_effect_done(office: Office) -> None:
    claim = office.claimed()
    office.at(1)
    office.rt.call(RUN_A, "withdraw", {"decision": "d-7"})
    assert status(office) == fx.DONE
    # Not passed to the call: the claim holds on, its key completed, as for any claim.
    assert office.record(claim).completed == [KEY]


RETRACT = """

@commitments.effect(
    roles=["communication"], key="decision", completes={"decision": tell_customer}
)
def retract(ctx: ActionContext, decision: DecisionId) -> None:
    \"\"\"Tell a decision's customer it is withdrawn: whatever was to be told of it is moot.\"\"\"
    decisions = _load("decisions.json")
    decisions[decision]["withdrawn"] = True
    _save("decisions.json", decisions)
"""


@pytest.fixture
def retracting(tmp_path: Path) -> Iterator[Office]:
    """The app with `retract`, an effect that completes `tell_customer`'s key."""
    clock = [NOW]
    folder = tmp_path / "commitments"
    rt = serve(folder, lambda: clock[0], COMMITMENTS + RETRACT)
    yield Office(rt, clock, folder)
    rt.close()


def test_a_call_that_asks_and_completes_asks_first_as_a_program_does(
    retracting: Office,
) -> None:
    office = retracting
    office.rt.call(RUN_A, "tell_customer", {"decision": "d-7", "draft": "m-12"})
    assert office.state().status == fx.WAITING
    office.at(1)
    retracted = office.rt.call(RUN_A, "retract", {"decision": "d-7"}, claim_effects=True)
    assert isinstance(retracted, Committed)
    # Its own effect is asked and claimed, then the key it completes is done.
    assert [(one["key"], one["status"]) for one in retracted.effects or []] == [
        ("retract:d-7", "claimed")
    ]
    assert retracted.completed == [KEY]
    assert office.state().status == fx.DONE
    (claim,) = office.rt.claims.live(office.clock[0])
    assert claim.keys == ["retract:d-7"]


def test_effects_lists_newest_first_for_those_who_may_see_them(office: Office) -> None:
    office.rt.call(ACCOUNT_OWNER, "approve_message", {"draft": "m-12"})
    first = office.claimed("d-7")
    office.at(1)
    office.claimed("d-9")
    office.rt.report(RUN_A, fx.DONE, first, result={"message_id": "m-91"})
    keys = [one["key"] for one in office.rt.effects(OWNER)]
    assert keys == ["tell_customer:d-9", KEY]
    assert [one["key"] for one in office.rt.effects(OTHER, "done")] == [KEY]
    assert [one["key"] for one in office.rt.effects(OTHER, limit=1)] == ["tell_customer:d-9"]
    assert all("claim" not in one for one in office.rt.effects(OWNER))
    assert office.rt.effects(READER) == office.rt.effects(ACCOUNT_OWNER) == []
    for wrong in ({"status": "sent"}, {"limit": 0}, {"limit": 101}, {"limit": True}):
        with pytest.raises(InvalidArguments):
            office.rt.effects(OWNER, **wrong)
    # A view sees the oldest not done first, then the latest done.
    viewed = office.rt.effects_for_view(OTHER)
    assert [(one["key"], one["status"]) for one in viewed] == [
        ("tell_customer:d-9", "claimed"),
        (KEY, "done"),
    ]
    assert office.rt.effects_for_view(ACCOUNT_OWNER) == []


def test_a_program_reports_an_effect_at_once(office: Office) -> None:
    claim = office.claimed()

    def report(app: Any, cliquet: Any) -> Any:
        return cliquet.effect_done(claim=claim, result={"message_id": "m-91"})

    done = office.execute(report)
    assert isinstance(done, Executed) and done.value["status"] == "done"

    def listed(app: Any, cliquet: Any) -> Any:
        return [one["key"] for one in cliquet.effects(status="done")]

    seen = office.execute(listed, read_only=True)
    assert isinstance(seen, Executed) and seen.value == [KEY]


def test_a_program_s_report_takes_the_lock_and_comes_alone(office: Office) -> None:
    claim = office.claimed()

    def report(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        try:
            return cliquet.effect_failed(claim=claim, reason="mailbox full")
        except Denied as error:
            return str(error)

    told_ = office.execute(report, read_only=True)
    assert isinstance(told_, Executed)
    assert told_.value.startswith("This program runs read_only, so it takes no lock")

    def note_then_report(app: Any, cliquet: Any) -> None:
        app.note(text="sending")
        cliquet.effect_failed(claim=claim, reason="mailbox full")

    stopped = office.execute(note_then_report)
    assert isinstance(stopped, NotKept)
    assert stopped.failed.message.startswith("This program changed data, which is kept only")
    assert office.state().status == fx.CLAIMED

    def report_then_note(app: Any, cliquet: Any) -> None:
        cliquet.effect_failed(claim=claim, reason="mailbox full")
        app.note(text="failed")

    stopped = office.execute(report_then_note)
    assert isinstance(stopped, NotKept) and stopped.acted == ("effect_failed",)
    assert stopped.failed.message == (
        "This program called cliquet.effect_failed, which took effect at once, so it can't "
        "change data too, and note wasn't called. Make the change in a program of its own."
    )
    assert office.state().status == fx.FAILED


def test_reporting_is_a_function_of_those_who_may_claim_effects(office: Office) -> None:
    def names(role: str, owner: bool = False) -> list[str]:
        usable = access(office.rt.manifest, role, owner=owner)
        reports = (tools.EFFECT_DONE, tools.EFFECT_FAILED, tools.EFFECTS)
        return [tool.name for tool in tools.built_ins(usable) if tool.name in reports]

    every = ["effect_done", "effect_failed", "effects"]
    assert names("communication") == names("owner", owner=True) == every
    assert names("account_owner") == names("reader") == []

    def report(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        try:
            return cliquet.effects()
        except (Denied, TypeError) as error:
            return str(error)

    done = office.execute(report, ACCOUNT_OWNER, read_only=True)
    assert isinstance(done, Executed)
    assert done.value == "There is no function cliquet.effects: see describe_app."


def test_an_app_with_no_effect_has_no_report(tmp_path: Path) -> None:
    rt = make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"}, owner="sam")
    usable = access(rt.manifest, "owner", owner=True)
    names = [tool.name for tool in tools.built_ins(usable)]
    assert not {"effect_done", "effect_failed", "effects"} & set(names)
    rt.close()


def test_a_server_reports_and_lists_effects(office: Office) -> None:
    claim = office.claimed()
    server = AppServer(office.rt, RUN_A)
    done = server.call_built_in("effect_done", {"claim": claim, "result": {"id": "m-91"}})
    assert not done.is_error and (done.structured_content or {})["status"] == "done"
    listed = server.call_built_in("effects", {"status": "done"})
    assert listed.structured_content == {"effects": office.rt.effects(RUN_A, "done")}
    assert AppServer(office.rt, ACCOUNT_OWNER).call_built_in("effects", {}).is_error
    again = server.call_built_in("effect_failed", {"claim": claim, "reason": "no"})
    assert again.is_error


def test_a_view_sees_the_done_by_when_they_were_done(office: Office) -> None:
    office.rt.call(ACCOUNT_OWNER, "approve_message", {"draft": "m-12"})
    first = office.claimed("d-7")
    office.at(1)
    second = office.claimed("d-9")
    # Reported in the other order: the latest done comes first, whenever it was asked.
    office.at(2)
    office.rt.report(RUN_A, fx.DONE, second, result=None)
    office.at(3)
    office.rt.report(RUN_A, fx.DONE, first, result=None)
    viewed = office.rt.effects_for_view(OWNER)
    assert [(one["key"], one["since"]) for one in viewed] == [
        (KEY, "2026-11-10T18:33:00+01:00"),
        ("tell_customer:d-9", "2026-11-10T18:32:00+01:00"),
    ]


@pytest.mark.parametrize("reported", ["done", "failed"])
def test_an_effect_completed_while_held_stays_done_and_its_holder_ends_the_claim(
    office: Office, reported: str
) -> None:
    claim = office.claimed()
    office.at(2)
    # Another agent withdraws the decision while the claim holds.
    office.rt.call(OTHER, "withdraw", {"decision": "d-7"})
    assert office.state().status == fx.DONE
    assert office.record(claim).ended is None
    server = AppServer(office.rt, RUN_A)
    if reported == "done":
        answer = server.call_built_in("effect_done", {"claim": claim, "result": {"id": "m-91"}})
        assert (answer.structured_content or {})["result"] == {"id": "m-91"}
    else:
        answer = server.call_built_in("effect_failed", {"claim": claim, "reason": "no"})
        assert "another change completed it while you held its claim" in str(answer.content)
    assert not answer.is_error, answer.content
    assert (answer.structured_content or {})["status"] == "done"
    assert office.record(claim).ended == cl.RELEASED
