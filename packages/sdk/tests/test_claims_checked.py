"""The claims an action's call is checked against: a key another run holds refuses the call
before any sandbox call, as the action validates it before anything is kept, and in a
transaction before it is committed."""

from collections.abc import Iterator
from dataclasses import replace
from pathlib import Path
from typing import Any

import pytest
from conftest import HEADER
from test_claims import INTAKE, OTHER_TOKEN, OWNER, RUN, Office
from test_runtime import LOG_APP, NOW, git, make_app

from cliquet import Caller
from cliquet import claims as cl
from cliquet.errors import AppFailed, Denied
from cliquet.outcomes import Changes
from cliquet.runtime import Committed, InvalidArguments, Refusal
from cliquet.worker import Worker, handle

COMMITMENTS = (
    HEADER
    + """\
\"\"\"An office's requests, which agents investigate.\"\"\"

from typing import Annotated

from pydantic import Field, StringConstraints

from cliquet import ActionContext, App, QueryContext, Screen

office = App("office", files=["log.txt"], roles=["owner", "investigator", "intake", "reader"])
REQUEST = office.claimable(
    "request", "A customer request, by its id", roles=["owner", "investigator", "intake"]
)
REPORT = office.claimable(
    "report", "An account's monthly report", roles=["owner"], minutes=60, max_minutes=360
)
RequestId = Annotated[str, StringConstraints(strip_whitespace=True)]


def _write(line: str) -> None:
    with open("log.txt", "a") as f:
        f.write(line + "\\n")


@office.action(roles=["owner", "investigator"], claims={"request": REQUEST})
def record_findings(ctx: ActionContext, request: RequestId, findings: str) -> None:
    \"\"\"Record what the investigation found.\"\"\"
    _write(f"{request}: {findings}")


@office.action(roles=["owner", "intake"], claims={"into": REQUEST, "duplicate": REQUEST})
def merge_requests(ctx: ActionContext, into: str, duplicate: str) -> None:
    \"\"\"Merge a duplicate request into another.\"\"\"
    _write(f"{duplicate} into {into}")


@office.action(roles=["owner", "investigator"], claims={"ticket_id": REQUEST})
def close(ctx: ActionContext, ticket_id: Annotated[str, Field(alias="ticket")]) -> None:
    \"\"\"Close a request, given as its ticket.\"\"\"
    _write(f"closed {ticket_id}")


@office.action(roles=["owner", "investigator"], claims={"request": REQUEST})
def remark(ctx: ActionContext, line: str, request: str = None) -> None:  # type: ignore
    \"\"\"Add a line, about a request if one is given.\"\"\"
    _write(line if request is None else f"{request}: {line}")


@office.action(roles=["owner", "investigator"], completes={"request": REQUEST})
def set_aside(ctx: ActionContext, request: RequestId, reason: str) -> None:
    \"\"\"Set a request aside without investigating it, and say why.\"\"\"
    _write(f"{request} set aside: {reason}")


@office.action(
    roles=["owner", "intake"], claims={"into": REQUEST}, completes={"duplicate": REQUEST}
)
def absorb(ctx: ActionContext, into: str, duplicate: RequestId) -> None:
    \"\"\"Absorb a duplicate request into another, which finishes the duplicate's work.\"\"\"
    _write(f"{duplicate} absorbed into {into}")


@office.action(roles=["owner", "investigator", "intake"])
def note(ctx: ActionContext, line: str) -> None:
    \"\"\"Add a line.\"\"\"
    _write(line)


@office.query(roles=["owner", "investigator", "intake", "reader"])
def claimed(ctx: QueryContext) -> list[str]:
    \"\"\"The keys claimed now: who holds each, until when, and if it is the caller's.\"\"\"
    return [
        f"{key} {one.by} {one.token_name} {one.until.isoformat()} {one.mine}"
        for key, one in sorted(ctx.claims.items())
    ]


@office.view(roles=["owner"])
def todo(ctx: QueryContext) -> Screen:
    \"\"\"What is claimed, by which agent, until when.\"\"\"
    claims = sorted(ctx.claims.items())
    shown = [f"{key}: {one.token_name}, until {one.until:%H:%M}" for key, one in claims]
    return Screen("<p>{{ shown }}</p>", shown="; ".join(shown))
"""
)


class Counted:
    """The app's engine, counting the actions it runs: `strip` drops what it says of the
    claimed arguments' values, as an engine that doesn't give them."""

    def __init__(self, engine: Any) -> None:
        self.engine, self.actions, self.strip = engine, 0, False

    def __getattr__(self, name: str) -> Any:
        return getattr(self.engine, name)

    def run_action(self, *args: Any, **kwargs: Any) -> Any:
        self.actions += 1
        changes = self.engine.run_action(*args, **kwargs)
        return (
            replace(changes, keyed=None) if self.strip and isinstance(changes, Changes) else changes
        )


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    clock = [NOW]
    rt = make_app(
        tmp_path / "office", COMMITMENTS, {"log.txt": ""}, owner="sam", clock=lambda: clock[0]
    )
    rt.app.engine = Counted(rt.engine)  # ty: ignore[invalid-assignment]
    yield Office(rt, clock)
    rt.close()


def actions(office: Office) -> int:
    """How many actions the office's engine ran."""
    engine = office.rt.engine
    assert isinstance(engine, Counted)
    return engine.actions


def findings(office: Office, caller: Caller, request: str, **more: Any) -> Committed | Refusal:
    """Record findings on a request."""
    return office.rt.call(caller, "record_findings", {"request": request, "findings": "x"}, **more)


def log(office: Office) -> str:
    return (office.rt.store.data_dir / "log.txt").read_text()


def trailers(office: Office, commit: str | None) -> str:
    """The trailers of a commit's message."""
    assert commit is not None
    return git(office.rt.store.root, "log", "-1", "--format=%(trailers)", commit)


def test_a_call_on_a_key_another_run_claimed_is_refused_before_it_runs(office: Office) -> None:
    office.take(RUN, "request:r-12", token_name="investigation agent")
    head = office.rt.store.head()
    # The same person with the same token, without the claim, is another run.
    refused = findings(office, RUN, "r-12")
    assert isinstance(refused, Refusal)
    assert refused.message == (
        "request:r-12 is claimed by another run until 2026-11-10T19:00:00+01:00. Nothing was "
        "changed: work on something else, or call again once it is free."
    )
    # Only the app's owner is told who holds it.
    owner = findings(office, OWNER, "r-12")
    assert isinstance(owner, Refusal)
    assert "claimed by robin with the token 'investigation agent' until" in (owner.message or "")
    assert actions(office) == 0
    assert office.rt.store.head() == head
    # A key nobody holds runs, and a call that claims nothing runs on any.
    done = findings(office, RUN, "r-15")
    assert isinstance(done, Committed) and done.commit is not None
    assert done.relied == {} and "App-Claim" not in trailers(office, done.commit)
    assert isinstance(office.rt.call(INTAKE, "note", {"line": "r-12"}), Committed)
    assert actions(office) == 2


def test_a_call_with_its_claim_runs_and_its_commit_says_so(office: Office) -> None:
    taken = office.take(RUN, "request:r-12")
    done = findings(office, RUN, "r-12", claims=[taken.id])
    assert isinstance(done, Committed)
    assert done.relied == {taken.id: ["request:r-12"]}
    assert f"App-Claim: {taken.id}" in trailers(office, done.commit)
    assert office.rt.history(OWNER)[0].claim == taken.id
    assert log(office) == "r-12: x\n"


def test_a_call_claims_each_of_its_keys(office: Office) -> None:
    both = office.take(INTAKE, "request:r-12", "request:r-19")
    office.take(RUN, "request:r-20")
    done = office.rt.call(
        INTAKE, "merge_requests", {"into": "r-12", "duplicate": "r-19"}, claims=[both.id]
    )
    assert isinstance(done, Committed)
    assert done.relied == {both.id: ["request:r-12", "request:r-19"]}
    # One key held by another run refuses the call, though its claim holds the other.
    refused = office.rt.call(
        INTAKE, "merge_requests", {"into": "r-12", "duplicate": "r-20"}, claims=[both.id]
    )
    assert isinstance(refused, Refusal)
    assert refused.message is not None and refused.message.startswith("request:r-20 is claimed")
    # A key nobody holds runs beside one its claim holds.
    one = office.rt.call(
        INTAKE, "merge_requests", {"into": "r-12", "duplicate": "r-30"}, claims=[both.id]
    )
    assert isinstance(one, Committed) and one.relied == {both.id: ["request:r-12"]}


def test_a_claim_that_expired_is_refused_though_its_token_claimed_the_key_again(
    office: Office,
) -> None:
    first = office.take(RUN, "request:r-12")
    office.at(30)
    second = office.take(RUN, "request:r-12")
    office.at(40)
    refused = findings(office, RUN, "r-12", claims=[first.id])
    assert isinstance(refused, Refusal)
    assert refused.message == (
        f"Claim {first.id} expired at 2026-11-10T19:00:00+01:00, and request:r-12 is claimed "
        "by another run until 2026-11-10T19:30:00+01:00. Nothing was changed: work on something "
        "else, or call again once it is free."
    )
    assert actions(office) == 0
    done = findings(office, RUN, "r-12", claims=[second.id])
    assert isinstance(done, Committed) and done.relied == {second.id: ["request:r-12"]}


def test_a_claim_that_ended_is_refused_though_its_key_is_free(office: Office) -> None:
    taken = office.take(RUN, "request:r-12")
    office.at(5)
    office.rt.release_claim(RUN, taken.id)
    refused = findings(office, RUN, "r-12", claims=[taken.id])
    assert isinstance(refused, Refusal)
    assert refused.message == (
        f"Claim {taken.id} was released at 2026-11-10T18:35:00+01:00. Nothing was changed: take "
        "a new claim, then call again with its id in claims."
    )
    # Without it, the call runs on the free key.
    assert isinstance(findings(office, RUN, "r-12"), Committed)


def test_a_claim_is_used_only_by_whoever_took_it_for_its_keys(office: Office) -> None:
    taken = office.take(RUN, "request:r-12")
    for caller in (OTHER_TOKEN, OWNER):
        refused = findings(office, caller, "r-12", claims=[taken.id])
        assert isinstance(refused, Refusal)
        assert (refused.message or "").startswith(f"You have no claim {taken.id}, and request:r-12")
    office.rt.release_claim(RUN, taken.id)
    # How someone else's claim ended isn't theirs to know.
    refused = findings(office, OTHER_TOKEN, "r-12", claims=[taken.id])
    assert isinstance(refused, Refusal)
    assert refused.message == (
        f"You have no claim {taken.id}. Nothing was changed: take a new claim, then call again "
        "with its id in claims."
    )
    assert actions(office) == 0
    # A claim given that holds none of the call's keys is passed all the same: a program
    # gives its claims to every call. So is one given to a call that claims nothing.
    other = office.take(RUN, "request:r-1")
    assert isinstance(findings(office, RUN, "r-2", claims=[other.id]), Committed)
    assert isinstance(office.rt.call(RUN, "note", {"line": "x"}, claims=[other.id]), Committed)
    # Each claim given must be the caller's own and live, wherever the call's keys are.
    refused = findings(office, RUN, "r-3", claims=[other.id, taken.id])
    assert isinstance(refused, Refusal)
    assert (refused.message or "").startswith(f"Claim {taken.id} was released at ")
    with pytest.raises(InvalidArguments, match="claims must be a list of the ids"):
        office.rt.call(RUN, "record_findings", {"request": "r-1", "findings": "x"}, claims=7)  # ty: ignore[invalid-argument-type]


def test_a_value_the_action_validates_can_t_slip_past_a_claim(office: Office) -> None:
    office.take(RUN, "request:r-12")
    head = office.rt.store.head()
    # Sent with a space, the key is another, so the call runs: its validated value is r-12.
    refused = findings(office, OTHER_TOKEN, " r-12")
    assert isinstance(refused, Refusal)
    assert (refused.message or "").startswith("request:r-12 is claimed by another run")
    # So does an argument given by its Python name rather than its name in the schema.
    refused = office.rt.call(OTHER_TOKEN, "close", {"ticket_id": "r-12"})
    assert isinstance(refused, Refusal)
    assert (refused.message or "").startswith("request:r-12 is claimed by another run")
    assert actions(office) == 2
    assert office.rt.store.head() == head and log(office) == ""
    # By its name in the schema, it is refused before it runs.
    assert isinstance(office.rt.call(OTHER_TOKEN, "close", {"ticket": "r-12"}), Refusal)
    assert actions(office) == 2


def test_an_engine_that_doesn_t_give_the_validated_values_keeps_nothing(office: Office) -> None:
    engine = office.rt.engine
    assert isinstance(engine, Counted)
    engine.strip = True
    with pytest.raises(AppFailed, match="gave no values for the arguments record_findings claims"):
        findings(office, RUN, "r-12")
    assert log(office) == ""
    # An action that claims nothing has none to give.
    assert isinstance(office.rt.call(RUN, "note", {"line": "x"}), Committed)


def test_a_claimed_argument_left_out_makes_no_key(office: Office) -> None:
    office.take(RUN, "request:r-12")
    # Left out, the argument is None: its value makes no key, and the call runs.
    assert isinstance(office.rt.call(OTHER_TOKEN, "remark", {"line": "general"}), Committed)
    refused = office.rt.call(OTHER_TOKEN, "remark", {"line": "x", "request": "r-12"})
    assert isinstance(refused, Refusal)
    assert log(office) == "general\n"


def test_a_retried_request_is_answered_though_its_claim_ended_since(office: Office) -> None:
    taken = office.take(RUN, "request:r-12")
    done = findings(office, RUN, "r-12", claims=[taken.id], request_id="run-7")
    assert isinstance(done, Committed)
    office.at(30)
    office.take(OTHER_TOKEN, "request:r-12")
    again = findings(office, RUN, "r-12", claims=[taken.id], request_id="run-7")
    assert isinstance(again, Committed) and again.replayed
    assert again.commit == done.commit
    assert actions(office) == 1


def test_a_transaction_keeps_nothing_once_a_claim_its_calls_relied_on_ended(
    office: Office,
) -> None:
    taken = office.take(RUN, "request:r-12")
    transaction = office.rt.begin(RUN)
    done = findings(office, RUN, "r-12", claims=[taken.id], transaction=transaction)
    assert isinstance(done, Committed)
    assert f"App-Claim: {taken.id}" in trailers(office, done.commit)
    office.at(30)
    office.take(OTHER_TOKEN, "request:r-12")
    head = office.rt.store.head()
    refused = office.rt.commit_transaction(RUN, transaction)
    assert isinstance(refused, Refusal)
    assert refused.message is not None
    assert refused.message.startswith(
        f"Claim {taken.id} expired at 2026-11-10T19:00:00+01:00, and request:r-12 is claimed by "
        "another run until 2026-11-10T19:30:00+01:00.\nAnother run holds a key this "
        "transaction's calls changed"
    )
    assert "- record_findings" in refused.message
    assert office.rt.store.head() == head
    # Asked again, it answers how it ended.
    again = office.rt.commit_transaction(RUN, transaction)
    assert isinstance(again, Refusal)
    assert (again.message or "").startswith("Another run holds a key this transaction's calls")
    with pytest.raises(InvalidArguments, match="another run held a key its calls changed first"):
        office.rt.rollback(RUN, transaction)


def test_a_transaction_keeps_nothing_once_another_run_claimed_a_key_it_changed(
    office: Office,
) -> None:
    transaction = office.rt.begin(RUN)
    assert isinstance(findings(office, RUN, "r-15", transaction=transaction), Committed)
    # Nobody held r-15 when the call was made; another run claims it before the commit.
    office.take(OTHER_TOKEN, "request:r-15")
    head = office.rt.store.head()
    refused = office.rt.commit_transaction(RUN, transaction)
    assert isinstance(refused, Refusal)
    assert (refused.message or "").startswith(
        "request:r-15 is claimed by another run until 2026-11-10T19:00:00+01:00, though nobody "
        "held it when the call on it was made.\nAnother run holds a key"
    )
    assert office.rt.store.head() == head and log(office) == ""
    # A claim the transaction takes itself, after its call, is its own.
    other = office.rt.begin(RUN)
    assert isinstance(findings(office, RUN, "r-16", transaction=other), Committed)
    office.take(RUN, "request:r-16", transaction=other)
    assert isinstance(office.rt.commit_transaction(RUN, other), Committed)
    assert log(office) == "r-16: x\n"


def test_a_claim_an_open_transaction_relied_on_is_released_once_it_ends(
    office: Office,
) -> None:
    taken = office.take(RUN, "request:r-12")
    transaction = office.rt.begin(RUN)
    assert isinstance(
        findings(office, RUN, "r-12", claims=[taken.id], transaction=transaction), Committed
    )
    with pytest.raises(Denied) as refused:
        office.rt.release_claim(RUN, taken.id)
    assert str(refused.value) == (
        f"Calls of your open transaction {transaction} relied on claim {taken.id}, so it wasn't "
        f"released: its commit would keep nothing without it. Commit or roll back {transaction} "
        "first, then release it."
    )
    # Once the transaction is kept, its claim is released.
    kept = office.rt.commit_transaction(RUN, transaction)
    assert isinstance(kept, Committed) and kept.commit is not None
    assert office.rt.release_claim(RUN, taken.id).ended == cl.RELEASED


def test_a_transaction_under_its_own_claim_is_committed_and_the_claim_ends(
    office: Office,
) -> None:
    transaction = office.rt.begin(RUN)
    taken = office.take(RUN, "request:r-12", transaction=transaction)
    done = findings(office, RUN, "r-12", claims=[taken.id], transaction=transaction)
    assert isinstance(done, Committed)
    kept = office.rt.commit_transaction(RUN, transaction)
    assert isinstance(kept, Committed) and kept.commits == [done.commit]
    assert office.record(taken.id).ended == cl.TRANSACTION_ENDED
    assert office.rt.history(OWNER)[0].claim == taken.id


def test_an_app_without_kinds_of_claim_takes_no_claim(tmp_path: Path) -> None:
    rt = make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"}, owner="sam")
    assert "claimables" not in rt.manifest
    assert isinstance(rt.call(OWNER, "append", {"line": "hello"}), Committed)
    # A claim given to its call is never looked at: the app claims nothing.
    passed = rt.call(OWNER, "append", {"line": "hello"}, claims=["c-0123456789abcdef"])
    assert isinstance(passed, Committed)
    assert not (rt.store.git_dir / "app" / "claims").exists()
    rt.close()


# A desk that tells a request's customer once it is decided: an effect, keyed by an aliased,
# stripped argument, which another argument completes.
TELLING = (
    HEADER
    + """\
\"\"\"A desk's requests, whose customers are told what was decided.\"\"\"

from typing import Annotated

from pydantic import Field, StringConstraints

from cliquet import ActionContext, App

desk = App("desk", files=["log.txt"])
DECISION = desk.claimable("decision", "Deciding a request, by its id")
RequestId = Annotated[str, StringConstraints(strip_whitespace=True)]


@desk.effect(key="request_", completes={"decision": DECISION})
def tell_customer(
    ctx: ActionContext, request_: Annotated[RequestId, Field(alias="request")], decision: RequestId
) -> None:
    \"\"\"Email a request's customer what was decided.\"\"\"
"""
)


def test_the_worker_gives_the_validated_value_of_an_effect_s_key(tmp_path: Path) -> None:
    folder = tmp_path / "desk"
    folder.mkdir()
    (folder / "app.py").write_text(TELLING)
    worker = Worker(folder / "app.py", "cliquet_effect_keyed")
    sent = {"caller": {"id": "robin", "role": None}, "now": NOW.isoformat(), "files": {}}
    # By its name in the schema, stripped as the action validates it, beside what it completes.
    arguments = {"request": " r-12 ", "decision": "r-12"}
    call = {"op": "call", "name": "tell_customer", "arguments": arguments, **sent}
    assert handle(worker, folder, call)["keyed"] == {"decision": "r-12", "request": "r-12"}
    changes = worker.run_action(Caller("robin", None), NOW, "tell_customer", arguments, {})
    assert isinstance(changes, Changes) and changes.keyed == {
        "decision": "r-12",
        "request": "r-12",
    }


def test_queries_and_views_see_the_live_claims(office: Office) -> None:
    office.take(RUN, "request:r-12", token_name="investigation agent")
    office.take(INTAKE, "request:r-19")
    assert office.rt.query_json(RUN, "claimed", {}) == [
        "request:r-12 robin investigation agent 2026-11-10T18:00:00+00:00 True",
        "request:r-19 ines None 2026-11-10T18:00:00+00:00 False",
    ]
    # The same token, another person, or none: not theirs.
    mine = [line.endswith("True") for line in office.rt.query_json(OTHER_TOKEN, "claimed", {})]
    assert mine == [False, False]
    assert office.rt.query_json(INTAKE, "claimed", {})[1].endswith("True")
    screen = office.rt.view(OWNER, "todo")
    assert "request:r-12: investigation agent, until 18:00; request:r-19: None, until 18:00" in str(
        screen
    )
    # What changed since is the data's: both sides see the same claims.
    changes = office.rt.changes_since(RUN, "claimed", {}, "2026-11-01T00:00:00+01:00")
    assert changes["added"] == changes["removed"] == []
    # Once they end, a query no longer sees them.
    office.at(30)
    assert office.rt.query_json(RUN, "claimed", {}) == []


def test_the_worker_process_gives_claimed_values_and_takes_claims(tmp_path: Path) -> None:
    folder = tmp_path / "office"
    folder.mkdir()
    (folder / "app.py").write_text(COMMITMENTS)
    worker = Worker(folder / "app.py", "cliquet_claims_process")
    caller = {"id": "robin", "role": "investigator"}
    sent = {"caller": caller, "now": NOW.isoformat(), "files": {}}
    arguments = {"request": " r-12", "findings": "x"}
    answer = handle(
        worker, folder, {"op": "call", "name": "record_findings", "arguments": arguments, **sent}
    )
    assert answer["keyed"] == {"request": "r-12"}
    assert "keyed" not in handle(
        worker, folder, {"op": "call", "name": "note", "arguments": {"line": "x"}, **sent}
    )
    # It gives those of the arguments an action completes too, claimed or not, once each.
    arguments = {"request": " r-12", "reason": "a typo"}
    answer = handle(
        worker, folder, {"op": "call", "name": "set_aside", "arguments": arguments, **sent}
    )
    assert answer["keyed"] == {"request": "r-12"}
    arguments = {"into": "r-1", "duplicate": " r-2"}
    caller = {"id": "ines", "role": "intake"}
    call = {"op": "call", "name": "absorb", "arguments": arguments, **sent, "caller": caller}
    assert handle(worker, folder, call)["keyed"] == {"into": "r-1", "duplicate": "r-2"}
    until = "2026-11-10T19:00:00+01:00"
    claims = [
        {"key": "request:r-12", "by": "robin", "token_name": None, "until": until, "mine": True}
    ]
    asked = {"op": "query", "name": "claimed", "arguments": {}, "state": None, **sent}
    assert handle(worker, folder, {**asked, "claims": claims}) == {
        "result": ["request:r-12 robin None 2026-11-10T18:00:00+00:00 True"]
    }
    assert handle(worker, folder, asked) == {"result": []}
    worker.close()


def test_a_call_that_completes_a_key_is_checked_only_on_those_it_claims(office: Office) -> None:
    mine = office.take(INTAKE, "request:r-12")
    office.take(RUN, "request:r-19")
    # What an action completes is recorded, not guarded: another run's claim refuses nothing.
    done = office.rt.call(
        INTAKE, "absorb", {"into": "r-12", "duplicate": " r-19"}, claims=[mine.id]
    )
    assert isinstance(done, Committed)
    assert done.relied == {mine.id: ["request:r-12"]} and done.unheld == []
    # An action that completes and claims nothing runs on any key.
    aside = office.rt.call(OTHER_TOKEN, "set_aside", {"request": "r-19", "reason": "a typo"})
    assert isinstance(aside, Committed) and aside.relied == {}
    assert log(office) == "r-19 absorbed into r-12\nr-19 set aside: a typo\n"
