"""An app's endpoint runs a program over the app's functions with `app_execute`: what it takes,
what it says of itself, and what it answers. The programs are Python functions, run by
`FunctionInterpreter`; the server's tests run real ones in a sandbox."""

from pathlib import Path
from types import FunctionType
from typing import Any

import mcp_types as types
import pytest
from test_runtime import LOG_APP, OWNER, READER, make_app

from cliquet.execution import Ended, Lost, Program
from cliquet.function_interpreter import FunctionInterpreter
from cliquet.limits import MAX_QUERY_ANSWER
from cliquet.mcp_server import AppServer
from cliquet.programs import ABOUT, LIMITS
from cliquet.runtime import EVERYONE, Runtime
from cliquet.tools import EXECUTE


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


def test_app_execute_is_listed_with_the_role_s_functions_only_with_an_interpreter(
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
        "app_request_id",
        "app_remark",
        "app_if_unchanged_since",
    ]
    reader = {tool.name: tool for tool in served(rt, notes, READER).tools}[EXECUTE]
    assert reader.description is not None and "app.note(" not in reader.description
    # A role that only reads has no change to name or retry.
    assert list(reader.input_schema["properties"]) == ["code", "read_only"]
    assert f"run one short Python program with `{EXECUTE}`" in (
        served(rt, notes).server.instructions or ""
    )


def test_a_program_answers_its_value_version_and_commit(rt: Runtime) -> None:
    answer = served(rt, notes).call(EXECUTE, {"code": "the function", "app_remark": "two notes"})
    assert not answer.is_error, text(answer)
    head = rt.store.head()
    assert answer.structured_content == {"result": 1, "app_data_version": head, "commit": head}
    assert text(answer) == f'{{"result":1,"app_data_version":"{head}","commit":"{head}"}}'
    (entry, *_) = rt.history(OWNER, 1)
    assert (entry.action, entry.remark) == (EXECUTE, "two notes")


@pytest.mark.parametrize(
    ("arguments", "said"),
    [
        ({}, f"{EXECUTE} takes the program as `code`, its Python text."),
        ({"code": "  "}, f"{EXECUTE} takes the program as `code`, its Python text."),
        ({"code": "x", "read_only": "yes"}, "read_only must be true or false."),
        ({"code": "x", "app_transaction": "t-1"}, "A program can't run in a transaction yet"),
        ({"code": "x", "room": "oak"}, f"{EXECUTE} doesn't take room. It takes code, read_only"),
        ({"code": "x", "app_request_id": "a b"}, "app_request_id must be 1 to 200 letters"),
    ],
)
def test_wrong_arguments_say_what_it_takes(
    rt: Runtime, arguments: dict[str, Any], said: str
) -> None:
    head = rt.store.head()
    answer = served(rt, notes).call(EXECUTE, arguments)
    assert answer.is_error and said in text(answer)
    assert rt.store.head() == head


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


def test_an_answer_too_large_keeps_the_change_and_says_so(rt: Runtime) -> None:
    def program(app: Any) -> Any:
        app.note(text="one")
        return "x" * MAX_QUERY_ANSWER

    answer = served(rt, program).call(EXECUTE, {"code": "the function"})
    assert not answer.is_error
    assert answer.structured_content == {
        "result": None,
        "app_data_version": rt.store.head(),
        "commit": rt.store.head(),
    }
    assert "so it wasn't sent" in answer.content[1].model_dump()["text"]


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
    (namespace,) = program.namespaces
    assert namespace.name == "app" and namespace.stubs is not None
