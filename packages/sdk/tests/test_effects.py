"""Effects: an action that also asks for something outside is asked once per key, recorded in
its commit, and claimed for its caller once its change is kept."""

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import HEADER
from effects_app import (
    ACCOUNT_OWNER,
    KEY,
    OTHER,
    OWNER,
    PROGRAM,
    RUN_A,
    RUN_B,
    UNTIL,
    Office,
    office_at,
)
from test_runtime import LOG_APP, NOW, make_app

from cliquet import claim_rules, programs
from cliquet import claims as cl
from cliquet import effects as fx
from cliquet.errors import AppFailed
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.mcp_server import AppServer
from cliquet.outcomes import Changes, InvalidArguments
from cliquet.runtime import Committed, Executed, NotKept, Refusal, Runtime
from cliquet.worker import Worker

TOLD = {"key": "tell_customer:d-7", "effect": "tell_customer"}


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    yield from office_at(tmp_path / "commitments")


def test_telling_a_decision_asks_once_and_claims_it_for_the_caller(office: Office) -> None:
    done = office.tell()
    (effect,) = done.effects or []
    claim = effect["claim"]
    assert effect == {
        **TOLD,
        "arguments": {"decision": "d-7", "draft": "m-12"},
        "status": "claimed",
        "claim": claim,
        "until": UNTIL,
    }
    record = office.record(claim)
    assert (record.keys, record.caller, record.token_id) == (
        ["tell_customer:d-7"],
        "robin",
        "tok-a",
    )
    lines = office.trailers(done.commit)
    assert 'App-Effect: {"key":"tell_customer:d-7","effect":"tell_customer",' in lines
    state = office.state()
    assert (state.status, state.claim, state.commit) == (fx.CLAIMED, claim, done.commit)
    said = programs.answer(done, False)
    assert said.data is not None and said.data["effects"] == done.effects
    assert "claimed for you: perform each" in said.text
    # Told again, by the same run: the body doesn't run, and the answer is the first effect.
    again = office.tell()
    assert again.commit is None and office.told() == 1
    assert again.effects == [{**effect, "claim": None}]


def test_a_second_run_with_the_same_token_gets_no_claim(office: Office) -> None:
    first = office.tell(caller=RUN_A)
    office.at(5)
    second = office.tell(caller=RUN_B)
    (effect,) = second.effects or []
    assert (effect["status"], effect["claim"], effect["until"]) == ("claimed", None, UNTIL)
    assert second.commit is None and office.told() == 1
    said = programs.answer(second, False)
    assert "another run holds the claim: don't perform it" in said.text
    # Only the first holds the claim, and the state still names it.
    assert office.state().claim == (first.effects or [{}])[0]["claim"]


def test_the_same_key_twice_in_one_program_asks_once(office: Office) -> None:
    def program(app: Any) -> list[Any]:
        return [
            app.tell_customer(decision="d-7", draft="m-12"),
            app.tell_customer(decision=" d-7 ", draft="m-12"),
        ]

    done = office.execute(program)
    assert isinstance(done, Executed) and done.commit is not None
    assert done.value == [None, None]
    assert [one["key"] for one in done.effects or []] == ["tell_customer:d-7"]
    assert office.trailers(done.commit).count("App-Effect:") == 1
    assert office.told() == 1


def test_a_key_sent_unlike_its_validated_value_is_still_asked_once(office: Office) -> None:
    def program(app: Any) -> None:
        app.tell_customer(decision="d-7 ", draft="m-12")

    first = office.execute(program)
    assert isinstance(first, Executed)
    # Its key's argument is recorded as validated, as its key is.
    assert office.state().arguments == {"decision": "d-7", "draft": "m-12"}
    again = office.tell(" d-7")
    assert again.commit is None and office.told() == 1
    assert [one["key"] for one in again.effects or []] == ["tell_customer:d-7"]


def test_a_refused_program_asks_for_nothing(office: Office) -> None:
    def program(app: Any) -> None:
        app.tell_customer(decision="d-7", draft="m-12")
        raise ValueError("stopped")

    stopped = office.execute(program)
    assert isinstance(stopped, NotKept)
    assert office.state() is None and office.rt.claims.live(NOW) == []
    assert not office.rt.outbox.folder.exists()
    # The data's own rule refuses a second message to one account in a week, whoever asks.
    office.tell("d-7")
    office.at(60 * 24 * 3)

    def second(app: Any) -> None:
        app.tell_customer(decision="d-8", draft="m-12")

    refused = office.execute(second, OTHER)
    assert isinstance(refused, NotKept) and "bolt was told twice in a week" in str(refused.failed)
    assert office.state("tell_customer:d-8") is None


def test_a_key_account_is_told_only_once_its_draft_is_approved(office: Office) -> None:
    def program(app: Any) -> None:
        app.tell_customer(decision="d-9", draft="m-12")

    refused = office.execute(program)
    assert isinstance(refused, NotKept) and "isn't approved" in str(refused.failed)
    assert office.state("tell_customer:d-9") is None

    def approve(app: Any) -> None:
        app.approve_message(draft="m-12")

    assert isinstance(office.execute(approve, ACCOUNT_OWNER), Executed)
    done = office.tell("d-9")
    assert [one["status"] for one in done.effects or []] == ["claimed"]


def test_an_effect_whose_state_is_missing_is_waiting_and_never_asked_twice(
    office: Office,
) -> None:
    done = office.tell()
    path = office.rt.outbox.path("tell_customer:d-7")
    assert path is not None
    # A stop after the commit, before its state was written.
    path.unlink()
    again = office.tell()
    assert again.commit is None and office.told() == 1
    assert [one["status"] for one in again.effects or []] == ["waiting"]
    state = office.state()
    assert (state.status, state.commit, state.claim) == (fx.WAITING, done.commit, None)
    # And on a start.
    path.unlink()
    restarted = serve_again(office)
    state = restarted.outbox.load("tell_customer:d-7")
    assert state is not None and state.status == fx.WAITING
    restarted.close()


def serve_again(office: Office) -> Runtime:
    """The same app served again, as after a restart."""
    engine = Worker(office.folder / "app.py", f"cliquet_effects_again_{id(office)}")
    return Runtime(office.folder, engine=engine, owner="sam", clock=lambda: office.clock[0])


def test_a_call_on_its_own_asks_and_leaves_the_effect_waiting(office: Office) -> None:
    # As from a screen: nobody performs it for the person who clicked, so nobody holds it.
    done = office.rt.call(RUN_A, "tell_customer", {"decision": "d-7", "draft": "m-12"})
    assert isinstance(done, Committed) and done.commit is not None
    (effect,) = done.effects or []
    assert (effect["status"], effect["claim"], effect["until"]) == ("waiting", None, None)
    assert office.rt.claims.live(NOW) == []
    assert [item["key"] for item in office.rt.needs_you(OWNER)["items"]] == [KEY]
    again = office.rt.call(RUN_B, "tell_customer", {"decision": "d-7", "draft": "m-12"})
    assert isinstance(again, Committed) and again.commit is None
    assert again.answered == [KEY] and again.effects == [effect]
    # A click again says it was asked already, never that nothing needed to change.
    server = AppServer(office.rt, RUN_A)
    clicked = server.call("tell_customer", {"decision": "d-7", "draft": "m-12"})
    text = str(clicked.content)
    assert "Nothing was changed. tell_customer:d-7 was asked for already" in text
    assert "Nothing needed to change" not in text
    # An agent claims it, and performs it.
    taken = office.rt.take_claim(OTHER, [KEY])
    assert isinstance(taken, cl.Record) and office.state().claim == taken.id


def test_a_call_on_its_own_says_who_performs_what_it_asked(office: Office) -> None:
    server = AppServer(office.rt, RUN_A)
    clicked = server.call("tell_customer", {"decision": "d-7", "draft": "m-12"})
    assert not clicked.is_error, clicked.content
    assert (
        "tell_customer:d-7 was asked for, and nobody holds a claim on it: an agent claims it "
        "with `cliquet.take_claim(keys=[...])`"
    ) in str(clicked.content)


def test_a_program_that_asks_and_completes_one_key_ends_it_done(office: Office) -> None:
    def tell_then_withdraw(app: Any) -> None:
        app.tell_customer(decision="d-7", draft="m-12")
        app.withdraw(decision="d-7")

    done = office.execute(tell_then_withdraw)
    assert isinstance(done, Executed) and done.commit is not None
    assert [(one["status"], one["claim"]) for one in done.effects or []] == [("done", None)]
    assert office.state().status == fx.DONE and office.rt.claims.live(NOW) == []
    assert "tell_customer:d-7 is done." in programs.answer(done, False).text
    # In a transaction too, at its commit.
    office.rt.call(ACCOUNT_OWNER, "approve_message", {"draft": "m-12"})
    transaction = office.rt.begin(RUN_A)
    office.tell("d-9", transaction=transaction)

    def withdraw(app: Any) -> None:
        app.withdraw(decision="d-9")

    office.execute(withdraw, transaction=transaction)
    committed = office.rt.commit_transaction(RUN_A, transaction)
    assert isinstance(committed, Committed)
    assert [(one["status"], one["claim"]) for one in committed.effects or []] == [("done", None)]
    assert office.rt.claims.live(NOW) == []


def test_a_transaction_asks_at_its_commit_and_a_rollback_asks_nothing(office: Office) -> None:
    transaction = office.rt.begin(RUN_A)
    office.tell(transaction=transaction)
    office.tell(transaction=transaction)
    assert office.state() is None
    office.rt.rollback(RUN_A, transaction)
    assert office.state() is None and office.rt.claims.live(NOW) == []

    transaction = office.rt.begin(RUN_A)
    office.tell(transaction=transaction)
    inside = office.tell(transaction=transaction)
    assert inside.effects == [] and office.told() == 0
    done = office.rt.commit_transaction(RUN_A, transaction, "routine")
    assert isinstance(done, Committed) and done.commit is not None
    (effect,) = done.effects or []
    assert (effect["key"], effect["status"]) == ("tell_customer:d-7", "claimed")
    record = office.record(effect["claim"])
    assert (record.token_name, record.transaction) == ("routine", None)
    assert office.told() == 1
    # Committing again answers as it ended, with the effect as it is, and claims nothing more.
    again = office.rt.commit_transaction(RUN_A, transaction)
    assert isinstance(again, Committed) and again.replayed
    assert again.effects == [effect]
    assert len(office.rt.claims.live(NOW)) == 1


def test_two_transactions_asking_one_key_keep_only_the_first(office: Office) -> None:
    first = office.rt.begin(RUN_A)
    second = office.rt.begin(OTHER)
    office.tell(transaction=first)
    office.tell(caller=OTHER, transaction=second)
    assert isinstance(office.rt.commit_transaction(RUN_A, first), Committed)
    refused = office.rt.commit_transaction(OTHER, second)
    assert isinstance(refused, Refusal)
    assert refused.message == (
        "tell_customer:d-7 was asked by another change meanwhile, so nothing was kept: run it "
        "again, and it answers it as it is now."
    )
    assert office.told() == 1 and len(office.rt.claims.live(NOW)) == 1


def test_a_program_and_a_transaction_asking_one_key_keep_only_the_first(office: Office) -> None:
    transaction = office.rt.begin(OTHER)
    office.tell(caller=OTHER, transaction=transaction)
    office.tell()
    refused = office.rt.commit_transaction(OTHER, transaction)
    assert isinstance(refused, Refusal) and "asked by another change meanwhile" in str(refused)


def test_no_room_for_the_claims_refuses_the_change(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_rules, "MAX_LIVE", 1)
    office.rt.call(ACCOUNT_OWNER, "approve_message", {"draft": "m-12"})
    office.tell("d-7")

    def program(app: Any) -> None:
        app.tell_customer(decision="d-9", draft="m-12")

    refused = office.execute(program)
    assert isinstance(refused, Refusal) and "couldn't be claimed" in str(refused)
    assert office.state("tell_customer:d-9") is None and office.told("acme") == 0


def test_a_replay_answers_its_effects_as_they_are_now(office: Office) -> None:
    done = office.tell(request_id="r-1")
    (effect,) = done.effects or []
    replayed = office.execute(lambda app: None, RUN_A, request_id="r-1")
    assert isinstance(replayed, Committed) and replayed.replayed
    assert replayed.commit is not None
    effects = office.rt.effects_of_request(RUN_A, "r-1", replayed.commit)
    assert effects == [effect]
    said = programs.answer(replayed, False, None, effects)
    assert said.data is not None and said.data["effects"] == [effect]
    # Anyone else gets no claim.
    assert office.rt.effects_of_request(OTHER, "r-1", replayed.commit) == [
        {**effect, "claim": None}
    ]


def test_an_app_with_no_effect_is_unchanged(tmp_path: Path) -> None:
    rt = make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"}, owner="sam")

    def program(app: Any) -> None:
        app.append(line="hello")

    done = rt.execute(OWNER, PROGRAM, FunctionInterpreter(program), person="sam")
    assert isinstance(done, Executed) and done.commit is not None and done.effects is None
    said = programs.answer(done, False)
    assert said.data is not None and "effects" not in said.data
    assert not (rt.store.git_dir / "app" / "effects").exists()
    rt.close()


def test_a_serve_of_an_app_with_effects_writes_nothing_until_one_is_asked(
    office: Office,
) -> None:
    assert not (office.rt.store.git_dir / "app" / "effects").exists()
    office.rt.call(RUN_A, "note", {"text": "hello"})
    assert not (office.rt.store.git_dir / "app" / "effects").exists()


# An effect keyed by a name its action puts in lower case, which says nothing when told to.
WELCOMES = (
    HEADER
    + """\
\"\"\"Welcomes each customer, once.\"\"\"

from typing import Annotated

from pydantic import StringConstraints

from cliquet import ActionContext, App

desk = App("desk", files=["log.txt"])
VISIT = desk.claimable("visit", "Visiting a customer, by its name")
Name = Annotated[str, StringConstraints(to_lower=True)]


@desk.effect(key="customer")
def welcome(ctx: ActionContext, customer: Name, recorded: bool = True) -> None:
    \"\"\"Email a customer a welcome.\"\"\"
    if recorded:
        with open("log.txt", "a") as f:
            f.write(customer + "\\n")


@desk.action(completes={"customer": VISIT})
def visited(ctx: ActionContext, customer: Name) -> None:
    \"\"\"Record a visit.\"\"\"
"""
)


@pytest.fixture
def welcomes(tmp_path: Path) -> Iterator[Runtime]:
    rt = make_app(tmp_path / "desk", WELCOMES, {"log.txt": ""}, owner="sam")
    yield rt
    rt.close()


def _log(rt: Runtime) -> str:
    return (rt.store.data_dir / "log.txt").read_text()


def test_a_key_the_action_makes_another_of_is_asked_once_all_the_same(welcomes: Runtime) -> None:
    first = welcomes.call(OWNER, "welcome", {"customer": "acme"})
    assert isinstance(first, Committed) and first.commit is not None
    head = welcomes.store.head()
    # As sent, its key was never asked: its body runs, and nothing of it is kept.
    again = welcomes.call(OWNER, "welcome", {"customer": "ACME"})
    assert isinstance(again, Committed) and again.commit is None
    assert again.answered == ["welcome:acme"]
    assert [one["key"] for one in again.effects or []] == ["welcome:acme"]
    assert welcomes.store.head() == head and _log(welcomes) == "acme\n"


def test_an_effect_whose_value_makes_no_key_is_refused(welcomes: Runtime) -> None:
    head = welcomes.store.head()
    refused = welcomes.call(OWNER, "welcome", {"customer": "two\nlines"})
    assert isinstance(refused, Refusal) and str(refused).startswith(
        "customer 'two\\nlines' can't make the key of welcome: a key's value is "
    )
    assert welcomes.store.head() == head and _log(welcomes) == ""


def test_an_effect_that_records_nothing_is_refused(welcomes: Runtime) -> None:
    refused = welcomes.call(OWNER, "welcome", {"customer": "acme", "recorded": False})
    assert isinstance(refused, Refusal) and str(refused).startswith(
        "welcome is an effect, and changed no data, so nothing was asked"
    )
    assert welcomes.effects(OWNER) == []


@pytest.mark.parametrize(
    ("action", "message"),
    [
        ("welcome", "the engine gave no value for the argument welcome's key is of"),
        ("visited", "the engine gave no values for the arguments visited completes"),
    ],
)
def test_an_engine_that_gives_no_value_for_a_key_keeps_nothing(
    welcomes: Runtime, monkeypatch: pytest.MonkeyPatch, action: str, message: str
) -> None:
    run = welcomes.engine.run_action

    def gives_none(*args: Any, **kwargs: Any) -> Any:
        changes = run(*args, **kwargs)
        assert isinstance(changes, Changes)
        return replace(changes, keyed=None)

    monkeypatch.setattr(welcomes.engine, "run_action", gives_none)
    head = welcomes.store.head()
    with pytest.raises(AppFailed) as failed:
        welcomes.call(OWNER, action, {"customer": "acme"})
    assert str(failed.value) == message
    assert welcomes.store.head() == head and _log(welcomes) == ""


def test_a_report_names_an_effect(welcomes: Runtime) -> None:
    # A claim on something else holds no effect to report.
    claim = welcomes.take_claim(OWNER, ["visit:acme"])
    assert isinstance(claim, cl.Record)
    with pytest.raises(InvalidArguments, match=f"Claim {claim.id} holds no effect now"):
        welcomes.report(OWNER, fx.DONE, claim.id)
    with pytest.raises(InvalidArguments, match="key must be an effect's key"):
        welcomes.report(OWNER, fx.DONE, key=7)


def test_a_transaction_that_ended_asks_for_nothing_more(office: Office) -> None:
    transaction = office.rt.begin(RUN_A)
    told = {"decision": "d-7", "draft": "m-12"}
    office.rt.call(RUN_A, "tell_customer", told, transaction=transaction)
    office.rt.rollback(RUN_A, transaction)
    with pytest.raises(InvalidArguments, match="was rolled back"):
        office.rt.commit_transaction(RUN_A, transaction)
    assert office.rt.effects(OWNER) == [] and office.told() == 0


def test_no_room_for_a_call_s_own_claim_refuses_it(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_rules, "MAX_LIVE", 0)
    told = {"decision": "d-7", "draft": "m-12"}
    # Only the test harness claims what a call on its own asks for.
    refused = office.rt.call(RUN_A, "tell_customer", told, claim_effects=True)
    assert isinstance(refused, Refusal) and "couldn't be claimed" in str(refused)
    assert office.told() == 0
    waiting = office.rt.call(RUN_A, "tell_customer", told)
    assert isinstance(waiting, Committed)
    assert [one["status"] for one in waiting.effects or []] == ["waiting"]
