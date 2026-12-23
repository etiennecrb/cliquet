"""The text of an app's functions: the stubs a program is type-checked against, the table the
server routes its calls by, and the text its agent reads, for each role."""

import json
import re
import shutil
import subprocess
import sys
import tempfile
from collections.abc import Iterator
from pathlib import Path
from typing import Any

import pytest
from conftest import APPS, EXAMPLES, WriteApp, module_name
from pydantic_monty import Monty, MontyTypingError

from cliquet.commits import Entry
from cliquet.execution import (
    ALIASES,
    Call,
    Finished,
    Limits,
    Program,
    Returned,
    by_position,
    signatures,
)
from cliquet.functions import NAME, app_functions
from cliquet.interpreter import MontyInterpreter
from cliquet.manifest import build_manifest
from cliquet.roles import access
from cliquet.runtime import history_entry
from cliquet.scaffold import local_sdk, set_sdk_source
from cliquet.tools import BUILT_IN, CHANGES_SINCE, CLIQUET

# Every example agents read, and every app the tests run, with the roles each has. The ledger
# needs its own libraries: its manifest comes from its own environment.
APPS_AND_ROLES = {
    "meeting-rooms": ["admin", "member"],
    "environments": ["admin", "editor", "reader"],
    "ledger": ["owner", "reader"],
    "stock": ["owner", "staff"],
}
FOLDERS = {
    "meeting-rooms": EXAMPLES / "meeting-rooms",
    "environments": EXAMPLES / "environments",
    "ledger": EXAMPLES / "ledger",
    "stock": APPS / "stock",
}
# How long the text of each app's functions may be for its largest role, in characters: a
# tool's description and describe_app give it whole.
BUDGETS = {"meeting-rooms": 11_000, "environments": 15_000, "ledger": 22_500, "stock": 9_000}
_MANIFESTS: dict[str, dict[str, Any]] = {}


def manifest(app: str) -> dict[str, Any]:
    """The manifest of one of `FOLDERS`, made once, then as the server keeps it: as JSON."""
    if app not in _MANIFESTS:
        folder = FOLDERS[app]
        if app == "ledger":
            made = _manifest_in_its_environment(folder)
        else:
            made = json.dumps(build_manifest(folder / "app.py", f"cliquet_test_functions_{app}"))
        _MANIFESTS[app] = json.loads(made)
    return _MANIFESTS[app]


def _manifest_in_its_environment(folder: Path) -> str:
    """The manifest of an app that needs its own libraries, made in its environment from a
    copy: uv may write the app's lock, which the repository's must stay as it is."""
    with tempfile.TemporaryDirectory() as temporary:
        copy = Path(temporary)
        source = (folder / "app.py").read_text()
        (copy / "app.py").write_text(set_sdk_source(source, local_sdk()))
        shutil.copy(folder / "app.py.lock", copy / "app.py.lock")
        return subprocess.run(
            [sys.executable, "-m", "cliquet.cli", "manifest", str(copy)],
            capture_output=True,
            text=True,
            check=True,
        ).stdout


def each_role() -> list[Any]:
    """Each app and role, the ledger's marked slow: its environment is built first."""
    return [
        pytest.param(app, role, id=f"{app}-{role}", marks=_marks(app))
        for app, roles in APPS_AND_ROLES.items()
        for role in roles
    ]


def each_app() -> list[Any]:
    """Each app, the ledger's marked slow."""
    return [pytest.param(app, marks=_marks(app)) for app in APPS_AND_ROLES]


def _marks(app: str) -> list[pytest.MarkDecorator]:
    return [pytest.mark.slow] if app == "ledger" else []


@pytest.fixture(scope="module")
def monty() -> Iterator[Monty]:
    with Monty() as pool:
        yield pool


def prelude(stubs: str) -> str:
    """The stubs as the interpreter binds them: with the names every program has for the
    exceptions a call raises."""
    aliases = "".join(f"{alias} = {kind}\n" for alias, kind in ALIASES.items())
    return aliases + stubs


def type_errors(monty: Monty, stubs: str, code: str) -> str | None:
    """What Monty's type checker finds wrong with `code` against `stubs`, or None when it
    passes: the program then waits at its first call."""
    with monty.checkout(
        type_check=True, type_check_stubs=prelude(stubs), type_check_format="concise"
    ) as session:
        try:
            session.feed_start(code)
        except MontyTypingError as error:
            return error.display()
    return None


def ty_check(tmp_path: Path, stubs: str) -> None:
    """Check the stubs themselves with ty, as a stub file: Monty's checker says nothing of a
    stub it can't read, and takes what it can't as Any."""
    path = tmp_path / "app_stubs.pyi"
    path.write_text(prelude(stubs))
    checked = subprocess.run(
        [sys.executable, "-m", "ty", "check", "--python-version", "3.14", str(path)],
        capture_output=True,
        text=True,
        cwd=tmp_path,
    )
    assert checked.returncode == 0, checked.stdout + checked.stderr


def sample(schema: Any, root: dict[str, Any]) -> str:
    """A value that fits `schema`, as Python writes it: every key of an object, so each type
    a function takes is checked."""
    if not isinstance(schema, dict):
        return "None"
    if "$ref" in schema:
        return sample(root["$defs"][schema["$ref"].rsplit("/", 1)[1]], root)
    if "const" in schema:
        return json.dumps(schema["const"])
    if "enum" in schema:
        return json.dumps(schema["enum"][0])
    if "anyOf" in schema:
        options = [one for one in schema["anyOf"] if one != {"type": "null"}]
        return sample(options[0], root)
    match schema.get("type"):
        case "string":
            return '"x"'
        case "integer":
            return "1"
        case "number":
            return "1.5"
        case "boolean":
            return "True"
        case "array":
            return f"[{sample(schema.get('items'), root)}]"
        case "object":
            keys = schema.get("properties", {})
            return "{" + ", ".join(f'"{k}": {sample(v, root)}' for k, v in keys.items()) + "}"
    return "None"


def calls(app: str, role: str) -> str:
    """A program that calls each of the role's functions with every argument it takes: none of
    these apps names one like a Python keyword."""
    functions = app_functions(manifest(app), role)
    lines = []
    for on, table in ((NAME, functions.functions), (CLIQUET, functions.built_ins)):
        for name, function in table.items():
            schema = function.arguments
            properties = schema.get("properties", {})
            given = {key: sample(sub, schema) for key, sub in properties.items()}
            arguments = ", ".join(f"{k}={v}" for k, v in given.items())
            lines.append(f"{on}_{name}_answer = {on}.{name}({arguments})")
    return "\n".join(lines)


# The stubs and the table, for each app and role.


@pytest.mark.parametrize(("app", "role"), each_role())
def test_stubs_check_and_take_every_call_the_schemas_allow(
    app: str, role: str, monty: Monty, tmp_path: Path
) -> None:
    stubs = app_functions(manifest(app), role).stubs
    assert stubs is not None
    ty_check(tmp_path, stubs)
    assert type_errors(monty, stubs, calls(app, role)) is None


@pytest.mark.parametrize(("app", "role"), each_role())
def test_a_call_gives_arguments_by_position_in_the_order_the_text_shows(
    app: str, role: str
) -> None:
    functions = app_functions(manifest(app), role)
    known = signatures(functions.namespaces)
    lines = functions.text.splitlines()
    for on, table in ((NAME, functions.functions), (CLIQUET, functions.built_ins)):
        for name, function in table.items():
            signature = known[f"{on}.{name}"]
            declared = tuple(function.arguments.get("properties", {}))
            # In the order declared: by position up to the first required one after an
            # optional one, then by name only.
            assert (*signature.parameters, *signature.keywords) == declared
            assert set(signature.required) == set(function.arguments.get("required", []))
            required = [one in signature.required for one in declared]
            assert len(signature.parameters) == by_position(required)
            # As the text shows the call, with its `*`.
            line = next(one for one in lines if one.startswith(f"{on}.{name}("))
            shown = [line.index(f"{one}: ") for one in declared]
            assert shown == sorted(shown), line
            assert ("*, " in line) == bool(signature.keywords), line
    if CHANGES_SINCE in functions.built_ins:
        assert known[f"{CLIQUET}.{CHANGES_SINCE}"].parameters == ("query", "arguments")
        assert "arguments: dict[str, Any] = {}, *, since: str)" in functions.text


@pytest.mark.parametrize(("app", "role"), each_role())
def test_stubs_refuse_what_the_app_does_not_take(app: str, role: str, monty: Monty) -> None:
    functions = app_functions(manifest(app), role)
    stubs = functions.stubs
    assert stubs is not None
    # A function the app hasn't, or a role without it doesn't have.
    everything = {spec["name"] for kind in ("actions", "queries") for spec in manifest(app)[kind]}
    for name in ["nope", *sorted(everything - set(functions.functions))]:
        found = type_errors(monty, stubs, f"{NAME}.{name}()")
        assert found is not None and "unresolved-attribute" in found, name
    # More positional arguments than it takes, and a key no change has.
    assert type_errors(monty, stubs, "cliquet.history(5)") is None
    too_many = type_errors(monty, stubs, 'cliquet.history(5, "abc", 1)') or ""
    assert "too-many-positional-arguments" in too_many
    unknown = type_errors(monty, stubs, 'cliquet.history()[0]["nope"]')
    assert unknown is not None and "invalid-key" in unknown
    # A number for each text argument.
    for name, function in functions.functions.items():
        properties = function.arguments.get("properties", {})
        text = next((k for k, v in properties.items() if v.get("type") == "string"), None)
        if text is not None:
            found = type_errors(monty, stubs, f'{NAME}.{name}(**{{"{text}": 1}})')
            assert found is not None and "invalid-argument-type" in found, name


@pytest.mark.parametrize(("app", "role"), each_role())
def test_the_table_is_the_roles_functions(app: str, role: str) -> None:
    made = manifest(app)
    functions = app_functions(made, role)
    usable = access(made, role)
    expected = {
        **{name: ("action", spec["input_schema"]) for name, spec in usable.actions.items()},
        **{name: ("query", spec["input_schema"]) for name, spec in usable.queries.items()},
    }
    built_ins = {}
    for name in ("history", "changes_since", "revert"):
        if BUILT_IN[name].gets(usable):
            schema = BUILT_IN[name].schema(usable)
            kept = {k: v for k, v in schema["properties"].items() if k != "transaction"}
            kept = {k: v for k, v in kept.items() if k not in ("request_id", "remark")}
            built_ins[name] = ("builtin", {**schema, "properties": kept})
    # A transaction's own functions take it as theirs.
    if usable.writes:
        built_ins["begin_transaction"] = ("builtin", {"type": "object", "properties": {}})
        takes = {
            "type": "object",
            "properties": {"transaction": {"type": "string"}},
            "required": ["transaction"],
        }
        for name in ("transaction_calls", "commit_transaction", "rollback_transaction"):
            built_ins[name] = ("builtin", takes)
    for table, wanted in ((functions.functions, expected), (functions.built_ins, built_ins)):
        assert {name: (f.kind, f.arguments) for name, f in table.items()} == wanted
        assert all(name == f.name for name, f in table.items())


@pytest.mark.parametrize("app", each_app())
def test_the_text_says_each_function_within_its_budget(app: str) -> None:
    made = manifest(app)
    each = {role: app_functions(made, role) for role in APPS_AND_ROLES[app]}
    texts = {role: functions.text for role, functions in each.items()}
    assert max(len(text) for text in texts.values()) < BUDGETS[app]
    for role, functions in each.items():
        for name in functions.functions:
            assert f"\n{NAME}.{name}(" in functions.text, (role, name)
    # The same manifest gives the same text, so an agent sees no change between two publishes.
    again = json.loads(json.dumps(made))
    assert {role: app_functions(again, role).text for role in texts} == texts


def test_a_role_sees_only_its_own_functions() -> None:
    member = app_functions(manifest("meeting-rooms"), "member")
    admin = app_functions(manifest("meeting-rooms"), "admin")
    assert "add_room" in admin.functions and "add_room" not in member.functions
    assert member.stubs is not None and "def add_room" not in member.stubs
    assert "app.add_room(" not in member.text and "app.add_room(" in admin.text
    # A role that changes nothing has nothing to undo.
    reader = app_functions(manifest("environments"), "reader")
    assert "revert" not in reader.built_ins and "history" in reader.built_ins
    assert not [f for f in reader.functions.values() if f.kind == "action"]


def test_the_issues_job_type_checks(monty: Monty) -> None:
    stubs = app_functions(manifest("meeting-rooms"), "member").stubs
    assert stubs is not None
    job = """
moved, stuck = [], []
for booking in app.bookings(room="oak", days=5):
    try:
        app.move(booking=booking["id"], room="pine")
        moved.append(booking["id"])
    except Refused as refused:
        stuck.append({"booking": booking["id"], "why": str(refused)})
    except Denied:
        stuck.append({"booking": booking["id"], "why": "not mine"})
{"moved": moved, "stuck": stuck}
"""
    assert type_errors(monty, stubs, job) is None
    found = type_errors(monty, stubs, job.replace('booking["id"], room', "booking.id, room"))
    assert found is not None and "unresolved-attribute" in found


def test_a_program_reads_what_an_undo_answers(monty: Monty) -> None:
    functions = app_functions(manifest("meeting-rooms"), "member")
    stubs = functions.stubs
    assert stubs is not None
    assert "cliquet.revert(commit: str) -> AppUndone" in functions.text
    program = """
change = cliquet.history(limit=1)[0]
undone = cliquet.revert(commit=change["commit"])
[undone["commit"], *undone["files"]]
"""
    assert type_errors(monty, stubs, program) is None
    found = type_errors(monty, stubs, program.replace('undone["files"]', 'undone["result"]'))
    assert found is not None and "invalid-key" in found


def test_a_change_is_described_with_the_fields_history_answers() -> None:
    """A program that read any other would pass the type check, then fail."""
    entry = Entry(
        commit="c1",
        time="2026-11-10T18:30:00+01:00",
        subject="undo",
        action="undo",
        caller="sam",
        role="owner",
        reverts=None,
        app="a blob",
        request=None,
        files=["log.txt"],
        effects=[{"key": "tell:d-7", "effect": "tell", "arguments": {}}],
        freed=["tell:d-8"],
    )
    stubs = app_functions(manifest("stock"), "owner").stubs
    described = stubs.partition("class AppChange(TypedDict):\n")[2].partition("\nclass ")[0]
    assert re.findall(r"^    (\w+): ", described, re.MULTILINE) == list(history_entry(entry))


# What an app's own names make of the stubs.

ODD = '''
"""An app whose names are odd for Python."""

import builtins
from typing import Annotated

from cliquet import ActionContext, App, BaseModel, Field, QueryContext

odd = App("odd", files=["notes.txt"])


class Window(BaseModel):
    from_: Annotated[builtins.str, Field(alias="from")]
    to: builtins.str
    str: int = 0


class Node(BaseModel):
    name: str
    children: list["Node"] = []


@odd.action
def reopen(ctx: ActionContext, from_: Annotated[str, Field(alias="from")], until: str) -> Window:
    """Open again from a day until another."""
    return Window.model_validate({"from": from_, "to": until})


@odd.query
def list(ctx: QueryContext, window: Window | None = None) -> builtins.list[Node]:
    """Each node, with a \\"\\"\\"quoted\\"\\"\\" name."""
    return []
'''


def test_names_python_reads_otherwise_still_type_check(
    write_app: WriteApp, monty: Monty, tmp_path: Path
) -> None:
    path = write_app(ODD)
    made = build_manifest(path, module_name(path))
    functions = app_functions(made, None)
    stubs = functions.stubs
    assert stubs is not None
    ty_check(tmp_path, stubs)
    # An argument named like a keyword is passed in a dict, which the text shows.
    assert "def reopen(self, **kwargs: Unpack[ReopenArguments]) -> Window:" in stubs
    assert "app.reopen(**ReopenArguments) -> Window" in functions.text
    assert 'app.reopen(**{"from": ...})' in functions.text
    assert 'ReopenArguments = TypedDict("ReopenArguments", {' in functions.text
    assert 'Window = TypedDict("Window", {' in functions.text
    # A method named like a type doesn't hide it.
    assert "def list(self, window: Window2 | None = ...) -> _builtins.list[Node]:" in stubs
    assert "    files: list[str]\n" in stubs  # outside the class, `list` is itself
    program = """
window = app.reopen(**{"from": "2026-11-23", "until": "2026-11-30"})
nodes = app.list(window={"from": window["from"], "to": window["to"], "str": window["str"] + 1})
[node["children"][0]["name"] for node in nodes]
"""
    assert type_errors(monty, stubs, program) is None
    wrong = program.replace('"str": window["str"] + 1', '"str": window["to"]')
    assert "invalid-argument-type" in (type_errors(monty, stubs, wrong) or "")
    assert "invalid-argument-type" in (
        type_errors(monty, stubs, 'app.reopen(**{"from": 1, "until": "2026-11-30"})') or ""
    )
    assert "missing-argument" in (type_errors(monty, stubs, 'app.reopen(until="x")') or "")


def test_an_app_without_roles_and_queries_gets_no_changes_since(write_app: WriteApp) -> None:
    path = write_app(
        '''
        """Notes."""

        from cliquet import ActionContext, App

        notes = App("notes", files=["notes.txt"])


        @notes.action
        def note(ctx: ActionContext, text: str) -> None:
            """Note a line."""
        '''
    )
    functions = app_functions(build_manifest(path, module_name(path)), None)
    assert list(functions.functions) == ["note"]
    assert list(functions.built_ins) == [
        "history",
        "revert",
        "begin_transaction",
        "transaction_calls",
        "commit_transaction",
        "rollback_transaction",
    ]
    assert "app.note(text: str) -> None  # action" in functions.text


def test_arguments_go_by_position_in_their_declared_order_up_to_names_only(
    write_app: WriteApp, monty: Monty
) -> None:
    path = write_app(
        '''
        """Tasks."""

        from cliquet import ActionContext, App

        tasks = App("tasks", files=["tasks.txt"])


        @tasks.action
        def add(ctx: ActionContext, title: str, note: str = "", *, tag: str) -> None:
            """Add a task."""


        @tasks.action
        def label(ctx: ActionContext, task: str, *, label: str, color: str = "") -> None:
            """Label a task."""


        @tasks.action
        def done(ctx: ActionContext, task: str, when: str = "", by: str = "") -> None:
            """Mark a task done."""
        '''
    )
    made = build_manifest(path, module_name(path))
    functions = app_functions(made, None)
    stubs = functions.stubs
    # `tag` follows an optional argument, so it is by name only.
    assert "def add(self, title: str, note: str = ..., *, tag: str) -> None:" in stubs
    # An author's own `*` doesn't limit a call: only the declared order does.
    assert "def label(self, task: str, label: str, color: str = ...) -> None:" in stubs
    assert "def done(self, task: str, when: str = ..., by: str = ...) -> None:" in stubs
    assert 'app.label(task: str, label: str, color: str = "") -> None' in functions.text
    assert type_errors(monty, stubs, 'app.done("t", "mon", "sam")') is None
    assert type_errors(monty, stubs, 'app.label("t", "urgent")') is None
    found = type_errors(monty, stubs, 'app.add("t", "n", "x")') or ""
    assert "too-many-positional-arguments" in found


def test_a_list_of_records_built_before_the_call_runs() -> None:
    functions = app_functions(manifest("stock"), "staff")
    lines = '[{"sku": "TEA-SEN", "quantity": 2}, {"sku": "TEA-OOL", "quantity": 1}]'
    code = f'lines = {lines}\napp.record_receipt(receipt="R-1", lines=lines)'
    calls: list[Call] = []

    def answer(call: Call) -> Returned:
        calls.append(call)
        return Returned(None)

    program = Program(code, functions.namespaces, Limits(seconds=5, memory=64 << 20, calls=10))
    assert MontyInterpreter().run("sam", program, answer) == Finished(None)
    assert [call.arguments["lines"] for call in calls] == [json.loads(lines)]


def test_an_effect_is_offered_as_an_action_that_names_its_key(write_app: WriteApp) -> None:
    path = write_app(
        '''
        """Decisions, whose customers are told."""

        from cliquet import ActionContext, App

        desk = App("desk", files=["decisions.csv"])


        @desk.effect(key="decision")
        def tell_customer(ctx: ActionContext, decision: str, draft: str) -> None:
            """Email a decision's customer the drafted message about it."""
        '''
    )
    functions = app_functions(build_manifest(path, module_name(path)), None)
    assert functions.functions["tell_customer"].kind == "action"
    assert (
        "app.tell_customer(decision: str, draft: str) -> None  # action\n"
        "    Email a decision's customer the drafted message about it.\n\n"
        "    An effect: it asks for something outside, once per key tell_customer:<decision>."
    ) in functions.text
