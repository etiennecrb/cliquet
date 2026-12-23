"""What a caller may use of an app: its actions, queries and views, by its manifest, and the
built-in functions and tools, the same in every app.

`BUILT_IN` is the one table of the built-ins: for each, what it takes, who gets it, what
answers it, and what the server's instructions say of it. A program calls each as a function
of `cliquet`, apart from the app's own on `app`, but `ask_for_file`, a tool, which opens a
panel. The MCP server answers them, and checks a call's arguments against it. It imports
nothing of MCP, so the worker checks a screen's calls without loading it.

What Cliquet adds to a program, and to a view's tool, is named without a prefix:
`request_id`, `remark`, `if_unchanged_since`, `transaction` and `claims`. A screen's call
gives an action's or a query's beside its arguments, never among them.
"""

import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, time
from typing import Any, Final, Literal, get_args

from pydantic_core.core_schema import ErrorType

from cliquet import claim_rules
from cliquet.limits import MAX_INBOX_ADD, amount_text

# What no name of an app's own may start with: what Cliquet does itself has names that do,
# such as an undo's `app_revert` in the history.
PREFIX = "app_"
# The arguments the server adds: `request_id`, `remark` and `if_unchanged_since` to a program
# that changes data, and `transaction` to a program and a view, and to the built-in tools on
# the history, for a role that writes.
REQUEST_ID = "request_id"
TRANSACTION = "transaction"
REMARK = "remark"
# A form's field for the person's remark on the change its action makes: a name no argument of
# an app's may have, so it is never one of the action's own.
FORM_REMARK = "app_remark"
UNCHANGED = "if_unchanged_since"
# What the server adds to a program's answer: the version of the data it read or left, the id
# of its commit, which a program takes back as `if_unchanged_since`.
DATA_VERSION = "data_version"
# How long a remark may be, in characters, on one line.
MAX_REMARK = 200
REQUEST_ID_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": (
        "Optional. A unique id for this call, such as a UUID. When you retry after a "
        "timeout or a lost connection, send the same id: a call already done isn't done twice."
    ),
}
REMARK_SCHEMA: dict[str, Any] = {
    "type": "string",
    "maxLength": MAX_REMARK,
    "description": (
        "Why this change: what the person asked for, or the source it came from, such as "
        f'"statement of March, line 14". One line, at most {MAX_REMARK} characters, kept for '
        "good in the app's history with the change, where whoever may read the change reads "
        "it. Send one with every change. Leave out people's names and the values: the change "
        "holds the values, and history can't forget either."
    ),
}
REVERT_REMARK_SCHEMA: dict[str, Any] = {
    **REMARK_SCHEMA,
    "description": (
        "Why you undo this change: what the person asked for, or what was wrong with it, such "
        f'as "entered twice". One line, at most {MAX_REMARK} characters, kept for good in the '
        "app's history with the undo. Send one with every undo. Leave out people's names and "
        "the values."
    ),
}
UNCHANGED_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": (
        f"Optional. The `{DATA_VERSION}` of an earlier answer. Send it when this change depends "
        "on what that answer told you: if the data changed since, it is refused without "
        "running, and you read again and decide again."
    ),
}
COMMIT_SCHEMA: dict[str, Any] = {
    "type": ["string", "null"],
    "description": "The commit that kept the change: null when nothing had to change.",
}
FILES_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": "The data files the change wrote.",
}


def result_is_wrapped(output_schema: dict[str, Any] | None) -> bool:
    """MCP results are objects: a query returning anything else is served as {"result": ...}."""
    return output_schema is not None and output_schema.get("type") != "object"


# What a screen's data-then-result names for an action's whole result, when it isn't an object.
WHOLE_RESULT = "result"


def result_fields(output_schema: object) -> tuple[set[str], bool] | None:
    """The fields of an action's result a screen may set its view's arguments from, and whether
    the one field, `WHOLE_RESULT`, is the whole value: None if it returns nothing.

    An object offers its properties, and so does an optional model (`-> Booking | None`). Any
    other value offers only `WHOLE_RESULT`. The schema comes from a sandbox: read defensively.
    """
    if output_schema is None:
        return None
    if not isinstance(output_schema, dict):
        return {WHOLE_RESULT}, True
    model = _model_of(output_schema, output_schema)
    if model is None:
        branches = output_schema.get("anyOf")
        if isinstance(branches, list) and {"type": "null"} in branches:
            others = [branch for branch in branches if branch != {"type": "null"}]
            model = _model_of(others[0], output_schema) if len(others) == 1 else None
    if model is None:
        return {WHOLE_RESULT}, True
    properties = model.get("properties")
    return {str(name) for name in properties} if isinstance(properties, dict) else set(), False


def _model_of(schema: object, root: dict[str, Any]) -> dict[str, Any] | None:
    """The object schema `schema` is, or refers to within `root`'s `$defs`, or None."""
    if isinstance(schema, dict) and isinstance(ref := schema.get("$ref"), str):
        defs = root.get("$defs")
        name = ref.removeprefix("#/$defs/")
        schema = defs.get(name) if isinstance(defs, dict) and name != ref else None
    if isinstance(schema, dict) and schema.get("type") == "object":
        return schema
    return None


# The text pydantic reads as a boolean, in any case.
_BOOLEAN_TEXT = frozenset({"0", "off", "f", "false", "n", "no", "1", "on", "t", "true", "y", "yes"})
# How deep `fits` follows a schema: one a sandbox answered may refer to itself.
_FIT_DEPTH = 32


def fits(value: object, schema: object, root: object = None) -> bool:
    """Whether a JSON value fits one of an app's argument schemas, as pydantic's lax mode
    takes a value a view sends: an int for a float, ISO text for a date, seconds for a length
    of time. `root` holds the `$defs` a `$ref` names: the schema itself without it.

    It reads `type`, `enum`, `const`, `anyOf`, `oneOf`, `allOf`, `$ref`, `items`,
    `properties`, `required` and `additionalProperties`, and the formats date and date-time,
    and accepts whatever else the schema says: it may pass what the call then refuses, never
    the reverse. The schema comes from a sandbox: read defensively.
    """
    return _fits(value, schema, schema if root is None else root, 0, {})


def _fits(
    value: object, schema: object, root: object, depth: int, met: dict[tuple[int, str], bool]
) -> bool:
    """`fits`, `depth` schemas down. `met` holds whether each value fits each `$ref` it was read
    by: a schema that leads back to itself is so read once, not once for every path to it."""
    if depth > _FIT_DEPTH or not isinstance(schema, dict):
        return True
    ref = schema.get("$ref")
    if isinstance(ref, str):
        key = (id(value), ref)
        if key not in met:
            met[key] = True  # while it is read: meeting it again inside itself says nothing more
            met[key] = _fits(value, defined(ref, root), root, depth + 1, met)
        if not met[key]:
            return False
    if "const" in schema and value != schema["const"]:
        return False
    # Python's == mirrors pydantic's Literal: 1.0 and True are 1, never "1".
    enum = schema.get("enum")
    if isinstance(enum, list) and value not in enum:
        return False

    def each(key: str) -> list[bool]:
        branches = schema.get(key)
        branches = branches if isinstance(branches, list) else []
        return [_fits(value, one, root, depth + 1, met) for one in branches]

    # oneOf as anyOf: a value that fits two of its branches isn't refused here.
    for key in ("anyOf", "oneOf"):
        fitting = each(key)
        if fitting and not any(fitting):
            return False
    if not all(each("allOf")):
        return False
    kinds = schema.get("type")
    if isinstance(kinds, str):
        kinds = [kinds]
    if not isinstance(kinds, list) or not kinds:
        return True
    return any(_fits_type(value, kind, schema, root, depth, met) for kind in kinds)


def defined(ref: str, root: object) -> object:
    """The schema a `$ref` names in the root's `$defs`, or None, which fits anything."""
    defs = root.get("$defs") if isinstance(root, dict) else None
    name = ref.removeprefix("#/$defs/")
    return defs.get(name) if isinstance(defs, dict) and name != ref else None


def edited(schema: object, root: object) -> Literal["choice", "yes/no"] | None:
    """How a grid's cell edits an argument of this schema: a choice, a `Literal` or an enum
    with a value other than null, or a yes/no, a bool. None for any other type. An optional
    one, `| None`, is the same. `root` holds the `$defs` a `$ref` names."""
    node = _unwrapped(schema, root)
    if node is None:
        return None
    enum = node.get("enum")
    if isinstance(enum, list):
        return "choice" if any(value is not None for value in enum) else None
    return "yes/no" if node.get("type") == "boolean" else None


def items_of(schema: object, root: object) -> object | None:
    """The schema of each item of a list argument of this schema, such as `list[str]`, or
    None when it takes no list. An optional one, `| None`, is the same, and a list of anything
    gives `{}`. `root` holds the `$defs` a `$ref` names."""
    node = _unwrapped(schema, root)
    if node is None or node.get("type") != "array":
        return None
    return node.get("items", {})


def _unwrapped(schema: object, root: object) -> dict[str, Any] | None:
    """The object schema `schema` is, its `$ref`s followed and its `| None` taken off, or
    None when it is several types."""
    node = _followed(schema, root)
    branches = node.get("anyOf") if node else None
    if isinstance(branches, list):
        others = [
            one for one in branches if not (isinstance(one, dict) and one.get("type") == "null")
        ]
        node = _followed(others[0], root) if len(others) == 1 else None
    return node


def _followed(schema: object, root: object) -> dict[str, Any] | None:
    """The object schema `schema` is, its `$ref`s followed within `root`, or None."""
    for _ in range(_FIT_DEPTH):
        if not (isinstance(schema, dict) and isinstance(ref := schema.get("$ref"), str)):
            break
        schema = defined(ref, root)
    return schema if isinstance(schema, dict) and "$ref" not in schema else None


def _fits_type(
    value: object,
    kind: object,
    schema: dict[str, Any],
    root: object,
    depth: int,
    met: dict[tuple[int, str], bool],
) -> bool:
    """Whether a value is of one JSON type, as pydantic's lax mode reads it."""
    number = isinstance(value, int | float)  # True and False included, as pydantic takes them
    if kind == "null":
        return value is None
    if kind == "boolean":
        if isinstance(value, str):
            return value.strip().lower() in _BOOLEAN_TEXT
        return number and value in (0, 1)
    if kind == "integer":
        read = _number(value) if isinstance(value, str) else value if number else None
        return isinstance(read, int) or (isinstance(read, float) and read.is_integer())
    if kind == "number":
        return number or (isinstance(value, str) and _number(value) is not None)
    if kind == "string":
        return _fits_text(value, schema.get("format"))
    if kind == "array":
        if not isinstance(value, list):
            return False
        items = schema.get("items")
        return all(_fits(one, items, root, depth + 1, met) for one in value)
    if kind == "object":
        if not isinstance(value, dict):
            return False
        properties = schema.get("properties")
        properties = properties if isinstance(properties, dict) else {}
        required = schema.get("required")
        if isinstance(required, list) and any(name not in value for name in required):
            return False
        # A dict's values fit `additionalProperties`; a model's other keys are left to the call.
        others = schema.get("additionalProperties")
        return all(
            _fits(one, properties.get(name, others), root, depth + 1, met)
            for name, one in value.items()
        )
    return True


def _fits_text(value: object, form: object) -> bool:
    """Whether a value fits a string of this format: a date as ISO text, a moment as ISO text
    or seconds, a length of time as ISO text or seconds. Any other format is accepted."""
    seconds = isinstance(value, int | float)
    if form == "date":
        if not isinstance(value, str):
            return seconds  # pydantic takes a moment at midnight, as its seconds
        try:
            moment = datetime.fromisoformat(value.strip())
        except ValueError:
            return False
        # A date, or a moment at midnight, as pydantic reads it.
        return moment.time() == time()
    if form == "date-time":
        if not isinstance(value, str):
            return seconds
        try:
            datetime.fromisoformat(value.strip())
        except ValueError:
            return _number(value) is not None
        return True
    if form is None:
        return isinstance(value, str)
    # Another format, such as a length of time's, which pydantic also takes as its seconds.
    return isinstance(value, str | int | float)


def _number(text: str) -> float | None:
    """The number a text writes, as pydantic reads one, or None."""
    try:
        return float(text.strip())
    except ValueError:
        return None


# The names a program reaches the app's own functions by, and Cliquet's built-ins.
APP: Final = "app"
CLIQUET: Final = "cliquet"
TRANSACTION_SCHEMA: dict[str, Any] = {
    "type": "string",
    "description": (
        f"Optional. The id {CLIQUET}.begin_transaction() gave: the call reads or changes that "
        "transaction's data, which is kept only once you commit it."
    ),
}
# The built-in functions a program calls on `cliquet`, with no prefix: an app's own function
# may have the same name, which a program calls on `app`.
HISTORY = "history"
CHANGES_SINCE = "changes_since"
REVERT = "revert"
BEGIN_TRANSACTION = "begin_transaction"
TRANSACTION_CALLS = "transaction_calls"
COMMIT_TRANSACTION = "commit_transaction"
ROLLBACK_TRANSACTION = "rollback_transaction"
TAKE_CLAIM = "take_claim"
RENEW_CLAIM = "renew_claim"
RELEASE_CLAIM = "release_claim"
NEEDS_YOU = "needs_you"
DISMISS = "dismiss"
EFFECT_DONE = "effect_done"
EFFECT_FAILED = "effect_failed"
EFFECTS = "effects"
INBOX_ADD = "inbox_add"
INBOX = "inbox"
INBOX_ITEM = "inbox_item"
# What renewing and releasing a claim take, its id.
CLAIM_ID = "claim"
# The claims a program is given, taken in earlier programs: every call it makes passes them.
CLAIMS = "claims"
CLAIMS_SCHEMA: dict[str, Any] = {
    "type": "array",
    "items": {"type": "string"},
    "description": (
        f"Optional. The ids of claims you took in earlier programs, as {CLIQUET}.{TAKE_CLAIM}() "
        "gave them: each of the program's calls works under them, and under those it takes "
        "itself. Each must be your own, and live."
    ),
}
# How to use a transaction: in the instructions, and begin_transaction's description and
# answer.
STEPS = (
    f"run programs with its id as `{TRANSACTION}`, read the result with the app's queries or "
    f"show it with a view, then call {CLIQUET}.{COMMIT_TRANSACTION}(...) or "
    f"{CLIQUET}.{ROLLBACK_TRANSACTION}(...)"
)
# What Cliquet does itself reads in the history as an action no app's action can have: an
# invariant's `ctx.action`, and what the history reads a change as. Kept in each commit, so
# never renamed.
# The action an undo's change reads as, by its trailer.
REVERT_ACTION = "app_revert"
# The tool that runs a program over the app's functions.
EXECUTE = "execute"
# The action a program's kept change reads as, with the action calls it made.
EXECUTE_ACTION = "app_execute"
# The action of the commit that keeps a transaction, which the history never lists: it is
# Cliquet's, so a write cut off after it is finished (`repair`).
COMMIT_ACTION = "app_commit_transaction"
# The tool that makes a reference to a file the person uploads, for an action's file argument.
ASK_FOR_FILE = "ask_for_file"
# The hidden tool a screen calls the app with, on the app's address and the person's alike:
# one of the app's actions, queries or views, by its kind and name. No view may take its name.
SCREEN_CALL = "screen_call"
SCREEN_KINDS = ("action", "query", "view")
# A publish: the action it reads as in the history, by its `App-Version` trailer, whatever
# its label, and the action its migration's change is checked as, since the publish keeps it.
PUBLISH = "app_publish"
# A check of the data as it is, which changes nothing: before a version goes live, and when
# the app is checked.
CHECK = "app_check"
# A test's `world.change`: an edit of the data that no action made.
CHANGE = "app_change"
# What every built-in tool's description ends with.
SAME = "This is a built-in tool, the same in every Cliquet app."


def listed(names: list[str]) -> str:
    """Names joined as a sentence lists them: a, b and c. No names make an empty string."""
    if not names:
        return ""
    return " and ".join(filter(None, [", ".join(names[:-1]), names[-1]]))


def reserved(name: str) -> bool:
    """Whether a name is Cliquet's: it starts with `app_`, in any case."""
    return name.casefold().startswith(PREFIX)


@dataclass(frozen=True)
class Access:
    """What a caller's role may use of the app's actions, queries and views, by name, with
    their manifest, and the kinds of claim it may take. `claims` says whether the app declares
    any kind, `completes` whether any of its actions completes one, so that it lists what was
    dropped, `effects` whether any of its actions is an effect, so that it has an outbox,
    `inbox` whether it declares a kind of item, so that it has an inbox, and `owner` whether
    the caller is the app's owner, who may release any claim.

    `adds` holds the kinds of item the caller may add to the inbox, and `handles` those it may
    read, claim and complete, by name, with their manifest: every kind for the owner. A kind's
    handler, which only the inbox calls, is none of the caller's actions."""

    actions: dict[str, dict[str, Any]]
    queries: dict[str, dict[str, Any]]
    views: dict[str, dict[str, Any]]
    kinds: dict[str, dict[str, Any]] = field(default_factory=dict)
    claims: bool = False
    owner: bool = False
    completes: bool = False
    effects: bool = False
    inbox: bool = False
    adds: dict[str, dict[str, Any]] = field(default_factory=dict)
    handles: dict[str, dict[str, Any]] = field(default_factory=dict)

    @property
    def writes(self) -> bool:
        """Whether the role may call an action, and so use transactions."""
        return bool(self.actions)

    @property
    def releases(self) -> bool:
        """Whether the caller may release claims: those it takes, or as the app's owner,
        anyone's."""
        return bool(self.kinds) or (self.claims and self.owner)


def access(manifest: dict[str, Any], role: str | None, *, owner: bool = False) -> Access:
    """What a caller with `role` may use of the app whose manifest this is: `owner` says the
    caller is the app's owner."""

    def usable(kind: str) -> dict[str, dict[str, Any]]:
        return {
            spec["name"]: spec
            for spec in manifest.get(kind, [])
            if spec["roles"] is None or role in spec["roles"]
        }

    # Of every action, not only the role's: a role that only reads may act on what was dropped.
    completes = any(spec.get("completes") for spec in manifest.get("actions", []))
    effects = any(isinstance(spec.get("effect"), dict) for spec in manifest.get("actions", []))
    inbox = manifest.get("inbox", [])
    # A kind's handler is called by the inbox alone, as the caller that added an item.
    handled = handlers(manifest)
    actions = {name: spec for name, spec in usable("actions").items() if name not in handled}

    def inbox_kinds(word: str) -> dict[str, dict[str, Any]]:
        return {kind["name"]: kind for kind in inbox if owner or role in kind[word]}

    return Access(
        actions=actions,
        queries=usable("queries"),
        views=usable("views"),
        kinds=usable("claimables"),
        claims=bool(manifest.get("claimables")),
        owner=owner,
        completes=completes,
        effects=effects,
        inbox=bool(inbox),
        adds=inbox_kinds("add"),
        handles=inbox_kinds("roles"),
    )


def handlers(manifest: Mapping[str, Any]) -> set[str]:
    """The actions that handle a kind of item of the app's inbox, by name: only the inbox
    calls them, so they are no caller's function."""
    return {kind["handler"] for kind in manifest.get("inbox", []) if kind.get("handler")}


class NoSuchRole(ValueError):
    """A role that isn't one of the app's. The message says which roles it has."""

    @property
    def sentence(self) -> str:
        """The message as a sentence of its own, with its capital and full stop. The role
        names in it keep their case."""
        text = str(self)
        return f"{text[:1].upper()}{text[1:]}."


def app_role(manifest: dict[str, Any], role: str | None) -> str | None:
    """`role`, if a caller of the app whose manifest this is may act with it: one of its
    roles, or None for an app without roles. Raises `NoSuchRole` otherwise."""
    roles = manifest["roles"]
    if not roles:
        if role is not None:
            raise NoSuchRole(f"the app has no roles, so not {role}: use - for the role")
        return None
    if role not in roles:
        raise NoSuchRole(f"the app has no role {role or '-'}. Its roles are: {', '.join(roles)}")
    return role


@dataclass(frozen=True)
class BuiltIn:
    """A tool of every app: what it takes, and who gets it. Its answer is the MCP server's."""

    name: str
    # The method of the MCP server's `AppServer` that answers it.
    handler: str
    # What it does: its description says that, then that every app has it.
    does: str
    # Its own arguments, for a caller with this access.
    arguments: Callable[[Access], dict[str, Any]]
    required: tuple[str, ...] = ()
    gets: Callable[[Access], bool] = lambda access: True
    # Whether it takes `transaction`, as a program and a view do: the call
    # then reads or changes that transaction's data.
    in_transaction: bool = False
    # What the server's instructions say of it, to a caller who gets it.
    instructions: Callable[[Access], str] = lambda access: ""
    # What Cliquet adds to its arguments as a tool, as to an action's: a program gives them to
    # the whole program instead.
    adds: Callable[[Access], dict[str, Any]] = lambda access: {}

    @property
    def description(self) -> str:
        """The tool's description: what it does, and that it is the same in every app."""
        return f"{self.does} {SAME}"

    def schema(self, access: Access, *, program: bool = False) -> dict[str, Any]:
        """The tool's input schema, for a caller with `access`: as a function of a `program`,
        only its own arguments."""
        properties = self.arguments(access)
        if not program:
            properties |= self.adds(access)
            if self.in_transaction and access.writes:
                properties[TRANSACTION] = TRANSACTION_SCHEMA
        schema: dict[str, Any] = {"type": "object", "properties": properties}
        if self.required:
            schema["required"] = list(self.required)
        return schema

    def problem(
        self, access: Access, arguments: dict[str, Any], *, program: bool = False
    ) -> str | None:
        """What is wrong with a call's `arguments`, by the tool's schema for a caller with
        `access`, or as a function of a `program`, or None: an argument it doesn't take, a
        required one missing, or a value of the wrong type or past a limit. A null, or an
        empty required string, counts as left out."""
        properties = self.schema(access, program=program)["properties"]
        found: list[str] = []
        unknown = [key for key in arguments if key not in properties]
        if unknown:
            found.append(unknown_text(self.name, unknown, list(properties)))
        for key in self.required:
            # An empty string names nothing either: "commit": "" is still a missing commit.
            if arguments.get(key) in (None, ""):
                found.append(_missing_text(key, properties[key]["description"]))
        for key, value in arguments.items():
            if key in properties and value is not None:
                wrong = _value_problem(key, value, properties[key])
                if wrong is not None:
                    found.append(wrong)
        return " ".join(found) or None


def _value_problem(key: str, value: object, schema: dict[str, Any]) -> str | None:
    """What is wrong with one argument's value, by its schema's type and limits, if anything."""
    kind = schema.get("type")
    if kind == "integer":
        low, high = schema.get("minimum"), schema.get("maximum")
        whole = isinstance(value, int) and not isinstance(value, bool)
        if whole and (low is None or low <= value) and (high is None or value <= high):
            return None
        within = f" from {low} to {high}" if low is not None and high is not None else ""
        return f"{key} must be a whole number{within}."
    if kind == "string" and not isinstance(value, str):
        return f"{key} must be a string."
    if kind == "object" and not isinstance(value, dict):
        return f"{key} must be an object."
    if kind == "array":
        items = schema.get("items", {}).get("type")
        if not isinstance(value, list):
            return f"{key} must be a list."
        if items == "string" and not all(isinstance(one, str) for one in value):
            return f"{key} must be a list of strings."
    return None


def takes_text(takes: list[str]) -> str:
    """The sentence that says which arguments a tool takes."""
    return f"It takes {listed(takes) if takes else 'no arguments'}."


def unknown_text(name: str, unknown: list[str], takes: list[str]) -> str:
    """The sentences for arguments a tool doesn't take, and those it takes."""
    return f"{name} doesn't take {listed(unknown)}. {takes_text(takes)}"


def wrong_arguments(
    name: str, errors: Sequence[Any], takes: dict[str, str | None], given: dict[str, Any]
) -> str:
    """What is wrong with the arguments given to an app's tool, one line per problem."""
    # From the `errors` of a Pydantic validation error: arguments it doesn't take, first, then
    # one missing, or a wrong value. `takes` maps each argument by its public name to the
    # description the app gave it, which a problem with that argument repeats.
    unknown: list[str] = []
    lines: list[str] = []
    for error in errors:
        loc, kind = tuple(error["loc"]), error["type"]
        path = _path(loc, given, kind == "missing")
        if kind == "extra_forbidden" and len(loc) == 1:
            unknown.append(path)
            continue
        if kind == "extra_forbidden":
            line = f"{_path(loc[:-1], given, False)} doesn't take {loc[-1]}."
        elif kind == "missing":
            line = _missing_text(path, takes.get(path))
        else:
            line = _wrong_value(path, kind, error["msg"], takes.get(path))
        if line not in lines:
            lines.append(line)
    if unknown:
        lines.insert(0, unknown_text(name, unknown, list(takes)))
    return "\n".join(lines)


# The subject of a Pydantic message on a value, such as "Input" in "Input should be greater
# than 0", whose place the argument's name takes. Only in Pydantic's own kinds of error: the
# text of an app's own is the app's.
_SUBJECT = re.compile(r"[A-Z][A-Za-z]*(?: input)? should ")
_PYDANTIC_KINDS = frozenset(get_args(ErrorType))
# Pydantic's kinds of error on a value past a limit, whose message says the limit in full,
# such as "should be greater than 0": the argument's description would only repeat it.
_LIMITS = frozenset(
    {
        "greater_than",
        "greater_than_equal",
        "less_than",
        "less_than_equal",
        "multiple_of",
        "too_short",
        "too_long",
        "string_too_short",
        "string_too_long",
        "bytes_too_short",
        "bytes_too_long",
        "decimal_max_digits",
        "decimal_max_places",
        "decimal_whole_digits",
    }
)
# What Pydantic puts before the text of an error raised in a validator: the app's own words.
_RAISED = ("Value error, ", "Assertion failed, ")


def _path(loc: tuple[Any, ...], given: Any, missing: bool) -> str:
    """Where a problem is in the arguments `given`, by public names, such as lines[0].quantity.
    A step of `loc` that is no key or index of what was given, such as the member of a union
    that Pydantic names, is left out, except the last step of a `missing` key."""
    parts: list[str] = []
    value = given
    for i, step in enumerate(loc):
        last = i == len(loc) - 1
        if isinstance(step, int) and isinstance(value, list) and -len(value) <= step < len(value):
            parts.append(f"[{step}]")
            value = value[step]
        elif (
            isinstance(step, str)
            and isinstance(value, dict)
            and (step in value or (last and missing))
        ):
            parts.append(f".{step}" if parts else step)
            value = value.get(step)
    return "".join(parts)


def _wrong_value(path: str, kind: str, message: str, description: str | None) -> str:
    """A wrong value at `path`, from Pydantic's `message` of what it should be, with the
    argument's `description`, if the app gave one and the message doesn't say a limit."""
    raised = next((message.removeprefix(p) for p in _RAISED if message.startswith(p)), None)
    subject = _SUBJECT.match(message) if kind in _PYDANTIC_KINDS else None
    if not path:
        text = raised or message
    elif raised is not None:
        text = f"{path} is wrong: {raised}"
    elif subject is not None:
        text = f"{path} should {message[subject.end() :]}"
    else:
        text = f"{path} is wrong: {message}"
    text = text.rstrip().removesuffix(".")
    if description is None or not description.strip() or kind in _LIMITS:
        return f"{text}."
    return f"{text}: {_lowered(description)}"


def _missing_text(key: str, description: str | None) -> str:
    """The sentence for a required argument left out, with its description if it has one."""
    if description is None or not description.strip():
        return f"{key} is required."
    return f"{key} is required: {_lowered(description)}"


def _lowered(sentence: str) -> str:
    """A description, as the end of a sentence with its full stop: "The id." becomes "the
    id.". A first word in capitals, such as "SKU" or "I", keeps them."""
    sentence = sentence.strip()
    first = sentence.split(maxsplit=1)[0] if sentence else ""
    if not (first.isupper() and (len(first) > 1 or first == "I")):
        sentence = sentence[:1].lower() + sentence[1:]
    return sentence if sentence.endswith((".", "!", "?")) else f"{sentence}."


_SINCE = {
    "type": "string",
    "description": (
        "A time in ISO 8601, with its zone, such as 2026-11-01T00:00:00+01:00, or a version "
        f"of the data, such as an answer's `{DATA_VERSION}`."
    ),
}
# How many changes `history` lists when the caller doesn't say.
HISTORY_LIMIT = 20
_LIMIT = {"type": "integer", "minimum": 1, "maximum": 200, "default": HISTORY_LIMIT}
_COMMIT = {
    "type": "string",
    "description": f"A commit id from {CLIQUET}.{HISTORY}(), in full or its first 7+ characters.",
}
_ID = {"type": "string", "description": f"The id {CLIQUET}.{BEGIN_TRANSACTION}() gave."}


def _changes_since(access: Access) -> dict[str, Any]:
    return {
        "query": {
            "type": "string",
            "enum": list(access.queries),
            "description": "One of your queries.",
        },
        "arguments": {
            "type": "object",
            "description": "The query's arguments, as you would call it.",
            "default": {},
        },
        "since": _SINCE,
    }


def _writes(access: Access) -> bool:
    return access.writes


def _queries(access: Access) -> bool:
    """Whether the caller gets `changes_since`: a role without queries would learn
    nothing from it."""
    return bool(access.queries)


def file_actions(access: Access) -> dict[str, str]:
    """The caller's actions that take a file, each with its file argument's name. A manifest
    made by an SDK before file arguments names none."""
    found = {name: spec.get("file_argument") for name, spec in access.actions.items()}
    return {name: argument for name, argument in found.items() if isinstance(argument, str)}


def _takes_files(access: Access) -> bool:
    """Whether the caller gets `ask_for_file`: one of their actions takes a file."""
    return bool(file_actions(access))


def _ask_for_file(access: Access) -> dict[str, Any]:
    return {
        "action": {
            "type": "string",
            "enum": list(file_actions(access)),
            "description": "The action that takes the file.",
        },
        "argument": {
            "type": "string",
            "description": "Optional. The action's argument that is the file: its only one.",
        },
    }


def _claims(access: Access) -> bool:
    """Whether the caller gets `take_claim` and `renew_claim`: its role may claim a
    kind the app declares."""
    return bool(access.kinds)


def _releases(access: Access) -> bool:
    return access.releases


def kinds_text(access: Access) -> str:
    """The kinds of claim the caller's role may take, each with what its values are."""
    return "; ".join(f"{name}: {kind['description']}" for name, kind in access.kinds.items())


_MINUTES = {
    "type": "integer",
    "minimum": claim_rules.MIN_MINUTES,
    "maximum": claim_rules.MAX_MINUTES,
    "description": (
        "Optional. How long the claim lasts, in minutes from now: by default its kinds' own "
        "length, and at most their longest."
    ),
}


def _take_claim(access: Access) -> dict[str, Any]:
    return {
        "keys": {
            "type": "array",
            "items": {"type": "string"},
            "description": (
                f"The keys to claim, at most {claim_rules.MAX_KEYS}, each <kind>:<value>, such "
                f"as request:r-12, of the kinds you may claim. {kinds_text(access)}."
            ),
        },
        "minutes": _MINUTES,
    }


_CLAIM_ID = {
    "type": "string",
    "description": f"The id {CLIQUET}.{TAKE_CLAIM}() gave, such as c-…",
}


def _release_claim(access: Access) -> dict[str, Any]:
    if not access.owner:
        return {CLAIM_ID: _CLAIM_ID}
    described = (
        f"The id {CLIQUET}.{TAKE_CLAIM}() gave, such as c-…, or, as you are the app's owner, a "
        "key the claim holds, such as request:r-12: you may release anyone's."
    )
    return {CLAIM_ID: {"type": "string", "description": described}}


# The most items `needs_you` lists, and how many when the caller doesn't say.
NEEDS_YOU_MOST = 100
NEEDS_YOU_LIMIT = 20


def _completes(access: Access) -> bool:
    """Whether the caller gets `needs_you`: an action of the app completes a claimable, or
    the app has an effect, or an inbox."""
    return access.completes or access.effects or access.inbox


def _dismisses(access: Access) -> bool:
    """Whether the caller gets `dismiss`: the app's owner, in an app that lists what needs
    them."""
    return _completes(access) and access.owner


# The most effects `effects` lists, and how many when the caller doesn't say.
EFFECTS_MOST = 100
EFFECTS_LIMIT = 20


def _reports(access: Access) -> bool:
    """Whether the caller gets `effect_done`, `effect_failed` and `effects`: in an app with
    effects, a role that may claim one, or the app's owner."""
    once = any(kind.get("once") for kind in access.kinds.values())
    return access.effects and (once or access.owner)


_REPORTED = {
    "claim": {
        "type": "string",
        "description": (
            "The claim the effect's change, or take_claim, gave you, such as c-…: give it, or "
            "the key."
        ),
    },
    "key": {
        "type": "string",
        "description": (
            "Only once the effect is ambiguous, its key, such as tell_customer:d-7, when you "
            "checked what happened: give it, or the claim."
        ),
    },
}


# The most items `inbox` lists, and how many when the caller doesn't say.
INBOX_MOST = 100
INBOX_LIMIT = 20
# What `inbox` lists, by status: "claimed" is a waiting item a live claim holds.
INBOX_STATUSES = ("waiting", "claimed", "done")
# What an action's file argument takes for a file of an inbox item: this, then the item's key, a
# slash and the file's name, such as inbox:ticket:i-41/contract.pdf.
INBOX_FILE = "inbox:"
# The source of an item a person adds from the app's page on the server, each with an id of its
# own.
INBOX_PAGE = "page"


def _adds(access: Access) -> bool:
    """Whether the caller gets `inbox_add`: its role may add items of a kind, or it is the
    app's owner, in an app with an inbox."""
    return bool(access.adds)


def _handles(access: Access) -> bool:
    """Whether the caller gets `inbox` and `inbox_item`: its role may handle items of a kind,
    or it is the app's owner, in an app with an inbox."""
    return bool(access.handles)


def _inbox_kinds(kinds: dict[str, dict[str, Any]]) -> str:
    """Kinds of item, each with what its items are."""
    return "; ".join(f"{name} ({kind['description']})" for name, kind in kinds.items())


def _inbox_add(access: Access) -> dict[str, Any]:
    return {
        "kind": {
            "type": "string",
            "enum": list(access.adds),
            "description": f"The kind of item: {_inbox_kinds(access.adds)}.",
        },
        "source": {
            "type": "string",
            "description": (
                "Where the item comes from, such as helpdesk: 1 to 200 printable characters."
            ),
        },
        "id": {
            "type": "string",
            "description": (
                "Its id there, such as the ticket's number: with the kind and the source, it "
                "names one item, so adding it again adds nothing."
            ),
        },
        "subject": {"type": "string", "default": "", "description": "Its subject, as it came."},
        "text": {"type": "string", "default": "", "description": "Its text, as it came."},
        "fields": {
            "type": "object",
            "description": "Optional. Its other fields, as it came, as a JSON object.",
        },
        "files": {
            "type": "object",
            "description": (
                "Optional. Its files, each name with its bytes in base64: at most "
                f"{amount_text(MAX_INBOX_ADD)} in all."
            ),
        },
    }


def _inbox(access: Access) -> dict[str, Any]:
    return {
        "kind": {
            "type": "string",
            "enum": list(access.handles),
            "description": (
                f"Optional. Only the items of this kind: {_inbox_kinds(access.handles)}."
            ),
        },
        "status": {
            "type": "string",
            "enum": list(INBOX_STATUSES),
            "default": INBOX_STATUSES[0],
            "description": "The items in this status.",
        },
        "subject": {
            "type": "string",
            "description": "Optional. Only the items of this subject, exactly.",
        },
        "limit": {"type": "integer", "minimum": 1, "maximum": INBOX_MOST, "default": INBOX_LIMIT},
    }


_ITEM_KEY = {
    "type": "string",
    "description": f"The item's key, such as ticket:i-41, as {CLIQUET}.{INBOX}() lists it.",
}


def _inbox_instructions(access: Access) -> str:
    """What the instructions say of the inbox, to a caller who may handle its items."""
    return (
        "Items wait in the app's inbox, outside its data, until one of its actions gives them "
        f"an outcome: list them with `{CLIQUET}.{INBOX}()`, read one with "
        f"`{CLIQUET}.{INBOX_ITEM}(key=...)`, claim it with `{CLIQUET}.{TAKE_CLAIM}(...)`, then "
        "call the action that completes it, which takes the item by its key's part after the "
        "colon, such as `i-41` for `ticket:i-41`."
    )


def _needs_you_instructions(access: Access) -> str:
    """What the instructions say of `needs_you`: each source it lists in this app."""
    waiting = [
        what
        for what, has in (("the effects", access.effects), ("the inbox items", access.inbox))
        if has
    ]
    sources = ["what was dropped before it was completed"] if access.completes else []
    sources += waiting
    if waiting:
        sources[-1] += " that need someone"
    see = f"{listed(sources)} with `{CLIQUET}.{NEEDS_YOU}()`."
    if access.completes:
        return (
            "Complete what you claim, done or set aside, and never release what you didn't "
            f"finish: see {see}"
        )
    return f"See {see}"


def _begin_instructions(access: Access) -> str:
    begin = f"`{CLIQUET}.{BEGIN_TRANSACTION}()`"
    text = f"To check changes before they are kept, call {begin}, then {STEPS}."
    if _queries(access):
        text += (
            f" In a transaction, `{CLIQUET}.{CHANGES_SINCE}(...)` from the `{DATA_VERSION}` "
            f"{begin} answers shows what your calls change in a query."
        )
    text += f" `{CLIQUET}.{TRANSACTION_CALLS}(...)` lists the calls a transaction holds."
    return text + " A transaction is dropped an hour after its last change."


BUILT_IN: dict[str, BuiltIn] = {
    tool.name: tool
    for tool in (
        BuiltIn(
            HISTORY,
            "_history",
            "Your latest changes to the data, or every change if you are the app's owner, "
            "newest first: who made each, with which action and which files changed, and "
            "`agent`, the name of the API token it was made with, if any. A program's change "
            f"reads as {EXECUTE_ACTION}, with `calls`, each action it called in order. A new "
            f"version that changed the data reads as {PUBLISH}. With `since`, only those made "
            "after that version, or at that time or after: a time may list one made a little "
            "before, and never misses one made after. Inside a program kept as one change, "
            f"its own calls are listed too, with ids only a `{CLIQUET}.{REVERT}(...)` in the same "
            "program can use: once it ends they are one change, whose id is the answer's "
            "`commit`.",
            lambda access: {"limit": _LIMIT, "since": _SINCE},
            in_transaction=True,
            instructions=lambda access: (
                f"Every change is recorded: see yours with `{CLIQUET}.{HISTORY}()`."
            ),
        ),
        BuiltIn(
            CHANGES_SINCE,
            "_changes_since",
            "What changed in one of your queries' answers since a version of the data or a "
            "time: the query runs on the data as it was then and as it is now. For a list, "
            "`added` holds the new items and `removed` the ones gone, so a changed item is in "
            "both; for any other answer, the new value and the old one. Use it to catch up "
            "since you last looked: pass the `now` of its last answer as `since`, and nothing "
            "is missed or told twice. A time never misses a change made at that time or after, "
            "and may count one made a little before. A transaction's changes count from when it "
            "was committed.",
            _changes_since,
            ("query", "since"),
            gets=_queries,
            in_transaction=True,
            instructions=lambda access: (
                "To see what changed in a query's answer since a time, call "
                f"`{CLIQUET}.{CHANGES_SINCE}(...)`."
            ),
        ),
        BuiltIn(
            REVERT,
            "_revert",
            "Undo one of your changes, or anyone's if you are the app's owner, keeping later "
            "ones. It goes through the app's rules like any other change.",
            lambda access: {"commit": _COMMIT},
            ("commit",),
            # A role that only reads has made no change to undo.
            gets=_writes,
            in_transaction=True,
            instructions=lambda access: f"Undo one of your changes with `{CLIQUET}.{REVERT}(...)`.",
            adds=lambda access: {REQUEST_ID: REQUEST_ID_SCHEMA, REMARK: REVERT_REMARK_SCHEMA},
        ),
        BuiltIn(
            ASK_FOR_FILE,
            "_ask_for_file",
            "Ask the person for a file an action takes, so you never copy its contents: it "
            "answers a reference at once, and a link to the page where the person uploads the "
            "file. Pass the reference as the action's file argument once they did: it works "
            "once, for you alone, and ends an hour after the file came, or an hour after you "
            "asked if no file came. A server with no upload page refuses it: there the person "
            "sends the file from their own assistant.",
            _ask_for_file,
            ("action",),
            gets=_takes_files,
            instructions=lambda access: (
                "When an action takes a file, call the tool `ask_for_file`, and pass the "
                "reference it gives to the action once the person uploaded the file: never the "
                "file's contents."
            ),
        ),
        BuiltIn(
            BEGIN_TRANSACTION,
            "_begin",
            "Begin a transaction: a group of calls to this app whose changes are kept only "
            "once you commit it, all together, or not at all. Use one to check changes before "
            f"they are kept: {STEPS}. It answers the transaction's id and the "
            f"`{DATA_VERSION}` it began from: the `since` that shows what the transaction "
            "changes.",
            lambda access: {},
            gets=_writes,
            instructions=_begin_instructions,
        ),
        BuiltIn(
            TRANSACTION_CALLS,
            "_transaction_calls",
            "List the calls of your open transaction, oldest first: each one's action, its "
            "arguments, and the files it changed, with how many lines it added and removed. "
            "Use it to say what the transaction holds before you commit it.",
            lambda access: {TRANSACTION: _ID},
            (TRANSACTION,),
            gets=_writes,
        ),
        BuiltIn(
            COMMIT_TRANSACTION,
            "_commit",
            "Commit a transaction: keep what its calls changed, as one commit per call, and "
            f"answer each commit, oldest first, and the `{DATA_VERSION}` of the data it leaves. "
            "If someone else changed the data since it began, nothing is kept.",
            lambda access: {TRANSACTION: _ID},
            (TRANSACTION,),
            gets=_writes,
        ),
        BuiltIn(
            ROLLBACK_TRANSACTION,
            "_rollback",
            "Roll back a transaction: nothing its calls changed is kept.",
            lambda access: {TRANSACTION: _ID},
            (TRANSACTION,),
            gets=_writes,
        ),
        BuiltIn(
            TAKE_CLAIM,
            "_take_claim",
            "Claim keys before you work on them, so no other run works on them meanwhile: "
            "every key, or none when one is held, which it says until when. It answers the "
            "claim's id, its keys, and `until`, when it ends unless you renew it. Taking a claim "
            "reads no data. A call on a key another run claimed is refused; one on a key nobody "
            "claimed runs.",
            _take_claim,
            ("keys",),
            gets=_claims,
            in_transaction=True,
            instructions=lambda access: (
                "Before you work on something another run may work on too, claim it with "
                f"`{CLIQUET}.{TAKE_CLAIM}(...)`, and give its id in a later program's `{CLAIMS}`."
            ),
        ),
        BuiltIn(
            RENEW_CLAIM,
            "_renew_claim",
            "Make a live claim you took last longer: it ends `minutes` from now, and answers "
            "its id, its keys and its new `until`.",
            lambda access: {CLAIM_ID: _CLAIM_ID, "minutes": _MINUTES},
            (CLAIM_ID,),
            gets=_claims,
        ),
        BuiltIn(
            RELEASE_CLAIM,
            "_release_claim",
            "Release a claim in a later program, once the change made under it is kept, so "
            "another run may take its keys. It answers its id, its keys, and `until`, when it "
            "ended.",
            _release_claim,
            (CLAIM_ID,),
            gets=_releases,
        ),
        BuiltIn(
            NEEDS_YOU,
            "_needs_you",
            "What needs you in this app, oldest first: each key a run claimed, then dropped "
            "before it was completed, for the roles that can act on it, with `what` to do. "
            "Claim it again and complete it, or complete it. In an app with effects, each "
            "effect waiting, failed or ambiguous too, and in an app with an inbox, each item "
            "nobody claimed that waited longer than its kind's wait. `more` counts the items "
            f"past `limit`, and `not_kept` those dropped past the {claim_rules.MAX_DROPPED:,} "
            "the app keeps. It reads no data.",
            lambda access: {
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": NEEDS_YOU_MOST,
                    "default": NEEDS_YOU_LIMIT,
                }
            },
            gets=_completes,
            instructions=_needs_you_instructions,
        ),
        BuiltIn(
            DISMISS,
            "_dismiss",
            "Dismiss an item of what needs you, by its key, such as investigation:r-12, when "
            "nothing can complete it, such as a request since deleted. It clears the count of its "
            "kind's items not kept too, and answers whether there was either. An effect, or an "
            "inbox item, is hidden until it is claimed or its status changes. Only the app's "
            "owner may.",
            lambda access: {
                "key": {
                    "type": "string",
                    "description": f"The key of an item {CLIQUET}.{NEEDS_YOU}() listed.",
                }
            },
            ("key",),
            gets=_dismisses,
            instructions=lambda access: (
                f"As the app's owner, dismiss an item nothing can complete with "
                f'`{CLIQUET}.{DISMISS}(key="…")`.'
            ),
        ),
        BuiltIn(
            EFFECT_DONE,
            "_effect_done",
            "Report an effect you performed, such as an email you sent, with its result: "
            "plain JSON that identifies what was done, such as the message's id, at most "
            "10 KB. It completes the effect, which is never claimed again, ends its claim, and "
            "answers the effect.",
            lambda access: {
                **_REPORTED,
                "result": {"description": "What was done, as plain JSON, at most 10 KB."},
            },
            gets=_reports,
            instructions=lambda access: (
                "An app's effect asks for something outside it, such as an email, once per key: "
                "when a program's answer lists an effect claimed for you, perform it with your "
                f"own tools, then report it with `{CLIQUET}.{EFFECT_DONE}(claim=..., result=...)`, "
                f"or `{CLIQUET}.{EFFECT_FAILED}(claim=..., reason=...)` if nothing went out. One "
                "whose claim ends unreported is ambiguous, and never claimed again."
            ),
        ),
        BuiltIn(
            EFFECT_FAILED,
            "_effect_failed",
            "Report an effect that failed, with nothing sent outside, and why. It ends its "
            f"claim, and anyone its roles may claim it again with {CLIQUET}.{TAKE_CLAIM}, to "
            "perform it, without its change being made again. It answers the effect.",
            lambda access: {
                **_REPORTED,
                "reason": {
                    "type": "string",
                    "maxLength": 500,
                    "description": "Why nothing went out, on one line, at most 500 characters.",
                },
            },
            gets=_reports,
        ),
        BuiltIn(
            EFFECTS,
            "_effects",
            "The effects you may see, newest first: each one's key, arguments and status, "
            "waiting, claimed, done, failed or ambiguous, with its claim's end while it is "
            "claimed, and its result or reason once reported. Use it to find what a run before "
            "you asked for. It reads no data.",
            lambda access: {
                "status": {
                    "type": "string",
                    "enum": ["waiting", "claimed", "done", "failed", "ambiguous"],
                    "description": "Optional. Only the effects in this status.",
                },
                "limit": {
                    "type": "integer",
                    "minimum": 1,
                    "maximum": EFFECTS_MOST,
                    "default": EFFECTS_LIMIT,
                },
            },
            gets=_reports,
            instructions=lambda access: (
                f"See what the effects asked for became with `{CLIQUET}.{EFFECTS}()`."
            ),
        ),
        BuiltIn(
            INBOX_ADD,
            "_inbox_add",
            "Add an item to the app's inbox as it arrived, such as a helpdesk's ticket: once "
            "per kind, source and id. Adding it again adds nothing, and answers only its key "
            "and status. No app code decides whether it lands: only the inbox's limits refuse "
            "it. An item is never the app's data: it waits until one of the app's actions gives "
            "it an outcome, its kind's handler as it arrives, or an agent that claims it. It "
            "acts at once, outside the program's change: call it in a program that changes no "
            "data. It answers the item's `key`, its `status`, whether it is `new`, and for a new "
            "item of a kind with a handler, the `handler`'s outcome: kept, with its commit, or "
            "refused, with why, and the item waits for an agent.",
            _inbox_add,
            ("kind", "source", "id"),
            gets=_adds,
            instructions=lambda access: (
                f"Add each item that arrives, as it came, with `{CLIQUET}.{INBOX_ADD}(...)`."
            ),
        ),
        BuiltIn(
            INBOX,
            "_inbox",
            "The items of the app's inbox you may handle: waiting ones and claimed ones the "
            "longest waiting first, done ones the latest done first. Each has its key, kind, "
            "source and id, subject, its files' names, when it was added, its status, and why "
            "its kind's handler refused it, if it did. Read one whole with "
            f"{CLIQUET}.{INBOX_ITEM}(key). Claim a waiting one before you work on it, then call "
            "the app's action that completes it. It reads no data.",
            _inbox,
            gets=_handles,
            instructions=_inbox_instructions,
        ),
        BuiltIn(
            INBOX_ITEM,
            "_inbox_item",
            "One item of the app's inbox, whole: its subject, text and fields, its files' names "
            "and sizes, its status, and once done, when and by which commit. Give one of its "
            f'files to an action\'s file argument as "{INBOX_FILE}<key>/<file name>", such as '
            f'"{INBOX_FILE}ticket:i-41/contract.pdf". It reads no data.',
            lambda access: {"key": _ITEM_KEY},
            ("key",),
            gets=_handles,
        ),
    )
}


# Some MCP clients accept a tool's full name, which starts with its server's, only up to this
# many characters.
MAX_FULL_NAME = 64


def full_name(app: str, tool: str) -> str:
    """A tool's name in an MCP client that puts its server's name first, as some do."""
    return f"mcp__{app}__{tool}"


# The tools Cliquet itself gives every app's address, beside its views.
CLIQUET_TOOLS = (EXECUTE, ASK_FOR_FILE, SCREEN_CALL)
# The longest name an app may have: the longest of Cliquet's own tools' full name still fits.
MAX_APP_NAME = MAX_FULL_NAME - len(full_name("", max(CLIQUET_TOOLS, key=len)))


def view_problem(view: dict[str, Any]) -> str | None:
    """Why a view of a manifest can't be a tool of the app's endpoint, or None when it can:
    it takes the name of one of Cliquet's own tools there, or an argument named
    `transaction`, which Cliquet adds to every view's tool. `cliquet check`, the builder's
    check of a draft and a publish refuse either, but a manifest may hold one: a version
    kept before still builds, and its endpoint leaves the view out."""
    name = view.get("name")
    if name in CLIQUET_TOOLS:
        return (
            f"The view {name} can't be offered: {listed(list(CLIQUET_TOOLS))} are the names of "
            "Cliquet's own tools on every app's endpoint, beside one per view. Rename the view."
        )
    schema = view.get("input_schema")
    properties = schema.get("properties") if isinstance(schema, dict) else None
    if isinstance(properties, dict) and TRANSACTION in properties:
        return (
            f"The view {name} can't be offered: it takes an argument named {TRANSACTION}, "
            "which Cliquet adds to every view's tool, for the transaction it is shown in. Rename "
            "the argument."
        )
    return None


def view_problems(manifest: dict[str, Any]) -> list[str]:
    """Why some of a manifest's views can't be tools of the app's endpoint, one sentence
    each, or none (`view_problem`)."""
    found = (view_problem(view) for view in manifest.get("views", []))
    return [problem for problem in found if problem is not None]


# Some MCP clients accept a key in a tool's schema, such as an argument's name or a field's,
# only up to this many characters.
MAX_KEY = 64


def built_ins(access: Access) -> list[BuiltIn]:
    """The built-in tools a caller with `access` gets, in the order they are listed."""
    return [tool for tool in BUILT_IN.values() if tool.gets(access)]
