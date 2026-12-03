"""The harness runs an app with effects as the runtime does, so an app's tests can show what a
call asked for, that a repeat sends nothing new, and that an unreported effect turns ambiguous:
the customer commitments of issue #27."""

from typing import Any

import pytest
from conftest import WriteApp, module_name
from effects_app import COMMITMENTS, DATA, KEY, UNTIL
from tally_app import tally
from test_runtime import NOW

from cliquet.manifest import load_app
from cliquet.testing import Connection, InvalidArguments, Refused, World, given


@pytest.fixture
def office(write_app: WriteApp) -> tuple[Any, World]:
    """The commitments app, and a world of it whose owner is sam."""
    path = write_app(COMMITMENTS, header="")
    m = load_app(path, module_name(path)).module
    return m, given(m.commitments, dict(DATA), now=NOW, owner="sam")


def run(world: World, token: str = "tok-a") -> Connection:
    """A run of the communication routine, with its token."""
    return world.connect("communication", id="robin", token_id=token)


def test_an_app_with_an_effect_lists_and_dismisses_what_needs_you(
    office: tuple[Any, World],
) -> None:
    m, world = office
    owner = world.connect("owner", id="sam")
    run(world).call(m.tell_customer, decision="d-7", draft="m-12").expect_ok()
    assert owner.needs_you()["items"] == []
    # The owner stops it early: whatever went out, it is ambiguous.
    owner.release_claim(KEY)
    (item,) = owner.needs_you()["items"]
    assert (item["source"], item["key"]) == ("effect", KEY)
    assert owner.dismiss(KEY) is True
    assert owner.needs_you()["items"] == []


def test_a_repeat_sends_nothing_new(office: tuple[Any, World]) -> None:
    m, world = office
    a = run(world)
    asked = a.call(m.tell_customer, decision="d-7", draft="m-12")
    (effect,) = asked.effects
    assert (effect["key"], effect["status"], effect["until"]) == (KEY, "claimed", UNTIL)
    assert effect["claim"] is not None
    # Run B of the same routine asks again: the body doesn't run, and it gets no claim.
    again = run(world).call(m.tell_customer, decision="d-7", draft="m-12")
    assert again.commit is None
    assert again.effects == [{**effect, "claim": None}]
    assert [one["key"] for one in a.effects()] == [KEY]
    done = a.effect_done(effect["claim"], result={"message_id": "m-91"})
    assert (done["status"], done["result"]) == ("done", {"message_id": "m-91"})
    # Done, it is never asked again, and needs nobody.
    assert run(world).call(m.tell_customer, decision="d-7", draft="m-12").effects[0] == {
        **effect,
        "status": "done",
        "claim": None,
        "until": None,
    }
    assert world.connect("owner", id="sam").needs_you()["items"] == []


def test_an_unreported_effect_turns_ambiguous(office: tuple[Any, World]) -> None:
    m, world = office
    owner = world.connect("owner", id="sam")
    run(world).call(m.tell_customer, decision="d-7", draft="m-12").expect_ok()
    # The run crashes: at 18:45 its claim ends unreported.
    world.advance(minutes=15)
    (effect,) = owner.effects(status="ambiguous")
    assert effect["key"] == KEY
    assert [item["key"] for item in owner.needs_you()["items"]] == [KEY]
    # Never claimed again: someone checks the sent mail, then reports it by its key.
    with pytest.raises(Refused, match="is ambiguous: its claim ended without a report"):
        run(world, "tok-b").take_claim([KEY])
    run(world, "tok-b").effect_done(key=KEY, result={"checked": "the sent mail"})
    assert owner.effects(status="done")[0]["key"] == KEY


def test_a_failed_effect_is_claimed_again(office: tuple[Any, World]) -> None:
    m, world = office
    a = run(world)
    (effect,) = a.call(m.tell_customer, decision="d-7", draft="m-12").effects
    failed = a.effect_failed(effect["claim"], reason="mailbox full")
    assert (failed["status"], failed["reason"]) == ("failed", "mailbox full")
    b = run(world, "tok-b").take_claim([KEY])
    b.effect_done(b.id, result={"message_id": "m-92"})
    assert [one["status"] for one in b.effects()] == ["done"]
    with pytest.raises(InvalidArguments, match="status must be one of"):
        b.effects(status="sent")
    with pytest.raises(InvalidArguments, match="limit must be"):
        b.effects(limit=0)


def test_a_refused_call_asks_for_nothing(office: tuple[Any, World]) -> None:
    m, world = office
    # A key account's message waits for its account owner's approval.
    refused = run(world).call(m.tell_customer, decision="d-9", draft="m-12")
    refused.expect_refused(by=m.approved)
    assert refused.effects == []
    assert run(world).effects() == []


def test_an_app_with_no_effect_has_no_outbox() -> None:
    owner = given(tally, {"amounts.txt": "1\n"}, now=NOW).connect()
    for reading in (
        owner.effects,
        lambda: owner.effect_done(key="item:tea"),
        lambda: owner.effect_failed(key="item:tea", reason="no"),
    ):
        with pytest.raises(TypeError, match="tally has no effect"):
            reading()
