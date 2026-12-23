"""Reading a JSON schema: what it says of a value, and whether a value fits it.

Pydantic writes an app's schemas, but the server reads them from a manifest that a sandbox
answered. So nothing here trusts their shape: what isn't a schema says nothing, and anything
fits it. This module imports nothing of Cliquet's.
"""

from datetime import datetime, time
from typing import Any, Literal


def properties_of(schema: object) -> dict[str, Any]:
    """The schema of each property an object's schema names, by name: none for any other."""
    properties = schema.get("properties") if isinstance(schema, dict) else None
    return properties if isinstance(properties, dict) else {}


def required_of(schema: object) -> set[str]:
    """The names of the properties an object's schema requires: none for any other."""
    required = schema.get("required") if isinstance(schema, dict) else None
    if not isinstance(required, list):
        return set()
    return {name for name in required if isinstance(name, str)}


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
    return set(properties_of(model)), False


def _model_of(schema: object, root: dict[str, Any]) -> dict[str, Any] | None:
    """The object schema `schema` is, or refers to within `root`'s `$defs`, or None."""
    if isinstance(schema, dict) and isinstance(ref := schema.get("$ref"), str):
        schema = defined(ref, root)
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
        if any(name not in value for name in required_of(schema)):
            return False
        properties = properties_of(schema)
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
