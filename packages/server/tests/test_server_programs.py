"""An agent drives an app with one program, through `execute` on the person's endpoint and
`app_execute` on the app's own, run in the caller's own sandbox."""

import contextlib
from collections.abc import Generator
from types import SimpleNamespace
from typing import Any, cast

import anyio
import mcp_types as types
import pytest
from starlette.applications import Starlette

from cliquet.execution import Call, Finished, Limits, Namespace, Program, Returned
from cliquet.limits import MB
from cliquet.programs import ABOUT, LIMITS
from cliquet.sandbox import MEMORY_LIMIT
from cliquet.tools import EXECUTE
from cliquet_server.app import create_app
from cliquet_server.apps import Apps
from cliquet_server.executor import LocalExecutor, SandboxClient
from cliquet_server.me import DESCRIBE, READ, RUN, WRITE
from cliquet_server.programs import MEMBERS_NOT_YET, CallerSandbox
from cliquet_server.sandbox_time import OverBudget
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
    done = run(office, WEEK, app_remark="asked to free pine and the lounge")
    assert value(done) == {"moved": MOVED, "stuck": STUCK}
    answer = done.structured_content
    assert isinstance(answer, dict)
    commit = answer["commit"]
    assert answer["app_data_version"] == commit
    assert (
        f"Kept as one change, commit {commit}, changing bookings.csv, by 4 action"
        in (texts(done)[1])
    )
    assert {one: room for one, room in rooms_now(office).items() if room == "oak"}.keys() >= set(
        MOVED
    )

    # The history lists it once, call by call, with its remark.
    history = call(
        office, "etienne", READ, {"app": "etienne/rooms", "role": "admin", "tool": "app_history"}
    )
    assert isinstance(history.structured_content, dict)
    (latest, *_) = history.structured_content["changes"]
    assert (latest["commit"], latest["action"], latest["remark"]) == (
        commit,
        EXECUTE,
        "asked to free pine and the lounge",
    )
    assert latest["calls"] == [
        {"action": "move", "arguments": {"booking": booking, "room": "oak"}} for booking in MOVED
    ]

    # One undo takes it all back.
    undo = {"app": "etienne/rooms", "role": "admin", "tool": "app_revert"}
    undo["arguments"] = {"commit": commit}
    undone = call(office, "etienne", WRITE, undo)
    assert not undone.is_error, text(undone)
    assert rooms_now(office) == before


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
        "app_data_version": head,
        "commit": None,
    }
    assert office.state.apps.repo("etienne", "rooms").head() == head


def test_a_retried_request_id_answers_its_commit_without_running_again(
    office: Starlette,
) -> None:
    move = 'app.move(booking="B-0003", room="oak")\n"moved"\n'
    first = run(office, move, app_request_id="free-pine-1")
    assert value(first) == "moved"
    assert isinstance(first.structured_content, dict)
    commit = first.structured_content["commit"]
    # Another program under the same id doesn't run: its move would be refused otherwise.
    again = run(office, 'app.move(booking="B-0002", room="oak")\n', app_request_id="free-pine-1")
    assert not again.is_error, text(again)
    assert again.structured_content == {
        "result": None,
        "app_data_version": commit,
        "commit": commit,
        "replayed": True,
    }
    assert "already kept as commit" in texts(again)[1]
    assert office.state.apps.repo("etienne", "rooms").head() == commit


def test_a_program_calls_only_the_functions_of_its_role(office: Starlette) -> None:
    sam = office.state.apps.database.person_for(
        "https://example.eu.auth0.com/", "auth0|sam", "sam@example.com", "sam", NOW
    )
    member(office.state.apps.database, sam, "etienne", "rooms", "member")
    described = call(office, "sam", DESCRIBE, {"app": "etienne/rooms"})
    assert isinstance(described.structured_content, dict)
    functions = described.structured_content["functions"]
    assert "app.move(" in functions and "app.add_room(" not in functions
    # The tools list leaves the program's tool to its own section.
    assert EXECUTE not in {one["name"] for one in described.structured_content["tools"]}
    assert f"run one short Python program with {RUN}" in text(described)

    # On the local executor, a member's program runs in the one sandbox.
    assert value(run(office, "len(app.rooms())", "sam")) == 3
    refused = run(office, 'app.add_room(id="elm", name="Elm", capacity=4)\n', "sam")
    assert refused.is_error
    said = text(refused)
    assert said.startswith("The program was refused before it ran, with TypeError:\nline 1: ")
    assert "add_room" in said and said.endswith("Nothing ran: fix the program, then send it again.")
    # And through the wrong tool, it is pointed to the right one.
    wrong = call(office, "sam", WRITE, {"app": "etienne/rooms", "tool": EXECUTE})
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


class Elsewhere:
    """An executor with one sandbox for everyone that isn't the local one: as on Docker or
    Sprites, members have no sandbox there yet."""

    def __init__(self, local: LocalExecutor) -> None:
        self.local = local

    def sandbox(self, owner: str) -> SandboxClient:
        return self.local.sandbox(owner)

    def sweep(self, owners: set[str]) -> None:
        """Nothing to sweep."""

    def destroy(self, owner: str) -> None:
        """Nothing to destroy."""

    def close(self) -> None:
        """Nothing to close: the local executor is the test run's."""


def test_a_member_is_offered_no_program_where_members_have_no_sandbox(
    settings: Settings, executor: LocalExecutor
) -> None:
    server = _office(create_app(settings, executor=Elsewhere(executor), clock=lambda: NOW))
    sam = server.state.apps.database.person_for(
        "https://example.eu.auth0.com/", "auth0|sam", "sam@example.com", "sam", NOW
    )
    member(server.state.apps.database, sam, "etienne", "rooms", "member")

    async def at_the_app_s_address(token: str) -> tuple[set[str], str]:
        with running(server) as address:
            async with app_client(address, "/apps/etienne/rooms/mcp", token) as client:
                names = {tool.name for tool in (await client.list_tools()).tools}
                return names, client.instructions or ""

    # At the app's address, the member's tools and instructions say nothing of programs.
    names, instructions = anyio.run(at_the_app_s_address, app_token(server, "member", "rooms", sam))
    assert "move" in names and EXECUTE not in names
    assert EXECUTE not in instructions and "program" not in instructions
    # Nor does describe_app, on the person's endpoint.
    described = call(server, "sam", DESCRIBE, {"app": "etienne/rooms"})
    assert isinstance(described.structured_content, dict)
    assert "functions" not in described.structured_content
    assert "Python program" not in text(described) and ABOUT not in text(described)
    # The person's execute is everyone's tool: it refuses, saying why.
    refused = run(server, 'app.move(booking="B-0003", room="oak")\n', "sam")
    assert refused.is_error
    assert text(refused) == MEMBERS_NOT_YET
    # The owner's runs in their own sandbox, which is the app's.
    owner, _ = anyio.run(at_the_app_s_address, app_token(server, "admin", "rooms"))
    assert EXECUTE in owner
    assert value(run(server, "len(app.rooms())")) == 3


def test_app_execute_at_the_app_s_address_runs_for_the_token_s_role(office: Starlette) -> None:
    token = app_token(office, "admin", "rooms")

    async def scenario() -> tuple[types.Tool, types.CallToolResult, types.CallToolResult]:
        with running(office) as address:
            async with app_client(address, "/apps/etienne/rooms/mcp", token) as client:
                listed = {tool.name: tool for tool in (await client.list_tools()).tools}
                done = await client.call_tool(EXECUTE, {"code": WEEK})
                wrong = await client.call_tool(EXECUTE, {"code": "1", "app_transaction": "t-1"})
                return listed[EXECUTE], done, wrong

    tool, done, wrong = anyio.run(scenario)
    assert tool.annotations is not None and tool.annotations.destructive_hint
    assert tool.description is not None
    assert "app.move(booking: str" in tool.description
    assert "app.app_history()" in tool.description
    assert tool.input_schema["required"] == ["code"]
    assert value(done) == {"moved": MOVED, "stuck": STUCK}
    assert wrong.is_error and "can't run in a transaction yet" in text(wrong)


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
        executor=executor,
        over_budget=over.get,
        busy=lambda login: _counted(seen, login),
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
