"""Python types for JSON schemas, as a program sees the JSON an app's functions take and answer.

A program reads and passes plain dicts and lists. `Types` gives each JSON schema its Python
type: an object with properties is a `TypedDict` named after its model, a list `list[...]`, an
enum `Literal[...]`, a date its ISO text, `str`, and whatever JSON Schema can't say precisely
`Any`. Each `TypedDict` is declared once, under a name that depends only on the schemas, so the
same app gives the same types each time. The types render twice: as stubs a type checker reads,
and as text an agent reads, with each key's description.
"""

import builtins
import json
import keyword
import re
import unicodedata
from collections.abc import Iterable, Iterator, Mapping
from dataclasses import dataclass, replace
from typing import Any

from cliquet.execution import ALIASES


@dataclass(frozen=True)
class Named:
    """A type by its name, with its arguments, such as `str` or `list[Booking]`."""

    name: str
    args: tuple[PyType, ...] = ()


@dataclass(frozen=True)
class Literal:
    """`Literal[...]` of JSON values: strings, whole numbers, booleans."""

    values: tuple[str | int | bool, ...]


@dataclass(frozen=True)
class Union:
    """`A | B`: two or more types, `None` last."""

    members: tuple[PyType, ...]


type PyType = Named | Literal | Union
"""A Python type expression."""

ANY = Named("Any")
NONE = Named("None")
STR = Named("str")
INT = Named("int")
FLOAT = Named("float")
BOOL = Named("bool")

# The names stubs may use besides their records', which no record may take: Python's own,
# typing's, and those every program has.
TYPING = ("Any", "Literal", "NotRequired", "TypedDict", "Unpack")
RESERVED = frozenset(dir(builtins)) | frozenset(keyword.kwlist) | {*TYPING, *ALIASES}

# What a key's or an argument's text says of a string by its format, when its description
# doesn't say it already.
_FORMATS = {
    "date": "YYYY-MM-DD",
    "date-time": "ISO 8601, such as 2026-11-23T09:00:00+01:00",
}


def union(members: Iterable[PyType]) -> PyType:
    """The union of `members`, flattened, each once, `None` last: `Any` if one is `Any`, and
    the literals merged into one."""
    flat: list[PyType] = []
    for member in members:
        flat.extend(member.members if isinstance(member, Union) else [member])
    if ANY in flat:
        return ANY
    values = [value for member in flat if isinstance(member, Literal) for value in member.values]
    others = [member for member in flat if not isinstance(member, Literal) and member != NONE]
    merged: list[PyType] = [*dict.fromkeys(others)]
    if values:
        merged.insert(0, Literal(tuple(dict.fromkeys(values))))
    if NONE in flat:
        merged.append(NONE)
    if not merged:
        return ANY
    return merged[0] if len(merged) == 1 else Union(tuple(merged))


def render(kind: PyType, names: Mapping[str, str] | None = None) -> str:
    """A type as Python writes it, such as `list[Booking] | None`. `names` renames some names,
    as stubs write a built-in type a method's name hides."""
    names = names or {}
    match kind:
        case Literal(values):
            return f"Literal[{', '.join(python_value(value) for value in values)}]"
        case Union(members):
            return " | ".join(render(member, names) for member in members)
        case Named(name, ()):
            return names.get(name, name)
        case Named(name, args):
            return f"{names.get(name, name)}[{', '.join(render(a, names) for a in args)}]"


def python_name(name: str) -> bool:
    """Whether code may write `name` as a name, such as a key of `name=...`: not `from`."""
    return name.isascii() and name.isidentifier() and not keyword.iskeyword(name)


def names_in(kind: PyType) -> Iterator[str]:
    """Each name a type uses, such as `list` and `Booking` in `list[Booking]`."""
    match kind:
        case Literal():
            yield "Literal"
        case Union(members):
            for member in members:
                yield from names_in(member)
        case Named(name, args):
            yield name
            for arg in args:
                yield from names_in(arg)


def python_value(value: Any) -> str:
    """A JSON value as Python writes it: `None`, `True`, `"oak"`, `[]`."""
    match value:
        case None | bool() | int() | float():
            return repr(value)
        case str():
            return json.dumps(value, ensure_ascii=False)
        case list():
            return f"[{', '.join(python_value(item) for item in value)}]"
        case dict():
            pairs = (f"{python_value(str(k))}: {python_value(v)}" for k, v in value.items())
            return f"{{{', '.join(pairs)}}}"
        case _:
            return "..."


def note(schema: Any) -> str:
    """What a key's or an argument's text says of it: its description, and what its format
    asks for, such as YYYY-MM-DD, when the description doesn't say so."""
    if not isinstance(schema, dict):
        return ""
    options = [schema, *[one for one in schema.get("anyOf", []) if isinstance(one, dict)]]
    description = next(
        (d.strip() for one in options if isinstance(d := one.get("description"), str)), ""
    )
    formats = (_FORMATS.get(one.get("format", "")) for one in options)
    asked = next((f for f in formats if f is not None), None)
    if asked is None or asked.split(",")[0] in description:
        return description
    return f"{description} ({asked})" if description else asked


@dataclass(frozen=True)
class Key:
    """A key of a `TypedDict`, with its type and its note."""

    name: str
    type: PyType
    required: bool
    note: str = ""


@dataclass(frozen=True)
class Record:
    """A `TypedDict`: an object with properties, such as a model's."""

    name: str
    keys: tuple[Key, ...]
    description: str = ""

    def _functional(self) -> bool:
        """Whether it is declared by the call `TypedDict("Name", {...})`, not a class: a key
        that isn't a Python name, such as `from`, or that a class's body would read as one of
        the names its types use."""
        used = {name for key in self.keys for name in names_in(key.type)}
        return any(not python_name(key.name) or key.name in used for key in self.keys)

    def declaration(self, notes: bool) -> str:
        """Its declaration, for stubs, or with `notes` for an agent: each key's note follows
        it as a comment, and the model's description as a docstring."""
        lines: list[str] = []
        functional = self._functional()
        if functional:
            lines.append(f"{self.name} = TypedDict({python_value(self.name)}, {{")
        else:
            lines.append(f"class {self.name}(TypedDict):")
            if notes and self.description:
                lines.append(f"    {docstring(self.description, '    ')}")
        for key in self.keys:
            kind = render(key.type)
            if not key.required:
                kind = f"NotRequired[{kind}]"
            line = (
                f"    {python_value(key.name)}: {kind},"
                if functional
                else f"    {key.name}: {kind}"
            )
            comment = " ".join(key.note.split())
            lines.append(f"{line}  # {comment}" if notes and comment else line)
        if functional:
            lines.append("})")
        elif not self.keys:
            lines.append("    pass")
        return "\n".join(lines)


def docstring(text: str, indent: str) -> str:
    """`text` as a docstring whose lines after the first are indented by `indent`."""
    text = text.strip().replace("\\", "\\\\").replace('"""', '\\"\\"\\"')
    if text.endswith('"'):
        text += " "
    return '"""' + text.replace("\n", f"\n{indent}").replace(f"\n{indent}\n", "\n\n") + '"""'


def class_name(title: str) -> str:
    """A model's title as a class's name: `Page[Booking]` gives `PageBooking`, `room_name`
    gives `RoomName`, and a title of no ASCII letter gives an empty name."""
    letters = unicodedata.normalize("NFKD", title)
    plain = "".join(c for c in letters if c.isascii() and not unicodedata.combining(c))
    parts = re.split(r"[^A-Za-z0-9]+", plain)
    name = "".join(part[:1].upper() + part[1:] for part in parts)
    return name.lstrip("0123456789")


@dataclass(frozen=True)
class _Walk:
    """What a schema's type depends on beyond the schema: the root its `$ref`s point into, and
    whether it is a function's answer."""

    root: Any
    answer: bool
    ref: tuple[int, str] | None = None
    """The `$ref` that led here, whose name the record of this schema takes."""


# How many schemas one `Types` reads, and how many `$ref`s may lead into one another: past
# either, a type is `Any`. A model is read again wherever it is met, so thirty that each hold the
# next one twice would take hours, and a server answers nobody meanwhile. Apps stay far below:
# the examples' largest makes 403 schemas, 2 references deep.
_MOST_SCHEMAS = 20_000
_DEEPEST_REFS = 64


class Types:
    """The Python types of JSON schemas, and the records they declare, each once."""

    def __init__(self) -> None:
        self.records: list[Record] = []
        self._read = 0
        self._taken: set[str] = set(RESERVED)
        # The `$ref`s being typed, each with the name its record took, or None before it does.
        self._pending: dict[tuple[int, str], str | None] = {}
        self._recursive: set[str] = set()
        # Each record by the name it was made after and its keys: their notes may differ, as an
        # argument's description does from a result's.
        self._shapes: dict[tuple[str, tuple[tuple[str, PyType, bool], ...]], str] = {}

    def of(
        self, schema: Any, root: Any = None, hint: str = "Record", answer: bool = False
    ) -> PyType:
        """The Python type of `schema`. `root` is the schema its `$ref`s point into, itself by
        default. `hint` names a record whose schema has no title. With `answer`, it is what a
        function answers: a key with a default is always there."""
        return self._of(schema, _Walk(schema if root is None else root, answer), hint)

    def _of(self, schema: Any, walk: _Walk, hint: str) -> PyType:
        """The type of `schema`, one of those `walk` holds."""
        self._read += 1
        if not isinstance(schema, dict) or self._read > _MOST_SCHEMAS:
            return ANY
        if isinstance(ref := schema.get("$ref"), str):
            return self._ref(ref, walk, hint)
        if "const" in schema:
            return _literal([schema["const"]]) or ANY
        if isinstance(enum := schema.get("enum"), list):
            found = _literal(enum)
            if found is not None:
                return found
        for word in ("anyOf", "oneOf"):
            if isinstance(options := schema.get(word), list) and options:
                return union(self._of(option, walk, hint) for option in options)
        if isinstance(every := schema.get("allOf"), list):
            return self._of(every[0], walk, hint) if len(every) == 1 else ANY
        kind = schema.get("type")
        if isinstance(kind, list) and kind:
            return union(self._of({**schema, "type": one}, walk, hint) for one in kind)
        match kind:
            case "string":
                return STR
            case "integer":
                return INT
            case "number":
                return FLOAT
            case "boolean":
                return BOOL
            case "null":
                return NONE
            case "array":
                return self._array(schema, walk, hint)
            case "object":
                return self._object(schema, walk, hint)
            case None if isinstance(schema.get("properties"), dict):
                return self._object(schema, walk, hint)
        return ANY

    def _ref(self, ref: str, walk: _Walk, hint: str) -> PyType:
        """The type a `$ref` points at, in its root's `$defs` or `definitions`. A `$ref` met
        again inside itself, as a tree's node holds nodes, is the name its record takes, or
        `Any` when it has no record."""
        found: Any = None
        root = walk.root
        for word in ("$defs", "definitions"):
            defs = root.get(word) if isinstance(root, dict) else None
            if ref.startswith(f"#/{word}/") and isinstance(defs, dict):
                found = defs.get(ref.removeprefix(f"#/{word}/"))
        if not isinstance(found, dict):
            return ANY
        key = (id(root), ref)
        if key in self._pending:
            name = self._pending[key]
            if name is None:
                return ANY
            self._recursive.add(name)
            return Named(name)
        if len(self._pending) == _DEEPEST_REFS:
            return ANY
        self._pending[key] = None
        try:
            hint = class_name(ref.rsplit("/", 1)[1]) or hint
            return self._of(found, replace(walk, ref=key), hint)
        finally:
            del self._pending[key]

    def _array(self, schema: dict[str, Any], walk: _Walk, hint: str) -> PyType:
        items = schema.get("prefixItems")
        if isinstance(items, list) and items:
            within = replace(walk, ref=None)
            return Named("list", (union(self._of(item, within, hint) for item in items),))
        if "items" in schema:
            return Named("list", (self._of(schema["items"], replace(walk, ref=None), hint),))
        return Named("list", (ANY,))

    def _object(self, schema: dict[str, Any], walk: _Walk, hint: str) -> PyType:
        properties = schema.get("properties")
        if isinstance(properties, dict) and properties:
            return Named(self._record(schema, properties, walk, hint))
        values = schema.get("additionalProperties")
        if isinstance(values, dict):
            return Named("dict", (STR, self._of(values, replace(walk, ref=None), hint)))
        return Named("dict", (STR, ANY))

    def _record(
        self, schema: dict[str, Any], properties: dict[str, Any], walk: _Walk, hint: str
    ) -> str:
        """The name of the record of an object with properties: one declared already with the
        same keys and types, or a new one."""
        title = schema.get("title")
        base = (class_name(title) if isinstance(title, str) else "") or hint
        name = self._free(base)
        self._taken.add(name)
        if walk.ref is not None:
            self._pending[walk.ref] = name
        inside = replace(walk, ref=None)
        required = schema.get("required", [])
        required = required if isinstance(required, list) else []
        keys = tuple(
            Key(
                key,
                self._of(sub, inside, base + class_name(key)),
                key in required or (walk.answer and isinstance(sub, dict) and "default" in sub),
                note(sub),
            )
            for key, sub in properties.items()
        )
        description = schema.get("description")
        record = Record(name, keys, description.strip() if isinstance(description, str) else "")
        # A record that holds itself names itself: it is never one declared before.
        shape = (base, tuple((key.name, key.type, key.required) for key in keys))
        if name not in self._recursive and shape in self._shapes:
            self._taken.discard(name)
            return self._shapes[shape]
        self._shapes.setdefault(shape, name)
        self.records.append(record)
        return name

    def _free(self, base: str) -> str:
        """`base`, or `base2`, `base3`... : the first name no record or reserved name takes."""
        if base not in self._taken:
            return base
        number = 2
        while f"{base}{number}" in self._taken:
            number += 1
        return f"{base}{number}"


def _literal(values: list[Any]) -> PyType | None:
    """`Literal[...]` of `values`, with `| None` for a null among them, or None when one of
    them can't be a literal, such as a decimal number."""
    if not values or not all(v is None or isinstance(v, str | int | bool) for v in values):
        return None
    return union(NONE if value is None else Literal((value,)) for value in values)
