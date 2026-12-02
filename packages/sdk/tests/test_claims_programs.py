"""Claims in programs: a program takes, renews and releases claims as functions of the app, its
calls pass the claims it took, and it keeps nothing once one its change relied on ended."""

from collections.abc import Iterator
from pathlib import Path
from types import FunctionType
from typing import Any

import pytest
from test_claims import INTAKE, OTHER_TOKEN, OWNER, READER, RUN, Office
from test_claims_checked import COMMITMENTS, Counted, findings, log, trailers
from test_runtime import LOG_APP, NOW, make_app

from cliquet import Caller
from cliquet import claims as cl
from cliquet.execution import Limits, Namespace, Program
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.functions import app_functions
from cliquet.interpreter import MontyInterpreter
from cliquet.mcp_server import AppServer
from cliquet.runtime import Committed, Executed, NotKept, Refusal, Runtime

PROGRAM = Program(
    "the function", (Namespace("app", None), Namespace("cliquet", None)), Limits(10, 10**8, 100)
)


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    clock = [NOW]
    rt = make_app(
        tmp_path / "office", COMMITMENTS, {"log.txt": ""}, owner="sam", clock=lambda: clock[0]
    )
    rt.engine = Counted(rt.engine)  # ty: ignore[invalid-assignment]
    yield Office(rt, clock)
    rt.close()


def execute(
    rt: Runtime, function: FunctionType, caller: Caller = RUN, **options: Any
) -> Executed | NotKept | Committed | Refusal:
    """Run `function` as a program of `caller`'s."""
    return rt.execute(caller, PROGRAM, FunctionInterpreter(function), person=caller.id, **options)


def value(done: object) -> Any:
    """The value of a program that ran to its end."""
    assert isinstance(done, Executed), done
    return done.value


def test_a_program_works_under_the_claim_it_took(office: Office) -> None:
    def program(app: Any, cliquet: Any) -> Any:
        taken = cliquet.take_claim(keys=["request:r-12"])
        app.record_findings(request="r-12", findings="found")
        return taken

    done = execute(office.rt, program, agent="investigation agent")
    assert isinstance(done, Executed) and done.commit is not None
    taken = done.value
    assert taken == {
        "claim": taken["claim"],
        "keys": ["request:r-12"],
        "until": "2026-11-10T19:00:00+01:00",
    }
    assert f"App-Claim: {taken['claim']}" in trailers(office, done.commit)
    # The claim outlives the program, with the token's name.
    live = office.rt.live_claims(RUN)["request:r-12"]
    assert live.token_name == "investigation agent" and live.mine
    assert done.calls == [
        {"action": "record_findings", "arguments": {"request": "r-12", "findings": "found"}}
    ]


def test_two_runs_with_one_token_claim_one_request(office: Office) -> None:
    def first(app: Any, cliquet: Any) -> Any:
        return cliquet.take_claim(keys=["request:r-12"])["claim"]

    def second(app: Any, cliquet: Any, Refused: type[Exception]) -> Any:
        try:
            cliquet.take_claim(keys=["request:r-12"])
        except Refused as error:
            return str(error)
        return "taken"

    claim = value(execute(office.rt, first))
    assert value(execute(office.rt, second)) == (
        "request:r-12 is claimed by another run until 2026-11-10T19:00:00+01:00.\n"
        "Nothing was claimed: claim again after that."
    )

    # Its next program is given the claim it took, by its id; without it, it is another run.
    def later(app: Any) -> None:
        app.record_findings(request="r-12", findings="found")

    done = execute(office.rt, later, claims=[claim])
    assert isinstance(done, Executed) and f"App-Claim: {claim}" in trailers(office, done.commit)

    def without(app: Any) -> None:
        app.record_findings(request="r-12", findings="again")

    stopped = execute(office.rt, without)
    assert isinstance(stopped, NotKept)
    assert stopped.failed.message.startswith("request:r-12 is claimed by another run")


def test_a_run_claims_three_keys_or_none(office: Office) -> None:
    office.take(INTAKE, "request:r-3")

    def program(app: Any, cliquet: Any, Refused: type[Exception]) -> Any:
        told = ""
        try:
            cliquet.take_claim(keys=["request:r-1", "request:r-2", "request:r-3"])
        except Refused as error:
            told = str(error)
        return told, cliquet.take_claim(keys=["request:r-1", "request:r-2", "request:r-4"])["keys"]

    told, keys = value(execute(office.rt, program))
    assert told.startswith("request:r-3 is claimed by another run") and "r-1" not in told
    assert keys == ["request:r-1", "request:r-2", "request:r-4"]
    assert set(office.rt.live_claims(RUN)) == {f"request:r-{n}" for n in (1, 2, 3, 4)}


def test_a_program_whose_claim_was_taken_over_keeps_nothing(office: Office) -> None:
    head = office.rt.store.head()

    def program(app: Any, cliquet: Any) -> None:
        cliquet.take_claim(keys=["request:r-12"])
        app.record_findings(request="r-12", findings="found")
        # Meanwhile, the claim expires, and another run takes the request.
        office.at(31)
        office.take(OTHER_TOKEN, "request:r-12")

    refused = execute(office.rt, program)
    assert isinstance(refused, Refusal)
    assert refused.message is not None
    assert refused.message.endswith(
        "expired at 2026-11-10T19:00:00+01:00, and request:r-12 is claimed by another run "
        "until 2026-11-10T19:31:00+01:00. Nothing the program changed was kept: take a claim "
        "again, then run it again."
    )
    assert office.rt.store.head() == head and log(office) == ""


def test_a_run_again_gets_back_the_claim_it_took(office: Office) -> None:
    taken: list[str] = []

    def program(app: Any, cliquet: Any) -> None:
        taken.append(cliquet.take_claim(keys=["request:r-12"])["claim"])
        if len(taken) == 1:
            # Someone commits meanwhile: the program runs again on the new data.
            office.rt.call(INTAKE, "note", {"line": "meanwhile"})
        app.record_findings(request="r-12", findings="found")

    done = execute(office.rt, program)
    assert isinstance(done, Executed) and done.runs == 2
    assert taken[0] == taken[1]
    assert [record.id for record in office.rt.claims.records.every()] == [taken[0]]
    assert log(office) == "meanwhile\nr-12: found\n"


def test_a_read_only_program_takes_no_claim(office: Office) -> None:
    def program(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        told = []
        for call in (
            lambda: cliquet.take_claim(keys=["request:r-1"]),
            lambda: cliquet.renew_claim(claim="c-0123456789abcdef"),
            lambda: cliquet.release_claim(claim="c-0123456789abcdef"),
        ):
            try:
                call()
            except Denied as error:
                told.append(str(error))
        return told

    told = value(execute(office.rt, program, read_only=True))
    assert len(told) == 3
    assert told[0].startswith("This program runs read_only, so it takes no lock")
    assert office.rt.live_claims(RUN) == {}


def test_a_program_releases_a_claim_its_change_relies_on_only_once_it_is_kept(
    office: Office,
) -> None:
    def program(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        claim = cliquet.take_claim(keys=["request:r-12"])["claim"]
        other = cliquet.take_claim(keys=["request:r-15"])["claim"]
        app.record_findings(request="r-12", findings="found")
        # The other claim is no part of the change: it goes at once.
        cliquet.release_claim(claim=other)
        try:
            cliquet.release_claim(claim=claim)
        except Denied as error:
            return claim, str(error)

    claim, told = value(execute(office.rt, program))
    assert told == (
        f"This program changed data under claim {claim}, which is kept only when it ends, so "
        "release_claim wasn't called: the change would be kept with no claim. Release it in "
        "a program of its own, once this one is kept."
    )
    assert set(office.rt.live_claims(RUN)) == {"request:r-12"}

    def release(app: Any, cliquet: Any) -> Any:
        return cliquet.release_claim(claim=claim)

    assert value(execute(office.rt, release))["claim"] == claim
    assert office.record(claim).ended == cl.RELEASED


def test_a_program_renews_its_claim(office: Office) -> None:
    claim = office.take(RUN, "request:r-12").id
    office.at(20)

    def program(app: Any, cliquet: Any) -> Any:
        return cliquet.renew_claim(claim=claim, minutes=60)

    assert value(execute(office.rt, program))["until"] == "2026-11-10T19:50:00+01:00"
    office.rt.release_claim(RUN, claim)

    def ended(app: Any, cliquet: Any, Refused: type[Exception]) -> Any:
        try:
            cliquet.renew_claim(claim=claim)
        except Refused as error:
            return str(error)

    assert value(execute(office.rt, ended)).startswith(f"Claim {claim} was released at")


def test_a_role_a_kind_doesn_t_list_can_t_claim_it(office: Office) -> None:
    def take(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        try:
            cliquet.take_claim(keys=["report:acme/2026-11"])
        except (Denied, TypeError) as error:
            return f"{type(error).__name__}: {error}"

    assert value(execute(office.rt, take, INTAKE)) == (
        "NotImplementedError: 'report' is not a kind you may claim: request."
    )
    # A role that may claim no kind has no claim function at all.
    assert value(execute(office.rt, take, READER)) == (
        "TypeError: There is no function cliquet.take_claim: see describe_app."
    )


def test_the_reporting_agent_claims_a_report_no_action_names(office: Office) -> None:
    def claim(app: Any, cliquet: Any, Refused: type[Exception]) -> Any:
        try:
            return cliquet.take_claim(keys=["report:acme/2026-11"])["keys"]
        except Refused as error:
            return str(error)

    assert value(execute(office.rt, claim, OWNER)) == ["report:acme/2026-11"]
    other = Caller("sam", "owner", token_id="tok-9")
    told = value(execute(office.rt, claim, other))
    assert told.startswith("report:acme/2026-11 is claimed by sam until")


def test_the_owner_releases_anyone_s_claim_in_a_program(office: Office) -> None:
    stuck = office.take(RUN, "request:r-12")
    other = office.take(INTAKE, "request:r-19")

    def program(app: Any, cliquet: Any) -> Any:
        by_key = cliquet.release_claim(claim="request:r-12")
        by_id = cliquet.release_claim(claim=other.id)
        return by_key["claim"], by_id["claim"]

    assert value(execute(office.rt, program, OWNER)) == [stuck.id, other.id]
    assert office.record(stuck.id).ended == cl.RELEASED_BY_OWNER

    def member(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        try:
            cliquet.release_claim(claim="request:r-1")
        except Denied as error:
            return str(error)

    told = value(execute(office.rt, member))
    assert told == "Only the app's owner may release a claim by its key: give its id."


def test_a_program_keeps_nothing_once_another_run_claimed_a_key_it_changed(
    office: Office,
) -> None:
    head = office.rt.store.head()

    def program(app: Any) -> None:
        # Nobody holds r-15: the call runs. Then another run claims it before the end.
        app.record_findings(request="r-15", findings="found")
        office.take(OTHER_TOKEN, "request:r-15")

    refused = execute(office.rt, program)
    assert isinstance(refused, Refusal)
    assert refused.message == (
        "request:r-15 is claimed by another run until 2026-11-10T19:00:00+01:00, though nobody "
        "held it when the call on it was made. Nothing the program changed was kept: take a "
        "claim again, then run it again."
    )
    assert office.rt.store.head() == head

    # A claim the program takes itself, after its call, is its own.
    def claims_after(app: Any, cliquet: Any) -> None:
        app.record_findings(request="r-16", findings="found")
        cliquet.take_claim(keys=["request:r-16"])

    assert isinstance(execute(office.rt, claims_after), Executed)
    assert log(office) == "r-16: found\n"


def test_a_transaction_s_program_releases_no_claim_its_calls_relied_on(office: Office) -> None:
    claim = office.take(RUN, "request:r-12").id
    transaction = office.rt.begin(RUN)

    def work(app: Any) -> None:
        app.record_findings(request="r-12", findings="found")

    assert isinstance(execute(office.rt, work, transaction=transaction, claims=[claim]), Executed)

    def release(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        try:
            cliquet.release_claim(claim=claim)
        except Denied as error:
            return str(error)

    told = value(execute(office.rt, release, transaction=transaction))
    assert told.startswith(f"Calls of your open transaction {transaction} relied on claim {claim}")
    assert office.record(claim).ended is None
    kept = office.rt.commit_transaction(RUN, transaction)
    assert isinstance(kept, Committed) and kept.commit is not None


def test_a_claim_taken_in_a_transaction_s_program_ends_with_it(office: Office) -> None:
    transaction = office.rt.begin(RUN)

    def program(app: Any, cliquet: Any) -> Any:
        claim = cliquet.take_claim(keys=["request:r-12"])["claim"]
        app.record_findings(request="r-12", findings="found")
        return claim

    claim = value(execute(office.rt, program, transaction=transaction))
    assert office.record(claim).transaction == transaction
    kept = office.rt.commit_transaction(RUN, transaction)
    assert isinstance(kept, Committed) and kept.commit is not None
    assert office.record(claim).ended == cl.TRANSACTION_ENDED
    assert f"App-Claim: {claim}" in trailers(office, kept.commits[0])


def test_a_call_takes_no_claim_of_its_own(office: Office) -> None:
    def program(app: Any, cliquet: Any) -> Any:
        told = []
        for call in (
            lambda: app.note(line="x", app_claim="c-0123456789abcdef"),
            lambda: cliquet.take_claim(keys="request:r-1"),
            lambda: cliquet.take_claim(keys=[1]),
        ):
            try:
                call()
            except TypeError as error:
                told.append(str(error))
        return told

    assert value(execute(office.rt, program)) == [
        "note doesn't take app_claim: give the ids of the claims you took in earlier programs "
        "to the whole program, as the program's claims, and call note without it.",
        "keys must be a list.",
        "keys must be a list of strings.",
    ]


def test_a_retried_program_gives_back_the_claims_it_took(office: Office) -> None:
    def program(app: Any, cliquet: Any) -> None:
        cliquet.take_claim(keys=["request:r-12"])
        app.record_findings(request="r-12", findings="found")

    server = AppServer(office.rt, RUN, interpreter=FunctionInterpreter(program))
    sent = {"code": "the program", "app_request_id": "run-7", "app_remark": "findings"}
    first = server.call("app_execute", dict(sent))
    assert not first.is_error and first.structured_content is not None
    assert "claims" not in first.structured_content
    (claim,) = office.rt.claims_of_request(RUN, "run-7")
    # The claim ends; the program sent again is answered, not run nor refused.
    office.at(31)
    office.take(OTHER_TOKEN, "request:r-12")
    again = server.call("app_execute", dict(sent))
    assert again.structured_content is not None and again.structured_content["replayed"]
    assert again.structured_content["claims"] == [
        {
            "claim": claim.id,
            "keys": ["request:r-12"],
            "until": "2026-11-10T19:00:00+01:00",
            "ended": cl.EXPIRED,
        }
    ]
    assert log(office) == "r-12: found\n"


def test_a_server_takes_and_releases_claims_by_name(office: Office) -> None:
    server = AppServer(office.rt, RUN, agent="investigation agent")
    taken = server.call_built_in("take_claim", {"keys": ["request:r-12"]})
    assert taken.structured_content is not None
    claim = taken.structured_content["claim"]
    assert office.rt.live_claims(OWNER)["request:r-12"].token_name == "investigation agent"
    refused = AppServer(office.rt, OTHER_TOKEN).call_built_in(
        "take_claim", {"keys": ["request:r-12"]}
    )
    assert refused.is_error
    renewed = server.call_built_in("renew_claim", {"claim": claim, "minutes": 60})
    assert (renewed.structured_content or {})["until"] == "2026-11-10T19:30:00+01:00"
    owner = AppServer(office.rt, OWNER)
    released = owner.call_built_in("release_claim", {"claim": "request:r-12"})
    assert (released.structured_content or {})["claim"] == claim
    # A screen's call can pass no claim: it runs on a key nobody holds.
    assert isinstance(findings(office, RUN, "r-12"), Committed)


def test_describe_lists_the_kinds_a_role_may_claim(office: Office) -> None:
    manifest = office.rt.manifest
    investigator = app_functions(manifest, "investigator")
    assert "of these kinds: request (A customer request, by its id)." in investigator.text
    assert "give a later program the claim's id in its `claims`" in investigator.text
    stubs = str(investigator.stubs)
    assert "def take_claim(self, *, keys: list[str], minutes: int | None = ...)" in stubs
    assert "def release_claim(self, *, claim: str)" in stubs
    # An action takes only its own arguments.
    assert "app_claim" not in stubs and "app_claim" not in investigator.text
    assert "A customer request, by its id" in str(investigator.built_ins["take_claim"])
    owner = app_functions(manifest, "owner", owner=True)
    assert "report (An account's monthly report)" in owner.text
    assert "As the app's owner, you may release anyone's claim" in owner.text
    # A role that may claim no kind has no claim function, but the owner, who releases any.
    reader = app_functions(manifest, "reader")
    assert not {"take_claim", "renew_claim", "release_claim"} & set(reader.built_ins)
    assert "take_claim" not in reader.text and "Before you work" not in reader.text
    as_owner = app_functions(manifest, "reader", owner=True)
    assert set(as_owner.built_ins) >= {"release_claim"}
    assert "take_claim" not in as_owner.built_ins


def test_a_real_program_claims_against_the_stubs(office: Office) -> None:
    # Monty runs it in this process, type-checked against the app's stubs.
    server = AppServer(office.rt, RUN, interpreter=MontyInterpreter())
    code = (
        'taken = cliquet.take_claim(keys=["request:r-12"], minutes=10)\n'
        'app.record_findings(request="r-12", findings="found")\n'
        'taken["claim"]'
    )
    first = server.call("app_execute", {"code": code})
    assert not first.is_error, first.content
    claim = (first.structured_content or {})["result"]
    later = 'app.close(ticket="r-12")'
    second = server.call("app_execute", {"code": later, "claims": [claim]})
    assert not second.is_error, second.content
    assert log(office) == "r-12: found\nclosed r-12\n"
    release = f'cliquet.release_claim(claim="{claim}")["claim"]'
    released = server.call("app_execute", {"code": release})
    assert (released.structured_content or {})["result"] == claim
    # A call that doesn't fit the stubs is refused before any call.
    wrong = server.call("app_execute", {"code": 'cliquet.take_claim(keys="request:r-1")'})
    assert wrong.is_error and office.rt.live_claims(RUN) == {}
    # The claims given to a program are a list of ids.
    one = server.call("app_execute", {"code": "1", "claims": claim})
    assert one.is_error and "claims must be a list of the ids" in str(one.content)
    # A role that may claim nothing takes no claims.
    reader = AppServer(office.rt, READER, interpreter=MontyInterpreter())
    (program,) = [tool for tool in reader.tools if tool.name == "app_execute"]
    assert "claims" not in program.input_schema["properties"]
    refused = reader.call("app_execute", {"code": "1", "claims": [claim]})
    assert refused.is_error and "app_execute doesn't take claims." in str(refused.content)


def test_a_program_works_under_every_claim_it_is_given(office: Office) -> None:
    first = office.take(RUN, "request:r-12").id
    second = office.take(RUN, "request:r-19").id

    def both(app: Any) -> None:
        app.record_findings(request="r-12", findings="one")
        app.record_findings(request="r-19", findings="two")

    given: dict[str, Any] = {"claims": [first, second], "request_id": "run-1"}
    done = execute(office.rt, both, **given)
    assert isinstance(done, Executed)
    assert f"App-Claim: {first}, {second}" in trailers(office, done.commit)
    # Another run can't pass them, though its person is the same.
    stolen = execute(office.rt, both, OTHER_TOKEN, claims=[first])
    assert isinstance(stolen, NotKept)
    assert stolen.failed.message.startswith(f"You have no claim {first}, and request:r-12")
    # A program may release one it was given before its calls: they pass it no more.
    third = office.take(RUN, "request:r-20").id

    def releases_then_works(app: Any, cliquet: Any) -> None:
        cliquet.release_claim(claim=third)
        app.record_findings(request="r-12", findings="three")

    released = execute(office.rt, releases_then_works, claims=[first, third])
    assert isinstance(released, Executed), released
    assert office.record(third).ended == cl.RELEASED
    # One that ended refuses each call that works on keys, though the other still holds.
    office.rt.release_claim(RUN, second)
    ended = execute(office.rt, both, claims=[first, second])
    assert isinstance(ended, NotKept)
    assert ended.failed.message.startswith(f"Claim {second} was released at ")
    # A program sent again with its request id answers as it did, though a claim ended.
    again = execute(office.rt, both, **given)
    assert isinstance(again, Committed) and again.replayed and again.commit == done.commit


def test_an_app_without_kinds_of_claim_has_no_claim_function(tmp_path: Path) -> None:
    rt = make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"}, owner="sam")
    functions = app_functions(rt.manifest, "owner", owner=True)
    assert not [name for name in functions.built_ins if "claim" in name]
    assert "claim" not in functions.text and "claim" not in str(functions.stubs)
    server = AppServer(rt, OWNER, interpreter=FunctionInterpreter(lambda app: None))
    assert "claim" not in str(server.server.instructions)

    def program(app: Any, cliquet: Any) -> Any:
        try:
            cliquet.take_claim(keys=["request:r-1"])
        except TypeError as error:
            return str(error)

    assert value(execute(rt, program, OWNER)) == (
        "There is no function cliquet.take_claim: see describe_app."
    )
    sent = {"code": "x", "app_request_id": "run-1", "app_remark": "hello"}
    server = AppServer(
        rt, OWNER, interpreter=FunctionInterpreter(lambda app: app.append(line="hello"))
    )
    server.call("app_execute", dict(sent))
    again = server.call("app_execute", dict(sent))
    assert again.structured_content is not None and again.structured_content["replayed"]
    assert "claims" not in again.structured_content
    rt.close()
