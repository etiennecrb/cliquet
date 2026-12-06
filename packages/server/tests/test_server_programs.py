"""An agent drives an app with one program, through `execute` on the person's endpoint and
`execute` on the app's own, run in the caller's own sandbox."""

import contextlib
import threading
from collections.abc import Generator
from pathlib import Path
from types import SimpleNamespace
from typing import Any, cast

import anyio
import mcp_types as types
import pytest
from starlette.applications import Starlette

from cliquet.execution import (
    DENIED,
    Answer,
    Call,
    Finished,
    Limits,
    Namespace,
    Program,
    Raised,
    Returned,
)
from cliquet.limits import MB
from cliquet.programs import LIMITS
from cliquet.sandbox import MEMORY_LIMIT
from cliquet.tools import EXECUTE, EXECUTE_ACTION
from cliquet_server.app import create_app
from cliquet_server.apps import SETTING_UP, Apps
from cliquet_server.db import PersonInfo
from cliquet_server.endpoints import OwnerBudget
from cliquet_server.executor import LocalExecutor, SandboxClient
from cliquet_server.me import DESCRIBE, RUN, SHOW
from cliquet_server.programs import CallerSandbox
from cliquet_server.sandbox_time import GRACE_TOLD, OverBudget
from cliquet_server.settings import Settings

from .server_helpers import (
    EXAMPLES,
    NOW,
    app_client,
    app_token,
    call,
    member,
    running,
    text,
    texts,
    tools,
)

# Move the week's bookings of pine and the lounge to oak, which seats 8: pine's fit, and
# the lounge's, of 10 and 12 people, are refused.
WEEK = """\
moved, stuck = [], []
for booking in app.bookings(since="2026-11-23", days=5):
    if booking["room"] in ("pine", "lounge"):
        try:
            app.move(booking=booking["id"], room="oak")
            moved.append(booking["id"])
        except Refused as refused:
            stuck.append({"booking": booking["id"], "why": str(refused)})
{"moved": moved, "stuck": [one["booking"] for one in stuck]}
"""
MOVED = ["B-0003", "B-0005", "B-0008", "B-0011"]
STUCK = ["B-0002", "B-0007"]
# Where each of the week's bookings is, by its number.
ROOMS = "{one['id']: one['room'] for one in app.bookings(since='2026-11-23', days=5)}"


def _office(server: Starlette) -> Starlette:
    """`server`, with the meeting rooms' example published as etienne/rooms."""
    apps = server.state.apps
    apps.import_folder(EXAMPLES / "meeting-rooms", "etienne", "rooms", email="etienne@example.com")
    return server


def a_member(server: Starlette) -> PersonInfo:
    """sam, who owns no app, a member of etienne/rooms."""
    database = server.state.apps.database
    sam = database.person_for(
        "https://example.eu.auth0.com/", "auth0|sam", "sam@example.com", "sam", NOW
    )
    return member(database, sam, "etienne", "rooms", "member")


@pytest.fixture
def office(server: Starlette) -> Starlette:
    """The server, with the meeting rooms published as etienne/rooms, owned by etienne."""
    return _office(server)


def run(server: Starlette, code: str, login: str = "etienne", **more: Any) -> types.CallToolResult:
    """Run a program over etienne/rooms as `login`, through the person's `execute`: as admin
    for etienne, its owner, and as their one role for anyone else."""
    role = {"role": "admin"} if login == "etienne" else {}
    return call(server, login, RUN, {"app": "etienne/rooms", "code": code, **role, **more})


def value(answer: types.CallToolResult) -> Any:
    """What a program answered, from its structured answer."""
    assert not answer.is_error, text(answer)
    assert isinstance(answer.structured_content, dict)
    return answer.structured_content["result"]


def rooms_now(server: Starlette) -> dict[str, str]:
    """Where each of the week's bookings is now, read by a program."""
    return value(run(server, ROOMS, read_only=True))


def test_a_week_of_moves_is_kept_as_one_change_that_one_revert_undoes(office: Starlette) -> None:
    before = rooms_now(office)
    done = run(office, WEEK, remark="asked to free pine and the lounge")
    assert value(done) == {"moved": MOVED, "stuck": STUCK}
    answer = done.structured_content
    assert isinstance(answer, dict)
    commit = answer["commit"]
    assert answer["data_version"] == commit
    assert (
        f"Kept as one change, commit {commit}, changing bookings.csv, by 4 action"
        in (texts(done)[1])
    )
    assert {one: room for one, room in rooms_now(office).items() if room == "oak"}.keys() >= set(
        MOVED
    )

    # The history lists it once, call by call, with its remark.
    (latest, *_) = value(run(office, "cliquet.history()", read_only=True))
    assert (latest["commit"], latest["action"], latest["remark"]) == (
        commit,
        EXECUTE_ACTION,
        "asked to free pine and the lounge",
    )
    assert latest["calls"] == [
        {"action": "move", "arguments": {"booking": booking, "room": "oak"}} for booking in MOVED
    ]

    # One undo takes it all back.
    undone = run(office, f'cliquet.revert(commit="{commit}")', remark="moved by mistake")
    assert not undone.is_error, text(undone)
    assert rooms_now(office) == before


def test_a_program_gives_arguments_by_position_or_by_name(office: Starlette) -> None:
    done = run(office, 'app.move("B-0003", room="oak")["room"]', remark="moved by position")
    assert value(done) == "oak"
    # The app's functions get them by name, as the history keeps them.
    (latest,) = value(run(office, "cliquet.history(1)", read_only=True))
    assert latest["calls"] == [
        {"action": "move", "arguments": {"booking": "B-0003", "room": "oak"}}
    ]
    # More than it takes, or one given twice, says the call to write, and nothing runs.
    move_as = (
        "app.move takes booking, date=..., start=..., end=..., room=..., attendees=...: "
        "call it as app.move(booking=...)."
    )
    for code in (
        'app.move("B-0005", None, None, None, "oak", 4, 5)',
        'app.move("B-0005", booking="B-0008")',
    ):
        failed = run(office, code)
        assert failed.is_error and move_as in text(failed), code
    assert rooms_now(office)["B-0005"] != "oak"


def test_an_uncaught_refusal_keeps_nothing_and_says_which_call_and_line(
    office: Starlette,
) -> None:
    before = rooms_now(office)
    code = 'app.move(booking="B-0003", room="oak")\napp.move(booking="B-0002", room="oak")\n'
    failed = run(office, code)
    assert failed.is_error
    said = text(failed)
    assert said.startswith("The program stopped with Refused: ")
    assert "B-0002" in said and "seats 8" in said
    assert 'At line 2: app.move(booking="B-0002", room="oak").' in said
    assert "Raised by app.move, called at line 2." in said
    assert "Nothing was kept, not even the 1 action call it made before" in said
    assert rooms_now(office) == before


def test_what_a_program_prints_comes_back_after_its_answer(office: Starlette) -> None:
    code = 'print("moving B-0003")\napp.move(booking="B-0003", room="oak")\nprint("moved")\n1'
    done = run(office, code)
    assert value(done) == 1
    # The structured answer keeps its shape: what it printed is text only.
    assert isinstance(done.structured_content, dict)
    assert set(done.structured_content) == {"result", "data_version", "commit"}
    assert texts(done)[2] == "Printed:\nmoving B-0003\nmoved\n"
    failed = run(office, 'print("moving B-0002")\napp.move(booking="B-0002", room="oak")')
    assert failed.is_error and texts(failed)[0].startswith("The program stopped with Refused")
    assert texts(failed)[1] == "Printed:\nmoving B-0002\n"


def test_a_read_only_program_reads_and_can_t_change_anything(office: Starlette) -> None:
    code = """\
first = app.bookings(since="2026-11-23", days=1)[0]
try:
    app.cancel(booking=first["id"])
    denied = None
except Denied as error:
    denied = str(error)
{"first": first["id"], "denied": denied}
"""
    head = office.state.apps.repo("etienne", "rooms").head()
    answered = run(office, code, read_only=True)
    found = value(answered)
    assert found["first"] == "B-0001"
    assert "runs read_only" in found["denied"] and "without read_only" in found["denied"]
    assert answered.structured_content == {
        "result": found,
        "data_version": head,
        "commit": None,
    }
    assert office.state.apps.repo("etienne", "rooms").head() == head


def test_a_retried_request_id_answers_its_commit_without_running_again(
    office: Starlette,
) -> None:
    move = 'app.move(booking="B-0003", room="oak")\n"moved"\n'
    first = run(office, move, request_id="free-pine-1")
    assert value(first) == "moved"
    assert isinstance(first.structured_content, dict)
    commit = first.structured_content["commit"]
    # Another program under the same id doesn't run: its move would be refused otherwise.
    again = run(office, 'app.move(booking="B-0002", room="oak")\n', request_id="free-pine-1")
    assert not again.is_error, text(again)
    assert again.structured_content == {
        "result": None,
        "data_version": commit,
        "commit": commit,
        "replayed": True,
    }
    assert "already kept as commit" in texts(again)[1]
    assert office.state.apps.repo("etienne", "rooms").head() == commit


def test_a_program_calls_only_the_functions_of_its_role(office: Starlette) -> None:
    a_member(office)
    described = call(office, "sam", DESCRIBE, {"app": "etienne/rooms"})
    assert isinstance(described.structured_content, dict)
    functions = described.structured_content["functions"]
    assert "app.move(" in functions and "app.add_room(" not in functions
    # Its views come apart: an agent uses the app with the program's tool.
    assert [one["name"] for one in described.structured_content["views"]] == [
        "week",
        "day",
        "find_room",
    ]
    assert f"Use it with {RUN}: one short Python program over its functions" in text(described)

    # A member's program runs, in their own sandbox.
    assert value(run(office, "len(app.rooms())", "sam")) == 3
    refused = run(office, 'app.add_room(id="elm", name="Elm", capacity=4)\n', "sam")
    assert refused.is_error
    said = text(refused)
    assert said.startswith("The program was refused before it ran, with TypeError:\nline 1: ")
    assert "add_room" in said and said.endswith("Nothing ran: fix the program, then send it again.")
    # And through the wrong tool, it is pointed to the right one.
    wrong = call(office, "sam", SHOW, {"app": "etienne/rooms", "view": EXECUTE})
    assert text(wrong) == f"{EXECUTE} runs a program: call {RUN}, giving the program as `code`."


def test_an_answer_past_its_size_is_not_sent(office: Starlette) -> None:
    big = f'"x" * {MB + 1}\n'
    refused = run(office, big, read_only=True)
    assert refused.is_error
    assert text(refused) == (
        "The program's answer is more than the 1 MB of JSON it may be, so it wasn't sent: "
        "return less, such as counts or the first few items. Nothing was kept."
    )
    # A change is kept all the same, and its answer says so.
    kept = run(office, f'app.move(booking="B-0003", room="oak")\n{big}')
    assert not kept.is_error, text(kept)
    assert isinstance(kept.structured_content, dict)
    assert kept.structured_content["result"] is None
    assert kept.structured_content["commit"] is not None
    assert "so it wasn't sent" in texts(kept)[1]


class Apart:
    """An executor that gives each person a local sandbox of their own, as Docker and Sprites
    do, set up the first time they need one."""

    def __init__(self, root: Path) -> None:
        self.root = root
        self.local: dict[str, LocalExecutor] = {}
        # Whose sandbox each client speaks to, by its id.
        self.clients: dict[int, str] = {}
        self._lock = threading.Lock()

    def sandbox(self, owner: str) -> SandboxClient:
        with self._lock:
            local = self.local.get(owner)
            if local is None:
                local = self.local[owner] = LocalExecutor(self.root / owner)
        client = local.sandbox(owner)
        self.clients[id(client)] = owner
        return client

    def sweep(self, owners: set[str]) -> None:
        """Nothing to sweep."""

    def destroy(self, owner: str) -> None:
        """Nothing to destroy."""

    def close(self) -> None:
        for local in self.local.values():
            local.close()


# A member's program: sam moves their own booking, then counts the rooms.
SAM_S = 'app.move(booking="B-0003", room="oak")\nlen(app.rooms())\n'


@pytest.mark.sandbox
@pytest.mark.slow
def test_a_member_s_program_runs_in_their_own_sandbox_never_the_owner_s(
    settings: Settings, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    apart = Apart(tmp_path / "sandboxes")
    sent: list[tuple[SandboxClient, str]] = []
    send = SandboxClient._send

    def recorded(self: SandboxClient, method: str, path: str, *args: Any) -> Any:
        sent.append((self, path))
        return send(self, method, path, *args)

    monkeypatch.setattr(SandboxClient, "_send", recorded)
    try:
        server = _office(create_app(settings, executor=apart, clock=lambda: NOW))
        sam = a_member(server)
        # sam owns no app: their first program sets up a sandbox of their own, and runs there.
        moved = run(server, SAM_S, "sam")
        assert value(moved) == 3
        assert isinstance(moved.structured_content, dict) and moved.structured_content["commit"]
        # The owner's program runs in the owner's sandbox, where the app's code runs.
        assert value(run(server, "len(app.rooms())", read_only=True)) == 3
        # At the app's address too, as a token's person.
        token = app_token(server, "member", "rooms", sam)

        async def at_the_app_s_address() -> types.CallToolResult:
            with running(server) as address:
                async with app_client(address, "/apps/etienne/rooms/mcp", token) as client:
                    return await client.call_tool(EXECUTE, {"code": "len(app.rooms())"})

        assert value(anyio.run(at_the_app_s_address)) == 3
    finally:
        apart.close()
    paths: dict[str | None, list[str]] = {}
    for client, path in sent:
        paths.setdefault(apart.clients.get(id(client)), []).append(path)
    assert set(paths) == {"etienne", "sam"}
    # sam's sandbox ran sam's programs alone: no app's code, no version of anyone's.
    sam_s = [path for path in paths["sam"] if path != "/health"]
    assert sam_s and all(path.startswith("/people/sam/executions") for path in sam_s)
    assert not (tmp_path / "sandboxes" / "sam" / "apps" / "etienne").exists()
    # The owner's ran the app's code, and the owner's program, never sam's.
    assert any(path.startswith("/apps/etienne/rooms/") for path in paths["etienne"])
    assert any(path.startswith("/people/etienne/executions") for path in paths["etienne"])
    assert not any(path.startswith("/people/sam/") for path in paths["etienne"])


class Gated:
    """The run's local executor, whose sandbox for sam is set up only once `ready` is set."""

    def __init__(self, local: LocalExecutor) -> None:
        self.local = local
        self.ready = threading.Event()

    def sandbox(self, owner: str) -> SandboxClient:
        if owner == "sam":
            assert self.ready.wait(timeout=60), "the test never let sam's sandbox be set up"
        return self.local.sandbox(owner)

    def sweep(self, owners: set[str]) -> None:
        """Nothing to sweep."""

    def destroy(self, owner: str) -> None:
        """Nothing to destroy."""

    def close(self) -> None:
        """Nothing to close: the local executor is the test run's."""


def test_a_first_program_is_told_to_come_back_while_its_sandbox_is_set_up(
    settings: Settings, executor: LocalExecutor
) -> None:
    gated = Gated(executor)
    server = _office(create_app(settings, executor=gated, clock=lambda: NOW))
    a_member(server)
    server.state.apps.start_wait = 0
    try:
        waiting = run(server, "len(app.rooms())", "sam")
        assert waiting.is_error
        assert text(waiting) == (
            f"Not done: {SETTING_UP}. Nothing was changed. Try again in a minute."
        )
    finally:
        gated.ready.set()
    server.state.apps.start_wait = 60
    assert value(run(server, "len(app.rooms())", "sam")) == 3
    # The owner's sandbox was never waited for.
    assert value(run(server, "len(app.rooms())", read_only=True)) == 3


class Asked(Gated):
    """A gated executor that says when sam's sandbox was first asked for."""

    def __init__(self, local: LocalExecutor) -> None:
        super().__init__(local)
        self.asked = threading.Event()

    def sandbox(self, owner: str) -> SandboxClient:
        if owner == "sam":
            self.asked.set()
        return super().sandbox(owner)


def test_a_first_program_waits_for_its_sandbox_holding_no_thread(
    settings: Settings, executor: LocalExecutor
) -> None:
    gated = Asked(executor)
    server = _office(create_app(settings, executor=gated, clock=lambda: NOW))
    a_member(server)
    apps = server.state.apps
    apps.start_wait = 60
    answers: list[types.CallToolResult] = []
    sent = threading.Thread(target=lambda: answers.append(run(server, "len(app.rooms())", "sam")))
    sent.start()
    try:
        assert gated.asked.wait(timeout=30), "sam's sandbox was never asked for"
        # While sam's sandbox is set up, sam's call waits on the event loop: no worker thread
        # of the app calls' is held, so other apps' calls never queue behind it.
        assert apps.calls.borrowed_tokens == 0
    finally:
        gated.ready.set()
        sent.join(timeout=60)
    (answer,) = answers
    assert value(answer) == 3


def test_execute_at_the_app_s_address_runs_for_the_token_s_role(office: Starlette) -> None:
    token = app_token(office, "admin", "rooms")

    async def scenario() -> tuple[types.Tool, types.CallToolResult]:
        with running(office) as address:
            async with app_client(address, "/apps/etienne/rooms/mcp", token) as client:
                listed = {tool.name: tool for tool in (await client.list_tools()).tools}
                done = await client.call_tool(EXECUTE, {"code": WEEK})
                return listed[EXECUTE], done

    tool, done = anyio.run(scenario)
    assert tool.annotations is not None and tool.annotations.destructive_hint
    assert tool.description is not None
    assert "app.move(booking: str" in tool.description
    assert "cliquet.history()" in tool.description
    assert tool.input_schema["required"] == ["code"]
    assert value(done) == {"moved": MOVED, "stuck": STUCK}
    assert "transaction" in tool.input_schema["properties"]


def test_programs_begin_fill_and_commit_a_transaction(office: Starlette) -> None:
    before = rooms_now(office)
    begun = value(run(office, "cliquet.begin_transaction()"))
    transaction = begun["transaction"]
    done = run(office, WEEK, transaction=transaction, remark="free pine and the lounge")
    assert value(done) == {"moved": MOVED, "stuck": STUCK}
    assert isinstance(done.structured_content, dict) and done.structured_content["commit"] is None
    assert f"Made 4 action calls in transaction {transaction}" in texts(done)[1]
    # Nothing is kept until the transaction is: the person reviews its calls first.
    assert rooms_now(office) == before
    listed = f'cliquet.transaction_calls(transaction="{transaction}")["calls"]'
    actions = value(run(office, f'[call["action"] for call in {listed}]', read_only=True))
    assert actions == ["move"] * 4
    kept = value(run(office, f'cliquet.commit_transaction(transaction="{transaction}")'))
    assert len(kept["commits"]) == 4 and kept["files"] == ["bookings.csv"]
    assert {one for one, room in rooms_now(office).items() if room == "oak"} >= set(MOVED)


def test_execute_is_one_of_the_person_s_tools(office: Starlette) -> None:
    (listed,) = tools(office, (RUN, {"app": "rooms", "role": "admin", "code": "len(app.rooms())"}))
    assert value(listed) == 3


@contextlib.contextmanager
def _counted(seen: list[str], login: str) -> Generator[None]:
    seen.append(f"busy {login}")
    yield
    seen.append(f"idle {login}")


def test_a_program_counts_as_its_caller_s_sandbox_time(executor: LocalExecutor) -> None:
    seen: list[str] = []
    over: dict[str, OverBudget] = {}
    apps = SimpleNamespace(
        over_budget=lambda login, grace=0.0: over.get(login),
        busy=lambda login: _counted(seen, login),
        own_sandbox=executor.sandbox,
    )
    interpreter = CallerSandbox(cast(Apps, apps))
    program = Program("app.rooms()\n1", (Namespace("app", None),), Limits(5, 64 << 20, 5))

    def answer(made: Call) -> Returned:
        seen.append(f"call {made.function}")
        return Returned([])

    assert interpreter.run("sam", program, answer) == Finished(1)
    assert seen == ["busy sam", "call rooms", "idle sam"]
    over["sam"] = OverBudget("used", "used by sam", 60, server=False)
    with pytest.raises(OverBudget):
        interpreter.run("sam", program, answer)


def test_only_a_program_admitted_past_its_sender_s_time_has_its_actions_refused() -> None:
    over: dict[str, OverBudget] = {}
    apps = SimpleNamespace(over_budget=lambda login, grace=0.0: over.get(login))
    sale = Call("app", "record_sale", {}, 1)

    class Interpreter:
        """Calls one action, then sam's time runs out, then calls another."""

        def run(self, person: str, program: Program, answer: Any) -> Finished:
            first = answer(sale)
            over["sam"] = OverBudget("used", "used by sam", 60, server=False)
            return Finished([first, answer(sale)])

    budget = OwnerBudget(
        Interpreter(), cast(Apps, apps), "etienne", lambda over: None, lambda item, over: None
    )
    program = Program("", (Namespace("app", None),), Limits(5, 64 << 20, 5))

    def answer(made: Call) -> Answer:
        return Returned(made.function)

    # Begun with time left, it keeps calling actions once sam's time runs out.
    kept = Returned("record_sale")
    assert budget.run("sam", program, answer) == Finished([kept, kept])
    # Admitted on the grace past it, each of its actions is refused.
    refused = Raised(DENIED, GRACE_TOLD)
    assert budget.run("sam", program, answer) == Finished([refused, refused])


def test_a_program_meets_its_memory_limit_before_the_system_s(office: Starlette) -> None:
    # Monty's limit is well under the address space the sandbox gives the program's process,
    # so a program that grows is told the limit in Cliquet's words, not crashed by the system.
    assert (LIMITS.memory, LIMITS.calls) == (512 * MB, 1000)
    assert LIMITS.memory <= MEMORY_LIMIT // 2
    grows = 'kept = []\nwhile True:\n    kept.append("x" * 1000000)\n'
    failed = run(office, grows, read_only=True)
    assert failed.is_error
    assert text(failed).startswith(
        "The program stopped with MemoryError: the program used more than 512 MB of memory, "
        "its limit: work on less data at once, or ask the app for less.\nAt line 3: "
    )
