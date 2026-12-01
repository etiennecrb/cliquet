"""A program's run in the runtime: one change kept whole, or nothing, run again when the data
moved. The programs are Python functions, run by `FunctionInterpreter`."""

import threading
from pathlib import Path
from types import FunctionType
from typing import Any

import pytest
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

# The code is the function's: the interpreter runs it whatever `code` says.
PROGRAM = Program("the function", (Namespace("app", None),), Limits(10, 10**8, 100))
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
        assert not rt._write_lock.locked()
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
    def program(app: Any) -> Any:
        said = {}
        for name, call in {
            "wrong": lambda: app.append(lin="x"),
            "unknown": lambda: app.nothing(),
            "theirs": lambda: app.append(line="x", app_remark="why"),
            "transaction": lambda: app.lines(app_transaction="t-0123456789abcdef"),
            "begin": lambda: app.app_begin_transaction(),
            "file": lambda: app.app_ask_for_file(action="append"),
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
    assert said["theirs"].startswith("app_remark can't be given to append")
    assert said["transaction"].startswith("A program can't use transactions yet")
    assert said["begin"].startswith("A program can't use transactions yet")
    assert said["file"].startswith("A program can't pass files yet")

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

    monkeypatch.setattr(rt, "_locked", no_lock)

    def program(app: Any, Denied: type[Exception]) -> Any:
        try:
            app.append(line="one")
        except Denied as denied:
            return str(denied), app.lines(), len(app.app_history())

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
        assert not rt._write_lock.locked()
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
    with pytest.raises(InvalidArguments, match="app_request_id must be"):
        execute(rt, program, request_id="no spaces allowed")
    rt.close()


def test_a_program_that_changes_nothing_keeps_nothing(rt: Runtime) -> None:
    head = rt.store.head()

    def reads(app: Any) -> Any:
        return app.line(number=1)

    done = execute(rt, reads)
    assert isinstance(done, Executed) and done.value == "start"
    assert done.commit is None and done.version == head

    def undoes(app: Any) -> None:
        app.note(text="one")
        (change, *_) = app.app_history(limit=1)
        app.app_revert(commit=change["commit"])

    done = execute(rt, undoes)
    assert isinstance(done, Executed) and done.commit is None and done.files == []
    assert rt.store.head() == head and branches(rt) == []
    rt.close()


def test_the_history_tools_see_the_program_s_branch(rt: Runtime) -> None:
    start = data_version(rt.store.head())

    def program(app: Any) -> Any:
        app.append(line="one")
        app.note(text="a note")
        (noted, appended, *_) = app.app_history()
        undone = app.app_revert(commit=noted["commit"])
        since = app.app_changes_since(query="lines", since=start)
        return (
            appended["action"],
            sorted(undone),
            undone["files"],
            undone["commit"] is not None,
            since["added"],
            since["removed"],
            [since["then"], since["now"]],
        )

    done = execute(rt, program)
    assert isinstance(done, Executed)
    # The versions it answers outlive the run: its own commits are never kept.
    assert done.value == [
        "append",
        ["commit", "files"],
        ["extra/notes.txt"],
        True,
        ["one"],
        [],
        [start, start],
    ]
    assert data(rt) == "start\none\n" and done.files == ["log.txt"]
    assert [call["action"] for call in done.calls] == ["append", "note", "app_revert"]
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


def test_a_program_can_t_pass_a_file_yet(tmp_path: Path) -> None:
    source = FILES_APP.read_text()
    rt = make_app(tmp_path / "rows", source, {"rows.csv": "start,1\n"}, owner=EVERYONE)

    def program(app: Any) -> Any:
        try:
            app.maybe_import(statement="f-0123")
        except TypeError as error:
            return str(error), app.maybe_import()

    done = execute(rt, program)
    assert isinstance(done, Executed)
    told, counted = done.value
    assert told.startswith("maybe_import takes a file as statement, which a program can't")
    assert counted == 1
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
    assert rt._undo_roles(rt.history(READER)[0]) == ["owner", "reader"]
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


def test_app_history_lists_a_kept_program_s_calls(rt: Runtime) -> None:
    def program(app: Any) -> None:
        app.append(line="one")

    done = execute(rt, program)
    assert isinstance(done, Executed)
    server = AppServer(rt, OWNER)
    answer = server.call("app_history", {"limit": 2}).structured_content
    assert answer is not None
    kept, start = answer["changes"]
    assert (kept["action"], kept["commit"]) == ("app_execute", done.commit)
    assert kept["calls"] == [{"action": "append", "arguments": {"line": "one"}}]
    assert start["calls"] is None
    rt.close()


def test_an_answer_too_large_can_be_caught(rt: Runtime, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setattr(runtime, "MAX_QUERY_ANSWER", 20)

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
        return rt.answer(caller, Call("app", function, arguments, 1))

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
    history = answer("app_history", limit=1)
    assert isinstance(history, Returned) and history.value[0]["commit"] == noted
    undone = answer("app_revert", commit=noted)
    assert isinstance(undone, Returned) and undone.value["commit"] == rt.store.head() != noted
    assert not (rt.store.data_dir / "extra" / "notes.txt").exists()
    assert data(rt, "log.txt") == "start\none\n" and branches(rt) == []
    rt.close()
