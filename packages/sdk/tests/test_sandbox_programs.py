"""The sandbox service runs a person's programs, each in a process of its own, as that person.

`test_interpreter.py` says what a program may do, and `test_sandbox_walls.py` what holds when
the process is the person's own Unix user, behind the launcher.
"""

import itertools
import resource
import threading
import time
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any, cast

import pytest
from conftest import wait_until
from starlette.applications import Starlette
from starlette.testclient import TestClient
from test_sandbox_owners import Of, Recorded, asked, stand_in

from cliquet import sandbox
from cliquet.execution import REFUSED, Call, Limits, Namespace, Program, Raised, Returned
from cliquet.interpreter import answer_json, call_json, program_json
from cliquet.sandbox import OWNER_ID_HEADER, Starter, WorkerPool, create_sandbox
from cliquet.sandbox.processes import Refusal

LIMITS = Limits(seconds=5, memory=64 << 20, calls=100)
MOVES = """\
moved = app.move(booking="b1", room="pine")
try:
    app.move(booking="b2", room="pine")
except Refused as refused:
    moved = [moved, str(refused)]
moved
"""
STARTS = "/people/sam/executions"


def program(code: str = MOVES) -> dict[str, Any]:
    """A program over the `app` namespace, as the server sends one."""
    return program_json(Program(code, (Namespace("app", None),), LIMITS))


def returned(value: Any, step: int) -> dict[str, Any]:
    return {"step": step, "answer": answer_json(Returned(value))}


def running(client: TestClient) -> list[Any]:
    """The programs the sandbox's pool holds, and their processes."""
    pool: WorkerPool = cast(Starlette, client.app).state.pool
    return [warm for warm in pool._workers.values() if warm.program is not None]


def test_a_program_pauses_at_each_call_until_it_ends(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        started = client.post(STARTS, json={"program": program()})
        assert started.status_code == 200, started.text
        execution = started.json()["id"]
        assert started.json() == {
            "id": execution,
            "call": call_json(Call("app", "move", {"booking": "b1", "room": "pine"}, 1)),
            "step": 1,
        }
        (held,) = running(client)
        assert held.started.alive()
        second = client.post(f"{STARTS}/{execution}", json=returned("b1 in pine", 1))
        assert second.json()["call"]["arguments"] == {"booking": "b2", "room": "pine"}
        assert second.json()["step"] == 2
        refused = answer_json(Raised(REFUSED, "Pine is full."))
        ended = client.post(f"{STARTS}/{execution}", json={"step": 2, "answer": refused})
        assert ended.json() == {
            "id": execution,
            "ended": {"finished": {"value": ["b1 in pine", "Pine is full."]}},
        }
        # Once it ended, the program is gone, and its process with it.
        assert running(client) == []
        wait_until(lambda: not held.started.alive(), "the program's process outlived it")
        gone = client.post(f"{STARTS}/{execution}", json=returned(None, 3))
        assert (gone.status_code, gone.json()) == (404, {"error": "unknown program"})


def test_the_answer_to_a_call_sent_again_is_answered_again(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        execution = client.post(STARTS, json={"program": program()}).json()["id"]
        first = client.post(f"{STARTS}/{execution}", json=returned("moved", 1))
        # The server lost the first answer on the way, and sends the same again.
        again = client.post(f"{STARTS}/{execution}", json=returned("moved", 1))
        assert (again.status_code, again.json()) == (200, first.json())
        skipped = client.post(f"{STARTS}/{execution}", json=returned("moved", 5))
        assert skipped.status_code == 409
        assert skipped.json()["error"] == (
            "the program waits for the answer to its call 2, not 5: send that one"
        )
        ended = client.post(f"{STARTS}/{execution}", json=returned("moved too", 2))
        assert ended.json()["ended"] == {"finished": {"value": "moved"}}


def test_a_start_sent_again_answers_what_the_first_one_did(tmp_path: Path) -> None:
    execution = "0123456789abcdef" * 2
    start = {"id": execution, "program": program()}
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        started = client.post(STARTS, json=start)
        assert started.json()["id"] == execution and started.json()["step"] == 1
        (held,) = running(client)
        # The server lost the answer, and sends the same start again: the same program answers.
        again = client.post(STARTS, json=start)
        assert (again.status_code, again.json()) == (200, started.json())
        assert running(client) == [held]
        moved = client.post(f"{STARTS}/{execution}", json=returned("b1 in pine", 1))
        assert moved.json()["step"] == 2
        for wrong in ("", "abc", execution.upper(), execution + "\n", 7, [execution]):
            refused = client.post(STARTS, json={"id": wrong, "program": program()})
            assert (refused.status_code, refused.json()) == (
                422,
                {"error": "a program's id is 32 hexadecimal digits, in lower case"},
            )
        assert running(client) == [held]


def test_a_program_that_makes_no_call_ends_at_its_start(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        ended = client.post(STARTS, json={"program": program("sum(range(5))")}).json()
        assert ended["ended"] == {"finished": {"value": 10}}
        failed = client.post(STARTS, json={"program": program("1 / 0")}).json()
        assert failed["ended"]["failed"]["kind"] == "ZeroDivisionError"
        assert running(client) == []


def test_what_a_program_prints_comes_back_with_how_it_ended(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        code = 'print("moving b1")\nmoved = app.move(booking="b1", room="pine")\nprint(moved)'
        said = client.post(STARTS, json={"program": program(code)}).json()
        ended = client.post(f"{STARTS}/{said['id']}", json=returned("b1 in pine", 1)).json()
        assert ended["ended"] == {"finished": {"value": None, "printed": "moving b1\nb1 in pine\n"}}
        code = 'print("before")\n1 / 0'
        failed = client.post(STARTS, json={"program": program(code)}).json()["ended"]["failed"]
        assert (failed["kind"], failed["printed"]) == ("ZeroDivisionError", "before\n")


def test_a_program_is_stopped_when_asked(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        execution = client.post(STARTS, json={"program": program()}).json()["id"]
        (held,) = running(client)
        assert client.delete(f"{STARTS}/{execution}").status_code == 200
        assert not held.started.alive() and running(client) == []
        for again in (
            client.delete(f"{STARTS}/{execution}"),
            client.post(f"{STARTS}/{execution}", json=returned(None, 1)),
        ):
            assert (again.status_code, again.json()) == (404, {"error": "unknown program"})


def test_a_program_is_stopped_while_its_process_is_being_made(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    start, made = sandbox.pool._start_program, []
    begun, go_on = threading.Event(), threading.Event()

    def held_back(key: Path, starter: Starter, seconds: float) -> Any:
        begun.set()
        assert go_on.wait(30)
        made.append(start(key, starter, seconds))
        return made[0]

    monkeypatch.setattr(sandbox.pool, "_start_program", held_back)
    execution = "0" * 32
    with TestClient(create_sandbox(tmp_path / "root")) as client, ThreadPoolExecutor(1) as threads:
        # As the server does with a start whose answer it lost.
        asked_for = {"id": execution, "program": program()}
        started = threads.submit(client.post, STARTS, json=asked_for)
        try:
            assert begun.wait(30)
            assert client.delete(f"{STARTS}/{execution}").status_code == 200
        finally:
            go_on.set()
        assert started.result().status_code == 500
        assert not made[0].started.alive() and running(client) == []
        assert client.delete(f"{STARTS}/{execution}").status_code == 404


def test_a_program_whose_process_dies_is_told_so_in_its_own_words(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        execution = client.post(STARTS, json={"program": program()}).json()["id"]
        (held,) = running(client)
        held.started.process.kill()
        wait_until(lambda: not held.started.alive(), "the program's process outlived a kill")
        died = client.post(f"{STARTS}/{execution}", json=returned("b1 in pine", 1))
        assert died.status_code == 500
        told = died.json()["error"]
        assert told.startswith(
            "the program's process failed: it stopped before the program ended, as it died of "
            "SIGKILL, often because it used too much memory: "
        )
        assert (
            "Make it work on less data at once. If it ran in a transaction, the calls it made "
            "there stay in it: list them with `cliquet.transaction_calls(transaction=...)` "
            "before you send it again."
        ) in told
        assert "the worker died" not in told and running(client) == []


def test_an_unknown_program_and_a_wrong_request_are_refused(tmp_path: Path) -> None:
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        execution = client.post(STARTS, json={"program": program()}).json()["id"]
        for unknown in ("0" * 32, "not-an-id", execution.upper()):
            answer = client.post(f"{STARTS}/{unknown}", json=returned(None, 1))
            assert (answer.status_code, answer.json()) == (404, {"error": "unknown program"})
        # Another person's program is unknown to this one.
        other = client.post(f"/people/eve/executions/{execution}", json=returned(None, 1))
        assert other.status_code == 404
        assert client.post("/people/Sam/executions", json={"program": program()}).status_code == 404
        for wrong in ({}, {"program": {"code": 1}}, {"program": {**program(), "limits": {}}}):
            refused = client.post(STARTS, json=wrong)
            assert refused.status_code == 422 and refused.json()["error"].startswith(
                "not a program"
            )
        for wrong in ({"step": 1}, {"step": 1, "answer": {"raised": {"kind": "OSError"}}}):
            refused = client.post(f"{STARTS}/{execution}", json=wrong)
            assert refused.status_code == 422 and "not an answer" in refused.json()["error"]
        unnumbered = client.post(f"{STARTS}/{execution}", json={"answer": {"value": 1}})
        assert unnumbered.status_code == 422
        # The program still waits for its first answer.
        assert client.post(f"{STARTS}/{execution}", json=returned(1, 1)).json()["step"] == 2


def test_a_program_waiting_for_longer_than_its_idle_time_is_stopped(tmp_path: Path) -> None:
    pool = WorkerPool(program_idle_seconds=0)
    with TestClient(create_sandbox(tmp_path / "root", pool=pool)) as client:
        execution = client.post(STARTS, json={"program": program()}).json()["id"]
        (held,) = running(client)
        answer = client.post(f"{STARTS}/{execution}", json=returned(None, 1))
        assert (answer.status_code, answer.json()) == (404, {"error": "unknown program"})
        wait_until(lambda: not held.started.alive(), "an idle program was never stopped")


def test_a_program_of_many_calls_with_large_answers_is_never_short_of_cpu(
    tmp_path: Path,
) -> None:
    # Carrying a call and its answer is the sandbox's work, not the program's: however many
    # calls a program makes, its process has no CPU limit, and Monty bounds its own time.
    calls, size = 300, 256 << 10
    code = f"total = 0\nfor _ in range({calls}):\n    total += len(app.page())\ntotal"
    limits = Limits(seconds=5, memory=256 << 20, calls=calls + 1)
    sent = program_json(Program(code, (Namespace("app", None),), limits))
    page = "x" * size
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        said = client.post(STARTS, json={"program": sent}).json()
        (held,) = running(client)
        if hasattr(resource, "prlimit"):
            pid = held.started.process.pid
            unlimited = (resource.RLIM_INFINITY, resource.RLIM_INFINITY)
            assert resource.prlimit(pid, resource.RLIMIT_CPU) == unlimited
        while "call" in said:
            said = client.post(f"{STARTS}/{said['id']}", json=returned(page, said["step"])).json()
    assert said["ended"] == {"finished": {"value": calls * size}}


def test_a_sandbox_without_monty_says_so(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(sandbox.pool, "monty_binary", lambda: None)
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        refused = client.post(STARTS, json={"program": program()})
    assert refused.status_code == 500
    assert "install the SDK with its interpreter extra" in refused.json()["error"]


def test_a_program_runs_as_its_person_through_the_launcher(tmp_path: Path) -> None:
    launcher = stand_in(tmp_path)
    sam = {OWNER_ID_HEADER: "7"}
    with TestClient(create_sandbox(tmp_path / "root", launcher=launcher)) as client:
        missing = client.post(STARTS, json={"program": program()})
        assert missing.status_code == 400 and "numeric ID" in missing.json()["error"]
        execution = client.post(STARTS, json={"program": program()}, headers=sam).json()["id"]
        (held,) = running(client)
        assert held.owner == "7"
        # Another login with sam's ID would reach sam's programs.
        mixed_up = client.post(
            f"/people/eve/executions/{execution}", json=returned(None, 1), headers=sam
        )
        assert mixed_up.status_code == 409
        second = client.post(f"{STARTS}/{execution}", json=returned(1, 1), headers=sam)
        assert second.json()["call"]["function"] == "move"
    assert asked(tmp_path) == ["open 7", "enter 7"]


# A person's share of the sandbox's processes.


def pool_of_recorded(monkeypatch: pytest.MonkeyPatch, **limits: int) -> WorkerPool:
    """A pool whose workers and programs run nothing, each answering its first request with a
    call. Each is used later than the one before, and none is idle."""
    clock = (time.monotonic() + step / 1000 for step in itertools.count())

    def warm(folder: Path, starter: Starter, program: bool) -> Any:
        unused: Any = None  # nothing reads a recorded process's pipes
        return sandbox.pool._Warm(
            folder,
            "python",
            starter.owner,
            Recorded(),
            unused,
            unused,
            threading.Lock(),
            next(clock),
            program=sandbox.pool._Running(5) if program else None,
        )

    monkeypatch.setattr(
        sandbox.pool, "_start", lambda folder, python, starter, cpu: warm(folder, starter, False)
    )
    monkeypatch.setattr(
        sandbox.pool, "_start_program", lambda key, starter, seconds: warm(key, starter, True)
    )
    pool = WorkerPool(**limits)
    monkeypatch.setattr(pool, "_ask", lambda warm, payload: {"call": {}, "step": 1})
    return pool


def held(pool: WorkerPool) -> list[str]:
    return sorted(str(folder) for folder in pool._workers)


def processes(pool: WorkerPool, owner: str | None = None) -> int:
    """The processes the pool runs, an owner's or all: a program is two, its own and Monty's."""
    held = [warm for warm in pool._workers.values() if owner is None or warm.owner == owner]
    return sum(1 if warm.program is None else 2 for warm in held)


def test_a_person_s_programs_keep_room_for_the_workers_they_call_and_are_never_stopped(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = pool_of_recorded(monkeypatch, limit=6, total=40)
    sam, eve = Of("7"), Of("8")
    first = pool._worker(Path("/sam/stock"), "python", sam)
    pool.start_program(Path("/sam/.programs/1"), sam, {}, 5)
    second = pool._worker(Path("/sam/rooms"), "python", sam)
    pool._worker(Path("/eve/stock"), "python", eve)
    # A program counts as three: its own process, Monty's, and room for a worker it calls.
    # Sam's second stops both his workers, never his program.
    pool.start_program(Path("/sam/.programs/2"), sam, {}, 5)
    assert held(pool) == ["/eve/stock", "/sam/.programs/1", "/sam/.programs/2"]
    for worker in (first, second):
        wait_until(lambda w=worker: not w.started.alive(), "a worker let go of still runs")
    # A third would leave no room for the workers they call: it is refused, and nothing stops.
    with pytest.raises(Refusal) as refused:
        pool.start_program(Path("/sam/.programs/3"), sam, {}, 5)
    assert refused.value.status == 429
    assert "runs as many programs at once as it may" in refused.value.error
    # A worker a program calls starts in the room they kept, and another takes its place: the
    # owner never runs more processes than the limit.
    pool._worker(Path("/sam/stock"), "python", sam)
    assert processes(pool, "7") == 5
    pool._worker(Path("/sam/rooms"), "python", sam)
    assert held(pool) == ["/eve/stock", "/sam/.programs/1", "/sam/.programs/2", "/sam/rooms"]
    assert processes(pool, "7") == 5
    # Removing the person stops their programs too.
    pool.stop_under(Path("/sam"))
    assert held(pool) == ["/eve/stock"]


def test_a_program_has_its_place_from_the_moment_its_process_starts(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool, sam = pool_of_recorded(monkeypatch, limit=6, total=40), Of("7")
    start, begun, go_on = sandbox.pool._start_program, [], threading.Event()

    def held_back(key: Path, starter: Starter, seconds: float) -> Any:
        begun.append(key)
        assert go_on.wait(30)
        return start(key, starter, seconds)

    monkeypatch.setattr(sandbox.pool, "_start_program", held_back)
    with ThreadPoolExecutor(3) as threads:
        starts = [
            threads.submit(pool.start_program, Path(f"/sam/.programs/{number}"), sam, {}, 5)
            for number in range(3)
        ]
        try:
            wait_until(
                lambda: len(begun) + sum(start.done() for start in starts) == 3,
                "a start neither began nor was refused",
            )
            # A worker that starts meanwhile finds those places taken too.
            for app in ("stock", "rooms"):
                pool._worker(Path(f"/sam/{app}"), "python", sam)
        finally:
            go_on.set()
    refused = [start.exception() for start in starts if start.exception() is not None]
    assert [getattr(error, "status", error) for error in refused] == [429]
    assert processes(pool, "7") == 5 and "/sam/rooms" in held(pool)


@pytest.mark.parametrize("failure", [None, Refusal(500, "no more processes")])
def test_a_start_sent_again_waits_for_the_first_one(
    monkeypatch: pytest.MonkeyPatch, failure: Exception | None
) -> None:
    pool, sam = pool_of_recorded(monkeypatch, limit=3, total=40), Of("7")
    start, expire = sandbox.pool._start_program, pool._expire
    begun, arrived, go_on = [], [], threading.Event()

    def held_back(key: Path, starter: Starter, seconds: float) -> Any:
        begun.append(key)
        assert go_on.wait(30)
        if failure is not None:
            raise failure
        return start(key, starter, seconds)

    monkeypatch.setattr(sandbox.pool, "_start_program", held_back)
    monkeypatch.setattr(pool, "_expire", lambda: (arrived.append(1), expire()))
    with ThreadPoolExecutor(3) as threads:
        # One id, sent three times: it takes the place of one program, all that sam has.
        starts = [
            threads.submit(pool.start_program, Path("/sam/.programs/1"), sam, {}, 5)
            for _ in range(3)
        ]
        try:
            wait_until(lambda: (len(begun), len(arrived)) == (1, 3), "a start didn't arrive")
        finally:
            go_on.set()
    if failure is None:
        assert [one.result() for one in starts] == [{"call": {}, "step": 1}] * 3
        assert held(pool) == ["/sam/.programs/1"]
    else:
        assert [one.exception() for one in starts] == [failure] * 3
        assert held(pool) == []
    assert len(begun) == 1


def test_a_program_that_can_t_start_gives_its_place_back(monkeypatch: pytest.MonkeyPatch) -> None:
    pool, sam = pool_of_recorded(monkeypatch, limit=6, total=40), Of("7")
    start = sandbox.pool._start_program

    def fails(key: Path, starter: Starter, seconds: float) -> Any:
        raise OSError("no more processes")

    monkeypatch.setattr(sandbox.pool, "_start_program", fails)
    for number in range(3):
        with pytest.raises(OSError):
            pool.start_program(Path(f"/sam/.programs/{number}"), sam, {}, 5)
    monkeypatch.setattr(sandbox.pool, "_start_program", start)
    pool.start_program(Path("/sam/.programs/3"), sam, {}, 5)
    pool.start_program(Path("/sam/.programs/4"), sam, {}, 5)
    assert held(pool) == ["/sam/.programs/3", "/sam/.programs/4"]


def test_the_sandbox_s_programs_count_among_all_its_processes(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    pool = pool_of_recorded(monkeypatch, limit=9, total=6)
    pool._worker(Path("/eve/stock"), "python", Of("8"))
    pool.start_program(Path("/sam/.programs/1"), Of("7"), {}, 5)
    # The sandbox is full: the least recently used worker goes, whoever's it is.
    pool.start_program(Path("/ann/.programs/1"), Of("9"), {}, 5)
    assert held(pool) == ["/ann/.programs/1", "/sam/.programs/1"]
    with pytest.raises(Refusal):
        pool.start_program(Path("/ann/.programs/2"), Of("9"), {}, 5)
    for login in ("eve", "ann"):
        pool._worker(Path(f"/{login}/stock"), "python", Of("8" if login == "eve" else "9"))
    assert held(pool) == ["/ann/.programs/1", "/ann/stock", "/sam/.programs/1"]
    assert processes(pool) == 5 <= pool.total


def test_records_built_as_plain_dicts_reach_the_call_in_the_sandbox(tmp_path: Path) -> None:
    stubs = """\
from typing import TypedDict

class Booking(TypedDict):
    id: str
    room: str

class _App:
    def book(self, *, bookings: list[Booking]) -> int: ...

app: _App
"""
    code = 'bookings = [{"id": "b1", "room": "oak"}]\napp.book(bookings=bookings)'
    sent = program_json(Program(code, (Namespace("app", stubs),), LIMITS))
    with TestClient(create_sandbox(tmp_path / "root")) as client:
        said = client.post(STARTS, json={"program": sent}).json()
        assert said["call"]["arguments"] == {"bookings": [{"id": "b1", "room": "oak"}]}
        ended = client.post(f"{STARTS}/{said['id']}", json=returned(1, 1)).json()
        assert ended["ended"] == {"finished": {"value": 1}}
