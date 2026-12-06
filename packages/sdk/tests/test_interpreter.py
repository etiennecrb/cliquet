"""Monty runs an agent's program in this process's own worker, pausing at each call it makes.

`test_sandbox_programs.py` runs it in the sandbox service, and `test_sandbox_walls.py` as a
person's own user, behind the launcher.
"""

import io
import json
import sys
from collections.abc import Callable

import pydantic_monty as monty
import pytest

from cliquet.execution import (
    CUT_PRINTED,
    DENIED,
    MAX_PRINTED,
    REFUSED,
    WRONG_ARGUMENTS,
    Answer,
    Call,
    Ended,
    Failed,
    Finished,
    Limits,
    Lost,
    Namespace,
    Program,
    Raised,
    Returned,
)
from cliquet.interpreter import (
    NO_CLOCK,
    NOTHING_RAN,
    MontyInterpreter,
    ProcessInterpreter,
    answer_json,
    answer_of,
    call_json,
    call_of,
    ended_json,
    ended_of,
    program_json,
    program_of,
    serve,
    stubs_of,
    to_json,
)

STUBS = '''\
from typing import TypedDict

class Booking(TypedDict):
    id: str
    room: str

class Day(TypedDict):
    day: str
    bookings: list[Booking]

class _App:
    def bookings(self, room: str) -> list[Booking]:
        """The bookings of a room."""
    def move(self, booking: str, room: str) -> Booking:
        """Move a booking to another room."""
    def book(self, bookings: list[Booking]) -> int:
        """Book each of them."""
    def keep(self, booking: Booking) -> int:
        """Keep one booking."""
    def plan(self, day: Day) -> int:
        """Book a day's bookings."""

app: _App
'''
LIMITS = Limits(seconds=5, memory=64 << 20, calls=100)
OAK = [{"id": "b1", "room": "oak"}, {"id": "b2", "room": "oak"}]


def office(call: Call) -> Answer:
    """The meeting rooms' app, as the server would answer its calls: pine is full for b2."""
    if call.function == "bookings":
        return Returned([one for one in OAK if one["room"] == call.arguments["room"]])
    if call.function == "move" and call.arguments["booking"] == "b2":
        return Raised(REFUSED, "Pine is booked from 10:00 to 11:00.")
    if call.function == "move":
        return Returned({"id": call.arguments["booking"], "room": call.arguments["room"]})
    if call.function == "book":
        return Returned(len(call.arguments["bookings"]))
    if call.function == "keep":
        return Returned(1)
    if call.function == "plan":
        return Returned(len(call.arguments["day"]["bookings"]))
    return Raised(DENIED, f"{call.function} isn't yours to call.")


def run(
    code: str,
    answer: Callable[[Call], Answer] = office,
    stubs: str | None = STUBS,
    limits: Limits = LIMITS,
) -> tuple[Ended, list[Call]]:
    """Run a program over the `app` namespace, and say how it ended and what it called."""
    calls: list[Call] = []

    def answered(call: Call) -> Answer:
        calls.append(call)
        return answer(call)

    program = Program(code, (Namespace("app", stubs),), limits)
    return MontyInterpreter().run("sam", program, answered), calls


def test_a_call_s_answer_reaches_the_program() -> None:
    ended, calls = run('moved = app.move(booking="b1", room="pine")\nmoved["room"]')
    assert ended == Finished("pine")
    assert calls == [Call("app", "move", {"booking": "b1", "room": "pine"}, 1)]


def test_a_caught_refusal_lets_the_program_go_on() -> None:
    code = """\
moved, stuck = [], []
for booking in app.bookings(room="oak"):
    try:
        app.move(booking=booking["id"], room="pine")
        moved.append(booking["id"])
    except Refused as refused:
        stuck.append({"booking": booking["id"], "why": str(refused)})
{"moved": moved, "stuck": stuck}
"""
    ended, calls = run(code)
    why = "Pine is booked from 10:00 to 11:00."
    assert ended == Finished({"moved": ["b1"], "stuck": [{"booking": "b2", "why": why}]})
    assert [(call.function, call.line) for call in calls] == [
        ("bookings", 2),
        ("move", 4),
        ("move", 4),
    ]


def test_a_denial_is_caught_as_denied_and_nothing_else() -> None:
    code = """\
said = ""
try:
    app.cancel(booking="b1")
except Refused:
    said = "refused"
except Denied as denied:
    said = str(denied)
said
"""
    assert run(code, stubs=None)[0] == Finished("cancel isn't yours to call.")
    caught = code.replace("except Refused:", "except PermissionError:")
    assert run(caught, stubs=None)[0] == Finished("cancel isn't yours to call.")


def test_an_uncaught_refusal_fails_with_its_line_and_its_call() -> None:
    code = 'app.move(booking="b1", room="pine")\nmoved = app.move(booking="b2", room="pine")\n'
    ended, calls = run(code)
    assert ended == Failed(
        REFUSED,
        "Pine is booked from 10:00 to 11:00.",
        2,
        'moved = app.move(booking="b2", room="pine")',
        Call("app", "move", {"booking": "b2", "room": "pine"}, 2),
    )
    assert len(calls) == 2


def test_the_program_s_own_exception_fails_with_its_line_and_no_call() -> None:
    code = """\
def check(n):
    raise ValueError(f"too many: {n}")
app.move(booking="b1", room="pine")
check(3)
"""
    ended, _ = run(code)
    assert ended == Failed("ValueError", "too many: 3", 2, 'raise ValueError(f"too many: {n}")')


def test_a_call_that_doesn_t_fit_the_stubs_is_refused_before_any_call() -> None:
    ended, calls = run('app.bookings(room="oak")\napp.move(booking="b1", rooms="pine")\n')
    assert calls == []
    assert isinstance(ended, Failed) and (ended.kind, ended.line) == ("TypeError", 2)
    assert ended.source == 'app.move(booking="b1", rooms="pine")'
    assert "line 2: Argument `rooms` does not match any known parameter" in ended.message
    assert ended.message.endswith("Nothing ran: fix the program, then send it again.")
    unknown, _ = run("app.cancel(booking='b1')")
    assert isinstance(unknown, Failed) and "has no attribute `cancel`" in unknown.message
    broken, _ = run("moved = (\n")
    assert isinstance(broken, Failed) and broken.kind == "SyntaxError"


@pytest.mark.parametrize(
    "code",
    [
        'bookings = [{"id": "b1", "room": "oak"}, {"id": "b2", "room": "pine"}]\n'
        "app.book(bookings=bookings)",
        'one = {"id": "b1", "room": "oak"}\napp.book(bookings=[one, {"id": "b2", "room": "pine"}])',
        "bookings = []\nfor n in (1, 2):\n    bookings.append({'id': f'b{n}', 'room': 'oak'})\n"
        "app.book(bookings=bookings)",
        "app.book(bookings=[{'id': f'b{n}', 'room': 'oak'} for n in (1, 2)])",
        'booking = {"id": "b1", "room": "oak"}\napp.keep(booking=booking) + 1',
        'day = {"day": "mon", "bookings": [{"id": "b1", "room": "oak"}, {"id": "b2", '
        '"room": "oak"}]}\napp.plan(day=day)',
    ],
    ids=["variable", "mixed", "loop", "comprehension", "one", "nested"],
)
def test_records_built_as_plain_dicts_reach_the_call(code: str) -> None:
    ended, calls = run(code)
    assert ended == Finished(2)
    assert len(calls) == 1


def test_a_record_still_has_to_fit_where_the_check_can_tell() -> None:
    wrong_key, calls = run('app.book(bookings=[{"id": "b1", "rooms": "oak"}])')
    assert calls == [] and isinstance(wrong_key, Failed) and wrong_key.kind == "TypeError"
    assert 'Unknown key "rooms"' in wrong_key.message
    not_a_record, calls = run('app.book(bookings=["b1"])')
    assert calls == [] and isinstance(not_a_record, Failed) and not_a_record.kind == "TypeError"
    # Beside another error, plain dicts given for records aren't named: the call takes them.
    mixed, calls = run(
        'rows = [{"id": "b1", "room": "oak"}]\napp.book(bookings=rows)\n'
        'app.move(booking="b1", rooms="pine")'
    )
    assert calls == [] and isinstance(mixed, Failed) and mixed.line == 3
    assert "line 2" not in mixed.message and "rooms" in mixed.message
    # Plain dicts are let through only where a record goes.
    for code in ('room = {"name": "oak"}\napp.bookings(room=room)', 'd = {"a": 1}\nint(d)'):
        ended, calls = run(code)
        assert calls == [] and isinstance(ended, Failed) and "Nothing ran" in ended.message


def test_a_namespace_without_stubs_is_looked_up_at_each_call() -> None:
    code = 'app.added(name="x")\napp.move(booking="b1", room="pine")'
    ended, calls = run(code, stubs=None, answer=lambda call: Returned(call.function))
    assert ended == Finished("move")
    assert [call.function for call in calls] == ["added", "move"]


def test_a_process_of_another_python_runs_a_program_as_monty_does() -> None:
    # As `cliquet serve` runs one, from the app's environment, which holds no Monty.
    calls: list[Call] = []

    def answered(call: Call) -> Answer:
        calls.append(call)
        return office(call)

    code = """\
moved = []
for booking in app.bookings(room="oak"):
    try:
        moved.append(app.move(booking=booking["id"], room="pine")["id"])
    except Refused as refused:
        print(refused)
moved
"""
    program = Program(code, (Namespace("app", STUBS),), LIMITS)
    ended = ProcessInterpreter(sys.executable).run("sam", program, answered)
    assert ended == Finished(["b1"], "Pine is booked from 10:00 to 11:00.\n")
    assert [call.function for call in calls] == ["bookings", "move", "move"]


def test_a_process_that_stops_loses_its_program() -> None:
    program = Program("app.move(booking='b1', room='pine')", (Namespace("app", STUBS),), LIMITS)
    # A Python that exits at once, as a process that dies would.
    with pytest.raises(Lost):
        ProcessInterpreter("true").run("sam", program, office)
    # One that says anything but JSON, as `echo` does with its arguments.
    with pytest.raises(Lost):
        ProcessInterpreter("echo").run("sam", program, office)


def test_each_namespace_is_reached_by_its_name() -> None:
    answered: list[Call] = []

    def answer(call: Call) -> Answer:
        answered.append(call)
        return Returned(f"{call.namespace}.{call.function}")

    spaces = (
        Namespace("app", None),
        Namespace("builder", "class _B:\n    def check(self) -> str: ...\nbuilder: _B\n"),
    )
    program = Program("[builder.check(), app.move(room='pine')]", spaces, LIMITS)
    assert MontyInterpreter().run("sam", program, answer) == Finished(["builder.check", "app.move"])
    assert [call.namespace for call in answered] == ["builder", "app"]


def test_a_function_may_be_taken_as_a_value() -> None:
    code = """\
move = app.move
[move(booking="b1", room="pine")["room"], move(booking="b3", room="elm")["room"]]
"""
    ended, calls = run(code)
    assert ended == Finished(["pine", "elm"])
    assert [call.arguments["booking"] for call in calls] == ["b1", "b3"]


MOVE_AS = "app.move takes booking, room: call it as app.move(booking=..., room=...)."


@pytest.mark.parametrize(
    "code",
    [
        'app.move("b1", "pine")',
        'app.move("b1", room="pine")',
        'app.move(room="pine", booking="b1")',
        'move = app.move\nmove("b1", "pine")',
    ],
    ids=["positional", "mixed", "named", "taken"],
)
def test_arguments_are_given_by_position_or_by_name(code: str) -> None:
    ended, calls = run(code)
    assert ended == Finished({"id": "b1", "room": "pine"})
    assert [(call.arguments, call.positional) for call in calls] == [
        ({"booking": "b1", "room": "pine"}, ())
    ]


@pytest.mark.parametrize(
    ("code", "said"),
    [
        (
            'app.move("b1", "pine", "oak")',
            "line 1: Too many positional arguments to `app.move`: expected 2, got 3",
        ),
        (
            'app.move("b1", "pine", booking="b2")',
            "line 1: Multiple values provided for parameter `booking` of `app.move`",
        ),
        (
            'app.move("b1")',
            "line 1: No argument provided for required parameter `room` of `app.move`",
        ),
        (
            'app.move(booking="b1", room="pine", rooms="oak")',
            "line 1: Argument `rooms` does not match any known parameter of `app.move`",
        ),
    ],
    ids=["too-many", "twice", "missing", "unknown"],
)
def test_a_call_with_arguments_its_function_doesn_t_take_says_the_call_to_write(
    code: str, said: str
) -> None:
    ended, calls = run(code)
    assert calls == []
    assert ended == Failed(
        WRONG_ARGUMENTS,
        f"{said}\n{MOVE_AS}\nNothing ran: fix the program, then send it again.",
        1,
        code,
    )


def test_values_given_by_position_that_the_check_can_t_count_are_counted_at_the_call() -> None:
    # The type check can't tell how many values a list spreads: the call counts them.
    ended, calls = run('given = ["b1", "pine", "oak"]\napp.move(*given)')
    assert calls == []
    message = f"app.move takes at most 2 by position, and got 3. {MOVE_AS}"
    assert ended == Failed(WRONG_ARGUMENTS, message, 2, "app.move(*given)")
    code = 'given = ["b1"]\napp.move(*given, booking="b2", room="pine")'
    ended, calls = run(code)
    message = f"app.move got booking both by position and by name. {MOVE_AS}"
    assert calls == [] and ended == Failed(WRONG_ARGUMENTS, message, 2, code.splitlines()[1])
    # As does a run unchecked, for records built as plain dicts.
    code = 'rows = [{"id": "b1", "room": "oak"}, {"id": "b2", "room": "oak"}]\napp.book(rows)'
    ended, calls = run(code)
    assert ended == Finished(2) and calls[0].arguments == {"bookings": OAK}


def test_a_function_that_takes_one_record_takes_it_by_name_only() -> None:
    stubs = """\
from typing import NotRequired, TypedDict, Unpack

Span = TypedDict("Span", {"from": str, "to": NotRequired[str]})

class _App:
    def span(self, **kwargs: Unpack[Span]) -> int: ...

app: _App
"""
    as_one = "app.span takes its arguments as one dict, as one is named like a Python keyword: "
    as_one += 'call it as app.span(**{"from": ..., ...}).'
    ended, calls = run('app.span("mon")', stubs=stubs)
    assert calls == [] and isinstance(ended, Failed) and ended.kind == WRONG_ARGUMENTS
    assert ended.message.splitlines()[-2:] == [as_one, NOTHING_RAN]
    assert "expected 0, got 1" in ended.message
    code = 'given = ["mon"]\napp.span(*given, **{"from": "mon"})'
    ended, calls = run(code, stubs=stubs)
    message = f"app.span takes none by position, and got 1. {as_one}"
    assert calls == [] and ended == Failed(WRONG_ARGUMENTS, message, 2, code.splitlines()[1])
    ended, calls = run('app.span(**{"from": "mon"})', stubs=stubs, answer=lambda _: Returned(1))
    assert ended == Finished(1) and calls[0].arguments == {"from": "mon"}


def test_values_given_by_position_stop_where_the_stubs_take_names_only() -> None:
    # As the stubs write `def add(ctx, title, note="", *, tag)`: a second value is the note,
    # never the tag that follows it.
    stubs = """\
class _App:
    def add(self, title: str, note: str = ..., *, tag: str) -> str: ...

app: _App
"""
    add_as = "app.add takes title, note=..., *, tag: call it as app.add(title=..., tag=...)."
    ended, calls = run('app.add("t", "n", tag="x")', stubs=stubs, answer=lambda _: Returned("ok"))
    assert ended == Finished("ok") and calls[0].arguments == {"title": "t", "note": "n", "tag": "x"}
    for code in ('app.add("t", "n")', 'app.add("t", "n", "x")'):
        ended, calls = run(code, stubs=stubs)
        assert calls == [] and isinstance(ended, Failed) and ended.kind == WRONG_ARGUMENTS
        assert ended.message.splitlines()[-2:] == [add_as, NOTHING_RAN], code
    code = 'given = ["t", "n", "x"]\napp.add(*given, tag="x")'
    ended, calls = run(code, stubs=stubs)
    message = f"app.add takes at most 2 by position, and got 3. {add_as}"
    assert calls == [] and ended == Failed(WRONG_ARGUMENTS, message, 2, code.splitlines()[1])


def test_a_namespace_without_stubs_passes_on_the_values_given_by_position() -> None:
    ended, calls = run(
        'app.added("b1", ("oak", 2), room="pine")', stubs=None, answer=lambda _: Returned(None)
    )
    assert ended == Finished(None)
    assert calls == [Call("app", "added", {"room": "pine"}, 1, ("b1", ["oak", 2]))]


def test_arguments_are_plain() -> None:
    code = 'import datetime\napp.note(on=datetime.date(2026, 11, 23), rooms=("oak", "pine"))'
    _, calls = run(code, stubs=None, answer=lambda call: Returned(None))
    assert calls[0].arguments == {"on": "2026-11-23", "rooms": ["oak", "pine"]}
    ended, calls = run('app.note(raw=b"\\x00")', stubs=None)
    assert calls == [] and isinstance(ended, Failed) and ended.kind == WRONG_ARGUMENTS
    assert "a bytes can't be passed" in ended.message


def test_the_program_s_value_is_json() -> None:
    code = (
        "import datetime\nfrom decimal import Decimal\n"
        '[datetime.date(2026, 11, 23), Decimal("12.50"), (1, 2), {"b", "a"}, float("inf")]'
    )
    assert run(code)[0] == Finished(["2026-11-23", "12.50", [1, 2], ["a", "b"], "inf"])


def test_what_a_program_prints_comes_back_also_when_it_fails() -> None:
    code = 'print("moving b1")\nmoved = app.move(booking="b1", room="pine")\nprint(moved)\n1'
    printed = "moving b1\n{'id': 'b1', 'room': 'pine'}\n"
    assert run(code)[0] == Finished(1, printed)
    ended, _ = run('print("first")\napp.move(booking="b2", room="pine")')
    assert isinstance(ended, Failed) and ended.kind == REFUSED and ended.printed == "first\n"
    assert run("x = 1")[0] == Finished(None, "")


def test_what_a_program_prints_is_cut_and_says_so() -> None:
    ended, _ = run('for n in range(2000):\n    print("0123456789")\n"done"')
    assert isinstance(ended, Finished) and ended.value == "done"
    assert len(ended.printed) == MAX_PRINTED and ended.printed.endswith(CUT_PRINTED)
    assert ended.printed.startswith("0123456789\n" * 100)
    # A sandbox that sends more is cut again.
    sent = {"finished": {"value": None, "printed": "x" * (MAX_PRINTED + 1)}}
    assert ended_of(sent).printed.endswith(CUT_PRINTED)


@pytest.mark.parametrize(
    "code",
    [
        "import datetime\ndatetime.datetime.now()",
        "import datetime\ndatetime.date.today()",
        "import time\ntime.time()",
        "import time\ntime.monotonic()",
        "import random\nrandom.random()",
        "import os\nos.urandom(4)",
    ],
)
def test_a_program_has_no_clock_and_no_randomness(code: str) -> None:
    ended, _ = run(code)
    assert ended == Failed("RuntimeError", NO_CLOCK, 2, code.splitlines()[1])
    assert "ask the app for the time" in NO_CLOCK


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        ('open("app.py").read()', "PermissionError"),
        ('from pathlib import Path\nPath("/etc/passwd").read_text()', "PermissionError"),
        ('import os\nos.getenv("CLIQUET_SANDBOX_TOKEN")', "RuntimeError"),
        ("import os\nos.environ", "RuntimeError"),
    ],
)
def test_a_program_reads_no_file_and_no_environment(code: str, kind: str) -> None:
    ended, _ = run(code)
    assert isinstance(ended, Failed) and ended.kind == kind, ended


@pytest.mark.parametrize("module", ["socket", "subprocess", "urllib.request", "ctypes"])
def test_a_program_imports_nothing_that_reaches_out(module: str) -> None:
    ended, _ = run(f"import {module}")
    assert (
        isinstance(ended, Failed) and f"Cannot resolve imported module `{module}`" in ended.message
    )


def test_a_program_is_stopped_at_its_time_limit() -> None:
    limits = Limits(seconds=0.5, memory=64 << 20, calls=100)
    ended, _ = run("n = 0\nwhile True:\n    n += 1\n", limits=limits)
    assert ended == Failed(
        "TimeoutError",
        "the program ran for more than 0.5 seconds, its limit, not counting the time its calls "
        "took: do less in one program.",
        None,
        None,
    )
    caught = "try:\n    while True:\n        pass\nexcept TimeoutError:\n    'caught'\n"
    assert isinstance(run(caught, limits=limits)[0], Failed)


def test_a_program_is_stopped_at_its_memory_limit() -> None:
    limits = Limits(seconds=5, memory=8 << 20, calls=100)
    ended, _ = run('kept = []\nwhile True:\n    kept.append("x" * 1000)\n', limits=limits)
    assert ended == Failed(
        "MemoryError",
        "the program used more than 8 MB of memory, its limit: work on less data at once, or "
        "ask the app for less.",
        None,
        None,
    )


def test_a_program_is_stopped_at_its_calls_limit() -> None:
    limits = Limits(seconds=5, memory=64 << 20, calls=3)
    code = """\
for _ in range(10):
    try:
        app.bookings(room="oak")
    except Exception:
        pass
"""
    ended, calls = run(code, limits=limits)
    assert len(calls) == 3
    assert ended == Failed(
        "RuntimeError",
        "the program made more than 3 calls, its limit: make fewer, or split the work into "
        "several programs.",
        3,
        'app.bookings(room="oak")',
    )


def test_an_answer_that_raises_stops_the_program_and_goes_on_to_the_caller() -> None:
    def crashes(call: Call) -> Answer:
        raise OSError("the app's sandbox failed")

    with pytest.raises(OSError, match="the app's sandbox failed"):
        run('app.move(booking="b1", room="pine")\nwhile True:\n    pass', answer=crashes)


def test_a_paused_program_saved_resumes_in_a_fresh_session() -> None:
    # Monty can keep a paused program as bytes: a later version may hold one between calls.
    namespace = monty.ClassInstance(object())
    with monty.Monty() as pool:
        with pool.checkout(
            type_check=True, type_check_stubs=stubs_of((Namespace("app", STUBS),))
        ) as first:
            paused = first.feed_start(
                'moved = app.move(booking="b1", room="pine")\n'
                'again = app.move(booking=moved["id"], room="elm")\n[moved, again]',
                inputs={"app": namespace},
            )
            assert isinstance(paused, monty.FunctionSnapshot)
            paused = paused.resume({"return_value": {"id": "b1", "room": "pine"}})
            assert isinstance(paused, monty.FunctionSnapshot)
            saved = paused.dump()
        with pool.checkout() as fresh:
            resumed = fresh.load_snapshot(saved)
            assert isinstance(resumed, monty.FunctionSnapshot)
            assert (resumed.object_id, resumed.function_name) == (namespace.id, "move")
            assert resumed.kwargs == {"booking": "b1", "room": "elm"}
            ended = resumed.resume({"return_value": {"id": "b1", "room": "elm"}})
    assert isinstance(ended, monty.MontyComplete)
    assert ended.output == [{"id": "b1", "room": "pine"}, {"id": "b1", "room": "elm"}]


def test_programs_calls_and_answers_cross_as_json_and_back() -> None:
    program = Program("app.move()", (Namespace("app", STUBS), Namespace("builder", None)), LIMITS)
    assert program_of(json.loads(json.dumps(program_json(program)))) == program
    call = Call("app", "move", {"booking": "b1"}, 3)
    assert call_of(call_json(call)) == call
    assert "positional" not in call_json(call)
    given = Call("app", "added", {"room": "oak"}, 3, ("b1", [1, 2]))
    assert call_of(json.loads(json.dumps(call_json(given)))) == given
    for answer in (Returned({"id": "b1"}), Returned(None), Raised(REFUSED, "full")):
        assert answer_of(answer_json(answer)) == answer
    for ended in (
        Finished([1]),
        Finished(None, "printed\n"),
        Failed("AssertionError", "full", 3, "app.move()", call, "printed\n"),
        Failed("TimeoutError", "long", None, None),
    ):
        assert ended_of(json.loads(json.dumps(ended_json(ended)))) == ended
    # One that says nothing of what it printed, as before it was said, printed nothing.
    assert ended_of({"finished": {"value": 1}}) == Finished(1)
    for wrong in ({"raised": {"kind": "OSError", "message": "x"}}, {}, None):
        with pytest.raises(ValueError):
            answer_of(wrong)
    with pytest.raises(ValueError):
        program_of({**program_json(program), "limits": {"seconds": 0, "memory": 1, "calls": 1}})
    with pytest.raises(ValueError):
        program_of({**program_json(program), "namespaces": [{"name": "not a name", "stubs": None}]})
    assert to_json({"a": (1, 2.5)}) == {"a": [1, 2.5]}


def test_the_sandbox_s_process_serves_one_program_line_by_line() -> None:
    program = Program(
        '[app.move(booking="b1", room="pine"), app.move(booking="b3", room="elm")]',
        (Namespace("app", STUBS),),
        LIMITS,
    )
    answers = [
        {"id": 2, "op": "answer", "answer": answer_json(Returned({"id": "b1", "room": "pine"}))},
        {"id": 3, "op": "answer", "answer": answer_json(Raised(REFUSED, "Elm is closed."))},
    ]
    sent = "".join(
        json.dumps(line) + "\n"
        for line in [{"id": 1, "op": "start", "program": program_json(program)}, *answers]
    )
    said = io.StringIO()
    assert serve(io.StringIO(sent), said) == 0
    lines = [json.loads(line) for line in said.getvalue().splitlines()]
    assert [(line["id"], line.get("step")) for line in lines] == [(1, 1), (2, 2), (3, None)]
    assert lines[1]["call"] == call_json(Call("app", "move", {"booking": "b3", "room": "elm"}, 1))
    ended = ended_of(lines[2]["ended"])
    assert isinstance(ended, Failed) and ended.message == "Elm is closed."
    # A sandbox that stops sending stops the program, with nothing more said.
    said = io.StringIO()
    assert serve(io.StringIO(sent.splitlines(keepends=True)[0]), said) == 0
    assert [json.loads(line).get("step") for line in said.getvalue().splitlines()] == [1]
    said = io.StringIO()
    assert serve(io.StringIO('{"id": 1, "op": "start", "program": {}}\n'), said) == 1
    assert "the sandbox sent a wrong request" in json.loads(said.getvalue())["error"]["message"]
