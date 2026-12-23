"""What a program and its agent see of an app's functions, from its manifest and a role.

A program calls the app's actions and queries as methods of `app`:
`app.move(booking="B-0007", room="pine")`, and Cliquet's built-ins on its history,
transactions and claims as methods of `cliquet`: `cliquet.history(limit=5)`. `app_functions`
gives, for one role, the two `Namespace`s whose stubs a program is type-checked against, the
tables the server routes and checks each `Call` by, and the text an agent reads to write the
program. Each function answers what its call's result holds, as plain dicts and lists: an
action its result, a query its answer, with nothing Cliquet adds.
"""

from dataclasses import dataclass
from typing import Any, Final, Literal

from pydantic import TypeAdapter

from cliquet.execution import Namespace, by_position, keyword_only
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
from cliquet.store import HIDDEN_FIELDS, Entry
from cliquet.tools import (
    APP,
    ASK_FOR_FILE,
    BEGIN_TRANSACTION,
    BUILT_IN,
    CHANGES_SINCE,
    CLAIMS,
    CLIQUET,
    COMMIT_SCHEMA,
    COMMIT_TRANSACTION,
    DATA_VERSION,
    DISMISS,
    EFFECT_DONE,
    EFFECT_FAILED,
    EFFECTS,
    FILES_SCHEMA,
    HISTORY,
    INBOX,
    INBOX_ADD,
    INBOX_ITEM,
    NEEDS_YOU,
    RELEASE_CLAIM,
    RENEW_CLAIM,
    REVERT,
    ROLLBACK_TRANSACTION,
    TAKE_CLAIM,
    TRANSACTION,
    TRANSACTION_CALLS,
    Access,
    access,
    file_actions,
)

NAME: Final = APP
"""The name a program reaches an app's functions by."""
CLASS: Final = "_App"
"""The class of `app` in the stubs."""
_CLIQUET_CLASS: Final = "_Cliquet"
"""The class of `cliquet`, Cliquet's built-ins, in the stubs."""

type FunctionKind = Literal["action", "query", "builtin"]


@dataclass(frozen=True)
class Function:
    """One of the functions a program calls as `app.<name>(...)`, or a built-in as
    `cliquet.<name>(...)`."""

    name: str
    kind: FunctionKind
    arguments: dict[str, Any]
    """The JSON schema of its arguments, by name, which a call's are checked against."""


@dataclass(frozen=True)
class AppFunctions:
    """An app's functions for one role: their stubs, their tables and their text."""

    namespaces: tuple[Namespace, Namespace]
    """`app`, then `cliquet`, whose stubs come after the app's and use its records."""
    functions: dict[str, Function]
    """By name, the app's own functions the role may call, on `app`."""
    built_ins: dict[str, Function]
    """By name, the built-ins the role may call, on `cliquet`."""
    text: str
    """The functions as an agent reads them, after a short guide to calling them."""

    @property
    def stubs(self) -> str:
        """Both namespaces' stubs, for tests to read: a program is type-checked against each
        namespace's own."""
        return "".join(space.stubs or "" for space in self.namespaces)


def _entry(*, claims: bool, completes: bool) -> dict[str, Any]:
    """The JSON schema of an entry of the history, as `history` answers it: an `Entry`
    without `HIDDEN_FIELDS`. Only an app that declares kinds of claim has `claim`, the claims
    a change was made under, and only one whose actions complete some `completed`, the keys a
    change completed."""
    schema = TypeAdapter(Entry).json_schema(mode="serialization")
    hidden = {*HIDDEN_FIELDS}
    if not claims:
        hidden.add("claim")
    if not completes:
        hidden.add("completed")
    properties = {name: one for name, one in schema["properties"].items() if name not in hidden}
    required = [name for name in schema["required"] if name not in hidden]
    return {**schema, "properties": properties, "required": required, "title": "AppChange"}


def _history(*, claims: bool, completes: bool) -> dict[str, Any]:
    """The JSON schema of what `history` answers (`_entry`)."""
    return {"type": "array", "items": _entry(claims=claims, completes=completes)}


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
# What `revert` answers in a program: the undo's commit, and the files it wrote.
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
        "claim": {**_STRING, "description": f"Its id, to give a later program in {CLAIMS}"},
        "keys": {"type": "array", "items": _STRING},
        "until": {**_STRING, "description": "When it ends, or ended once released"},
    },
    "required": ["claim", "keys", "until"],
}
_NEEDS_YOU: dict[str, Any] = {
    "title": "AppNeedsYou",
    "type": "object",
    "properties": {
        "items": {
            "type": "array",
            "description": "Oldest first",
            "items": {
                "title": "AppNeedsYouItem",
                "type": "object",
                "properties": {
                    "source": {
                        **_STRING,
                        "description": "What it comes from: claim, effect, or inbox",
                    },
                    "key": {**_STRING, "description": "Such as investigation:r-12"},
                    "roles": {
                        "type": "array",
                        "items": _STRING,
                        "description": "The roles it is for",
                    },
                    "since": {**_STRING, "description": "Since when it needs you"},
                    "what": {**_STRING, "description": "What to do"},
                },
                "required": ["source", "key", "roles", "since", "what"],
            },
        },
        "more": {"type": "integer", "description": "The items past limit"},
        "not_kept": {
            "type": "integer",
            "description": "The items dropped past the most the app keeps, and not kept",
        },
    },
    "required": ["items", "more", "not_kept"],
}
_EFFECT: dict[str, Any] = {
    "title": "AppEffect",
    "type": "object",
    "properties": {
        "effect": _STRING,
        "key": {**_STRING, "description": "Such as tell_customer:d-7"},
        "arguments": {"type": "object", "description": "The arguments it was asked with"},
        "status": {
            **_STRING,
            "description": "waiting, claimed, done, failed or ambiguous",
        },
        "until": {**_OPTIONAL, "description": "When its claim ends, while it is claimed"},
        "asked": {**_STRING, "description": "When it was asked for"},
        "result": {"description": "A done one's result, as it was reported"},
        "reason": {**_OPTIONAL, "description": "Why a failed one failed, as it was reported"},
    },
    "required": ["effect", "key", "arguments", "status", "until", "asked", "result", "reason"],
}
_INBOX_ADDED: dict[str, Any] = {
    "title": "AppInboxAdded",
    "type": "object",
    "properties": {
        "key": {**_STRING, "description": "Such as ticket:i-41"},
        "status": {**_STRING, "description": "waiting, claimed or done"},
        "new": {"type": "boolean", "description": "False when it was added before"},
        "handler": {
            "anyOf": [
                {
                    "title": "AppInboxHandled",
                    "type": "object",
                    "properties": {
                        "kept": {"type": "boolean"},
                        "commit": {**_OPTIONAL, "description": "Null when it changed nothing"},
                        "refusal": {**_OPTIONAL, "description": "Why it was refused"},
                    },
                    "required": ["kept", "commit", "refusal"],
                },
                {"type": "null"},
            ],
            "description": "What its kind's handler did with a new item: null when none ran",
        },
    },
    "required": ["key", "status", "new", "handler"],
}
_INBOX_FIELDS: dict[str, Any] = {
    "key": {**_STRING, "description": "Such as ticket:i-41"},
    "kind": _STRING,
    "source": _STRING,
    "id": {**_STRING, "description": "Its id in its source"},
    "subject": _STRING,
    "added": {**_STRING, "description": "When it was added"},
    "status": {**_STRING, "description": "waiting, claimed or done"},
    "refusal": {**_OPTIONAL, "description": "Why its kind's handler refused it, if it did"},
}
_INBOX_LISTED: dict[str, Any] = {
    "title": "AppInboxListed",
    "type": "object",
    "properties": {
        **_INBOX_FIELDS,
        "files": {"type": "array", "items": _STRING, "description": "Its files' names"},
    },
    "required": [*_INBOX_FIELDS, "files"],
}
_INBOX_ITEM: dict[str, Any] = {
    "title": "AppInboxItem",
    "type": "object",
    "properties": {
        **_INBOX_FIELDS,
        "text": _STRING,
        "fields": {"type": "object"},
        "files": {
            "type": "array",
            "items": {
                "title": "AppInboxFile",
                "type": "object",
                "properties": {
                    "name": _STRING,
                    "size": {"type": "integer", "description": "In bytes"},
                },
                "required": ["name", "size"],
            },
            "description": "Its files: give one to an action as inbox:<key>/<name>",
        },
        "done_at": {**_OPTIONAL, "description": "When it was done"},
        "commit": {**_OPTIONAL, "description": "The commit that completed it, if any"},
    },
    "required": [*_INBOX_FIELDS, "text", "fields", "files", "done_at", "commit"],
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
# What `commit_transaction` answers in an app with effects: those its calls asked for too.
_COMMITTED_EFFECTS: dict[str, Any] = {
    **_COMMITTED,
    "properties": {
        **_COMMITTED["properties"],
        "effects": {
            "type": "array",
            "items": {
                "title": "AppAskedEffect",
                "type": "object",
                "properties": {
                    "effect": _STRING,
                    "key": _STRING,
                    "arguments": {"type": "object"},
                    "status": _STRING,
                    "claim": {**_OPTIONAL, "description": "Yours, to report it by"},
                    "until": {**_OPTIONAL, "description": "When its claim ends"},
                },
                "required": ["effect", "key", "arguments", "status", "claim", "until"],
            },
            "description": "Those its calls asked for, each claimed for you",
        },
    },
}
# The built-ins a program calls as functions, in their order, each with the JSON schema
# of what it answers, and what a program is told of it, when the table's own words don't fit.
_BUILT_INS: Final[dict[str, tuple[dict[str, Any] | None, str | None]]] = {
    HISTORY: (_history(claims=True, completes=True), None),
    CHANGES_SINCE: (_CHANGES, None),
    REVERT: (_UNDONE, None),
    BEGIN_TRANSACTION: (
        _BEGUN,
        "Begin a transaction, whose changes are kept only once it is committed: run the program "
        "that makes them with transaction set to its id, for the person to review.",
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
    NEEDS_YOU: (_NEEDS_YOU, None),
    DISMISS: ({"type": "boolean"}, None),
    EFFECT_DONE: (_EFFECT, None),
    EFFECT_FAILED: (_EFFECT, None),
    EFFECTS: ({"type": "array", "items": _EFFECT}, None),
    INBOX_ADD: (_INBOX_ADDED, None),
    INBOX: ({"type": "array", "items": _INBOX_LISTED}, None),
    INBOX_ITEM: (_INBOX_ITEM, None),
}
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
    positional: int
    """How many of its parameters, the first ones, a call may give by position: the others
    are by name only (`by_position`)."""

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
    answers = [source.answer(types) for source in built_in]
    ours = len(types.records)
    answers = [*(source.answer(types) for source in own), *answers]
    sources = [*own, *built_in]
    methods = [
        source.method(answer, types) for source, answer in zip(sources, answers, strict=True)
    ]
    namespaces = _namespaces(types.records, methods[: len(own)], methods[len(own) :])
    # The text gives the app's own types first.
    records = types.records[ours:] + types.records[:ours]
    text = _text(
        records,
        methods,
        files=bool(file_actions(usable)),
        transactions=usable.writes,
        usable=usable,
    )
    return AppFunctions(
        namespaces,
        {source.name: Function(source.name, source.kind, source.arguments) for source in own},
        {source.name: Function(source.name, source.kind, source.arguments) for source in built_in},
        text,
    )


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
        """An action's or a query's, from its manifest: it takes only its own arguments. An
        effect's description names its key."""
        description = spec.get("description") or ""
        key = (spec.get("effect") or {}).get("key")
        if key is not None:
            description += (
                f"\n\nAn effect: it asks for something outside, once per key "
                f"{spec['name']}:<{key}>."
            )
        return cls(
            spec["name"],
            kind,
            spec["input_schema"],
            spec.get("output_schema"),
            description,
            bool(spec.get("destructive")),
        )

    @classmethod
    def built_in(cls, name: str, usable: Access, *, claims: bool) -> _Source:
        """A built-in's, without the arguments Cliquet adds for a whole program: a
        transaction's functions take the transaction as their own. `claims` says whether the
        app declares kinds of claim, whose history names them."""
        tool = BUILT_IN[name]
        arguments = tool.schema(usable, program=True)
        if TRANSACTION in arguments["properties"]:
            # Its description says only where the id comes from, as the function's does.
            arguments["properties"][TRANSACTION] = {"type": "string"}
        output, told = _BUILT_INS[name]
        if name == HISTORY:
            # A handler's change completes the item it applied.
            output = _history(claims=claims, completes=usable.completes or usable.inbox)
        if name == COMMIT_TRANSACTION and usable.effects:
            output = _COMMITTED_EFFECTS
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
            by_position([one.required for one in parameters]),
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
    # In their declared order, which a call that gives them by position follows.
    return tuple(found)


def _namespaces(
    records: list[Record], own: list[_Method], built_in: list[_Method]
) -> tuple[Namespace, Namespace]:
    """`app` and `cliquet`, with the stubs a program is type-checked against: the records,
    `_App` and `app`, then `_Cliquet` and `cliquet`, which use the records."""
    # A method named like a built-in type, such as `list`, hides it in the class's body: there,
    # the stubs name the type through `builtins`.
    methods = [*own, *built_in]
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
    app = "\n".join(lines) + "\n" + _class(CLASS, NAME, own, names)
    return Namespace(NAME, app), Namespace(
        CLIQUET, _class(_CLIQUET_CLASS, CLIQUET, built_in, names)
    )


def _class(name: str, instance: str, methods: list[_Method], names: dict[str, str]) -> str:
    """The stubs of a class of `methods`, then of its one `instance`."""
    lines = [f"class {name}:"]
    for method in methods:
        lines.append(
            f"    def {method.name}({_stub_parameters(method, names)}) -> "
            f"{render(method.answer, names)}:"
        )
        body = docstring(method.description, " " * 8) if method.description else "..."
        lines.append(f"        {body}")
    if not methods:
        lines.append("    ...")
    lines += ["", f"{instance}: {name}", ""]
    return "\n".join(lines)


def _stub_parameters(method: _Method, names: dict[str, str]) -> str:
    """A method's parameters in stubs: `self`, then each in their order, each default `...`,
    by position or by name, then by name only after `*`. The interpreter names those a call
    gives by position from them (`signatures`)."""
    if method.unpacked is not None:
        return f"self, **kwargs: Unpack[{method.unpacked}]"
    shown = [
        f"{one.name}: {render(one.type, names)}{'' if one.required else ' = ...'}"
        for one in method.parameters
    ]
    return ", ".join(["self", *keyword_only(shown, method.positional)])


def _call_parameters(method: _Method) -> str:
    """A method's parameters as a call writes them, with their defaults."""
    if method.unpacked is not None:
        return f"**{method.unpacked}"
    shown = [
        f"{one.name}: {render(one.type)}{'' if one.required else f' = {_default(one.default)}'}"
        for one in method.parameters
    ]
    return ", ".join(keyword_only(shown, method.positional))


def _default(value: Any) -> str:
    """An argument's default as the text shows it: `...` when it is long."""
    if value is _NO_DEFAULT:
        return "None"
    text = python_value(value)
    return text if len(text) <= 40 else "..."


# The guide to the functions, before them.
_GUIDE = (
    f"A program calls the app's functions as methods of `{NAME}`, and Cliquet's built-ins, the "
    f"same in every app, as methods of `{CLIQUET}`, with their arguments by name, such as "
    "`{example}`, or by position, in the order each function below lists them, up to its "
    "`*` if it has one. Each answers "
    'plain dicts and lists, as the types below say: read `answer["key"]`, never '
    "`answer.key`; a date is its ISO text. A refusal raises "
    "`Refused`, and a call your role may not make raises `Denied`: the program may catch "
    "either, and `str(error)` says why. Wrong arguments raise `TypeError`. Actions change the "
    "data; queries only read it."
)
_SPREAD = (
    " A function whose argument is named like a Python keyword, such as `from`, takes its "
    'arguments as a dict, its TypedDict below: `app.{name}(**{{"{argument}": ...}})`.'
)


_TRANSACTIONS = (
    f" {', '.join(f'{CLIQUET}.{name}' for name in _AT_ONCE[:-1])} and "
    f"{CLIQUET}.{_AT_ONCE[-1]} act at once, outside the program's change: call them in a "
    f"program that changes no data, run without {TRANSACTION}."
)
_FILES = (
    f" A file argument takes the reference {ASK_FOR_FILE} gave, once the person uploaded the "
    "file: a program can't ask for it. It is used up only once the program's change is kept."
)
_CLAIMS = (
    " Before you work on something another run may work on too, claim it with "
    f"`{CLIQUET}.{TAKE_CLAIM}(keys=[...])`, each key <kind>:<value>, of these kinds: {{kinds}}. A "
    "call on a key another run claimed is refused, and one on a key nobody claimed runs; but "
    "the program keeps nothing if another run claims that key before it ends. Within one "
    "program, calls pass the claims it took by themselves; give a later program the claim's id "
    f"in its `{CLAIMS}`, and each of its calls passes it. Release a claim in a later program, "
    "once the change made under it is kept."
)
_OWNER_RELEASES = (
    " As the app's owner, you may release anyone's claim with "
    f"`{CLIQUET}.{RELEASE_CLAIM}(...)`, by its id or by a key it holds, for a run that is stuck."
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
    call = f"{CLIQUET}.{HISTORY}(limit=5)"
    if example is not None:
        first = next((one for one in example.parameters if one.required), None)
        given = f"{first.name}=..." if first else ""
        call = f"{NAME}.{example.name}({given})"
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
    on = CLIQUET if method.kind == "builtin" else NAME
    call = f"{on}.{method.name}({_call_parameters(method)})"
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
