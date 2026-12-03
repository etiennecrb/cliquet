"""Undoing a change that asked for effects: refused while any may have gone out, and once
each waits or failed, kept, freeing their keys to be asked again."""

from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from effects_app import KEY, OWNER, RUN_A, Office, office_at

from cliquet import effects as fx
from cliquet.mcp_server import AppServer
from cliquet.runtime import Committed, Executed, NotKept, Refusal


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    yield from office_at(tmp_path / "commitments")


def failed(office: Office) -> str:
    """Tell d-7, report it failed, and answer the commit that asked for it."""
    done = office.tell()
    (effect,) = done.effects or []
    office.rt.report(RUN_A, fx.FAILED, effect["claim"], reason="mailbox full")
    assert done.commit is not None
    return done.commit


@pytest.mark.parametrize("ended", ["claimed", "done", "ambiguous"])
def test_undoing_an_effect_that_may_have_gone_out_is_refused(office: Office, ended: str) -> None:
    done = office.tell()
    (effect,) = done.effects or []
    if ended == "done":
        office.rt.report(RUN_A, fx.DONE, effect["claim"], result={"message_id": "m-91"})
    elif ended == "ambiguous":
        office.at(16)
    assert done.commit is not None
    refused = office.rt.revert(RUN_A, done.commit)
    assert isinstance(refused, Refusal)
    assert refused.message == (
        f"This change asked for {KEY}, which is {ended}: an effect is undone only while it is "
        "waiting, or once it was reported failed, since what went out can't be taken back. "
        "Nothing was undone."
    )
    assert office.told() == 1 and office.state().status != fx.FREED


def test_undoing_a_failed_effect_frees_its_key_to_be_asked_again(office: Office) -> None:
    asked = failed(office)
    office.at(20)
    undone = office.rt.revert(RUN_A, asked)
    assert isinstance(undone, Committed) and undone.commit is not None
    assert undone.freed == {KEY: asked}
    assert 'App-Effect-Freed: {"key":"tell_customer:d-7"}' in office.trailers(undone.commit)
    assert office.told() == 0
    state = office.state()
    assert (state.status, state.commit) == (fx.FREED, asked)
    assert office.rt.effects(OWNER) == []
    # Asked again: the body runs, and the new change claims it.
    office.at(21)
    again = office.tell()
    assert again.commit is not None and office.told() == 1
    (effect,) = again.effects or []
    assert (effect["status"], office.state().commit) == ("claimed", again.commit)
    # The first change is undone already: its effect is the second's now, never freed by it.
    assert office.rt.outbox.asked(office.rt.store, KEY) is not None


def test_undoing_a_waiting_effect_goes_through(office: Office) -> None:
    done = office.tell()
    path = office.rt.outbox.path(KEY)
    assert path is not None and done.commit is not None
    path.unlink()
    undone = office.rt.revert(RUN_A, done.commit)
    assert isinstance(undone, Committed) and undone.freed == {KEY: done.commit}
    assert office.state().status == fx.FREED


def test_a_program_s_undo_is_checked_and_frees_once_kept(office: Office) -> None:
    done = office.tell()
    asked = done.commit

    def undo(app: Any, cliquet: Any) -> Any:
        return cliquet.revert(commit=asked)

    stopped = office.execute(undo)
    assert isinstance(stopped, NotKept) and "which is claimed" in str(stopped.failed)
    (effect,) = done.effects or []
    office.rt.report(RUN_A, fx.FAILED, effect["claim"], reason="mailbox full")
    kept = office.execute(undo)
    assert isinstance(kept, Executed) and kept.commit is not None
    assert "App-Effect-Freed" in office.trailers(kept.commit)
    assert office.state().status == fx.FREED and office.told() == 0


def test_a_program_undoing_its_own_call_asks_for_nothing(office: Office) -> None:
    def tell_then_undo(app: Any, cliquet: Any) -> None:
        app.tell_customer(decision="d-7", draft="m-12")
        (last,) = cliquet.history(limit=1)
        cliquet.revert(commit=last["commit"])

    done = office.execute(tell_then_undo)
    assert isinstance(done, Executed) and done.effects == []
    assert office.state() is None and office.rt.claims.live(office.clock[0]) == []


def test_a_transaction_frees_at_its_commit(office: Office) -> None:
    asked = failed(office)
    transaction = office.rt.begin(RUN_A)
    undone = office.rt.revert(RUN_A, asked, transaction=transaction)
    assert isinstance(undone, Committed) and undone.commit is not None
    assert office.state().status == fx.FAILED
    committed = office.rt.commit_transaction(RUN_A, transaction)
    assert isinstance(committed, Committed) and committed.effects == []
    assert office.state().status == fx.FREED


def test_a_transaction_undo_is_checked_again_at_its_commit(office: Office) -> None:
    asked = failed(office)
    transaction = office.rt.begin(RUN_A)
    office.rt.revert(RUN_A, asked, transaction=transaction)
    # Claimed again meanwhile: it may go out, so the undo can't be kept.
    office.rt.take_claim(RUN_A, [KEY])
    refused = office.rt.commit_transaction(RUN_A, transaction)
    assert isinstance(refused, Refusal) and "which is claimed" in str(refused)
    assert office.state().status == fx.CLAIMED and office.told() == 1


def test_a_transaction_undoing_its_own_call_asks_for_nothing(office: Office) -> None:
    transaction = office.rt.begin(RUN_A)
    office.tell(transaction=transaction)
    (last,) = office.rt.history(RUN_A, limit=1, transaction=transaction)
    office.rt.revert(RUN_A, last.commit, transaction=transaction)
    committed = office.rt.commit_transaction(RUN_A, transaction)
    assert isinstance(committed, Committed) and committed.effects == []
    assert office.state() is None and office.told() == 0


def test_the_console_undo_is_refused_too(office: Office) -> None:
    done = office.tell()
    answer = AppServer(office.rt, RUN_A).call_built_in("revert", {"commit": done.commit})
    assert answer.is_error
    assert "which is claimed" in str(answer.content)


def test_an_undo_that_freed_a_key_is_never_undone(office: Office) -> None:
    asked = failed(office)
    undone = office.rt.revert(RUN_A, asked)
    assert isinstance(undone, Committed) and undone.commit is not None
    refused = office.rt.revert(RUN_A, undone.commit)
    assert isinstance(refused, Refusal)
    assert refused.message == (
        f"This change undid one that asked for {KEY}, and freed it: undoing it would bring "
        "back what it recorded without asking for it again, so nothing was undone. Ask for "
        "it again by calling the effect."
    )
    assert office.data()["bolt"]["told"] == [] and office.state().status == fx.FREED


def test_a_program_that_undoes_then_asks_again_asks_anew(office: Office) -> None:
    asked = failed(office)

    def undo_then_tell(app: Any, cliquet: Any) -> None:
        cliquet.revert(commit=asked)
        app.tell_customer(decision="d-7", draft="m-12")

    office.at(20)
    done = office.execute(undo_then_tell)
    assert isinstance(done, Executed) and done.commit is not None
    ((key, status),) = [(one["key"], one["status"]) for one in done.effects or []]
    assert (key, status) == (KEY, "claimed")
    state = office.state()
    assert (state.status, state.commit) == (fx.CLAIMED, done.commit)
    assert office.data()["bolt"]["told"] == [office.clock[0].isoformat()]
    # Read again from the history alone, its commit asks for it.
    path = office.rt.outbox.path(KEY)
    assert path is not None
    path.unlink()
    office.rt.outbox.forget()
    again = office.rt.outbox.asked(office.rt.store, KEY)
    assert again is not None and again.commit == done.commit


def test_a_transaction_that_undoes_then_asks_again_asks_anew(office: Office) -> None:
    asked = failed(office)
    office.at(20)
    transaction = office.rt.begin(RUN_A)
    office.rt.revert(RUN_A, asked, transaction=transaction)
    inside = office.tell(transaction=transaction)
    assert inside.effects == []
    committed = office.rt.commit_transaction(RUN_A, transaction)
    assert isinstance(committed, Committed)
    assert [(one["key"], one["status"]) for one in committed.effects or []] == [(KEY, "claimed")]
    assert office.state().status == fx.CLAIMED


def test_an_undone_effect_is_never_answered_freed(office: Office) -> None:
    done = office.tell(request_id="r-1")
    (effect,) = done.effects or []
    office.rt.report(RUN_A, fx.FAILED, effect["claim"], reason="mailbox full")
    assert done.commit is not None
    office.rt.revert(RUN_A, done.commit)
    assert office.rt.effects_of_request(RUN_A, "r-1", done.commit) == []
    assert all(one["status"] != "freed" for one in office.rt.effects(OWNER))
