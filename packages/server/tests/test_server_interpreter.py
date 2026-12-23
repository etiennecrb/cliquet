"""The server runs a program in its person's own sandbox, and answers each of its calls."""

import gzip
import json
import re
import time
from collections.abc import Callable
from typing import Any

import httpx
import pytest

from cliquet.execution import (
    REFUSED,
    Answer,
    Call,
    Failed,
    Finished,
    Limits,
    Lost,
    Namespace,
    Program,
    Raised,
    Returned,
)
from cliquet.interpreter import call_json, ended_json
from cliquet_server.executor import (
    LocalExecutor,
    SandboxAway,
    SandboxClient,
    SandboxError,
    SandboxFault,
    UnknownProgram,
)
from cliquet_server.interpreter import SandboxInterpreter

from .server_helpers import one_unexpected

LIMITS = Limits(seconds=5, memory=64 << 20, calls=100)
MOVES = """\
moved, stuck = [], []
for booking in app.bookings(room="oak"):
    try:
        app.move(booking=booking["id"], room="pine")
        moved.append(booking["id"])
    except Refused as refused:
        stuck.append(str(refused))
{"moved": moved, "stuck": stuck}
"""


def program(code: str = MOVES) -> Program:
    return Program(code, (Namespace("app", None),), LIMITS)


def office(call: Call) -> Answer:
    """The meeting rooms' app, as the server answers its calls: pine is full for b2."""
    if call.function == "bookings":
        return Returned([{"id": "b1"}, {"id": "b2"}])
    if call.arguments.get("booking") == "b2":
        return Raised(REFUSED, "Pine is booked from 10:00 to 11:00.")
    return Returned(None)


class OneSandbox:
    """An executor with one sandbox for everyone, whose client may be a fake."""

    def __init__(self, client: SandboxClient) -> None:
        self.client = client
        self.asked: list[str] = []

    def sandbox(self, owner: str) -> SandboxClient:
        self.asked.append(owner)
        return self.client

    def sweep(self, owners: set[str]) -> None:
        """Nothing to sweep."""

    def destroy(self, owner: str) -> None:
        """Nothing to destroy."""

    def close(self) -> None:
        """Nothing to close."""


@pytest.mark.sandbox
def test_a_program_runs_in_its_person_s_sandbox_and_each_call_is_answered(
    executor: LocalExecutor,
) -> None:
    calls: list[Call] = []

    def answer(call: Call) -> Answer:
        calls.append(call)
        return office(call)

    ended = SandboxInterpreter(executor).run("sam", program(), answer)
    assert ended == Finished({"moved": ["b1"], "stuck": ["Pine is booked from 10:00 to 11:00."]})
    assert [(call.function, call.arguments, call.line) for call in calls] == [
        ("bookings", {"room": "oak"}, 2),
        ("move", {"booking": "b1", "room": "pine"}, 4),
        ("move", {"booking": "b2", "room": "pine"}, 4),
    ]


@pytest.mark.sandbox
def test_an_uncaught_refusal_ends_the_program_with_its_call(executor: LocalExecutor) -> None:
    code = 'app.move(booking="b2", room="pine")\n'
    ended = SandboxInterpreter(executor).run("sam", program(code), office)
    assert ended == Failed(
        REFUSED,
        "Pine is booked from 10:00 to 11:00.",
        1,
        'app.move(booking="b2", room="pine")',
        Call("app", "move", {"booking": "b2", "room": "pine"}, 1),
    )


@pytest.mark.sandbox
def test_an_answer_that_raises_stops_the_program_in_the_sandbox(
    executor: LocalExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = executor.sandbox("sam")
    seen: list[str] = []
    real = client.start_program

    def start(login: str, sent: dict[str, Any], timeout: float) -> dict[str, Any]:
        said = real(login, sent, timeout)
        seen.append(said["id"])
        return said

    def crashes(call: Call) -> Answer:
        raise OSError("the app's sandbox failed")

    monkeypatch.setattr(client, "start_program", start)
    with pytest.raises(OSError, match="the app's sandbox failed"):
        SandboxInterpreter(executor).run("sam", program(), crashes)
    with pytest.raises(UnknownProgram):
        client.answer_program("sam", seen[0], 1, {"value": None}, 30)


@pytest.mark.sandbox
def test_a_program_the_sandbox_lost_raises_lost(
    executor: LocalExecutor, monkeypatch: pytest.MonkeyPatch
) -> None:
    client = executor.sandbox("sam")
    answered: list[Call] = []

    def answer(call: Call) -> Answer:
        answered.append(call)
        return Returned([{"id": "b1"}])

    real = client.start_program

    def start(login: str, sent: dict[str, Any], timeout: float) -> dict[str, Any]:
        said = real(login, sent, timeout)
        # As when the sandbox restarts while the program waits.
        client.stop_program(login, said["id"])
        return said

    monkeypatch.setattr(client, "start_program", start)
    with pytest.raises(Lost):
        SandboxInterpreter(executor).run("sam", program(), answer)
    assert len(answered) == 1


def faked(handler: Callable[[httpx.Request], httpx.Response]) -> SandboxInterpreter:
    client = SandboxClient("http://sandbox", transport=httpx.MockTransport(handler))
    return SandboxInterpreter(OneSandbox(client))


def test_the_sandbox_s_answers_are_checked() -> None:
    call = call_json(Call("app", "bookings", {"room": "oak"}, 2))
    for wrong in (
        {"call": call, "step": 1},
        {"id": "a", "call": call},
        {"id": "a", "call": {**call, "line": 0}, "step": 1},
        {"id": "a", "ended": {"failed": {"kind": "TypeError"}}},
        {"id": "a", "ended": {}},
    ):
        run = faked(lambda request, wrong=wrong: httpx.Response(200, json=wrong))
        with pytest.raises(SandboxFault):
            run.run("sam", program(), office)

    def another(request: httpx.Request) -> httpx.Response:
        if request.url.path == "/people/sam/executions":
            return httpx.Response(200, json={"id": "a", "call": call, "step": 1})
        return httpx.Response(200, json={"id": "b", "ended": ended_json(Finished(1))})

    with pytest.raises(SandboxFault, match="another program"):
        faked(another).run("sam", program(), office)


@pytest.mark.parametrize("calls", [0, 1])
def test_a_program_whose_call_can_t_be_read_is_stopped_in_the_sandbox(calls: int) -> None:
    call = call_json(Call("app", "bookings", {"room": "oak"}, 2))
    # It waits at a call it says without its step, the first one or the next.
    said = iter([{"id": "p1", "call": call, "step": 1}] * calls + [{"id": "p1", "call": call}])
    stopped: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            stopped.append(request.url.path)
            return httpx.Response(200, json={})
        return httpx.Response(200, json=next(said))

    with pytest.raises(SandboxFault, match="a call comes with its step"):
        faked(handler).run("sam", program(), office)
    assert stopped == ["/people/sam/executions/p1"]


def test_the_answers_go_to_the_person_s_program_step_by_step() -> None:
    sent: list[tuple[str, str, Any]] = []
    said = iter(
        [
            {"id": "p1", "call": call_json(Call("app", "bookings", {"room": "oak"}, 2)), "step": 1},
            {"id": "p1", "call": call_json(Call("app", "move", {"booking": "b2"}, 4)), "step": 2},
            {"id": "p1", "ended": ended_json(Finished("done"))},
        ]
    )

    def handler(request: httpx.Request) -> httpx.Response:
        body = json.loads(gzip.decompress(request.content)) if request.content else None
        sent.append((request.method, request.url.path, body))
        return httpx.Response(200, json=next(said))

    interpreter = faked(handler)
    assert interpreter.run("sam", program(), office) == Finished("done")
    assert [(method, path) for method, path, _ in sent] == [
        ("POST", "/people/sam/executions"),
        ("POST", "/people/sam/executions/p1"),
        ("POST", "/people/sam/executions/p1"),
    ]
    assert sent[1][2] == {"step": 1, "answer": {"value": [{"id": "b1"}, {"id": "b2"}]}}
    refused = {"kind": REFUSED, "message": "Pine is booked from 10:00 to 11:00."}
    assert sent[2][2] == {"step": 2, "answer": {"raised": refused}}
    assert isinstance(interpreter.sandboxes, OneSandbox) and interpreter.sandboxes.asked == ["sam"]


def test_a_program_whose_answer_failed_is_stopped_in_the_sandbox(
    caplog: pytest.LogCaptureFixture,
) -> None:
    sent: list[tuple[str, str]] = []

    def handler(request: httpx.Request) -> httpx.Response:
        sent.append((request.method, request.url.path))
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        if request.url.path == "/people/sam/executions":
            call = call_json(Call("app", "bookings", {"room": "oak"}, 2))
            return httpx.Response(200, json={"id": "p1", "call": call, "step": 1})
        return httpx.Response(500, json={"error": "the program's process failed"})

    # The failure is the person's own sandbox's: said to them, never kept as the app's error.
    with pytest.raises(SandboxFault) as failed:
        faked(handler).run("sam", program(), office)
    assert str(failed.value).startswith("the sandbox that runs your programs failed: ")
    assert "the program's process failed" in str(failed.value)
    assert one_unexpected(caplog, SandboxError).getMessage() == (
        "unexpected: sam's program failed in their sandbox"
    )
    assert sent == [
        ("POST", "/people/sam/executions"),
        ("POST", "/people/sam/executions/p1"),
        ("DELETE", "/people/sam/executions/p1"),
    ]


def named(request: httpx.Request) -> str:
    """The id a program's start names it by, one the sandbox takes."""
    execution = json.loads(gzip.decompress(request.content))["id"]
    assert re.fullmatch("[0-9a-f]{32}", execution)
    return execution


def test_a_start_sent_again_names_the_same_program(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    started: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        started.append(named(request))
        if len(started) == 1:
            # The sandbox started it, and its answer was lost on the way.
            raise httpx.ReadError("the connection was reset")
        return httpx.Response(200, json={"id": "p1", "ended": ended_json(Finished("done"))})

    assert faked(handler).run("sam", program(), office) == Finished("done")
    assert len(started) == 2 and len(set(started)) == 1
    # Another program is another one.
    faked(handler).run("sam", program(), office)
    assert len(set(started)) == 2


@pytest.mark.parametrize(
    ("failure", "tries"), [(httpx.ReadTimeout("slow"), 1), (httpx.ReadError("reset"), 3)]
)
def test_a_start_given_up_is_stopped_in_the_sandbox(
    monkeypatch: pytest.MonkeyPatch, failure: httpx.TransportError, tries: int
) -> None:
    monkeypatch.setattr(time, "sleep", lambda seconds: None)
    started: list[str] = []
    stopped: list[str] = []

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            stopped.append(request.url.path)
            return httpx.Response(404, json={"error": "unknown program"})
        started.append(named(request))
        raise failure

    with pytest.raises(SandboxAway):
        faked(handler).run("sam", program(), office)
    # It may wait at its first call there, holding one of its person's places.
    assert len(started) == tries
    assert stopped == [f"/people/sam/executions/{started[0]}"]


def test_what_an_answer_raises_goes_on_as_it_is() -> None:
    # As the owner's sandbox failing in an action the program called: the app's, not theirs.
    owner_s = SandboxError("the owner's sandbox failed")

    def broken(call: Call) -> Answer:
        raise owner_s

    def handler(request: httpx.Request) -> httpx.Response:
        if request.method == "DELETE":
            return httpx.Response(200, json={})
        call = call_json(Call("app", "bookings", {"room": "oak"}, 2))
        return httpx.Response(200, json={"id": "p1", "call": call, "step": 1})

    with pytest.raises(SandboxError) as raised:
        faked(handler).run("sam", program(), broken)
    assert raised.value is owner_s


def test_a_full_sandbox_says_so_in_cliquet_s_words() -> None:
    full = faked(lambda request: httpx.Response(429, json={"error": "anything at all"}))
    with pytest.raises(SandboxFault, match="as many programs at once as it may"):
        full.run("sam", program(), office)
