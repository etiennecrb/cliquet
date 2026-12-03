"""The customer commitments of #27, served with an effect: what the effects' tests share.

An invented e-signature company tells each decision's customer about it, once: `tell_customer`
is an effect keyed by its decision.
"""

import json
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path
from types import FunctionType
from typing import Any

from conftest import HEADER
from test_runtime import NOW, git, git_init

from cliquet import Caller
from cliquet import claims as cl
from cliquet.execution import Limits, Namespace, Program
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.runtime import Committed, Executed, NotKept, Refusal, Runtime
from cliquet.worker import Worker

COMMITMENTS = (
    HEADER
    + """\
\"\"\"Customer commitments: each decision is told to its customer, once.\"\"\"

import json
from datetime import datetime, timedelta
from typing import Annotated

from pydantic import StringConstraints

from cliquet import ActionContext, App, InvariantContext, QueryContext, Refused, Screen

ROLES = ["owner", "communication", "account_owner", "reader"]
commitments = App(
    "commitments",
    files=["accounts.json", "decisions.json", "drafts.json"],
    roles=ROLES,
    timezone="Europe/Paris",
)
DecisionId = Annotated[str, StringConstraints(strip_whitespace=True)]
DraftId = Annotated[str, StringConstraints(strip_whitespace=True)]


def _load(name: str) -> dict:
    with open(name) as f:
        return json.load(f)


def _save(name: str, value: dict) -> None:
    with open(name, "w") as f:
        json.dump(value, f, indent=1, sort_keys=True)


@commitments.action(roles=["communication"])
def draft_message(ctx: ActionContext, decision: DecisionId, text: str) -> str:
    \"\"\"Draft what to tell a decision's customer about it.\"\"\"
    drafts = _load("drafts.json")
    draft = f"m-{len(drafts) + 1}"
    drafts[draft] = {"decision": decision, "text": text, "approved": False}
    _save("drafts.json", drafts)
    return draft


@commitments.action(roles=["account_owner"])
def approve_message(ctx: ActionContext, draft: DraftId) -> None:
    \"\"\"Approve a drafted message, exactly as written.\"\"\"
    drafts = _load("drafts.json")
    drafts[draft]["approved"] = True
    _save("drafts.json", drafts)


@commitments.effect(roles=["communication"], key="decision")
def tell_customer(ctx: ActionContext, decision: DecisionId, draft: DraftId) -> None:
    \"\"\"Email a decision's customer the drafted message about it.\"\"\"
    decisions, accounts = _load("decisions.json"), _load("accounts.json")
    if decision not in decisions:
        raise Refused(f"There is no decision {decision}.")
    decisions[decision]["told"] = draft
    accounts[decisions[decision]["customer"]]["told"].append(ctx.now.isoformat())
    _save("decisions.json", decisions)
    _save("accounts.json", accounts)


@commitments.action(roles=["communication"], completes={"decision": tell_customer})
def withdraw(ctx: ActionContext, decision: DecisionId) -> None:
    \"\"\"Withdraw a decision: whatever was to be told of it is moot.\"\"\"
    decisions = _load("decisions.json")
    decisions[decision]["withdrawn"] = True
    _save("decisions.json", decisions)


@commitments.action(roles=["communication"])
def note(ctx: ActionContext, text: str) -> None:
    \"\"\"Note something about the commitments, which tells no one.\"\"\"
    decisions = _load("decisions.json")
    decisions.setdefault("notes", {"customer": "", "lines": []})["lines"].append(text)
    _save("decisions.json", decisions)


@commitments.invariant("At most one message per account per week")
def one_a_week(ctx: InvariantContext) -> list[str]:
    problems = []
    for name, account in _load("accounts.json").items():
        told = sorted(datetime.fromisoformat(one) for one in account["told"])
        if any(b - a < timedelta(days=7) for a, b in zip(told, told[1:])):
            problems.append(f"{name} was told twice in a week")
    return problems


@commitments.invariant("A key account's message goes out only once its account owner approved it")
def approved(ctx: InvariantContext) -> list[str]:
    accounts, drafts = _load("accounts.json"), _load("drafts.json")
    return [
        f"{name}'s message {one['told']} isn't approved"
        for name, one in _load("decisions.json").items()
        if "told" in one
        and accounts[one["customer"]]["key"]
        and not drafts.get(one["told"], {}).get("approved")
    ]


@commitments.query(roles=ROLES)
def told(ctx: QueryContext) -> dict[str, str]:
    \"\"\"Each decision told, with the draft that went out.\"\"\"
    return {name: one["told"] for name, one in _load("decisions.json").items() if "told" in one}


@commitments.query(roles=ROLES)
def sent(ctx: QueryContext) -> list[str]:
    \"\"\"Each effect the caller may see: its key, its status since when, and its report.\"\"\"
    return [
        f"{one.key} {one.status} {one.since.isoformat()} {one.result or one.reason}"
        for one in ctx.effects
    ]


OUTBOX = (
    "<ul>{% for one in effects %}<li>{{ one.arguments.decision }}: {{ one.status }}"
    "{% if one.until %} until {{ one.until.strftime('%H:%M') }}{% endif %}"
    "{% if one.status == 'done' %} {{ one.since.strftime('%H:%M') }}{% endif %}"
    "{% if one.reason %}: {{ one.reason }}{% endif %}</li>{% endfor %}</ul>"
)


@commitments.view(roles=ROLES)
def outbox(ctx: QueryContext) -> Screen:
    \"\"\"What was told of each decision, as a ticket's screen shows it.\"\"\"
    return Screen(OUTBOX, effects=ctx.effects)
"""
)

DATA = {
    "accounts.json": json.dumps(
        {"acme": {"key": True, "told": []}, "bolt": {"key": False, "told": []}}
    ),
    "decisions.json": json.dumps(
        {
            "d-7": {"customer": "bolt"},
            "d-8": {"customer": "bolt"},
            "d-9": {"customer": "acme"},
            "d-10": {"customer": "bolt"},
        }
    ),
    "drafts.json": json.dumps({"m-12": {"decision": "d-7", "text": "Yes.", "approved": False}}),
}

OWNER = Caller("sam", "owner")
# Two runs of one communication routine: one person, one token.
RUN_A = Caller("robin", "communication", token_id="tok-a")
RUN_B = Caller("robin", "communication", token_id="tok-a")
# Another person's communication agent.
OTHER = Caller("lee", "communication", token_id="tok-c")
ACCOUNT_OWNER = Caller("ann", "account_owner")
READER = Caller("rae", "reader")

PROGRAM = Program(
    "the function", (Namespace("app", None), Namespace("cliquet", None)), Limits(10, 10**8, 100)
)
# The effect of telling d-7's customer.
KEY = "tell_customer:d-7"
# When a claim on an effect asked at `NOW` ends: its 15 minutes.
UNTIL = "2026-11-10T18:45:00+01:00"


_names = iter(range(10**6))


def serve(folder: Path, clock: Callable[[], datetime], source: str = COMMITMENTS) -> Runtime:
    """Write the app and its data, commit them in a new repository, and serve it, owned by
    sam, on `clock`."""
    (folder / "data").mkdir(parents=True)
    (folder / "app.py").write_text(source)
    for name, text in DATA.items():
        (folder / "data" / name).write_text(text)
    git_init(folder)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "start", when=NOW - timedelta(days=30))
    engine = Worker(folder / "app.py", f"cliquet_effects_{next(_names)}")
    return Runtime(folder, engine=engine, owner="sam", clock=clock)


@dataclass
class Office:
    """The commitments app, served on a clock the test moves."""

    rt: Runtime
    clock: list[datetime]
    folder: Path

    def at(self, minutes: float) -> datetime:
        """Move the clock to `minutes` after `NOW`."""
        self.clock[0] = NOW + timedelta(minutes=minutes)
        return self.clock[0]

    def execute(
        self, function: FunctionType, caller: Caller = RUN_A, **options: Any
    ) -> Executed | NotKept | Committed | Refusal:
        """Run `function` as a program of `caller`'s."""
        rt = self.rt
        interpreter = FunctionInterpreter(function)
        return rt.execute(caller, PROGRAM, interpreter, person=caller.id, **options)

    def tell(self, decision: str = "d-7", caller: Caller = RUN_A, **options: Any) -> Executed:
        """Tell a decision's customer in a program of its own, which must run to its end."""

        def program(app: Any) -> None:
            app.tell_customer(decision=decision, draft="m-12")

        done = self.execute(program, caller, **options)
        assert isinstance(done, Executed), done
        return done

    def claimed(self, decision: str = "d-7") -> str:
        """Tell a decision's customer, and the claim its change gave the caller."""
        (effect,) = self.tell(decision).effects or []
        assert effect["claim"] is not None
        return effect["claim"]

    def told(self, account: str = "bolt") -> int:
        """How many times an account was told, as its data says."""
        return len(self.data()[account]["told"])

    def data(self, name: str = "accounts.json") -> Any:
        """A data file, as it is on disk."""
        return json.loads((self.rt.store.data_dir / name).read_text())

    def state(self, key: str = "tell_customer:d-7") -> Any:
        """The state of an effect, as the outbox keeps it."""
        return self.rt.outbox.load(key)

    def record(self, claim: str) -> cl.Record:
        """A claim's record as it is on disk."""
        record = self.rt.claims.records.load(claim)
        assert record is not None
        return record

    def trailers(self, commit: str | None) -> str:
        """The trailers of a commit's message."""
        assert commit is not None
        return git(self.folder, "log", "-1", "--format=%(trailers)", commit)


def office_at(folder: Path) -> Iterator[Office]:
    """The office, served at `NOW`, closed after the test."""
    clock = [NOW]
    rt = serve(folder, lambda: clock[0])
    yield Office(rt, clock, folder)
    rt.close()
