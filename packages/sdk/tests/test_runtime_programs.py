"""A program's run in the runtime: one change kept whole, or nothing, run again when the data
moved. The programs are Python functions, run by `FunctionInterpreter`."""

import threading
from collections.abc import Iterator
from contextlib import AbstractContextManager
from dataclasses import dataclass, field
from pathlib import Path
from types import FunctionType
from typing import Any

import pytest
from test_file_arguments import CSV, Counted
from test_runtime import LOG_APP, NOW, OWNER, READER, _names, data, git, git_init, make_app

from cliquet import Caller, limits, runtime
from cliquet.errors import AppFailed
from cliquet.execution import (
    DENIED,
    REFUSED,
    WRONG_ARGUMENTS,
    Answer,
    Call,
    Ended,
    Limits,
    Lost,
    Namespace,
    Program,
    Raised,
    Returned,
)
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.inputs import Asked, Given, Upload
from cliquet.mcp_server import AppServer
from cliquet.runtime import (
    CHANGED,
    EVERYONE,
    KEPT_CHANGING,
    Committed,
    Executed,
    InvalidArguments,
    NotKept,
    Refusal,
    Runtime,
    data_version,
)
from cliquet.store import GitFailed, GitStore, Gone
from cliquet.tools import BUILT_IN

# The code is the function's: the interpreter runs it whatever `code` says.
PROGRAM = Program(
    "the function", (Namespace("app", None), Namespace("cliquet", None)), Limits(10, 10**8, 100)
)
OTHER = Caller("kim", "owner")
FILES_APP = Path(__file__).parent / "files_app.py"


@pytest.fixture
def rt(tmp_path: Path) -> Runtime:
    # Every caller is the owner: these tests read the whole history.
    return make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"}, owner=EVERYONE)


def execute(
    rt: Runtime, function: FunctionType, caller: Caller = OWNER, **options: Any
) -> Executed | NotKept | Committed | Refusal:
    """Run `function` as a program of `caller`'s, in their own sandbox."""
    return rt.execute(caller, PROGRAM, FunctionInterpreter(function), person=caller.id, **options)


def branches(rt: Runtime) -> list[str]:
    """The program branches the repository holds."""
    out = git(rt.store.root, "for-each-ref", "--format=%(refname)", "refs/app/programs/")
    return out.split()


def test_a_program_is_kept_as_one_commit_that_one_undo_reverses(rt: Runtime) -> None:
    start = rt.store.head()

    def program(app: Any) -> Any:
        app.note(text="one")
        # The write lock isn't held between calls.
        assert not rt.app.write_lock.locked()
        app.note(text="two")
        return app.lines()

    done = execute(rt, program, remark="two notes from the list", agent="Nightly")
    assert isinstance(done, Executed)
    assert done.value == ["start"]
    assert done.commit == rt.store.head() == done.version
    assert done.files == ["extra/notes.txt"] and done.runs == 1
    calls = [
        {"action": "note", "arguments": {"text": "one"}},
        {"action": "note", "arguments": {"text": "two"}},
    ]
    assert done.calls == calls
    # One ordinary commit on the one the program began from: no merge, no call of its own.
    assert git(rt.store.root, "rev-list", "--parents", "-1", "HEAD").split() == [
        done.commit,
        start,
    ]
    assert data(rt, "extra/notes.txt") == "two" and rt.store.dirty() == []
    (entry, _) = rt.history(OWNER)
    assert entry.commit == done.commit and entry.action == "app_execute"
    assert entry.calls == calls and entry.files == ["extra/notes.txt"]
    assert entry.remark == "two notes from the list" and entry.agent == "Nightly"
    assert entry.caller == "sam" and entry.role == "owner"
    assert branches(rt) == []
    undone = rt.revert(OWNER, done.commit)
    assert isinstance(undone, Committed) and undone.commit is not None
    assert not (rt.store.data_dir / "extra" / "notes.txt").exists()
    rt.close()


def test_the_calls_keep_their_arguments_as_given(rt: Runtime) -> None:
    # Long, as one trailer's line holds it: a call's arguments are kept up to 20,000 characters.
    text = 'start\ntwo  spaces, a tab\there, "quotes" \\ and élan\nthen a new line ' + "y" * 19_000

    def program(app: Any) -> None:
        app.rewrite(text=text)

    done = execute(rt, program)
    assert isinstance(done, Executed) and done.value is None
    assert rt.history(OWNER)[0].calls == [{"action": "rewrite", "arguments": {"text": text}}]
    rt.close()


def test_long_arguments_are_named_only(rt: Runtime) -> None:
    def program(app: Any) -> None:
        app.append(line="short")
        app.rewrite(text="start\nshort\n" + "x" * 30_000)
        app.append(line="after")

    done = execute(rt, program)
    assert isinstance(done, Executed)
    assert rt.history(OWNER)[0].calls == [
        {"action": "append", "arguments": {"line": "short"}},
        {"action": "rewrite", "arguments": None},
        {"action": "append", "arguments": None},
    ]
    rt.close()


def test_a_caught_refusal_lets_the_program_go_on(rt: Runtime) -> None:
    def program(app: Any, Refused: type[Exception]) -> Any:
        why = []
        for line in ("", "forbidden", "kept"):
            try:
                app.append(line=line)
            except Refused as refused:
                why.append(str(refused))
        return why

    done = execute(rt, program)
    assert isinstance(done, Executed)
    assert done.value == ["Empty line", "Refused by: No line says forbidden\n  - line 2"]
    assert done.calls == [{"action": "append", "arguments": {"line": "kept"}}]
    assert data(rt) == "start\nkept\n"
    rt.close()


def test_an_uncaught_refusal_keeps_nothing_and_says_where(rt: Runtime) -> None:
    head = rt.store.head()

    def program(app: Any) -> None:
        app.append(line="one")
        app.append(line="")

    stopped = execute(rt, program)
    assert isinstance(stopped, NotKept)
    failed = stopped.failed
    assert (failed.kind, failed.message) == (REFUSED, "Empty line")
    assert (failed.line, failed.source) == (3, 'app.append(line="")')
    assert failed.call is not None and failed.call.function == "append"
    assert failed.call.arguments == {"line": ""}
    assert stopped.calls == [{"action": "append", "arguments": {"line": "one"}}]
    assert rt.store.head() == head and data(rt) == "start\n" and branches(rt) == []
    rt.close()


def test_the_program_s_own_error_keeps_nothing(rt: Runtime) -> None:
    def program(app: Any) -> None:
        app.append(line="one")
        {}["missing"]

    stopped = execute(rt, program)
    assert isinstance(stopped, NotKept)
    assert stopped.failed.kind == "KeyError" and stopped.failed.call is None
    assert stopped.failed.line == 3 and data(rt) == "start\n"
    rt.close()


def test_the_app_failing_stops_the_program(rt: Runtime) -> None:
    def program(app: Any) -> None:
        app.append(line="one")
        app.append(line="boom")

    with pytest.raises(AppFailed, match="it went boom"):
        execute(rt, program)
    assert data(rt) == "start\n" and branches(rt) == []
    rt.close()


def test_wrong_arguments_and_denied_calls_can_be_caught(rt: Runtime) -> None:
    def program(app: Any, cliquet: Any) -> Any:
        said = {}
        for name, call in {
            "wrong": lambda: app.append(lin="x"),
            "unknown": lambda: app.nothing(),
            "theirs": lambda: app.append(line="x", app_remark="why"),
            "transaction": lambda: app.lines(app_transaction="t-0123456789abcdef"),
            "no transaction": lambda: cliquet.transaction_calls(),
            "file": lambda: app.ask_for_file(action="append"),
            "old file": lambda: app.app_ask_for_file(action="append"),
            "old name": lambda: app.app_history(),
            "built-in on app": lambda: app.revert(commit="x"),
            "own on cliquet": lambda: cliquet.lines(),
            "elsewhere": lambda: cliquet.nothing(),
            "old argument": lambda: cliquet.transaction_calls(app_transaction="t-1"),
        }.items():
            try:
                call()
            except TypeError as error:
                said[name] = str(error)
        return said

    done = execute(rt, program)
    assert isinstance(done, Executed)
    said = done.value
    assert "append doesn't take lin" in said["wrong"]
    assert said["unknown"] == "There is no function app.nothing: see describe_app."
    assert said["theirs"] == (
        "app_remark can't be given to append: Cliquet's arguments apply to the whole program, so "
        "give them to it, without the app_ prefix, and call append without them."
    )
    assert said["transaction"].startswith("app_transaction can't be given to lines")
    assert said["no transaction"].startswith("transaction is required")
    assert said["file"].startswith("ask_for_file isn't a function of a program")
    # Where the app's own address refuses the tool, it says who asks instead.
    assert said["file"].endswith(
        "A server with no upload page refuses ask_for_file at an app's own address: there the "
        "person sends the file from their own assistant."
    )
    assert said["old file"] == said["file"]
    # A built-in called as it was before `cliquet` says where it went.
    assert said["old name"] == (
        "There is no function app.app_history: Cliquet's built-ins are called on cliquet, "
        "without a prefix, as cliquet.history(...)."
    )
    assert said["built-in on app"].startswith("There is no function app.revert: ")
    assert said["own on cliquet"] == (
        "There is no function cliquet.lines: the app's own functions are called on app, as "
        "app.lines(...)."
    )
    assert said["elsewhere"] == "There is no function cliquet.nothing: see describe_app."
    assert said["old argument"] == (
        "cliquet.transaction_calls takes transaction, not app_transaction: call "
        "cliquet.transaction_calls(transaction=...)."
    )

    def reads(app: Any, Denied: type[Exception]) -> Any:
        try:
            app.append(line="x")
        except Denied as denied:
            return str(denied), app.lines()

    done = execute(rt, reads, READER)
    assert isinstance(done, Executed)
    assert done.value == ["the role 'reader' may not use the action 'append'", ["start"]]
    assert done.commit is None and data(rt) == "start\n"
    rt.close()


def test_read_only_refuses_actions_takes_no_lock_and_keeps_nothing(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    head = rt.store.head()

    def no_lock() -> None:
        raise AssertionError("a read-only program took the write lock")

    monkeypatch.setattr(rt.app, "locked", no_lock)

    def program(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        try:
            app.append(line="one")
        except Denied as denied:
            return str(denied), app.lines(), len(cliquet.history())

    done = execute(rt, program, read_only=True)
    assert isinstance(done, Executed) and done.commit is None
    told, lines, changes = done.value
    assert told.startswith("This program runs read_only, so it can't change data")
    assert lines == ["start"] and changes == 1
    assert done.version == data_version(head) == rt.store.head()
    assert branches(rt) == []

    def uncaught(app: Any) -> None:
        app.append(line="one")

    stopped = execute(rt, uncaught, read_only=True)
    assert isinstance(stopped, NotKept) and stopped.failed.kind == DENIED
    assert rt.store.head() == head
    rt.close()


def test_a_commit_made_between_two_calls_runs_the_program_again(rt: Runtime) -> None:
    interpreter: FunctionInterpreter

    def program(app: Any) -> Any:
        app.append(line="mine")
        # The write lock isn't held between calls: another write goes through.
        assert not rt.app.write_lock.locked()
        if interpreter.runs == 1:
            assert isinstance(rt.call(OTHER, "append", {"line": "theirs"}), Committed)
        app.append(line="mine again")
        return app.lines()

    interpreter = FunctionInterpreter(program)
    done = rt.execute(OWNER, PROGRAM, interpreter, person="sam")
    assert isinstance(done, Executed) and done.runs == interpreter.runs == 2
    assert done.value == ["start", "theirs", "mine", "mine again"]
    assert data(rt) == "start\ntheirs\nmine\nmine again\n"
    assert [entry.action for entry in rt.history(OWNER)] == ["app_execute", "append", None]
    assert branches(rt) == []
    rt.close()


def test_a_commit_made_after_the_last_call_runs_the_program_again(rt: Runtime) -> None:
    interpreter: FunctionInterpreter

    def program(app: Any) -> None:
        app.append(line="mine")
        if interpreter.runs == 1:
            rt.call(OTHER, "append", {"line": "theirs"})

    interpreter = FunctionInterpreter(program)
    done = rt.execute(OWNER, PROGRAM, interpreter, person="sam")
    assert isinstance(done, Executed) and done.runs == 2
    assert data(rt) == "start\ntheirs\nmine\n"
    rt.close()


def test_a_program_gives_up_if_others_keep_committing(rt: Runtime) -> None:
    interpreter: FunctionInterpreter

    def program(app: Any) -> None:
        app.append(line="mine")
        rt.call(OTHER, "append", {"line": f"theirs {interpreter.runs}"})

    interpreter = FunctionInterpreter(program)
    refused = rt.execute(OWNER, PROGRAM, interpreter, person="sam")
    assert refused == Refusal(message=KEPT_CHANGING) and interpreter.runs == 3
    assert data(rt) == "start\ntheirs 1\ntheirs 2\ntheirs 3\n" and branches(rt) == []
    rt.close()


def test_a_program_on_a_version_runs_only_on_it(rt: Runtime) -> None:
    version = data_version(rt.store.head())
    interpreter: FunctionInterpreter

    def program(app: Any) -> None:
        app.append(line="mine")
        rt.call(OTHER, "append", {"line": "theirs"})

    interpreter = FunctionInterpreter(program)
    refused = rt.execute(OWNER, PROGRAM, interpreter, person="sam", if_unchanged_since=version)
    assert refused == Refusal(message=CHANGED) and interpreter.runs == 1
    # On a version the data moved past, it doesn't run at all.
    again = FunctionInterpreter(program)
    refused = rt.execute(OWNER, PROGRAM, again, person="sam", if_unchanged_since=version)
    assert refused == Refusal(message=CHANGED) and again.runs == 0
    assert data(rt) == "start\ntheirs\n"
    rt.close()


class LosesIt(FunctionInterpreter):
    """An interpreter whose sandbox loses the program, in its first `times` runs, once the
    program made its calls."""

    def __init__(self, function: FunctionType, times: int) -> None:
        super().__init__(function)
        self.times = times

    def run(self, person: str, program: Program, answer: Any) -> Ended:
        ended = super().run(person, program, answer)
        if self.runs <= self.times:
            raise Lost("the sandbox restarted")
        return ended


def test_a_lost_program_runs_again(rt: Runtime) -> None:
    def program(app: Any) -> None:
        app.append(line="once")

    interpreter = LosesIt(program, times=1)
    done = rt.execute(OWNER, PROGRAM, interpreter, person="sam")
    assert isinstance(done, Executed) and done.runs == 2
    assert data(rt) == "start\nonce\n" and branches(rt) == []
    always = LosesIt(program, times=3)
    with pytest.raises(Lost):
        rt.execute(OWNER, PROGRAM, always, person="sam")
    assert always.runs == 3 and data(rt) == "start\nonce\n" and branches(rt) == []
    rt.close()


def test_a_retried_request_id_answers_without_running(rt: Runtime) -> None:
    def program(app: Any) -> str:
        app.append(line="once")
        return "the value"

    first = execute(rt, program, request_id="r-1")
    assert isinstance(first, Executed) and first.value == "the value"
    again = FunctionInterpreter(program)
    replayed = rt.execute(OWNER, PROGRAM, again, person="sam", request_id="r-1")
    assert replayed == Committed(first.commit, ["log.txt"], replayed=True)
    assert again.runs == 0 and data(rt) == "start\nonce\n"
    # An id is one request's: an action can't use it again.
    with pytest.raises(InvalidArguments, match="already used"):
        rt.call(OWNER, "append", {"line": "x"}, request_id="r-1")
    with pytest.raises(InvalidArguments, match="request_id must be"):
        execute(rt, program, request_id="no spaces allowed")
    rt.close()


def test_a_program_that_changes_nothing_keeps_nothing(rt: Runtime) -> None:
    head = rt.store.head()

    def reads(app: Any) -> Any:
        return app.line(number=1)

    done = execute(rt, reads)
    assert isinstance(done, Executed) and done.value == "start"
    assert done.commit is None and done.version == head

    def undoes(app: Any, cliquet: Any) -> None:
        app.note(text="one")
        (change, *_) = cliquet.history(limit=1)
        cliquet.revert(commit=change["commit"])

    done = execute(rt, undoes)
    assert isinstance(done, Executed) and done.commit is None and done.files == []
    assert rt.store.head() == head and branches(rt) == []
    rt.close()


def test_the_history_tools_see_the_program_s_branch(rt: Runtime) -> None:
    start = data_version(rt.store.head())

    def program(app: Any, cliquet: Any) -> Any:
        app.append(line="one")
        app.note(text="a note")
        (noted, appended, *_) = cliquet.history()
        undone = cliquet.revert(commit=noted["commit"])
        since = cliquet.changes_since(query="lines", since=start)
        return (
            appended["action"],
            sorted(undone),
            undone["files"],
            undone["commit"],
            since["added"],
            since["removed"],
            [since["then"], since["now"]],
        )

    done = execute(rt, program)
    assert isinstance(done, Executed)
    # What it answers outlives the run: its own commits are never kept, so the undo has none.
    assert done.value == [
        "append",
        ["commit", "files"],
        ["extra/notes.txt"],
        None,
        ["one"],
        [],
        [start, start],
    ]
    assert data(rt) == "start\none\n" and done.files == ["log.txt"]
    assert [call["action"] for call in done.calls] == ["append", "note", "app_revert"]
    # Agents are told those ids name nothing once the program ends.
    assert "ids only a `cliquet.revert(...)` in the same" in BUILT_IN["history"].does
    rt.close()


def test_every_commit_a_program_kept_as_one_change_answers_is_in_the_history(
    rt: Runtime,
) -> None:
    # A commit the run made is squashed away when it ends: an agent that reported one would
    # name a change nobody can find.
    rt.call(OWNER, "note", {"text": "kept"})
    noted = rt.store.head()
    start = data_version(noted)

    def program(app: Any, cliquet: Any) -> Any:
        app.append(line="one")
        undone = cliquet.revert(commit=noted)
        since = cliquet.changes_since(query="lines", since=start)
        return [undone["commit"], since["then"], since["now"]]

    done = execute(rt, program)
    assert isinstance(done, Executed) and done.commit is not None
    assert done.value == [None, start, start]
    named = {done.commit, done.version, *(one for one in done.value if one is not None)}
    kept = {entry.commit for entry in rt.history(OWNER)}
    assert named <= kept
    assert not (rt.store.data_dir / "extra" / "notes.txt").exists()
    rt.close()


def test_a_crashed_run_s_branch_is_swept(rt: Runtime) -> None:
    head = rt.store.head() or ""
    old = int(NOW.timestamp()) - 2 * 3600
    stale = f"refs/app/programs/p-{old}-0123456789abcdef"
    recent = f"refs/app/programs/p-{int(NOW.timestamp())}-fedcba9876543210"
    for name in (stale, recent):
        git(rt.store.root, "update-ref", name, head)

    def program(app: Any) -> None:
        app.append(line="one")

    assert isinstance(execute(rt, program), Executed)
    # One begun within the hour may be another process's live run.
    assert branches(rt) == [recent]
    rt.close()


def test_a_program_makes_the_first_commit_of_a_new_repository(tmp_path: Path) -> None:
    app_dir = tmp_path / "fresh"
    (app_dir / "data").mkdir(parents=True)
    (app_dir / "app.py").write_text(LOG_APP)
    git_init(app_dir)
    rt = Runtime(app_dir, module_name=f"cliquet_runtime_{next(_names)}", clock=lambda: NOW)

    def program(app: Any) -> Any:
        app.append(line="first")
        app.append(line="second")
        return app.lines()

    done = execute(rt, program)
    assert isinstance(done, Executed) and done.value == ["first", "second"]
    assert done.commit == rt.store.head()
    assert git(app_dir, "rev-list", "--count", "HEAD").strip() == "1"
    assert data(rt) == "first\nsecond\n" and branches(rt) == []
    rt.close()


def test_a_member_s_program_is_undone_with_a_role_for_each_of_its_actions(
    tmp_path: Path,
) -> None:
    source = LOG_APP.replace(
        '@log.action(roles=["owner"])\ndef note',
        '@log.action(roles=["owner", "reader"])\ndef note',
    )
    rt = make_app(tmp_path / "log", source, {"log.txt": "start\n"}, owner="sam")

    def program(app: Any) -> None:
        app.note(text="hello")

    done = execute(rt, program, READER)
    assert isinstance(done, Executed) and done.commit is not None
    assert rt._parts.history.undo_roles(rt.history(READER)[0]) == ["owner", "reader"]
    undone = rt.revert(READER, done.commit)
    assert isinstance(undone, Committed) and undone.commit is not None
    rt.close()


def test_calls_cross_threads_without_holding_the_lock(rt: Runtime) -> None:
    """A write made from another thread while a program waits for an answer goes through."""
    calls: list[Call] = []

    class Waits(FunctionInterpreter):
        def run(self, person: str, program: Program, answer: Any) -> Ended:
            def counted(call: Call) -> Answer:
                calls.append(call)
                if len(calls) == 1:
                    thread = threading.Thread(
                        target=rt.call, args=(OTHER, "append", {"line": "theirs"})
                    )
                    thread.start()
                    thread.join(timeout=30)
                    assert not thread.is_alive()
                return answer(call)

            return super().run(person, program, counted)

    def program(app: Any) -> None:
        app.append(line="mine")

    interpreter = Waits(program)
    done = rt.execute(OWNER, PROGRAM, interpreter, person="sam")
    assert isinstance(done, Executed) and done.runs == 2
    assert data(rt) == "start\ntheirs\nmine\n"
    assert [call.line for call in calls] == [2, 2]
    assert {call.namespace for call in calls} == {"app"}
    rt.close()


def test_history_lists_a_kept_program_s_calls(rt: Runtime) -> None:
    def program(app: Any) -> None:
        app.append(line="one")

    done = execute(rt, program)
    assert isinstance(done, Executed)
    server = AppServer(rt, OWNER)
    answer = server.call_built_in("history", {"limit": 2}).structured_content
    assert answer is not None
    kept, start = answer["changes"]
    assert (kept["action"], kept["commit"]) == ("app_execute", done.commit)
    assert kept["calls"] == [{"action": "append", "arguments": {"line": "one"}}]
    assert start["calls"] is None
    rt.close()


def test_an_answer_too_large_can_be_caught(rt: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime.answers, "MAX_QUERY_ANSWER", 20)

    def program(app: Any) -> Any:
        app.append(line="a line long enough to pass the limit")
        try:
            app.lines()
        except TypeError as error:
            return str(error), app.line(number=1)

    done = execute(rt, program)
    assert isinstance(done, Executed) and done.commit is not None
    told, first = done.value
    assert told.startswith("The answer of lines is more than") and "It was" not in told
    assert "Ask again with narrower arguments" in told and first == "start"
    rt.close()


def test_data_grown_past_its_limit_is_a_refusal_the_program_catches(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(limits, "MAX_APP_DATA", 10)

    def program(app: Any, Refused: type[Exception]) -> Any:
        try:
            app.append(line="more than ten bytes")
        except Refused as refused:
            return str(refused)

    done = execute(rt, program)
    assert isinstance(done, Executed) and done.commit is None
    assert "Remove data before adding more." in done.value
    rt.close()


def test_a_direct_call_is_kept_at_once_as_a_write_of_its_own(rt: Runtime) -> None:
    # A builder's program on a preview: each change is its own commit, kept as it is made.
    start = rt.store.head()

    def answer(function: str, caller: Caller = OWNER, **arguments: Any) -> Answer:
        on = "cliquet" if function in BUILT_IN else "app"
        return rt.answer(caller, Call(on, function, arguments, 1))

    assert answer("append", line="one") == Returned(None)
    assert rt.store.head() != start and data(rt, "log.txt") == "start\none\n"
    assert answer("lines") == Returned(["start", "one"])
    assert answer("append", line="") == Raised(REFUSED, "Empty line")
    denied, wrong = answer("append", caller=READER, line="x"), answer("append", lines="x")
    assert isinstance(denied, Raised) and denied.kind == DENIED
    assert isinstance(wrong, Raised) and wrong.kind == WRONG_ARGUMENTS
    assert answer("note", text="kept") == Returned(None)
    noted = rt.store.head()
    # The history and undo read the data as it is now: an undo is a write of its own too.
    history = answer("history", limit=1)
    assert isinstance(history, Returned) and history.value[0]["commit"] == noted
    undone = answer("revert", commit=noted)
    assert isinstance(undone, Returned) and undone.value["commit"] == rt.store.head() != noted
    assert not (rt.store.data_dir / "extra" / "notes.txt").exists()
    assert data(rt, "log.txt") == "start\none\n" and branches(rt) == []
    # Values given by position that reach it unnamed are refused, never dropped.
    head = rt.store.head()
    unnamed = rt.answer(OWNER, Call("app", "append", {}, 1, ("two",)))
    assert unnamed == Raised(
        WRONG_ARGUMENTS,
        "app.append got values by position that couldn't be named, so it wasn't called. "
        "app.append takes line: call it as app.append(line=...).",
    )
    denied = rt.answer(READER, Call("app", "append", {}, 1, ("two",)))
    assert isinstance(denied, Raised) and denied.kind == WRONG_ARGUMENTS
    assert denied.message.endswith("Call app.append with each argument named.")
    assert rt.store.head() == head
    rt.close()


# ---------------------------------------------------------------- In a transaction


def lines_in(rt: Runtime, transaction: str) -> list[str]:
    """The log's lines as the transaction sees them."""
    return rt.query_json(OWNER, "lines", {}, transaction)


def called(rt: Runtime, transaction: str) -> list[tuple[str, Any]]:
    """The calls a transaction holds: each one's action and arguments."""
    listed = rt.transaction_calls(OWNER, transaction)["calls"]
    return [(call["action"], call["arguments"]) for call in listed]


def test_a_program_in_a_transaction_makes_each_call_in_it(rt: Runtime) -> None:
    head = rt.store.head()
    transaction = rt.begin(OWNER)

    def program(app: Any, cliquet: Any) -> Any:
        app.append(line="one")
        app.append(line="two")
        return app.lines(), len(cliquet.history())

    done = execute(rt, program, transaction=transaction, remark="March", agent="Nightly")
    assert isinstance(done, Executed) and done.transaction == transaction
    # Its calls are the transaction's, and the program read them there.
    assert done.value == [["start", "one", "two"], 3]
    assert done.commit is None and done.files == ["log.txt"] and done.runs == 1
    assert done.calls == [
        {"action": "append", "arguments": {"line": "one"}},
        {"action": "append", "arguments": {"line": "two"}},
    ]
    assert done.version == rt.version(OWNER, transaction)
    assert rt.store.head() == head and data(rt) == "start\n" and branches(rt) == []
    assert called(rt, transaction) == [("append", {"line": "one"}), ("append", {"line": "two"})]
    (last, *_) = rt.history(OWNER, transaction=transaction)
    assert (last.action, last.remark, last.agent) == ("append", "March", "Nightly")
    assert last.transaction == transaction
    # The person reviewed it: it is kept as any transaction is.
    kept = rt.commit_transaction(OWNER, transaction)
    assert isinstance(kept, Committed) and len(kept.commits) == 2
    assert data(rt) == "start\none\ntwo\n"

    again = rt.begin(OWNER)
    assert isinstance(execute(rt, program, transaction=again), Executed)
    rt.rollback(OWNER, again)
    assert data(rt) == "start\none\ntwo\n"
    rt.close()


def test_a_read_only_program_reads_a_transaction(rt: Runtime) -> None:
    transaction = rt.begin(OWNER)
    rt.call(OWNER, "append", {"line": "one"}, transaction=transaction)

    def program(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        try:
            app.append(line="two")
        except Denied:
            listed = cliquet.transaction_calls(transaction=transaction)
            return app.lines(), [call["action"] for call in listed["calls"]]

    done = execute(rt, program, transaction=transaction, read_only=True)
    assert isinstance(done, Executed) and done.value == [["start", "one"], ["append"]]
    assert done.calls == [] and done.version == rt.version(OWNER, transaction)
    rt.close()


def test_a_program_that_stops_leaves_its_transaction_as_it_was(rt: Runtime) -> None:
    transaction = rt.begin(OWNER)
    rt.call(OWNER, "append", {"line": "before"}, transaction=transaction)
    version = rt.version(OWNER, transaction)

    def program(app: Any) -> None:
        app.append(line="one")
        app.append(line="")

    stopped = execute(rt, program, transaction=transaction)
    assert isinstance(stopped, NotKept) and stopped.failed.kind == REFUSED
    assert stopped.transaction == transaction and not stopped.stayed
    assert stopped.calls == [{"action": "append", "arguments": {"line": "one"}}]
    assert called(rt, transaction) == [("append", {"line": "before"})]
    assert lines_in(rt, transaction) == ["start", "before"]
    assert rt.version(OWNER, transaction) == version
    # So the same program, fixed, is sent again.
    assert isinstance(execute(rt, notes_two, transaction=transaction), Executed)
    assert called(rt, transaction)[1:] == [("note", {"text": "one"}), ("note", {"text": "two"})]

    # The app failing stops it too, and leaves the transaction as it was.
    def fails(app: Any) -> None:
        app.append(line="mine")
        app.append(line="boom")

    with pytest.raises(AppFailed, match="it went boom"):
        execute(rt, fails, transaction=transaction)
    assert len(called(rt, transaction)) == 3
    rt.close()


def notes_two(app: Any) -> None:
    app.note(text="one")
    app.note(text="two")


def test_a_call_made_meanwhile_in_the_transaction_keeps_the_program_s_calls(
    rt: Runtime,
) -> None:
    transaction = rt.begin(OWNER)

    def program(app: Any) -> None:
        app.append(line="mine")
        rt.call(OWNER, "append", {"line": "theirs"}, transaction=transaction)
        app.append(line="")

    stopped = execute(rt, program, transaction=transaction)
    assert isinstance(stopped, NotKept) and stopped.stayed
    assert [arguments for _, arguments in called(rt, transaction)] == [
        {"line": "mine"},
        {"line": "theirs"},
    ]
    rt.close()


def test_a_program_in_a_transaction_has_no_request_id_and_runs_on_its_version(
    rt: Runtime,
) -> None:
    transaction = rt.begin(OWNER)
    version = rt.version(OWNER, transaction)
    with pytest.raises(InvalidArguments, match="request_id can't be given"):
        execute(rt, notes_two, transaction=transaction, request_id="r-1")
    rt.call(OWNER, "append", {"line": "one"}, transaction=transaction)
    interpreter = FunctionInterpreter(notes_two)
    refused = rt.execute(
        OWNER,
        PROGRAM,
        interpreter,
        person="sam",
        transaction=transaction,
        if_unchanged_since=version,
    )
    assert refused == Refusal(message=CHANGED) and interpreter.runs == 0
    with pytest.raises(InvalidArguments, match="There is no transaction"):
        execute(rt, notes_two, transaction="t-0123456789abcdef")
    rt.close()


def test_a_program_lost_in_a_transaction_isn_t_run_again(rt: Runtime) -> None:
    transaction = rt.begin(OWNER)
    interpreter = LosesIt(notes_two, times=1)
    lost = rt.execute(OWNER, PROGRAM, interpreter, person="sam", transaction=transaction)
    assert isinstance(lost, NotKept) and lost.failed == runtime.LOST_RUN
    assert lost.transaction == transaction and not lost.stayed and len(lost.calls) == 2
    assert interpreter.runs == 1 and called(rt, transaction) == []

    # Another call came between its calls: they stay, and the answer says so.
    def program(app: Any) -> None:
        app.append(line="mine")
        rt.call(OWNER, "append", {"line": "theirs"}, transaction=transaction)
        app.append(line="mine again")

    interpreter = LosesIt(program, times=1)
    lost = rt.execute(OWNER, PROGRAM, interpreter, person="sam", transaction=transaction)
    assert isinstance(lost, NotKept) and lost.failed == runtime.LOST_RUN and lost.stayed
    assert len(called(rt, transaction)) == 3
    rt.close()


def test_a_program_begins_lists_and_commits_a_transaction(rt: Runtime) -> None:
    def begins(app: Any, cliquet: Any) -> Any:
        return cliquet.begin_transaction()

    begun = execute(rt, begins)
    assert isinstance(begun, Executed) and begun.acted == ("begin_transaction",)
    transaction, base = begun.value["transaction"], begun.value["data_version"]
    assert base == rt.store.head() and begun.commit is None and branches(rt) == []
    assert isinstance(execute(rt, notes_two, transaction=transaction), Executed)

    def commits(app: Any, cliquet: Any) -> Any:
        listed = cliquet.transaction_calls(transaction=transaction)
        kept = cliquet.commit_transaction(transaction=transaction)
        # From what acts at once on, it reads the data as it is.
        return len(listed["calls"]), kept, len(cliquet.history())

    done = execute(rt, commits)
    assert isinstance(done, Executed) and done.acted == ("commit_transaction",)
    count, kept, changes = done.value
    head = rt.store.head()
    assert count == 2 and kept["files"] == ["extra/notes.txt"] and len(kept["commits"]) == 2
    assert kept["data_version"] == head == done.version and done.commit is None
    assert changes == 3 and data(rt, "extra/notes.txt") == "two"

    def rolls_back(app: Any, cliquet: Any) -> Any:
        begun = cliquet.begin_transaction()
        cliquet.rollback_transaction(transaction=begun["transaction"])
        return begun["transaction"]

    done = execute(rt, rolls_back)
    assert isinstance(done, Executed)
    assert done.acted == ("begin_transaction", "rollback_transaction")
    with pytest.raises(InvalidArguments, match="was rolled back"):
        rt.transaction_calls(OWNER, done.value)
    rt.close()


def test_a_program_can_t_mix_its_own_change_with_what_acts_at_once(rt: Runtime) -> None:
    def changes_first(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        app.append(line="one")
        try:
            cliquet.begin_transaction()
        except Denied as denied:
            return str(denied)

    done = execute(rt, changes_first)
    assert isinstance(done, Executed) and done.commit is not None and not done.acted
    assert done.value.startswith("This program changed data, which is kept only when it ends")
    assert rt.transactions.any_open() is False

    def acts_first(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        begun = cliquet.begin_transaction()
        try:
            app.append(line="two")
        except Denied as denied:
            return str(denied), begun["transaction"]

    done = execute(rt, acts_first)
    assert isinstance(done, Executed) and done.commit is None
    told, transaction = done.value
    assert told.startswith("This program began, committed or rolled back a transaction")
    assert data(rt) == "start\none\n"

    def commits_its_own(app: Any, cliquet: Any, Denied: type[Exception]) -> Any:
        try:
            cliquet.commit_transaction(transaction=transaction)
        except Denied as denied:
            return str(denied)

    done = execute(rt, commits_its_own, transaction=transaction)
    assert isinstance(done, Executed)
    assert done.value.startswith(f"This program runs in transaction {transaction}")
    done = execute(rt, commits_its_own, read_only=True)
    assert isinstance(done, Executed) and done.value.startswith("This program runs read_only")
    assert rt.transaction_calls(OWNER, transaction)["calls"] == []

    # A begin refused, as when one is open already, takes no effect: the program goes on.
    def begins_again(app: Any, cliquet: Any) -> Any:
        try:
            cliquet.begin_transaction()
        except TypeError as error:
            app.append(line="three")
            return str(error)

    done = execute(rt, begins_again)
    assert isinstance(done, Executed) and done.commit is not None and not done.acted
    assert done.value.startswith("You have a transaction open in this app")
    rt.close()


def test_a_program_that_acted_isn_t_run_again(rt: Runtime) -> None:
    def begins(app: Any, cliquet: Any) -> Any:
        return cliquet.begin_transaction()

    interpreter = LosesIt(begins, times=1)
    lost = rt.execute(OWNER, PROGRAM, interpreter, person="sam")
    assert isinstance(lost, NotKept) and lost.failed == runtime.LOST_RUN
    assert lost.acted == ("begin_transaction",) and lost.calls == []
    assert interpreter.runs == 1 and branches(rt) == [] and rt.transactions.any_open()
    rt.close()


# ---------------------------------------------------------------- The app moves meanwhile


class Moves(FunctionInterpreter):
    """An interpreter during whose run, once the program made its calls, the app's repository
    goes to another address."""

    def __init__(self, function: FunctionType, rt: Runtime) -> None:
        super().__init__(function)
        self.folder = rt.store.root

    def run(self, person: str, program: Program, answer: Any) -> Ended:
        ended = super().run(person, program, answer)
        self.folder.rename(self.folder.with_name("moved"))
        return ended


def test_a_kept_program_is_answered_so_though_the_app_moves_before_its_cleanup(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    here, there = rt.store.root, rt.store.root.with_name("moved")
    real = GitStore.drop

    def drop(self: GitStore, ref: str) -> None:
        # The write lock was let go: a move that waited for it comes first.
        here.rename(there)
        real(self, ref)

    monkeypatch.setattr(GitStore, "drop", drop)
    done = execute(rt, notes_two)
    assert isinstance(done, Executed)
    assert done.commit == git(there, "rev-parse", "HEAD").strip()
    assert not here.exists()
    assert ["could not drop refs/app/programs/" in one.getMessage() for one in caplog.records] == [
        True
    ]


def test_a_cleanup_that_fails_never_replaces_a_kept_program_s_answer(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    def drop(self: GitStore, ref: str) -> None:
        raise GitFailed("git update-ref failed: the ref is locked")

    monkeypatch.setattr(GitStore, "drop", drop)
    done = execute(rt, notes_two)
    assert isinstance(done, Executed) and done.commit == rt.store.head()
    rt.close()


def test_a_program_in_a_transaction_says_what_stays_when_the_app_moves(rt: Runtime) -> None:
    transaction = rt.begin(OWNER)
    there = rt.store.root.with_name("moved")
    kept = rt.execute(OWNER, PROGRAM, Moves(notes_two, rt), person="sam", transaction=transaction)
    assert isinstance(kept, Executed) and kept.transaction == transaction
    assert kept.files == ["extra/notes.txt"] and len(kept.calls) == 2
    there.rename(rt.store.root)

    def stops(app: Any) -> None:
        app.append(line="one")
        app.append(line="")

    stopped = rt.execute(OWNER, PROGRAM, Moves(stops, rt), person="sam", transaction=transaction)
    assert isinstance(stopped, NotKept) and stopped.failed.kind == REFUSED and stopped.stayed
    there.rename(rt.store.root)
    assert len(called(rt, transaction)) == 3
    rt.close()


def test_a_program_that_acted_is_told_so_when_the_app_moves(rt: Runtime) -> None:
    def begins(app: Any, cliquet: Any) -> Any:
        return cliquet.begin_transaction()

    told = rt.execute(OWNER, PROGRAM, Moves(begins, rt), person="sam")
    assert isinstance(told, NotKept) and told.failed == runtime.GONE_RUN
    assert told.acted == ("begin_transaction",)


def test_a_program_stops_at_the_call_that_waited_while_the_app_moved(
    rt: Runtime, monkeypatch: pytest.MonkeyPatch
) -> None:
    here, real = rt.store.root, GitStore.write_lock
    caught: list[Exception] = []

    def write_lock(self: GitStore) -> AbstractContextManager[None]:
        # The move held it meanwhile.
        here.rename(here.with_name("moved"))
        return real(self)

    def begins(app: Any, cliquet: Any) -> None:
        monkeypatch.setattr(GitStore, "write_lock", write_lock)
        try:
            cliquet.begin_transaction()
        except Exception as error:
            caught.append(error)

    with pytest.raises(Gone, match="moved to another address or deleted meanwhile"):
        rt.execute(OWNER, PROGRAM, FunctionInterpreter(begins), person="sam")
    assert caught == []


def test_a_program_whose_app_moved_before_it_was_kept_is_told_it_changed_nothing(
    rt: Runtime,
) -> None:
    there = rt.store.root.with_name("moved")
    before = rt.store.head()
    with pytest.raises(Gone, match="moved to another address or deleted meanwhile"):
        rt.execute(OWNER, PROGRAM, Moves(notes_two, rt), person="sam")
    assert git(there, "rev-parse", "HEAD").strip() == before
    with pytest.raises(Gone, match="moved to another address or deleted meanwhile"):
        rt.query_json(OWNER, "lines", {})


# ---------------------------------------------------------------- File arguments


@dataclass
class Uploads:
    """References kept in memory, each with its upload, which counts what the runtime did."""

    files: dict[str, Counted]
    asked: list[tuple[str, str, str, str]] = field(default_factory=list)

    def ask(self, person: str, action: str, argument: str) -> Asked:
        raise AssertionError("a program never asks for a file")

    def upload(self, person: str, action: str, argument: str, reference: str) -> Upload:
        self.asked.append((person, action, argument, reference))
        return self.files[reference]


@pytest.fixture
def rows(tmp_path: Path) -> Iterator[Runtime]:
    found = make_app(tmp_path / "rows", FILES_APP.read_text(), {"rows.csv": "start,1\n"})
    yield found
    found.close()


def counts(upload: Counted) -> tuple[int, int, int]:
    return upload.takes, upload.uses, upload.releases


def test_a_file_argument_in_a_kept_program_is_used_up(rows: Runtime) -> None:
    upload = Counted()
    uploads = Uploads({"r-1": upload})

    def program(app: Any) -> Any:
        imported = app.import_rows(statement="r-1")
        return imported["rows"], app.listed()

    done = execute(rows, program, files=uploads)
    assert isinstance(done, Executed) and done.commit is not None
    assert done.value == [2, ["start,1", *CSV.splitlines()]]
    assert counts(upload) == (1, 1, 0)
    assert uploads.asked == [("sam", "import_rows", "statement", "r-1")]
    assert rows.history(OWNER)[0].calls == [
        {"action": "import_rows", "arguments": {"statement": "r-1"}}
    ]


def test_a_file_argument_in_a_program_that_fails_is_given_back(rows: Runtime) -> None:
    upload = Counted()

    def program(app: Any) -> None:
        app.import_rows(statement="r-1")
        app.import_rows(statement="r-1")
        raise ValueError("changed my mind")

    stopped = execute(rows, program, files=Uploads({"r-1": upload}))
    assert isinstance(stopped, NotKept) and stopped.failed.kind == "ValueError"
    # Taken once for the whole program: a call that takes it again gets the same.
    assert counts(upload) == (1, 0, 1)
    assert (rows.store.data_dir / "rows.csv").read_text() == "start,1\n"


def test_a_file_argument_survives_a_run_again(rows: Runtime) -> None:
    upload = Counted()
    interpreter: FunctionInterpreter

    def program(app: Any) -> None:
        app.import_rows(statement="r-1")
        if interpreter.runs == 1:
            theirs = {"statement": Given.of(b"theirs,2\n")}
            rows.call(OWNER, "maybe_import", {"statement": "r-0"}, inputs=theirs)
        app.listed()

    interpreter = FunctionInterpreter(program)
    uploads = Uploads({"r-1": upload})
    done = rows.execute(OWNER, PROGRAM, interpreter, person="sam", files=uploads)
    assert isinstance(done, Executed) and done.runs == 2 and done.commit is not None
    assert counts(upload) == (1, 1, 0)
    assert len(uploads.asked) == 1


def test_a_file_whose_call_keeps_nothing_is_given_back(rows: Runtime) -> None:
    refused, looked, kept = Counted(content=b"REFUSE"), Counted(), Counted()
    uploads = Uploads({"r-1": refused, "r-2": looked, "r-3": kept})

    def program(app: Any, Refused: type[Exception]) -> Any:
        try:
            app.import_rows(statement="r-1")
        except Refused as error:
            said = str(error)
        app.look(statement="r-2")
        app.maybe_import(statement="r-3")
        return said

    done = execute(rows, program, files=uploads)
    assert isinstance(done, Executed) and done.value == "The file asks to be refused."
    assert counts(refused) == (1, 0, 1) and counts(looked) == (1, 0, 1)
    assert counts(kept) == (1, 1, 0)


def test_a_file_argument_is_a_reference(rows: Runtime) -> None:
    upload = Counted(refused="There is no file r-9 for you.")

    def program(app: Any, Refused: type[Exception]) -> Any:
        said = []
        for statement in (12, "r-9"):
            try:
                app.import_rows(statement=statement)
            except (TypeError, Refused) as error:
                said.append(str(error))
        return said

    done = execute(rows, program, files=Uploads({"r-9": upload}))
    assert isinstance(done, Executed)
    assert done.value == [
        "statement must be the reference ask_for_file gave, a string: never the file's contents.",
        "There is no file r-9 for you.",
    ]
    nowhere = execute(rows, program)
    assert isinstance(nowhere, Executed) and nowhere.value[1] == runtime.NO_FILES


def test_a_file_argument_in_a_transaction_is_used_up_once_the_program_ends(
    rows: Runtime,
) -> None:
    transaction = rows.begin(OWNER)
    kept, given_back = Counted(), Counted()
    uploads = Uploads({"r-1": kept, "r-2": given_back})

    def imports(app: Any) -> None:
        app.import_rows(statement="r-1")

    assert isinstance(execute(rows, imports, transaction=transaction, files=uploads), Executed)
    assert counts(kept) == (1, 1, 0)

    def fails(app: Any) -> None:
        app.import_rows(statement="r-2")
        raise ValueError("stop")

    assert isinstance(execute(rows, fails, transaction=transaction, files=uploads), NotKept)
    assert counts(given_back) == (1, 0, 1)
    assert [call["action"] for call in rows.transaction_calls(OWNER, transaction)["calls"]] == [
        "import_rows"
    ]
