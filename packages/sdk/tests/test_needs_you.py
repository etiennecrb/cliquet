"""Completions and what needs you: a kept change completes keys, which leave its caller's own
claim and mark anyone else's, and a claim that ends holding a key nobody completed drops it,
for the roles that can act on it, until a completion or the owner's dismissal."""

from collections.abc import Iterator
from dataclasses import dataclass
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import FunctionType
from typing import Any

import pytest
from conftest import HEADER
from test_runtime import NOW, git, make_app

from cliquet import Caller, claim_rules, tools
from cliquet import claims as cl
from cliquet.errors import Denied
from cliquet.execution import Limits, Namespace, Program
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.functions import app_functions
from cliquet.interpreter import MontyInterpreter
from cliquet.mcp_server import AppServer
from cliquet.roles import access
from cliquet.runtime import (
    Committed,
    Executed,
    InvalidArguments,
    NotKept,
    Refusal,
    Runtime,
    count_needs_you,
    history_entry,
)

# The customer commitments of #29: a request is investigated, then decided. A report being
# edited is a plain lock, which no action completes.
COMMITMENTS = (
    HEADER
    + """\
\"\"\"Customer commitments: requests investigated, then decided.\"\"\"

from typing import Annotated

from pydantic import StringConstraints

from cliquet import ActionContext, App, QueryContext, Screen

EVERY_ROLE = ["owner", "investigator", "product_owner", "editor", "reader"]
commitments = App(
    "commitments", files=["log.txt"], roles=EVERY_ROLE, timezone="Europe/Paris"
)
INVESTIGATION = commitments.claimable(
    "investigation", "Investigating a request", roles=["investigator"]
)
DECISION = commitments.claimable("decision", "Deciding a request", roles=["product_owner"])
DOCUMENT = commitments.claimable("document", "A report being edited", roles=["editor"])
RequestId = Annotated[str, StringConstraints(strip_whitespace=True)]


def _write(line: str) -> None:
    with open("log.txt", "a") as f:
        f.write(line + "\\n")


@commitments.action(
    roles=["investigator"],
    claims={"request": INVESTIGATION},
    completes={"request": INVESTIGATION},
)
def record_findings(ctx: ActionContext, request: RequestId, findings: str) -> None:
    \"\"\"Record what the investigation found.\"\"\"
    _write(f"{request}: {findings}")


@commitments.action(
    roles=["investigator"],
    claims={"request": INVESTIGATION},
    completes={"request": INVESTIGATION},
)
def set_aside(ctx: ActionContext, request: RequestId, reason: str) -> None:
    \"\"\"Set a request aside without investigating it, and say why.\"\"\"
    _write(f"{request} set aside: {reason}")


@commitments.action(roles=["product_owner"], completes={"request": [DECISION, INVESTIGATION]})
def decide(ctx: ActionContext, request: RequestId, decision: str) -> None:
    \"\"\"Decide a request. Any investigation still open is moot.\"\"\"
    _write(f"{request} decided: {decision}")


@commitments.action(roles=["investigator"], completes={"request": INVESTIGATION})
def close(ctx: ActionContext, request: RequestId) -> None:
    \"\"\"Close a request whose investigation is done elsewhere: it changes no data.\"\"\"


@commitments.action(roles=["editor"], claims={"document": DOCUMENT})
def edit_report(ctx: ActionContext, document: str, text: str) -> None:
    \"\"\"Edit a report.\"\"\"
    _write(f"{document}: {text}")


@commitments.query(roles=EVERY_ROLE)
def waiting(ctx: QueryContext) -> list[str]:
    \"\"\"What needs the caller, as the query sees it, then how many more and not kept.\"\"\"
    listed = ctx.needs_you
    return [
        *(f"{one.key} {','.join(one.roles)} {one.since.isoformat()}" for one in listed),
        f"{listed.more} more, {listed.not_kept} not kept",
    ]


TO_DO = (
    '<ul>{% for item in needs_you %}<li><div class="layout-grow">{{ item.key }}<br>'
    '<small class="muted">{{ item.what }}</small></div></li>{% endfor %}</ul>'
    "<p>{{ needs_you.more }} more, {{ needs_you.not_kept }} not kept</p>"
)


@commitments.view(roles=EVERY_ROLE)
def to_do(ctx: QueryContext) -> Screen:
    \"\"\"What needs the caller, beside the app's own queries.\"\"\"
    return Screen(TO_DO, needs_you=ctx.needs_you)
"""
)

OWNER = Caller("sam", "owner")
# Two runs of one investigation routine: one person, two tokens.
RUN_A = Caller("robin", "investigator", token_id="tok-a")
RUN_B = Caller("robin", "investigator", token_id="tok-b")
PRODUCT = Caller("pat", "product_owner")
EDITOR = Caller("eli", "editor")
READER = Caller("rae", "reader")

PROGRAM = Program(
    "the function", (Namespace("app", None), Namespace("cliquet", None)), Limits(10, 10**8, 100)
)
# When a claim taken at `NOW`, for its kind's 30 minutes, expires.
EXPIRY = "2026-11-10T19:00:00+01:00"


class Counted:
    """The app's engine, counting every call of it."""

    def __init__(self, engine: Any) -> None:
        self.engine, self.calls = engine, 0

    def __getattr__(self, name: str) -> Any:
        found = getattr(self.engine, name)
        if not callable(found):
            return found

        def counted(*args: Any, **kwargs: Any) -> Any:
            self.calls += 1
            return found(*args, **kwargs)

        return counted


class Uncompleting:
    """The app's engine, as a version whose actions complete nothing."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        self.manifest = {
            **engine.manifest,
            "actions": [
                {key: value for key, value in action.items() if key != "completes"}
                for action in engine.manifest["actions"]
            ],
        }

    def __getattr__(self, name: str) -> Any:
        return getattr(self.engine, name)


class Unroled:
    """The app's engine, as a version whose investigations name no roles: any role's."""

    def __init__(self, engine: Any) -> None:
        self.engine = engine
        kinds = engine.manifest["claimables"]
        self.manifest = {
            **engine.manifest,
            "claimables": [
                {**kind, "roles": None} if kind["name"] == "investigation" else kind
                for kind in kinds
            ],
        }

    def __getattr__(self, name: str) -> Any:
        return getattr(self.engine, name)


@dataclass
class Office:
    """The commitments app, served on a clock the test moves."""

    rt: Runtime
    clock: list[datetime]

    def at(self, minutes: float) -> datetime:
        """Move the clock to `minutes` after `NOW`."""
        self.clock[0] = NOW + timedelta(minutes=minutes)
        return self.clock[0]

    def take(self, caller: Caller, *keys: str, **more: Any) -> cl.Record:
        """Take a claim that must be taken."""
        taken = self.rt.take_claim(caller, list(keys), **more)
        assert isinstance(taken, cl.Record), taken
        return taken

    def record(self, claim: str) -> cl.Record:
        """A claim's record as it is on disk."""
        record = self.rt.claims.records.load(claim)
        assert record is not None
        return record

    def keys(self, caller: Caller = OWNER) -> list[str]:
        """The keys of what needs `caller`, oldest first."""
        return [item["key"] for item in self.rt.needs_you(caller)["items"]]

    def call(self, caller: Caller, action: str, request: str, **more: Any) -> Committed:
        """Call an action on a request, which must keep its change."""
        arguments: dict[str, Any] = {"request": request}
        arguments |= {
            "record_findings": {"findings": "x"},
            "set_aside": {"reason": "y"},
            "decide": {"decision": "later"},
        }[action]
        done = self.rt.call(caller, action, arguments, **more)
        assert isinstance(done, Committed) and done.commit is not None, done
        return done

    def sweep(self) -> None:
        """Make every claim's end durable, as the next write does."""
        with self.rt.app.locked() as now:
            self.rt.claims.sweep(now)


@pytest.fixture
def office(tmp_path: Path) -> Iterator[Office]:
    clock = [NOW]
    rt = make_app(
        tmp_path / "commitments", COMMITMENTS, {"log.txt": ""}, owner="sam", clock=lambda: clock[0]
    )
    yield Office(rt, clock)
    rt.close()


def execute(
    rt: Runtime, function: FunctionType, caller: Caller, **options: Any
) -> Executed | NotKept | Committed | Refusal:
    """Run `function` as a program of `caller`'s."""
    return rt.execute(caller, PROGRAM, FunctionInterpreter(function), person=caller.id, **options)


def value(done: object) -> Any:
    """The value of a program that ran to its end."""
    assert isinstance(done, Executed), done
    return done.value


def trailers(office: Office, commit: str | None) -> str:
    """The trailers of a commit's message."""
    assert commit is not None
    return git(office.rt.store.root, "log", "-1", "--format=%(trailers)", commit)


def stored(rt: Runtime) -> dict[str, bytes]:
    """Every file Cliquet keeps beside the data, in `.git/app`, by its path."""
    folder = rt.store.git_dir / "app"
    return {
        str(path.relative_to(folder)): path.read_bytes()
        for path in sorted(folder.rglob("*"))
        if path.is_file()
    }


def test_an_expired_claim_drops_its_key_for_its_roles(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    item = {
        "source": "claim",
        "key": "investigation:r-12",
        "roles": ["investigator"],
        "since": EXPIRY,
        "what": f"investigation:r-12 was dropped at {EXPIRY}, when its claim expired, before it "
        "was completed: claim it again, or complete it.",
    }
    # Nothing swept it yet: the list settles it as the next sweep keeps it.
    assert office.rt.claims.dropped.total() == 0
    listed = {"items": [item], "more": 0, "not_kept": 0}
    assert office.rt.needs_you(OWNER) == listed
    assert office.rt.needs_you(RUN_B) == listed
    assert office.rt.needs_you(PRODUCT) == {"items": [], "more": 0, "not_kept": 0}
    assert office.rt.needs_you_count(OWNER) == office.rt.needs_you_count(RUN_B) == 1
    assert office.rt.needs_you_count(PRODUCT) == 0
    office.sweep()
    assert office.rt.claims.dropped.total() == 1
    assert office.rt.needs_you(OWNER) == listed
    assert office.rt.needs_you_count(RUN_A) == 1
    # An item keeps no login nor token name.
    (path,) = (office.rt.store.git_dir / "app" / "dropped" / "investigation").iterdir()
    assert b"robin" not in path.read_bytes() and b"tok-a" not in path.read_bytes()


def test_reading_what_needs_you_runs_no_app_code_and_writes_nothing(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.take(RUN_A, "investigation:r-13")
    office.sweep()
    office.at(31)
    counted = Counted(office.rt.engine)
    office.rt.app.engine = counted  # ty: ignore[invalid-assignment]
    before = stored(office.rt)
    assert office.keys() == ["investigation:r-12", "investigation:r-13"]
    assert office.rt.needs_you_count(OWNER) == 2
    assert counted.calls == 0
    assert stored(office.rt) == before


def test_a_run_that_completes_the_key_takes_it_off_and_its_claim_ends(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(45)
    taken = office.take(RUN_B, "investigation:r-12")
    assert office.keys() == ["investigation:r-12"]

    def program(app: Any) -> None:
        app.record_findings(request="r-12", findings="found")

    done = execute(office.rt, program, RUN_B, claims=[taken.id])
    assert isinstance(done, Executed) and done.commit is not None
    assert "App-Completed: investigation:r-12" in trailers(office, done.commit)
    assert office.keys() == []
    # The key left B's claim, which held nothing else, and ended released: it drops nothing.
    record = office.record(taken.id)
    assert (record.keys, record.ended) == ([], cl.RELEASED)
    office.at(200)
    office.sweep()
    assert office.keys() == []
    (entry,) = office.rt.history(OWNER, limit=1)
    assert history_entry(entry)["completed"] == ["investigation:r-12"]


def test_a_completion_takes_the_key_out_of_the_callers_own_claim(office: Office) -> None:
    taken = office.take(RUN_B, "investigation:r-1", "investigation:r-2")
    done = office.call(RUN_B, "set_aside", "r-1", claims=[taken.id])
    assert done.completed == ["investigation:r-1"]
    record = office.record(taken.id)
    assert (record.keys, record.ended) == (["investigation:r-2"], None)
    office.call(RUN_B, "record_findings", "r-2", claims=[taken.id])
    record = office.record(taken.id)
    assert (record.keys, record.ended) == ([], cl.RELEASED)
    assert office.keys() == []


def test_a_decision_unclaimed_takes_off_a_dropped_investigation(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    # Nothing swept the expired claim: the completion's keep does it first.
    done = office.call(PRODUCT, "decide", " r-12")
    assert done.completed == ["decision:r-12", "investigation:r-12"]
    lines = trailers(office, done.commit)
    assert "App-Completed: decision:r-12\nApp-Completed: investigation:r-12\n" in lines
    assert office.keys() == []
    assert office.rt.claims.dropped.total() == 0
    (entry,) = office.rt.history(OWNER, limit=1)
    assert entry.completed == ["decision:r-12", "investigation:r-12"]


def test_a_completion_under_another_runs_claim_marks_it_and_never_drops(office: Office) -> None:
    taken = office.take(RUN_A, "investigation:r-12", "investigation:r-13")
    office.at(10)
    office.call(PRODUCT, "decide", "r-12")
    # Nothing breaks under the running agent: its claim holds the key, and still guards it.
    record = office.record(taken.id)
    assert (record.keys, record.completed, record.ended) == (
        ["investigation:r-12", "investigation:r-13"],
        ["investigation:r-12"],
        None,
    )
    assert office.rt.holder("investigation:r-12", office.clock[0]) == record
    office.at(31)
    assert office.keys() == ["investigation:r-13"]
    office.sweep()
    assert office.keys() == ["investigation:r-13"]


def test_a_program_that_keeps_nothing_leaves_its_claim_as_it_was(office: Office) -> None:
    def program(app: Any, cliquet: Any) -> None:
        cliquet.take_claim(keys=["investigation:r-12"])
        app.record_findings(request="r-12", findings="found")
        raise ValueError("stopped")

    stopped = execute(office.rt, program, RUN_A)
    assert isinstance(stopped, NotKept)
    (record,) = office.rt.claims.live(office.clock[0])
    assert (record.keys, record.completed, record.ended) == (["investigation:r-12"], [], None)
    office.at(31)
    assert office.keys() == ["investigation:r-12"]


def test_a_committed_transaction_completes_at_its_commit(office: Office) -> None:
    taken = office.take(RUN_B, "investigation:r-12")
    transaction = office.rt.begin(RUN_B)
    inside = office.take(RUN_B, "investigation:r-5", "investigation:r-6", transaction=transaction)
    office.call(RUN_B, "record_findings", "r-12", transaction=transaction, claims=[taken.id])
    office.call(RUN_B, "set_aside", "r-5", transaction=transaction, claims=[inside.id])
    # Nothing counts before the commit.
    assert office.record(taken.id).keys == ["investigation:r-12"]
    assert office.record(inside.id).keys == ["investigation:r-5", "investigation:r-6"]
    done = office.rt.commit_transaction(RUN_B, transaction)
    assert isinstance(done, Committed) and done.commit is not None
    record = office.record(taken.id)
    assert (record.keys, record.ended) == ([], cl.RELEASED)
    # The claim taken in it ends with it: what it didn't complete is dropped.
    record = office.record(inside.id)
    assert (record.keys, record.ended) == (["investigation:r-6"], cl.TRANSACTION_ENDED)
    (item,) = office.rt.needs_you(OWNER)["items"]
    assert item["key"] == "investigation:r-6" and "ended with its transaction" in item["what"]
    # Committing again answers as it ended, and completes nothing again.
    office.call(PRODUCT, "decide", "r-99")
    again = office.rt.commit_transaction(RUN_B, transaction)
    assert isinstance(again, Committed) and again.replayed
    assert office.keys() == ["investigation:r-6"]


def test_a_transaction_rolled_back_completes_nothing(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    taken = office.take(RUN_B, "investigation:r-12")
    transaction = office.rt.begin(RUN_B)
    office.call(RUN_B, "record_findings", "r-12", transaction=transaction, claims=[taken.id])
    office.rt.rollback(RUN_B, transaction)
    assert office.record(taken.id).keys == ["investigation:r-12"]
    assert office.keys() == ["investigation:r-12"]


def test_a_plain_lock_is_never_dropped(office: Office) -> None:
    office.take(EDITOR, "document:q3")
    released = office.take(EDITOR, "document:q4")
    office.rt.release_claim(EDITOR, released.id)
    office.at(31)
    assert office.keys() == []
    office.sweep()
    assert office.rt.claims.dropped.total() == 0


def test_how_a_claim_ended_says_what_to_do(office: Office) -> None:
    mine = office.take(RUN_A, "investigation:r-1")
    office.rt.release_claim(RUN_A, mine.id)
    office.take(RUN_A, "investigation:r-2")
    office.rt.release_claim(OWNER, key="investigation:r-2")
    whats = [item["what"] for item in office.rt.needs_you(OWNER)["items"]]
    at = "2026-11-10T18:30:00+01:00"
    assert whats == [
        f"investigation:r-1 was dropped at {at}, when its claim was released, before it was "
        "completed: claim it again, or complete it.",
        f"investigation:r-2 was dropped at {at}, when the app's owner released its claim, "
        "before it was completed: claim it again, or complete it.",
    ]


def test_a_key_dropped_again_keeps_when_it_was_first_dropped(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    office.take(RUN_B, "investigation:r-12")
    office.at(62)
    (item,) = office.rt.needs_you(OWNER)["items"]
    assert item["since"] == EXPIRY
    office.sweep()
    (item,) = office.rt.needs_you(OWNER)["items"]
    assert item["since"] == EXPIRY


def test_a_member_sees_the_items_of_their_roles_and_the_owner_all(office: Office) -> None:
    office.take(RUN_A, "investigation:r-1")
    office.at(1)
    office.take(PRODUCT, "decision:r-2")
    office.at(40)
    assert office.keys(OWNER) == ["investigation:r-1", "decision:r-2"]
    assert office.keys(RUN_B) == ["investigation:r-1"]
    assert office.keys(PRODUCT) == ["decision:r-2"]
    assert office.keys(EDITOR) == office.keys(READER) == []
    assert [office.rt.needs_you_count(one) for one in (OWNER, RUN_B, PRODUCT, READER)] == [
        2,
        1,
        1,
        0,
    ]
    assert office.rt.needs_you(OWNER, limit=1) == {
        "items": office.rt.needs_you(OWNER)["items"][:1],
        "more": 1,
        "not_kept": 0,
    }


def test_only_the_owner_dismisses_an_item(office: Office) -> None:
    office.take(RUN_A, "investigation:typo")
    office.at(31)
    with pytest.raises(Denied):
        office.rt.dismiss(RUN_B, "investigation:typo")
    assert office.keys() == ["investigation:typo"]
    # Unswept, it is dismissed all the same: the sweep comes first.
    assert office.rt.dismiss(OWNER, "investigation:typo")
    assert office.keys() == []
    assert not office.rt.dismiss(OWNER, "investigation:typo")
    assert not office.rt.dismiss(OWNER, "../investigation:typo")
    office.sweep()
    assert office.keys() == []


def test_an_app_keeps_at_most_so_many_items_and_counts_the_others(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_rules, "MAX_DROPPED", 2)
    office.take(RUN_A, "investigation:r-1", "investigation:r-2", "investigation:r-3")
    office.at(31)
    unswept = office.rt.needs_you(OWNER)
    assert [item["key"] for item in unswept["items"]] == ["investigation:r-1", "investigation:r-2"]
    assert unswept["not_kept"] == 1
    assert office.rt.needs_you_count(OWNER) == 3
    office.sweep()
    assert office.rt.needs_you(OWNER) == unswept
    assert office.rt.needs_you_count(RUN_B) == 3
    assert office.rt.needs_you(PRODUCT)["not_kept"] == 0
    # A completion leaves the count; the owner's dismissal, who reads it, clears it.
    office.call(RUN_B, "record_findings", "r-2")
    assert office.rt.needs_you(OWNER)["not_kept"] == 1
    office.rt.dismiss(OWNER, "investigation:r-1")
    assert office.rt.needs_you(OWNER) == {"items": [], "more": 0, "not_kept": 0}


def test_a_version_that_completes_nothing_hides_the_items(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    office.sweep()
    engine = office.rt.engine
    office.rt.new_version(Uncompleting(engine))  # ty: ignore[invalid-argument-type]
    assert office.keys() == [] and office.rt.needs_you_count(OWNER) == 0
    assert not office.rt.dismiss(OWNER, "investigation:r-12")
    # A claim ending meanwhile drops nothing: no action completes its key.
    office.take(RUN_A, "investigation:r-13")
    office.at(70)
    office.sweep()
    office.rt.new_version(engine)
    assert office.keys() == ["investigation:r-12"]


def test_a_program_that_claims_and_completes_ends_its_claim_once_kept(office: Office) -> None:
    def program(app: Any, cliquet: Any) -> Any:
        taken = cliquet.take_claim(keys=["investigation:r-12"])
        app.record_findings(request="r-12", findings="found")
        return taken["claim"]

    done = execute(office.rt, program, RUN_A)
    assert isinstance(done, Executed)
    record = office.record(done.value)
    assert (record.keys, record.ended) == ([], cl.RELEASED)
    office.at(200)
    assert office.keys() == []


def test_a_claim_passed_by_someone_else_is_still_another_runs(office: Office) -> None:
    taken = office.take(RUN_A, "investigation:r-12")
    office.call(PRODUCT, "decide", "r-12", claims=[taken.id])
    record = office.record(taken.id)
    assert (record.keys, record.completed, record.ended) == (
        ["investigation:r-12"],
        ["investigation:r-12"],
        None,
    )


def test_a_claim_forgotten_unswept_still_drops_its_keys(office: Office) -> None:
    taken = office.take(RUN_A, "investigation:r-12")
    # Past the day an ended claim is kept, with no write since: its record goes at the sweep.
    office.at(31 + 2 * 24 * 60)
    assert office.keys() == ["investigation:r-12"]
    office.sweep()
    assert office.rt.claims.records.load(taken.id) is None
    assert office.keys() == ["investigation:r-12"]
    (item,) = office.rt.needs_you(OWNER)["items"]
    assert item["since"] == EXPIRY


def test_committing_again_completes_nothing_again(office: Office) -> None:
    taken = office.take(RUN_B, "investigation:r-12")
    transaction = office.rt.begin(RUN_B)
    office.call(RUN_B, "record_findings", "r-12", transaction=transaction, claims=[taken.id])
    assert isinstance(office.rt.commit_transaction(RUN_B, transaction), Committed)
    # Another run claims the request again, and drops it.
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    assert office.keys() == ["investigation:r-12"]
    again = office.rt.commit_transaction(RUN_B, transaction)
    assert isinstance(again, Committed) and again.replayed
    assert office.keys() == ["investigation:r-12"]


def test_a_transaction_committed_again_after_a_stop_completes_once(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    transaction = office.rt.begin(RUN_B)
    office.call(RUN_B, "record_findings", "r-12", transaction=transaction)
    # A claim taken in it ends at the next commit's first sweep, before what it completes counts.
    inside = office.take(RUN_B, "investigation:r-13", transaction=transaction)
    office.call(RUN_B, "set_aside", "r-13", transaction=transaction, claims=[inside.id])

    def stop(*args: Any) -> None:
        raise RuntimeError("stopped")

    # A stop between its commit and its completions: committing again counts them.
    monkeypatch.setattr(office.rt._parts.transactions, "complete", stop)
    with pytest.raises(RuntimeError):
        office.rt.commit_transaction(RUN_B, transaction)
    monkeypatch.undo()
    assert office.keys() == ["investigation:r-12", "investigation:r-13"]
    again = office.rt.commit_transaction(RUN_B, transaction)
    assert isinstance(again, Committed) and again.replayed
    assert office.keys() == []
    assert office.record(inside.id).ended == cl.TRANSACTION_ENDED


def test_a_transaction_counts_the_claims_its_completing_calls_passed(office: Office) -> None:
    taken = office.take(PRODUCT, "decision:r-12", "decision:r-13")
    transaction = office.rt.begin(PRODUCT)
    office.call(PRODUCT, "decide", "r-12", transaction=transaction, claims=[taken.id])
    assert isinstance(office.rt.commit_transaction(PRODUCT, transaction), Committed)
    record = office.record(taken.id)
    assert (record.keys, record.completed, record.ended) == (["decision:r-13"], [], None)


def test_a_call_that_changes_no_data_completes_all_the_same(office: Office) -> None:
    office.take(RUN_A, "investigation:r-1")
    office.at(31)
    taken = office.take(RUN_B, "investigation:r-2", "investigation:r-3")
    head = office.rt.store.head()
    done = office.rt.call(RUN_B, "close", {"request": "r-1"})
    assert isinstance(done, Committed) and done.commit is None
    assert done.completed == ["investigation:r-1"]
    office.rt.call(RUN_B, "close", {"request": "r-2"}, claims=[taken.id])
    assert office.keys() == []
    assert office.record(taken.id).keys == ["investigation:r-3"]

    # A program that changes nothing completes once it ends.
    def program(app: Any) -> None:
        app.close(request="r-3")

    done = execute(office.rt, program, RUN_B, claims=[taken.id])
    assert isinstance(done, Executed) and done.commit is None
    record = office.record(taken.id)
    assert (record.keys, record.ended) == ([], cl.RELEASED)
    assert office.rt.store.head() == head


def test_a_program_that_changes_nothing_never_completes_on_moved_data(office: Office) -> None:
    taken = office.take(RUN_B, "investigation:r-1", "investigation:r-2")
    runs: list[list[str]] = []

    # Someone commits after its last call, every run up to `moving`: it runs again, or is
    # refused, and completes only on a run whose data didn't move.
    def program(app: Any) -> None:
        runs.append(office.record(taken.id).keys)
        app.waiting()
        app.close(request=request)
        if len(runs) <= moving:
            office.call(PRODUCT, "decide", f"r-{10 + len(runs)}")

    request, moving = "r-1", 1
    done = execute(office.rt, program, RUN_B, claims=[taken.id])
    assert isinstance(done, Executed) and (done.commit, done.runs) == (None, 2)
    # The stale run completed nothing: the second still found the key on the claim.
    assert runs == [["investigation:r-1", "investigation:r-2"]] * 2
    assert office.record(taken.id).keys == ["investigation:r-2"]

    runs.clear()
    request, moving = "r-2", 3
    head = office.rt.store.head()
    done = execute(office.rt, program, RUN_B, claims=[taken.id])
    assert isinstance(done, Refusal) and "kept changing" in (done.message or "")
    assert runs == [["investigation:r-2"]] * 3 and office.rt.store.head() != head
    assert office.record(taken.id).keys == ["investigation:r-2"]


def test_a_call_in_a_transaction_that_changes_no_data_completes_nothing(office: Office) -> None:
    office.take(RUN_A, "investigation:r-1")
    office.at(31)
    transaction = office.rt.begin(RUN_B)
    done = office.rt.call(RUN_B, "close", {"request": "r-1"}, transaction=transaction)
    assert isinstance(done, Committed) and done.completed == []
    office.rt.commit_transaction(RUN_B, transaction)
    assert office.keys() == ["investigation:r-1"]


def test_a_key_a_commit_could_not_keep_as_it_is_is_never_claimed(office: Office) -> None:
    for key in ("investigation:c  d", "investigation: r-1", "investigation:a\tb"):
        with pytest.raises(InvalidArguments, match="is not a key"):
            office.rt.take_claim(RUN_A, [key])
    with pytest.raises(InvalidArguments, match="with a value of 1 to 200 characters"):
        office.rt.take_claim(RUN_A, ["investigation:" + "x" * 201])
    findings = {"request": "c  d", "findings": "x"}
    refused = office.rt.call(RUN_A, "record_findings", findings)
    assert isinstance(refused, Refusal)
    assert refused.message == (
        "request 'c  d' can't be claimed as given: a key's value is 1 to 200 characters on one "
        "line, with no space at either end nor two in a row. Nothing was changed: give it in that "
        "form."
    )


def test_dismissing_a_key_clears_what_its_claimable_did_not_keep(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_rules, "MAX_DROPPED", 1)
    office.take(RUN_A, "investigation:r-1", "investigation:r-2")
    office.at(31)
    office.sweep()
    office.call(RUN_B, "record_findings", "r-1")
    assert office.rt.needs_you(OWNER) == {"items": [], "more": 0, "not_kept": 1}
    # No item has the key: the dismissal clears the count all the same.
    assert office.rt.dismiss(OWNER, "investigation:r-2")
    assert office.rt.needs_you(OWNER)["not_kept"] == 0
    assert not office.rt.dismiss(OWNER, "investigation:r-2")


def test_what_needs_you_gives_its_times_in_the_apps_zone(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    # The runtime's clock is in UTC, the app's zone Paris's.
    office.clock[0] = (NOW + timedelta(minutes=31)).astimezone(UTC)
    (item,) = office.rt.needs_you(OWNER)["items"]
    assert item["since"] == EXPIRY
    assert item["what"].startswith(f"investigation:r-12 was dropped at {EXPIRY}, when")


def test_a_key_with_a_comma_completes_through_a_transaction(office: Office) -> None:
    taken = office.take(RUN_B, "investigation:a, b", "investigation:c")
    transaction = office.rt.begin(RUN_B)
    office.call(RUN_B, "record_findings", "a, b", transaction=transaction, claims=[taken.id])
    done = office.rt.commit_transaction(RUN_B, transaction)
    assert isinstance(done, Committed)
    assert office.record(taken.id).keys == ["investigation:c"]
    entries = office.rt.history(OWNER, limit=2)
    assert [entry.completed for entry in entries] == [["investigation:a, b"], None]


def test_what_needs_you_is_a_built_in_only_of_an_app_that_completes(office: Office) -> None:
    manifest = office.rt.manifest

    def names(role: str, owner: bool = False) -> list[str]:
        usable = access(manifest, role, owner=owner)
        return [
            tool.name for tool in tools.built_ins(usable) if tool.name in ("needs_you", "dismiss")
        ]

    # A role that only reads acts on what was dropped too; only the owner dismisses.
    assert names("reader") == names("investigator") == ["needs_you"]
    assert names("owner", owner=True) == ["needs_you", "dismiss"]
    owner = access(manifest, "owner", owner=True)
    assert '`cliquet.dismiss(key="…")`' in tools.BUILT_IN["dismiss"].instructions(owner)
    assert "completed" in app_functions(manifest, "reader").stubs
    plain = access(Uncompleting(office.rt.engine).manifest, "owner", owner=True)
    assert not [tool for tool in tools.built_ins(plain) if tool.name in ("needs_you", "dismiss")]
    functions = app_functions(Uncompleting(office.rt.engine).manifest, "owner", owner=True)
    assert "needs_you" not in functions.built_ins and "completed" not in functions.stubs


def test_a_program_lists_what_needs_you_and_the_owner_dismisses(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)

    def listed(app: Any, cliquet: Any) -> Any:
        return cliquet.needs_you(limit=5)

    found = office.rt.needs_you(OWNER)
    assert value(execute(office.rt, listed, RUN_B, read_only=True)) == found
    # A role that only reads gets the function, and none of the investigators' items.
    assert value(execute(office.rt, listed, READER, read_only=True)) == {
        "items": [],
        "more": 0,
        "not_kept": 0,
    }

    def dismiss(app: Any, cliquet: Any) -> Any:
        return cliquet.dismiss(key="investigation:r-12"), cliquet.dismiss(key="investigation:r-12")

    assert value(execute(office.rt, dismiss, OWNER)) == [True, False]
    assert office.keys() == []


def test_dismiss_is_no_function_of_a_member_nor_of_a_read_only_run(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)

    def dismiss(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        try:
            return cliquet.dismiss(key="investigation:r-12")
        except (Denied, TypeError) as error:
            return str(error)

    assert value(execute(office.rt, dismiss, RUN_B)) == (
        "There is no function cliquet.dismiss: see describe_app."
    )
    told = value(execute(office.rt, dismiss, OWNER, read_only=True))
    assert told.startswith("This program runs read_only, so it takes no lock, and dismiss")
    assert office.keys() == ["investigation:r-12"]


def test_a_dismissal_in_a_program_takes_effect_at_once(office: Office) -> None:
    # The owner, deciding.
    deciding = Caller("sam", "product_owner")
    office.take(RUN_A, "investigation:r-12")
    office.at(31)

    def dismiss_then_decide(app: Any, cliquet: Any) -> None:
        cliquet.dismiss(key="investigation:r-12")
        app.decide(request="r-13", decision="later")

    stopped = execute(office.rt, dismiss_then_decide, deciding)
    assert isinstance(stopped, NotKept) and stopped.acted == ("dismiss",)
    assert stopped.failed.message == (
        "This program called cliquet.dismiss, which took effect at once, so it can't change "
        "data too, and decide wasn't called. Make the change in a program of its own."
    )
    assert office.keys() == []
    office.take(RUN_A, "investigation:r-14")
    office.at(62)

    def decide_then_dismiss(app: Any, cliquet: Any) -> None:
        app.decide(request="r-13", decision="later")
        cliquet.dismiss(key="investigation:r-14")

    stopped = execute(office.rt, decide_then_dismiss, deciding)
    assert isinstance(stopped, NotKept) and stopped.acted == ()
    assert stopped.failed.message.startswith("This program changed data, which is kept only")
    assert office.keys() == ["investigation:r-14"]

    # In a transaction, it changes data after all the same: the transaction keeps it.
    def dismiss_in_transaction(app: Any, cliquet: Any) -> None:
        cliquet.dismiss(key="investigation:r-14")
        app.decide(request="r-13", decision="later")

    transaction = office.rt.begin(deciding)
    done = execute(office.rt, dismiss_in_transaction, deciding, transaction=transaction)
    assert isinstance(done, Executed) and len(done.calls) == 1
    assert office.keys() == []


def test_a_server_lists_what_needs_you_and_dismisses_by_name(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    listed = AppServer(office.rt, RUN_B).call_built_in("needs_you", {"limit": 1})
    assert listed.structured_content == office.rt.needs_you(OWNER)
    assert AppServer(office.rt, RUN_B).call_built_in("dismiss", {"key": "x:y"}).is_error
    owner = AppServer(office.rt, OWNER)
    dismissed = owner.call_built_in("dismiss", {"key": "investigation:r-12"})
    assert dismissed.structured_content == {"dismissed": True}
    assert office.keys() == []


def test_a_real_program_reads_what_needs_you_against_the_stubs(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    server = AppServer(office.rt, RUN_B, interpreter=MontyInterpreter())
    code = 'found = cliquet.needs_you(limit=10)\n[item["key"] for item in found["items"]]'
    answer = server.call("execute", {"code": code, "read_only": True})
    assert not answer.is_error, answer.content
    assert (answer.structured_content or {})["result"] == ["investigation:r-12"]


def test_queries_and_views_see_what_needs_the_caller(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.take(PRODUCT, "decision:r-13")
    office.at(31)
    # In the app's zone; at the same time, by key.
    expiry = EXPIRY
    owner = [
        f"decision:r-13 product_owner {expiry}",
        f"investigation:r-12 investigator {expiry}",
        "0 more, 0 not kept",
    ]
    # Unswept as swept: a query reads it as `needs_you` lists it, oldest first.
    assert office.rt.query_json(OWNER, "waiting", {}) == owner
    office.sweep()
    assert office.rt.query_json(OWNER, "waiting", {}) == owner
    assert office.rt.query_json(RUN_B, "waiting", {}) == owner[1:]
    assert office.rt.query_json(READER, "waiting", {}) == ["0 more, 0 not kept"]
    screen = str(office.rt.view(RUN_B, "to_do"))
    assert "investigation:r-12" in screen and "decision:r-13" not in screen
    assert "when its claim expired, before it was completed" in screen
    assert "0 more, 0 not kept" in screen
    # What changed since is the data's: both sides see the same list.
    changes = office.rt.changes_since(OWNER, "waiting", {}, "2026-11-01T00:00:00+01:00")
    assert changes["added"] == changes["removed"] == []
    office.call(RUN_B, "record_findings", "r-12")
    assert office.rt.query_json(RUN_B, "waiting", {}) == ["0 more, 0 not kept"]


def test_a_query_sees_the_oldest_hundred_and_how_many_more(
    office: Office, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(claim_rules, "MAX_DROPPED", 101)
    keys = [f"investigation:r-{n:03}" for n in range(102)]
    for start in range(0, len(keys), claim_rules.MAX_KEYS):
        office.take(RUN_A, *keys[start : start + claim_rules.MAX_KEYS])
    office.at(31)
    office.sweep()
    seen = office.rt.query_json(OWNER, "waiting", {})
    assert len(seen) == tools.NEEDS_YOU_MOST + 1
    assert seen[0].startswith("investigation:r-000 ") and seen[-1] == "1 more, 1 not kept"


def test_an_app_that_completes_nothing_shows_nothing_needs_you(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    office.sweep()
    office.rt.new_version(Uncompleting(office.rt.engine))  # ty: ignore[invalid-argument-type]
    assert office.rt.query_json(OWNER, "waiting", {}) == ["0 more, 0 not kept"]


def counted_from_files(office: Office, *, owner: bool = False, roles: list[str]) -> int | None:
    """What needs you counts from the app's files alone, at the office's time."""
    rt = office.rt
    return count_needs_you(
        rt.manifest,
        rt.store.data_dir,
        rt.store.git_dir,
        owner=owner,
        roles=roles,
        now=office.clock[0],
    )


def test_the_files_alone_count_what_needs_you_as_the_runtime_does(office: Office) -> None:
    assert counted_from_files(office, owner=True, roles=[]) == 0
    office.take(RUN_A, "investigation:r-12")
    office.take(PRODUCT, "decision:r-13")
    # A claim taken in a transaction, still open, asks when it ended: it hasn't.
    transaction = office.rt.begin(RUN_B)
    office.take(RUN_B, "investigation:r-14", transaction=transaction)
    office.at(31)
    counted = Counted(office.rt.engine)
    office.rt.app.engine = counted  # ty: ignore[invalid-assignment]
    before = stored(office.rt)
    for _ in range(2):
        assert counted_from_files(office, owner=True, roles=[]) == 3
        assert counted_from_files(office, roles=["investigator"]) == 2
        assert office.rt.needs_you_count(RUN_A) == 2
        # Someone holding two roles counts each item once.
        assert counted_from_files(office, roles=["investigator", "product_owner"]) == 3
        assert counted_from_files(office, roles=["reader"]) == 0
        office.sweep()
    assert counted.calls == 0
    office.call(RUN_B, "record_findings", "r-12")
    assert counted_from_files(office, owner=True, roles=[]) == 2
    assert stored(office.rt) != before


def test_a_claimable_that_names_no_roles_needs_every_role(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    office.rt.new_version(Unroled(office.rt.engine))  # ty: ignore[invalid-argument-type]
    (item,) = office.rt.needs_you(READER)["items"]
    assert item["roles"] == ["owner", "investigator", "product_owner", "editor", "reader"]
    assert office.rt.needs_you_count(PRODUCT) == 1


# An app with no roles: anyone may claim, and anyone sees every item.
OPEN = (
    HEADER
    + """\
\"\"\"Requests anyone investigates.\"\"\"

from cliquet import ActionContext, App

requests = App("requests", files=["log.txt"])
INVESTIGATION = requests.claimable("investigation", "Investigating a request")


@requests.action(claims={"request": INVESTIGATION}, completes={"request": INVESTIGATION})
def record_findings(ctx: ActionContext, request: str) -> None:
    \"\"\"Record what the investigation found.\"\"\"
    with open("log.txt", "a") as f:
        f.write(request + "\\n")
"""
)


def test_an_app_with_no_roles_shows_every_item_to_anyone(tmp_path: Path) -> None:
    clock = [NOW]
    rt = make_app(tmp_path / "requests", OPEN, {"log.txt": ""}, owner="sam", clock=lambda: clock[0])
    try:
        anyone = Caller("robin", None)
        rt.take_claim(anyone, ["investigation:r-12"])
        clock[0] = NOW + timedelta(minutes=31)
        (item,) = rt.needs_you(Caller("rae", None))["items"]
        assert (item["key"], item["roles"]) == ("investigation:r-12", [])
        assert rt.needs_you_count(anyone) == 1
    finally:
        rt.close()


def test_the_files_count_a_claimable_that_names_no_roles_for_every_role(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    office.rt.new_version(Unroled(office.rt.engine))  # ty: ignore[invalid-argument-type]
    assert counted_from_files(office, roles=["reader"]) == 1


def test_the_files_of_an_app_that_completes_nothing_count_nothing(office: Office) -> None:
    office.take(RUN_A, "investigation:r-12")
    office.at(31)
    office.rt.new_version(Uncompleting(office.rt.engine))  # ty: ignore[invalid-argument-type]
    assert counted_from_files(office, owner=True, roles=[]) is None
