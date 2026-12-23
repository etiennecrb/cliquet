"""An app's endpoint runs a program over the app's functions with `execute`: what it takes,
what it says of itself, and what it answers. The programs are Python functions, run by
`FunctionInterpreter`; the server's tests run real ones in a sandbox."""

from pathlib import Path
from types import FunctionType
from typing import Any

import mcp_types as types
import pytest
from test_file_arguments import CSV, FILES_APP, MARKER, Store
from test_runtime import LOG_APP, OWNER, READER, make_app

from cliquet import programs
from cliquet.execution import Ended, Lost, Program
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.interpreter import MontyInterpreter
from cliquet.limits import MAX_QUERY_ANSWER
from cliquet.mcp_server import AppServer, Hosting
from cliquet.programs import ABOUT, LIMITS
from cliquet.runtime import EVERYONE, Executed, Runtime
from cliquet.tools import ASK_FOR_FILE, EXECUTE


@pytest.fixture
def rt(tmp_path: Path) -> Runtime:
    return make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"}, owner=EVERYONE)


def served(rt: Runtime, function: FunctionType, caller: Any = OWNER) -> AppServer:
    """The app's endpoint for `caller`, whose programs run `function`."""
    return AppServer(rt, caller, interpreter=FunctionInterpreter(function))


def text(answer: types.CallToolResult) -> str:
    (first, *_) = answer.content
    assert isinstance(first, types.TextContent)
    return first.text


def notes(app: Any) -> Any:
    app.note(text="one")
    app.note(text="two")
    return len(app.lines())


def test_execute_is_listed_with_the_role_s_functions_only_with_an_interpreter(
    rt: Runtime,
) -> None:
    assert EXECUTE not in {tool.name for tool in AppServer(rt, OWNER).tools}
    owner = {tool.name: tool for tool in served(rt, notes).tools}[EXECUTE]
    assert owner.annotations is not None and owner.annotations.destructive_hint
    assert owner.description is not None and ABOUT in owner.description
    assert "app.note(text: str)" in owner.description
    assert list(owner.input_schema["properties"]) == [
        "code",
        "read_only",
        "request_id",
        "remark",
        "if_unchanged_since",
        "transaction",
    ]
    reader = {tool.name: tool for tool in served(rt, notes, READER).tools}[EXECUTE]
    assert reader.description is not None and "app.note(" not in reader.description
    # A role that only reads has no change to name or retry.
    assert list(reader.input_schema["properties"]) == ["code", "read_only"]
    assert f"Use the app with `{EXECUTE}`: one short Python program" in (
        served(rt, notes).server.instructions or ""
    )
    # With the views, it is all an agent sees: the app's functions are no tools of their own.
    assert {tool.name for tool in served(rt, notes).tools} <= {EXECUTE, "screen_call"} | {
        view["name"] for view in rt.manifest["views"]
    }


def test_a_program_answers_its_value_version_and_commit(rt: Runtime) -> None:
    answer = served(rt, notes).call(EXECUTE, {"code": "the function", "remark": "two notes"})
    assert not answer.is_error, text(answer)
    head = rt.store.head()
    assert answer.structured_content == {"result": 1, "data_version": head, "commit": head}
    assert text(answer) == f'{{"result":1,"data_version":"{head}","commit":"{head}"}}'
    (entry, *_) = rt.history(OWNER, 1)
    assert (entry.action, entry.remark) == ("app_execute", "two notes")


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({}, f"{EXECUTE} takes the program as `code`, its Python text."),
        ({"code": "  "}, f"{EXECUTE} takes the program as `code`, its Python text."),
        ({"code": "x", "read_only": "yes"}, "read_only must be true or false."),
        ({"code": "x", "transaction": 7}, "transaction must be the id"),
        ({"code": "x", "transaction": "t-1"}, "There is no transaction 't-1'."),
        (
            {"code": "x", "transaction": "t-0123456789abcdef", "request_id": "r-1"},
            "request_id can't be given with transaction",
        ),
        ({"code": "x", "room": "oak"}, f"{EXECUTE} doesn't take room. It takes code, read_only"),
        ({"code": "x", "request_id": "a b"}, "request_id must be 1 to 200 letters"),
    ],
)
def test_wrong_arguments_say_what_it_takes(
    rt: Runtime, arguments: dict[str, Any], said: str
) -> None:
    head = rt.store.head()
    answer = served(rt, notes).call(EXECUTE, arguments)
    assert answer.is_error and said in text(answer)
    assert rt.store.head() == head


def test_a_test_s_program_gives_arguments_by_position_as_a_real_one_does(rt: Runtime) -> None:
    def program(app: Any, cliquet: Any) -> Any:
        app.note("one")
        return len(cliquet.history(1))

    answer = served(rt, program).call(EXECUTE, {"code": "the function", "remark": "a note"})
    assert not answer.is_error, text(answer)
    (entry, *_) = rt.history(OWNER, 1)
    assert entry.calls == [{"action": "note", "arguments": {"text": "one"}}]

    def twice(app: Any) -> Any:
        app.note("one", text="two")

    answer = served(rt, twice).call(EXECUTE, {"code": "the function"})
    assert answer.is_error
    assert "TypeError: app.note got text both by position and by name. app.note takes " in (
        text(answer)
    )


def test_a_program_not_kept_says_what_raised_and_where(rt: Runtime) -> None:
    def program(app: Any) -> Any:
        app.note(text="one")
        app.append(line="")

    head = rt.store.head()
    answer = served(rt, program).call(EXECUTE, {"code": "the function"})
    assert answer.is_error
    assert text(answer) == (
        "The program stopped with Refused: Empty line.\n"
        'At line 3: app.append(line="").\n'
        "Raised by app.append, called at line 3.\n"
        "Nothing was kept, not even the 1 action call it made before: fix the program, then "
        "send it again."
    )
    assert rt.store.head() == head


def test_what_a_program_prints_follows_its_answer_in_text_only(rt: Runtime) -> None:
    # A real program, which Monty runs in this process.
    server = AppServer(rt, OWNER, interpreter=MontyInterpreter())
    code = 'print("noting")\napp.note(text="one")\nprint(len(app.lines()), "line")\n1'
    answer = server.call(EXECUTE, {"code": code})
    assert not answer.is_error, text(answer)
    head = rt.store.head()
    assert answer.structured_content == {"result": 1, "data_version": head, "commit": head}
    texts = [block.text for block in answer.content if isinstance(block, types.TextContent)]
    assert len(texts) == 3 and texts[2] == "Printed:\nnoting\n1 line\n"
    # Also when it fails, and keeps nothing.
    answer = server.call(EXECUTE, {"code": 'print("appending")\napp.append(line="")'})
    assert answer.is_error and answer.structured_content is None
    (said, printed) = [
        block.text for block in answer.content if isinstance(block, types.TextContent)
    ]
    assert said.startswith("The program stopped with Refused: Empty line.")
    assert printed == "Printed:\nappending\n"
    assert rt.store.head() == head
    # A program that prints nothing has no such block.
    assert len(server.call(EXECUTE, {"code": "1"}).content) == 2


def test_an_answer_too_large_keeps_the_change_and_says_so(rt: Runtime) -> None:
    def program(app: Any) -> Any:
        app.note(text="one")
        return "x" * MAX_QUERY_ANSWER

    answer = served(rt, program).call(EXECUTE, {"code": "the function"})
    assert not answer.is_error
    assert answer.structured_content == {
        "result": None,
        "data_version": rt.store.head(),
        "commit": rt.store.head(),
    }
    assert "so it wasn't sent" in answer.content[1].model_dump()["text"]


class LosesAfter(FunctionInterpreter):
    """An interpreter whose sandbox loses the program once it made its calls."""

    def run(self, person: str, program: Program, answer: Any) -> Ended:
        super().run(person, program, answer)
        raise Lost("the sandbox restarted")


def test_a_lost_program_says_what_stays(rt: Runtime) -> None:
    def begins(app: Any, cliquet: Any) -> Any:
        return cliquet.begin_transaction()

    lost = AppServer(rt, OWNER, interpreter=LosesAfter(begins)).call(EXECUTE, {"code": "x"})
    assert lost.is_error and text(lost) == (
        "The sandbox lost the program while it ran, as when it restarts.\n"
        "begin_transaction took effect as it ran, and stays. Nothing else was "
        "kept: see what took effect before you send it again."
    )
    (transaction,) = [record.id for record in rt.transactions.records.every()]

    def interleaved(app: Any) -> None:
        app.append(line="mine")
        rt.call(OWNER, "append", {"line": "theirs"}, transaction=transaction)

    server = AppServer(rt, OWNER, interpreter=LosesAfter(interleaved))
    lost = server.call(EXECUTE, {"code": "x", "transaction": transaction})
    assert lost.is_error and text(lost).endswith(
        f"The 1 action call it made stays in transaction {transaction}, where another call came "
        "meanwhile: see them with `cliquet.transaction_calls(...)` before you send it again."
    )
    lost = AppServer(rt, OWNER, interpreter=LosesAfter(notes)).call(
        EXECUTE, {"code": "x", "transaction": transaction}
    )
    assert lost.is_error and text(lost).endswith(
        f"Nothing was kept: transaction {transaction} is as it was before the program, without "
        "the 2 action calls it made. Send it again."
    )


class Losing:
    """An interpreter whose sandbox loses every program."""

    def run(self, person: str, program: Program, answer: Any) -> Ended:
        raise Lost("lost")


def test_a_program_the_sandbox_keeps_losing_says_to_send_it_again(rt: Runtime) -> None:
    server = AppServer(rt, OWNER, interpreter=Losing())
    answer = server.call(EXECUTE, {"code": "1"})
    assert answer.is_error
    assert text(answer) == (
        "Not done: the sandbox lost the program each time it ran, so nothing was kept. Send it "
        "again in a minute."
    )


def test_a_program_runs_in_its_person_s_sandbox_with_its_limits(rt: Runtime) -> None:
    seen: list[tuple[str, Program]] = []

    class Watching:
        def run(self, person: str, program: Program, answer: Any) -> Ended:
            seen.append((person, program))
            return FunctionInterpreter(notes).run(person, program, answer)

    AppServer(rt, OWNER, interpreter=Watching(), person="sam-login").call(
        EXECUTE, {"code": "len(app.lines())"}
    )
    ((person, program),) = seen
    assert (person, program.code, program.limits) == ("sam-login", "len(app.lines())", LIMITS)
    app, cliquet = program.namespaces
    assert (app.name, cliquet.name) == ("app", "cliquet")
    assert app.stubs is not None and cliquet.stubs is not None


def test_a_program_in_a_transaction_says_its_calls_wait_there(rt: Runtime) -> None:
    server = served(rt, notes)
    begun = server.call_built_in("begin_transaction", {}).structured_content
    assert begun is not None
    transaction = begun["transaction"]
    answer = server.call(EXECUTE, {"code": "the function", "transaction": transaction})
    assert not answer.is_error, text(answer)
    version = rt.version(OWNER, transaction)
    assert answer.structured_content == {
        "result": 1,
        "data_version": version,
        "commit": None,
    }
    said = answer.content[1].model_dump()["text"]
    assert said == (
        f"Made 2 action calls in transaction {transaction}, changing extra/notes.txt: they are "
        "kept only once the transaction is committed, and `cliquet.transaction_calls(...)` lists "
        f"them. It left the transaction's data at data_version {version}."
    )

    def stops(app: Any) -> None:
        app.note(text="three")
        app.append(line="")

    stopped = served(rt, stops).call(EXECUTE, {"code": "x", "transaction": transaction})
    assert stopped.is_error and text(stopped).endswith(
        f"Nothing was kept: transaction {transaction} is as it was before the program, without "
        "the 1 action call it made. Fix the program, then send it again."
    )
    # A role that only reads has no transaction to name.
    reader = served(rt, notes, READER).call(EXECUTE, {"code": "x", "transaction": "t-1"})
    assert reader.is_error and "execute doesn't take transaction" in text(reader)


def test_a_program_that_commits_a_transaction_says_it_took_effect(rt: Runtime) -> None:
    transaction = rt.begin(OWNER)
    rt.call(OWNER, "append", {"line": "one"}, transaction=transaction)

    def commits(app: Any, cliquet: Any) -> Any:
        return cliquet.commit_transaction(transaction=transaction)["files"]

    answer = served(rt, commits).call(EXECUTE, {"code": "the function"})
    assert not answer.is_error, text(answer)
    head = rt.store.head()
    assert answer.structured_content == {
        "result": ["log.txt"],
        "data_version": head,
        "commit": None,
    }
    assert answer.content[1].model_dump()["text"] == (
        "commit_transaction took effect as the program ran. It changed no data of its own, "
        f"and left the data at data_version {head}."
    )


def test_a_program_that_commits_no_transaction_says_nothing_was_kept(rt: Runtime) -> None:
    transaction = rt.begin(OWNER)
    rt.rollback(OWNER, transaction)

    def commits(app: Any, cliquet: Any) -> Any:
        return cliquet.commit_transaction(transaction=transaction)

    answer = served(rt, commits).call(EXECUTE, {"code": "the function"})
    assert answer.is_error and "was rolled back" in text(answer)
    assert text(answer).endswith("Nothing was kept: fix the program, then send it again.")


def test_a_program_passes_the_reference_app_ask_for_file_gave(tmp_path: Path) -> None:
    rows = make_app(tmp_path / "rows", FILES_APP.read_text(), {"rows.csv": "start,1\n"})
    store = Store()

    def program(app: Any) -> Any:
        return app.import_rows(statement="r-1")["rows"]

    server = AppServer(
        rows, OWNER, interpreter=FunctionInterpreter(program), hosting=Hosting(files=store)
    )
    asked = server.call(ASK_FOR_FILE, {"action": "import_rows"}).structured_content
    assert asked is not None and asked["reference"] == "r-1"
    store.receive("r-1", CSV.encode())
    answer = server.call(EXECUTE, {"code": "the function"})
    assert not answer.is_error, text(answer)
    assert answer.structured_content is not None and answer.structured_content["result"] == 2
    assert MARKER not in text(answer) and store.used == {"r-1"}
    again = server.call(EXECUTE, {"code": "the function"})
    assert again.is_error and "There is no file r-1 for you." in text(again)
    rows.close()


def test_a_program_run_again_says_its_prints_are_its_last_run_s() -> None:
    again = Executed(1, "c", ["log.txt"], [], "c", runs=2, printed="moved b1\n")
    said = programs.answer(again, read_only=False)
    assert said.text.endswith(
        "It ran 2 times, as the data changed while it ran. What it printed is its last run's."
    )
    assert said.texts()[1] == "Printed:\nmoved b1\n"
    once = programs.answer(Executed(1, "c", ["log.txt"], [], "c", runs=2), read_only=False)
    assert "last run" not in once.text
