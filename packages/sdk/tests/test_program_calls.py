"""What a program is told by a call that can't be made: the exception it gets, by its kind and
its words, for each of Cliquet's functions and in each state of its run."""

from collections.abc import Callable, Iterator
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any

import effects_app
import inbox_app
import pytest
from effects_app import Office, office_at
from inbox_app import COLLECTOR, INTAKE, OWNER, READER, Desk, desk_at

from cliquet import Caller
from cliquet.execution import (
    DENIED,
    REFUSED,
    WRONG_ARGUMENTS,
    Answer,
    Call,
    Ended,
    Finished,
    Program,
    Raised,
    Returned,
)
from cliquet.outcomes import InvalidArguments
from cliquet.runtime import CHANGED, Committed, Executed, Runtime


@dataclass
class Calls:
    """An interpreter whose program makes `calls` in turn, whatever each is answered."""

    calls: tuple[Call, ...]
    answers: list[Answer] = field(default_factory=list)

    def run(self, person: str, program: Program, answer: Callable[[Call], Answer]) -> Ended:
        self.answers = [answer(call) for call in self.calls]
        return Finished(None)


def call(shown: str, **arguments: Any) -> Call:
    """The call of a function by its full name, such as `cliquet.history`."""
    namespace, function = shown.split(".")
    return Call(namespace, function, arguments, 1)


def answers(rt: Runtime, caller: Caller, *calls: Call, **options: Any) -> list[Answer]:
    """What each of `calls` is answered, all made in one program."""
    interpreter = Calls(calls)
    rt.execute(caller, inbox_app.PROGRAM, interpreter, person=caller.id, **options)
    return interpreter.answers


@pytest.fixture
def desk(tmp_path: Path) -> Iterator[Desk]:
    yield from desk_at(tmp_path / "desk")


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    yield from office_at(tmp_path / "commitments")


UP_TO = "limit must be a whole number from 1 to {most}."


@pytest.mark.parametrize(
    ("caller", "made", "message"),
    [
        (INTAKE, call("cliquet.history", limit=0), UP_TO.format(most=200)),
        (INTAKE, call("cliquet.changes_since", query=3, since="r"), "query must be a string."),
        (INTAKE, call("cliquet.revert", commit=3), "commit must be a string."),
        (INTAKE, call("cliquet.needs_you", limit="all"), UP_TO.format(most=100)),
        (OWNER, call("cliquet.dismiss", key=3), "key must be a string."),
        (INTAKE, call("cliquet.inbox", kind=3), "kind must be a string."),
        (INTAKE, call("cliquet.inbox_item", key=3), "key must be a string."),
        (
            COLLECTOR,
            call("cliquet.inbox_add", kind=3, source="s", id="1"),
            "kind must be a string.",
        ),
        (
            INTAKE,
            call("cliquet.begin_transaction", name="x"),
            "begin_transaction doesn't take name. It takes no arguments.",
        ),
        (
            INTAKE,
            call("cliquet.commit_transaction", transaction=3),
            "transaction must be a string.",
        ),
        (INTAKE, call("cliquet.take_claim", keys="ticket:i-1"), "keys must be a list."),
    ],
    ids=lambda value: value.function if isinstance(value, Call) else "",
)
def test_wrong_arguments_are_said(desk: Desk, caller: Caller, made: Call, message: str) -> None:
    assert answers(desk.rt, caller, made) == [Raised(WRONG_ARGUMENTS, message)]
    # In a read-only program too, but for a claim, which it may not take whatever it names.
    (told,) = answers(desk.rt, caller, made, read_only=True)
    if made.function == "take_claim":
        assert isinstance(told, Raised) and told.kind == DENIED
    else:
        assert told == Raised(WRONG_ARGUMENTS, message)


def test_wrong_arguments_of_a_report_are_said(office: Office) -> None:
    told = answers(
        office.rt,
        effects_app.RUN_A,
        call("cliquet.effects", status=3),
        call("cliquet.effect_done", claim=3),
        call("cliquet.effect_failed", key="tell_customer:d-7", reason=3),
    )
    assert told == [
        Raised(WRONG_ARGUMENTS, "status must be a string."),
        Raised(WRONG_ARGUMENTS, "claim must be a string."),
        Raised(WRONG_ARGUMENTS, "reason must be a string."),
    ]


@pytest.mark.parametrize(
    "function", ["inbox", "inbox_item", "inbox_add", "take_claim", "renew_claim", "effects"]
)
def test_a_function_a_role_doesn_t_get_is_no_function(desk: Desk, function: str) -> None:
    # Whatever it is given, and in a read-only program too.
    made = call(f"cliquet.{function}", nonsense=1)
    said = f"There is no function cliquet.{function}: see describe_app."
    for options in ({}, {"read_only": True}):
        assert answers(desk.rt, READER, made, **options) == [Raised(WRONG_ARGUMENTS, said)]


def test_a_namespace_there_isn_t_is_said(desk: Desk) -> None:
    said = "There is no other: call the app's functions on app, and Cliquet's built-ins on cliquet."
    assert answers(desk.rt, INTAKE, call("other.history")) == [Raised(WRONG_ARGUMENTS, said)]


def test_a_program_reads_an_item_whole(desk: Desk) -> None:
    desk.add(text="The link we sent has expired.")
    (told,) = answers(desk.rt, INTAKE, call("cliquet.inbox_item", key="ticket:i-1"))
    assert isinstance(told, Returned) and told.value == desk.rt.inbox_item(INTAKE, "ticket:i-1")
    assert told.value["text"] == "The link we sent has expired."


def test_a_commit_there_isn_t_can_t_be_undone(desk: Desk) -> None:
    unknown = call("cliquet.revert", commit="f" * 40)
    (told,) = answers(desk.rt, OWNER, unknown)
    where = "is not in this app's history. Call cliquet.history() for the commits you may undo."
    assert told == Raised(WRONG_ARGUMENTS, f"{'f' * 40} {where}")
    # Whether it exists is the owner's to know.
    (told,) = answers(desk.rt, INTAKE, unknown)
    assert told == Raised(DENIED, "You can only undo your own changes.")


def test_a_transaction_whose_data_moved_is_refused_and_ends(desk: Desk) -> None:
    transaction = desk.rt.begin(INTAKE)
    desk.rt.call(INTAKE, "note", {"text": "in it"}, transaction=transaction)
    desk.rt.call(OWNER, "note", {"text": "meanwhile"})
    commit = call("cliquet.commit_transaction", transaction=transaction)
    # What it did took effect at once: the program changes no data after it.
    refused, after = answers(desk.rt, INTAKE, commit, call("app.note", text="after"))
    assert isinstance(refused, Raised) and refused.kind == REFUSED
    assert "changed since" in refused.message
    assert isinstance(after, Raised) and after.kind == DENIED
    assert after.message.startswith("This program began, committed or rolled back a transaction")
    with pytest.raises(InvalidArguments):
        desk.rt.transaction_calls(INTAKE, transaction)


def test_a_commit_that_does_nothing_leaves_the_program_its_change(desk: Desk) -> None:
    transaction = desk.rt.begin(INTAKE)
    desk.rt.rollback(INTAKE, transaction)
    commit = call("cliquet.commit_transaction", transaction=transaction)
    interpreter = Calls((commit, call("app.note", text="after")))
    done = desk.rt.execute(INTAKE, inbox_app.PROGRAM, interpreter, person=INTAKE.id)
    refused, _ = interpreter.answers
    assert isinstance(refused, Raised) and refused.kind == WRONG_ARGUMENTS
    assert "was rolled back" in refused.message
    # Nothing took effect at once, so the program may still change the data.
    assert isinstance(done, Executed) and done.acted == () and done.commit is not None


def test_a_refused_commit_that_leaves_its_transaction_open_did_nothing(office: Office) -> None:
    caller = effects_app.RUN_A
    transaction = office.rt.begin(caller)
    office.tell(transaction=transaction)
    # Asked by another change meanwhile: the transaction can't be kept as it is.
    office.tell()
    commit = call("cliquet.commit_transaction", transaction=transaction)
    interpreter = Calls((commit, call("cliquet.transaction_calls", transaction=transaction)))
    done = office.rt.execute(caller, inbox_app.PROGRAM, interpreter, person=caller.id)
    refused, calls = interpreter.answers
    assert isinstance(refused, Raised) and refused.kind == REFUSED
    assert "asked by another change meanwhile" in refused.message
    assert isinstance(calls, Returned)
    assert isinstance(done, Executed) and done.acted == ()


def test_an_empty_transaction_leaves_no_version(desk: Desk) -> None:
    transaction = desk.rt.begin(INTAKE)
    commit = call("cliquet.commit_transaction", transaction=transaction)
    assert answers(desk.rt, INTAKE, commit) == [Returned({"commits": [], "files": []})]


def test_a_transaction_s_effects_are_answered_once_committed(office: Office) -> None:
    caller = effects_app.RUN_A
    transaction = office.rt.begin(caller)
    told = {"decision": "d-7", "draft": "m-12"}
    made = office.rt.call(caller, "tell_customer", told, transaction=transaction)
    (answer,) = answers(
        office.rt, caller, call("cliquet.commit_transaction", transaction=transaction)
    )
    assert isinstance(answer, Returned)
    (effect,) = answer.value["effects"]
    assert (effect["key"], effect["status"]) == (effects_app.KEY, "claimed")
    assert isinstance(made, Committed) and answer.value["commits"] == [made.commit]
    assert answer.value["data_version"] == office.rt.store.head()
    # An empty one asks for nothing.
    empty = office.rt.begin(caller)
    (answer,) = answers(office.rt, caller, call("cliquet.commit_transaction", transaction=empty))
    assert answer == Returned({"commits": [], "files": [], "effects": []})


def test_a_version_the_data_left_refuses_the_program_before_it_runs(desk: Desk) -> None:
    before = desk.rt.store.head()
    assert isinstance(desk.rt.call(OWNER, "note", {"text": "x"}), Committed)
    interpreter = Calls((call("cliquet.history"),))
    refused = desk.rt.execute(
        INTAKE, inbox_app.PROGRAM, interpreter, person="ida", if_unchanged_since=before
    )
    assert str(refused) == CHANGED and interpreter.answers == []
