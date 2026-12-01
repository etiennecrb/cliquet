"""What a program and its agent see of an app's functions, from its manifest and a role.

A program calls the app's actions and queries, and three of Cliquet's built-in tools, as
methods of `app`: `app.move(booking="B-0007", room="pine")`. `app_functions` gives, for one
role, the `Namespace` whose stubs a program is type-checked against, the table the server
routes and checks each `Call` by, and the text an agent reads to write the program. Each
function answers what its tool's result holds, as plain dicts and lists: an action its
result, a query its answer, with nothing Cliquet adds.
"""

from dataclasses import dataclass
from typing import Any, Final, Literal

from pydantic import TypeAdapter

from cliquet.execution import Namespace
from cliquet.schema_types import (
    NONE,
    TYPING,
    PyType,
    Record,
    Types,
    class_name,
    docstring,
    names_in,
    note,
    python_name,
    python_value,
    render,
    union,
)
from cliquet.store import Entry
from cliquet.tools import (
    BUILT_IN,
    COMMIT_SCHEMA,
    FILES_SCHEMA,
    REMARK,
    REQUEST_ID,
    REVERT,
    TRANSACTION,
    Access,
    access,
)

NAME: Final = "app"
"""The name a program reaches an app's functions by."""
CLASS: Final = "_App"
"""The class of `app` in the stubs."""

# What Cliquet adds to a tool's arguments for a whole call, which a program's call doesn't take:
# the program has them.
_PROGRAM_ARGUMENTS = frozenset({REQUEST_ID, REMARK, TRANSACTION})

type FunctionKind = Literal["action", "query", "builtin"]


@dataclass(frozen=True)
class Function:
    """One of the functions a program calls as `app.<name>(...)`."""

    name: str
    kind: FunctionKind
    arguments: dict[str, Any]
    """The JSON schema of its keyword arguments, which a call's are checked against."""


@dataclass(frozen=True)
class AppFunctions:
    """An app's functions for one role: their stubs, their table and their text."""

    namespace: Namespace
    functions: dict[str, Function]
    """By name, the functions the role may call, the built-in ones included."""
    text: str
    """The functions as an agent reads them, after a short guide to calling them."""


def _entry() -> dict[str, Any]:
    """The JSON schema of an entry of the history, as `app_history` answers it: an `Entry`
    without `app`, the blob of the code that checked it."""
    schema = TypeAdapter(Entry).json_schema(mode="serialization")
    del schema["properties"]["app"]
    schema["required"].remove("app")
    return {**schema, "title": "AppChange"}


_OPTIONAL = {"anyOf": [{"type": "string"}, {"type": "null"}]}
_CHANGES: dict[str, Any] = {
    "title": "AppChanges",
    "type": "object",
    "properties": {
        "query": {"type": "string"},
        "since": {"type": "string"},
        "then": {**_OPTIONAL, "description": "The version compared from"},
        "now": {**_OPTIONAL, "description": "The version compared to: the next since"},
        "added": {"type": "array", "items": {}, "description": "The new items, or new value"},
        "removed": {"type": "array", "items": {}, "description": "The items gone, or old value"},
    },
    "required": ["query", "since", "then", "now", "added", "removed"],
}
# What `app_revert` answers: the undo's commit, and the files it wrote.
_UNDONE: dict[str, Any] = {
    "title": "AppUndone",
    "type": "object",
    "properties": {"commit": COMMIT_SCHEMA, "files": FILES_SCHEMA},
    "required": ["commit", "files"],
}
# The built-in tools a program calls as functions, in their order, each with the JSON schema
# of what it answers.
_BUILT_INS: Final[dict[str, dict[str, Any]]] = {
    "app_history": {"type": "array", "items": _entry()},
    "app_changes_since": _CHANGES,
    REVERT: _UNDONE,
}


_NO_DEFAULT = object()


@dataclass(frozen=True)
class _Parameter:
    name: str
    type: PyType
    required: bool
    default: Any
    """Its JSON default, or `_NO_DEFAULT`: an optional argument without one is None."""
    note: str


@dataclass(frozen=True)
class _Method:
    name: str
    kind: FunctionKind
    parameters: tuple[_Parameter, ...]
    answer: PyType
    description: str
    destructive: bool
    unpacked: str | None
    """The record of its arguments when one is named like a Python keyword, such as `from`,
    which a call can't write as `from=...`: it takes them all as a dict, `**{"from": ...}`."""

    @property
    def spread(self) -> str | None:
        """Its first argument named like a Python keyword, when it takes them as a dict."""
        return next((one.name for one in self.parameters if _awkward(one.name)), None)


def _awkward(name: str) -> bool:
    """Whether a call can't pass an argument named `name` as `name=...`, nor stubs declare it."""
    return not python_name(name) or name == "self"


def app_functions(manifest: dict[str, Any], role: str | None) -> AppFunctions:
    """The functions of the app whose manifest this is, for a caller with `role`: None for an
    app without roles. Only the actions, queries and built-in tools the role may use."""
    usable = access(manifest, role)
    built_in = [
        _Source.built_in(name, usable) for name in _BUILT_INS if BUILT_IN[name].gets(usable)
    ]
    own = [
        *(_Source.of(spec, "action") for spec in usable.actions.values()),
        *(_Source.of(spec, "query") for spec in usable.queries.values()),
    ]
    types = Types()
    # The built-in functions' records are named first, so their names never depend on the
    # app's; then what the functions answer, which programs read most, before what they take.
    answers = {source.name: source.answer(types) for source in built_in}
    ours = len(types.records)
    answers |= {source.name: source.answer(types) for source in own}
    methods = [source.method(answers[source.name], types) for source in [*own, *built_in]]
    functions = {
        source.name: Function(source.name, source.kind, source.arguments)
        for source in [*own, *built_in]
    }
    namespace = Namespace(NAME, _stubs(types.records, methods))
    # The text gives the app's own types first.
    records = types.records[ours:] + types.records[:ours]
    return AppFunctions(namespace, functions, _text(records, methods))


@dataclass(frozen=True)
class _Source:
    """What a function is made from: an action's or a query's manifest, or a built-in tool."""

    name: str
    kind: FunctionKind
    arguments: dict[str, Any]
    output: dict[str, Any] | None
    """The JSON schema of what it answers: None for nothing."""
    description: str
    destructive: bool

    @classmethod
    def of(cls, spec: dict[str, Any], kind: FunctionKind) -> _Source:
        """An action's or a query's, from its manifest."""
        return cls(
            spec["name"],
            kind,
            spec["input_schema"],
            spec.get("output_schema"),
            spec.get("description") or "",
            bool(spec.get("destructive")),
        )

    @classmethod
    def built_in(cls, name: str, usable: Access) -> _Source:
        """A built-in tool's, without the arguments Cliquet adds for a whole call."""
        schema = BUILT_IN[name].schema(usable)
        properties = {k: v for k, v in schema["properties"].items() if k not in _PROGRAM_ARGUMENTS}
        arguments = {**schema, "properties": properties}
        return cls(name, "builtin", arguments, _BUILT_INS[name], BUILT_IN[name].does, False)

    def answer(self, types: Types) -> PyType:
        """The type of what it answers: None when it answers nothing."""
        if self.output is None:
            return NONE
        return types.of(self.output, hint=f"{class_name(self.name)}Result", answer=True)

    def method(self, answer: PyType, types: Types) -> _Method:
        """Its method, which answers `answer`."""
        parameters = _parameters(self.arguments, types, class_name(self.name))
        unpacked = None
        if any(_awkward(one.name) for one in parameters):
            unpacked = render(types.of(self.arguments, hint=f"{class_name(self.name)}Arguments"))
        return _Method(
            self.name,
            self.kind,
            parameters,
            answer,
            self.description,
            self.destructive,
            unpacked,
        )


def _parameters(schema: Any, types: Types, hint: str) -> tuple[_Parameter, ...]:
    """The parameters a function's arguments' schema gives, in its order."""
    if not isinstance(schema, dict) or not isinstance(schema.get("properties"), dict):
        return ()
    required = schema.get("required", [])
    found = []
    for name, sub in schema["properties"].items():
        kind = types.of(sub, schema, hint + class_name(name))
        needed = isinstance(required, list) and name in required
        default = sub.get("default", _NO_DEFAULT) if isinstance(sub, dict) else _NO_DEFAULT
        if not needed and default is _NO_DEFAULT:
            kind = union([kind, NONE])
        found.append(_Parameter(name, kind, needed, default, note(sub)))
    # Required first, as a call reads best: they are keyword-only, in any order.
    return tuple(sorted(found, key=lambda one: not one.required))


def _stubs(records: list[Record], methods: list[_Method]) -> str:
    """The stubs a program is type-checked against: the records, then `_App`, then `app`."""
    # A method named like a built-in type, such as `list`, hides it in the class's body: there,
    # the stubs name the type through `builtins`.
    used = {
        name
        for method in methods
        for kind in (method.answer, *(one.type for one in method.parameters))
        for name in names_in(kind)
    }
    hidden = {method.name for method in methods} & used
    names = {name: f"_builtins.{name}" for name in hidden}
    lines = [f"from typing import {', '.join(TYPING)}"]
    if names:
        lines.append("import builtins as _builtins")
    lines.append("")
    for record in records:
        lines += [record.declaration(notes=False), ""]
    lines.append(f"class {CLASS}:")
    for method in methods:
        lines.append(
            f"    def {method.name}({_stub_parameters(method, names)}) -> "
            f"{render(method.answer, names)}:"
        )
        body = docstring(method.description, " " * 8) if method.description else "..."
        lines.append(f"        {body}")
    lines += ["", f"{NAME}: {CLASS}", ""]
    return "\n".join(lines)


def _stub_parameters(method: _Method, names: dict[str, str]) -> str:
    """A method's parameters in stubs: `self`, then keyword-only, each default `...`."""
    if method.unpacked is not None:
        return f"self, **kwargs: Unpack[{method.unpacked}]"
    shown = [
        f"{one.name}: {render(one.type, names)}{'' if one.required else ' = ...'}"
        for one in method.parameters
    ]
    return ", ".join(["self", *(["*"] if shown else []), *shown])


def _call_parameters(method: _Method) -> str:
    """A method's parameters as a call writes them, with their defaults."""
    if method.unpacked is not None:
        return f"**{method.unpacked}"
    return ", ".join(
        f"{one.name}: {render(one.type)}{'' if one.required else f' = {_default(one.default)}'}"
        for one in method.parameters
    )


def _default(value: Any) -> str:
    """An argument's default as the text shows it: `...` when it is long."""
    if value is _NO_DEFAULT:
        return "None"
    text = python_value(value)
    return text if len(text) <= 40 else "..."


# The guide to the functions, before them.
_GUIDE = (
    "A program calls the app's functions as methods of `app`, with keyword arguments only, "
    "such as `app.{example}`. Each answers plain dicts and lists, as the types below say: read "
    '`answer["key"]`, never `answer.key`; a date is its ISO text. A refusal raises '
    "`Refused`, and a call your role may not make raises `Denied`: the program may catch "
    "either, and `str(error)` says why. Wrong arguments raise `TypeError`. Actions change the "
    "data; queries only read it."
)
_SPREAD = (
    " A function whose argument is named like a Python keyword, such as `from`, takes its "
    'arguments as a dict, its TypedDict below: `app.{name}(**{{"{argument}": ...}})`.'
)


def _text(records: list[Record], methods: list[_Method]) -> str:
    """The functions as an agent reads them: the guide, the types, then one block each."""
    example = next((m for m in methods if m.kind != "builtin" and not m.spread), None)
    call = "app_history(limit=5)"
    if example is not None:
        first = next((one for one in example.parameters if one.required), None)
        call = f"{example.name}({first.name}=...)" if first else f"{example.name}()"
    guide = _GUIDE.format(example=call)
    spread = next((m for m in methods if m.spread), None)
    if spread is not None:
        guide += _SPREAD.format(name=spread.name, argument=spread.spread)
    parts = [guide]
    if records:
        parts.append(
            "The types they take and answer, as TypedDicts:\n\n"
            + "\n\n".join(record.declaration(notes=True) for record in records)
        )
    parts.append("The functions:\n\n" + "\n\n".join(_block(method) for method in methods))
    return "\n\n".join(parts)


def _block(method: _Method) -> str:
    """One function as an agent reads it: its call, with what kind it is, its docstring, then
    a line for each argument with a note."""
    kind = _KINDS["destructive" if method.destructive else method.kind]
    call = f"{NAME}.{method.name}({_call_parameters(method)})"
    lines = [f"{call} -> {render(method.answer)}  # {kind}"]
    lines += [f"    {line}" if line else "" for line in method.description.strip().splitlines()]
    if method.unpacked is None:  # else its arguments' record says each one
        lines += [
            f"    {one.name}: {' '.join(one.note.split())}" for one in method.parameters if one.note
        ]
    return "\n".join(lines)


# What each block's first line says of its function.
_KINDS = {
    "action": "action",
    "destructive": "action, destructive: ask the person before you call it",
    "query": "query",
    "builtin": "built-in, the same in every app",
}
