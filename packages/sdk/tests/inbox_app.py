"""The customer requests of #30, served with an inbox: what the inbox's tests share.

An invented e-signature company keeps its customers' requests. A collector, a script with no
model, adds each helpdesk ticket to the inbox as it is; the intake agent claims each one, and
turns it into a request, or sets it aside. A ticket's status change is a kind with a handler,
which copies the status onto its request with no agent. An account owner adds a customer's
document from the app's page, for the intake agent.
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
from cliquet.execution import Limits, Namespace, Program
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.runtime import Committed, Executed, NotKept, Refusal, Runtime
from cliquet.worker import Worker

DESK = (
    HEADER
    + """\
\"\"\"Customer requests, from a helpdesk's tickets.\"\"\"

import json
from datetime import timedelta

from cliquet import (
    ActionContext,
    App,
    File,
    InboxItem,
    InvariantContext,
    QueryContext,
    Refused,
)

ROLES = ["owner", "collector", "intake", "account_owner", "reader"]
desk = App("desk", files=["requests.json", "ignored.json"], roles=ROLES, timezone="Europe/Paris")


def _load(name: str = "requests.json") -> dict:
    with open(name) as f:
        return json.load(f)


def _save(value: dict, name: str = "requests.json") -> None:
    with open(name, "w") as f:
        json.dump(value, f, indent=1, sort_keys=True)


@desk.action(roles=["collector"])
def copy_status(ctx: ActionContext, item: InboxItem) -> None:
    \"\"\"Copy a ticket's new status onto the requests it led to.\"\"\"
    data = _load()
    found = [one for one in data["requests"].values() if one["ticket"] == item.id]
    if not found:
        raise Refused(f"No request comes from ticket {item.id} yet.")
    for one in found:
        one["status"] = item.fields["status"]
        one["status_at"] = item.added.isoformat()
    _save(data)


TICKET = desk.inbox_kind(
    "ticket",
    "A helpdesk ticket, as the helpdesk sent it",
    add=["collector", "account_owner"],
    roles=["intake"],
)
STATUS = desk.inbox_kind(
    "status",
    "A ticket's new status, as the helpdesk sent it",
    add=["collector"],
    roles=["intake"],
    wait=timedelta(hours=4),
    handler=copy_status,
)


@desk.action(roles=["intake"], claims={"item": TICKET}, completes={"item": TICKET})
def open_request(
    ctx: ActionContext,
    item: str,
    ticket: str,
    customer: str,
    summary: str,
    document: File | None = None,
) -> str:
    \"\"\"Turn a ticket, the inbox item `item`, into a request for its customer.\"\"\"
    data = _load()
    request = f"r-{len(data['requests']) + 1}"
    data["requests"][request] = {
        "item": item,
        "ticket": ticket,
        "customer": customer,
        "summary": summary,
        "status": "open",
        "document": None if document is None else document.read_text(),
    }
    _save(data)
    return request


@desk.action(roles=["intake"], completes={"item": TICKET})
def ignore_ticket(ctx: ActionContext, item: str, reason: str) -> None:
    \"\"\"Set a ticket, the inbox item `item`, aside, with why: it leads to no request.\"\"\"
    ignored = _load("ignored.json")
    ignored[item] = reason
    _save(ignored, "ignored.json")


@desk.action(roles=["intake", "owner"])
def note(ctx: ActionContext, text: str) -> None:
    \"\"\"Note something about the requests, which completes nothing.\"\"\"
    data = _load()
    data["notes"].append(text)
    _save(data)


@desk.invariant("A request's status is open, pending or solved")
def known_status(ctx: InvariantContext) -> list[str]:
    return [
        f"{name} is {one['status']}"
        for name, one in _load()["requests"].items()
        if one["status"] not in ("open", "pending", "solved")
    ]


@desk.query(roles=["intake", "reader", "owner"])
def requests(ctx: QueryContext) -> dict[str, dict]:
    \"\"\"Every request, by its id.\"\"\"
    return _load()["requests"]


@desk.query(roles=["intake", "reader", "owner"])
def waiting(ctx: QueryContext) -> list[str]:
    \"\"\"What needs the caller, each its source and key.\"\"\"
    return [f"{one.source} {one.key} {one.what}" for one in ctx.needs_you]
"""
)

DATA = {
    "requests.json": json.dumps({"requests": {}, "notes": []}),
    # Apart, so that setting a ticket aside and making a request undo apart.
    "ignored.json": json.dumps({}),
}

OWNER = Caller("sam", "owner")
# The collector: a script with no model, on a token of its own.
COLLECTOR = Caller("cron", "collector", token_id="tok-col")
# Two runs of the intake agent: one person, one token.
INTAKE = Caller("ida", "intake", token_id="tok-in")
INTAKE_B = Caller("ida", "intake", token_id="tok-in")
ACCOUNT_OWNER = Caller("ann", "account_owner")
READER = Caller("rae", "reader")

PROGRAM = Program(
    "the function", (Namespace("app", None), Namespace("cliquet", None)), Limits(10, 10**8, 100)
)

_names = iter(range(10**6))


def serve(folder: Path, clock: Callable[[], datetime], source: str = DESK) -> Runtime:
    """Write the app and its data, commit them in a new repository, and serve it, owned by
    sam, on `clock`."""
    (folder / "data").mkdir(parents=True)
    (folder / "app.py").write_text(source)
    for name, text in DATA.items():
        (folder / "data" / name).write_text(text)
    git_init(folder)
    git(folder, "add", "-A")
    git(folder, "commit", "-q", "-m", "start", when=NOW - timedelta(days=30))
    engine = Worker(folder / "app.py", f"cliquet_inbox_{next(_names)}")
    return Runtime(folder, engine=engine, owner="sam", clock=clock)


@dataclass
class Desk:
    """The desk app, served on a clock the test moves."""

    rt: Runtime
    clock: list[datetime]
    folder: Path

    def at(self, minutes: float) -> datetime:
        """Move the clock to `minutes` after `NOW`."""
        self.clock[0] = NOW + timedelta(minutes=minutes)
        return self.clock[0]

    def add(
        self, kind: str = "ticket", id: str = "4471", caller: Caller = COLLECTOR, **given: Any
    ) -> dict[str, Any]:
        """Add an item from the helpdesk, as the collector does."""
        given.setdefault("subject", f"Ticket {id}")
        return self.rt.inbox_add(caller, kind, "helpdesk", id, **given)

    def execute(
        self, function: FunctionType, caller: Caller = INTAKE, **options: Any
    ) -> Executed | NotKept | Committed | Refusal:
        """Run `function` as a program of `caller`'s."""
        interpreter = FunctionInterpreter(function)
        return self.rt.execute(caller, PROGRAM, interpreter, person=caller.id, **options)

    def requests(self) -> dict[str, Any]:
        """The requests, as the data says."""
        return json.loads((self.rt.store.data_dir / "requests.json").read_text())["requests"]

    def trailers(self, commit: str | None) -> str:
        """The trailers of a commit's message."""
        assert commit is not None
        return git(self.folder, "log", "-1", "--format=%(trailers)", commit)


def desk_at(folder: Path, source: str = DESK) -> Iterator[Desk]:
    """The desk, served at `NOW`, closed after the test."""
    clock = [NOW]
    rt = serve(folder, lambda: clock[0], source)
    yield Desk(rt, clock, folder)
    rt.close()
