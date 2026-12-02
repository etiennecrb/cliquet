"""What a program and its agent see of an app's functions, from its manifest and a role.

A program calls the app's actions and queries, and Cliquet's built-ins on its history and
transactions, as methods of `app`: `app.move(booking="B-0007", room="pine")`. `app_functions`
gives, for one role, the `Namespace` whose stubs a program is type-checked against, the table
the server routes and checks each `Call` by, and the text an agent reads to write the program.
Each
function answers what its call's result holds, as plain dicts and lists: an action its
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
    ASK_FOR_FILE,
    BEGIN_TRANSACTION,
    BUILT_IN,
    CLAIM,
    COMMIT_SCHEMA,
    COMMIT_TRANSACTION,
    DATA_VERSION,
    FILES_SCHEMA,
    RELEASE_CLAIM,
    REMARK,
    RENEW_CLAIM,
    REQUEST_ID,
    REVERT,
    ROLLBACK_TRANSACTION,
    TAKE_CLAIM,
    TRANSACTION,
    TRANSACTION_CALLS,
    Access,
    access,
    file_actions,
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


def _entry(*, claims: bool) -> dict[str, Any]:
    """The JSON schema of an entry of the history, as `app_history` answers it: an `Entry`
    without `app`, the blob of the code that checked it. Only an app that declares kinds of
    claim has `claim`, the claims a change was made under."""
    schema = TypeAdapter(Entry).json_schema(mode="serialization")
    del schema["properties"]["app"]
    schema["required"].remove("app")
    if not claims:
        del schema["properties"]["claim"]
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
# What `app_revert` answers in a program: the undo's commit, and the files it wrote.
_UNDONE: dict[str, Any] = {
    "title": "AppUndone",
    "type": "object",
    "properties": {
        "commit": {
            **COMMIT_SCHEMA,
            "description": (
                "The commit that kept the undo: null when nothing had to change, or when the "
                "program is kept as one change, whose own commit keeps the undo."
            ),
        },
        "files": FILES_SCHEMA,
    },
    "required": ["commit", "files"],
}
_STRING = {"type": "string"}
_BEGUN: dict[str, Any] = {
    "title": "AppTransaction",
    "type": "object",
    "properties": {
        "transaction": _STRING,
        DATA_VERSION: {**_STRING, "description": "The version it began from"},
    },
    "required": ["transaction", DATA_VERSION],
}
_CALLS: dict[str, Any] = {
    "title": "AppTransactionCalls",
    "type": "object",
    "properties": {
        "transaction": _STRING,
        "began": _STRING,
        "calls": {
            "type": "array",
            "items": {
                "title": "AppTransactionCall",
                "type": "object",
                "properties": {
                    "action": _STRING,
                    "commit": _STRING,
                    "arguments": {
                        "anyOf": [{"type": "object"}, {"type": "null"}],
                        "description": "None once they were too long to keep",
                    },
                    "files": {
                        "type": "array",
                        "items": {"type": "object"},
                        "description": "Each with its file, and lines added and removed",
                    },
                },
                "required": ["action", "commit", "arguments", "files"],
            },
        },
    },
    "required": ["transaction", "began", "calls"],
}
_CLAIM: dict[str, Any] = {
    "title": "AppClaim",
    "type": "object",
    "properties": {
        "claim": {**_STRING, "description": "Its id, to pass as app_claim"},
        "keys": {"type": "array", "items": _STRING},
        "until": {**_STRING, "description": "When it ends, or ended once released"},
    },
    "required": ["claim", "keys", "until"],
}
# What an action that claims arguments takes beside them, in a program: one claim's id.
CLAIM_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": (
        "Optional. The id of the claim, taken in an earlier program, that holds the keys this "
        "call works on. Within one program, calls pass the claims it took by themselves."
    ),
}
_COMMITTED: dict[str, Any] = {
    "title": "AppCommitted",
    "type": "object",
    "properties": {
        "commits": {"type": "array", "items": _STRING, "description": "Oldest first"},
        "files": {"type": "array", "items": _STRING},
        DATA_VERSION: {**_STRING, "description": "The version it left, when it kept any"},
    },
    "required": ["commits", "files"],
}
# The built-ins a program calls as functions, in their order, each with the JSON schema
# of what it answers, and what a program is told of it, when the table's own words don't fit.
_BUILT_INS: Final[dict[str, tuple[dict[str, Any] | None, str | None]]] = {
    "app_history": ({"type": "array", "items": _entry(claims=True)}, None),
    "app_changes_since": (_CHANGES, None),
    REVERT: (_UNDONE, None),
    BEGIN_TRANSACTION: (
        _BEGUN,
        "Begin a transaction, whose changes are kept only once it is committed: run the program "
        "that makes them with app_transaction set to its id, for the person to review.",
    ),
    TRANSACTION_CALLS: (
        _CALLS,
        "The calls of your open transaction, oldest first, with the files each changed.",
    ),
    COMMIT_TRANSACTION: (
        _COMMITTED,
        "Commit a transaction: keep its calls' changes, one commit each. Raises Refused, "
        "keeping nothing, if someone else changed the data since it began.",
    ),
    ROLLBACK_TRANSACTION: (None, "Roll back a transaction: nothing its calls changed is kept."),
    TAKE_CLAIM: (_CLAIM, None),
    RENEW_CLAIM: (_CLAIM, None),
    RELEASE_CLAIM: (_CLAIM, None),
}
# What `app_history` answers in an app that declares no kind of claim.
_UNCLAIMED_HISTORY = {"type": "array", "items": _entry(claims=False)}
# The transaction functions that act at once, outside a program's change.
_AT_ONCE = (BEGIN_TRANSACTION, COMMIT_TRANSACTION, ROLLBACK_TRANSACTION)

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


def app_functions(
    manifest: dict[str, Any], role: str | None, *, owner: bool = False
) -> AppFunctions:
    """The functions of the app whose manifest this is, for a caller with `role`: None for an
    app without roles. Only the actions, queries and built-ins the role may use, and those
    of the app's `owner`, who may release any claim."""
    usable = access(manifest, role, owner=owner)
    built_in = [
        _Source.built_in(name, usable, claims=bool(manifest.get("claimables")))
        for name in _BUILT_INS
        if BUILT_IN[name].gets(usable)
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
    text = _text(
        records,
        methods,
        files=bool(file_actions(usable)),
        transactions=usable.writes,
        usable=usable,
    )
    return AppFunctions(namespace, functions, text)


@dataclass(frozen=True)
class _Source:
    """What a function is made from: an action's or a query's manifest, or a built-in."""

    name: str
    kind: FunctionKind
    arguments: dict[str, Any]
    output: dict[str, Any] | None
    """The JSON schema of what it answers: None for nothing."""
    description: str
    destructive: bool

    @classmethod
    def of(cls, spec: dict[str, Any], kind: FunctionKind) -> _Source:
        """An action's or a query's, from its manifest. An action that claims arguments takes
        `app_claim` too."""
        arguments = spec["input_schema"]
        if spec.get("claims") and isinstance(arguments, dict):
            properties = {**arguments.get("properties", {}), CLAIM: CLAIM_SCHEMA}
            arguments = {**arguments, "properties": properties}
        return cls(
            spec["name"],
            kind,
            arguments,
            spec.get("output_schema"),
            spec.get("description") or "",
            bool(spec.get("destructive")),
        )

    @classmethod
    def built_in(cls, name: str, usable: Access, *, claims: bool) -> _Source:
        """A built-in's, without the arguments Cliquet adds for a whole program: a
        transaction's functions take the transaction as their own. `claims` says whether the
        app declares kinds of claim, whose history names them."""
        tool = BUILT_IN[name]
        schema = tool.schema(usable)
        added = _PROGRAM_ARGUMENTS - set(tool.required)
        properties = {k: v for k, v in schema["properties"].items() if k not in added}
        if TRANSACTION in properties:
            # Its description says only where the id comes from, as the function's does.
            properties[TRANSACTION] = {"type": "string"}
        arguments = {**schema, "properties": properties}
        output, told = _BUILT_INS[name]
        if name == "app_history" and not claims:
            output = _UNCLAIMED_HISTORY
        return cls(name, "builtin", arguments, output, told or tool.does, False)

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


_TRANSACTIONS = (
    f" {', '.join(_AT_ONCE[:-1])} and {_AT_ONCE[-1]} act at once, outside the program's "
    "change: call them in a program that changes no data, run without app_transaction."
)
_FILES = (
    f" A file argument takes the reference {ASK_FOR_FILE} gave, once the person uploaded the "
    "file: a program can't ask for it. It is used up only once the program's change is kept."
)
_CLAIMS = (
    " Before you work on something another run may work on too, claim it with "
    f"`{NAME}.{TAKE_CLAIM}(keys=[...])`, each key <kind>:<value>, of these kinds: {{kinds}}. A "
    "call on a key another run claimed is refused, and one on a key nobody claimed runs; but "
    "the program keeps nothing if another run claims that key before it ends. Within one "
    "program, calls pass the claims it took by themselves; in a later program, give a call "
    f"the claim's id as `{CLAIM}=`. Release a claim in a later program, once the change made "
    "under it is kept."
)
_OWNER_RELEASES = (
    f" As the app's owner, you may release anyone's claim with `{NAME}.{RELEASE_CLAIM}(...)`, "
    "by its id or "
    "by a key it holds, for a run that is stuck."
)


def _text(
    records: list[Record],
    methods: list[_Method],
    *,
    files: bool = False,
    transactions: bool = False,
    usable: Access | None = None,
) -> str:
    """The functions as an agent reads them: the guide, the types, then one block each. With
    `files`, the guide says what a file argument takes, with `transactions`, which of a
    transaction's functions act at once, and with `usable`, what the caller may use, the
    kinds of claim it may take and how to claim them."""
    example = next((m for m in methods if m.kind != "builtin" and not m.spread), None)
    call = "app_history(limit=5)"
    if example is not None:
        first = next((one for one in example.parameters if one.required), None)
        call = f"{example.name}({first.name}=...)" if first else f"{example.name}()"
    guide = _GUIDE.format(example=call)
    spread = next((m for m in methods if m.spread), None)
    if spread is not None:
        guide += _SPREAD.format(name=spread.name, argument=spread.spread)
    if transactions:
        guide += _TRANSACTIONS
    if files:
        guide += _FILES
    if usable is not None and usable.kinds:
        shown = "; ".join(f"{name} ({kind['description']})" for name, kind in usable.kinds.items())
        guide += _CLAIMS.format(kinds=shown)
    if usable is not None and usable.claims and usable.owner:
        guide += _OWNER_RELEASES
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
