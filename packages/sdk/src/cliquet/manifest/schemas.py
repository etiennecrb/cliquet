"""What the app's functions take and return, as JSON schemas."""

import inspect
import weakref
from collections.abc import Callable, Iterator
from typing import Any

from pydantic import BaseModel, ConfigDict, TypeAdapter, create_model

from cliquet.errors import AppError, Problem
from cliquet.files import holds_file, is_file_schema
from cliquet.json_schema import properties_of
from cliquet.tools import MAX_KEY, PREFIX, reserved

from .names import KEPT, keep_wording, label, name_problem
from .parts import name_of, where_is

_ARGUMENTS = ConfigDict(validate_by_name=True, validate_by_alias=True, extra="forbid")


def signature_of(
    fn: Callable[..., Any], context: type, where: str, problems: list[Problem]
) -> inspect.Signature | None:
    """A function's signature, whose first argument is its `context`, or None with a problem."""
    try:
        sig = inspect.signature(fn, eval_str=True)
    except Exception as e:
        problems.append(Problem(where, f"its signature can't be read: {e}"))
        return None
    params = list(sig.parameters.values())
    positional = (inspect.Parameter.POSITIONAL_ONLY, inspect.Parameter.POSITIONAL_OR_KEYWORD)
    if not params or params[0].kind not in positional:
        problems.append(Problem(where, f"take `ctx: {context.__name__}` as the first argument"))
        return None
    if params[0].annotation is not context:
        message = f"annotate the first argument as `{params[0].name}: {context.__name__}`"
        problems.append(Problem(where, message))
    return sig


def arguments_model(fn: Callable[..., Any], context: type) -> type[BaseModel]:
    """The pydantic model of a function's arguments, after `ctx`. Raises `AppError`."""
    problems: list[Problem] = []
    where = where_is(fn, "app.py")
    sig = signature_of(fn, context, where, problems)
    model = _arguments(fn, sig, where, problems) if sig else None
    if problems or model is None:
        raise AppError(problems)
    return model


def _arguments(
    fn: Callable[..., Any], sig: inspect.Signature, where: str, problems: list[Problem]
) -> type[BaseModel] | None:
    """The pydantic model of a function's arguments, after its first, or None with a problem."""
    fields: dict[str, Any] = {}
    ok = True
    for p in list(sig.parameters.values())[1:]:
        if p.kind in (inspect.Parameter.VAR_POSITIONAL, inspect.Parameter.VAR_KEYWORD):
            problems.append(Problem(where, f"`{p}`: name each argument instead"))
            ok = False
        elif p.kind is inspect.Parameter.POSITIONAL_ONLY:
            problems.append(Problem(where, f"`{p.name}` must not be positional-only"))
            ok = False
        elif p.annotation is p.empty:
            problems.append(Problem(where, f"annotate `{p.name}` with its type"))
            ok = False
        else:
            fields[p.name] = (p.annotation, ... if p.default is p.empty else p.default)
    if not ok:
        return None
    try:
        model = create_model(f"{name_of(fn)}_arguments", __config__=_ARGUMENTS, **fields)
        model.model_json_schema()
        model.model_json_schema(by_alias=False)  # the check of names reads it
    except Exception as e:
        problems.append(Problem(where, f"its arguments can't be described as JSON: {e}"))
        return None
    return model


def input_schema_of(
    fn: Callable[..., Any],
    sig: inspect.Signature | None,
    where: str,
    file: str,
    problems: list[Problem],
) -> tuple[dict[str, Any] | None, dict[str, str]]:
    """The JSON schema of what a function takes, by alias, once its arguments' names and its
    models' fields are checked, or None with a problem; and each argument's name in the schema,
    by its Python name."""
    model = _arguments(fn, sig, where, problems) if sig else None
    if model is None:
        _argument_names(sig, None, where, problems)
        return None, {}
    schema = model.model_json_schema()
    _argument_names(sig, schema, where, problems)
    twin = model.model_json_schema(by_alias=False)
    _field_names(schema, twin, file, problems, arguments=True)
    # A function's arguments are the top's properties, in the same order in both, unless two
    # share an alias.
    properties, twins = properties_of(schema), properties_of(twin)
    same = len(twins) == len(properties)
    return schema, dict(zip(twins, properties, strict=True)) if same else {}


def _argument_names(
    sig: inspect.Signature | None,
    schema: dict[str, Any] | None,
    where: str,
    problems: list[Problem],
) -> None:
    """Refuse an argument named, in Python or by its alias in `schema`, with Cliquet's prefix,
    or by a name some MCP clients refuse. Its Python name counts too, since an agent may send
    it."""
    if sig is None:
        return
    properties = properties_of(schema)
    used = set(list(sig.parameters)[1:]) | set(properties)
    for name in sorted(filter(reserved, used)):
        message = f"`{name}` starts with {PREFIX}, {KEPT}. Rename the argument."
        problems.append(Problem(where, message))
    for name in sorted(used):
        named = "the argument" if name in sig.parameters else "the argument's alias"
        # An aliased argument's wording comes from its alias, which renaming it keeps.
        keep = keep_wording(_wording(schema or {}, name)) if name in properties else ""
        problem = name_problem(name, named, keep, longest=MAX_KEY)
        if problem is not None:
            problems.append(Problem(where, problem))


_RETURN_ADAPTERS: weakref.WeakKeyDictionary[Callable[..., Any], TypeAdapter[Any]] = (
    weakref.WeakKeyDictionary()
)


def return_adapter(fn: Callable[..., Any]) -> TypeAdapter[Any]:
    """The adapter of what an action or a query returns, made once per function.

    The manifest's `output_schema` and the JSON callers get both come from it.
    """
    try:
        adapter = _RETURN_ADAPTERS.get(fn)
    except TypeError:  # not weak-referenceable or not hashable: build it each time
        return _make_return_adapter(fn)
    if adapter is None:
        adapter = _RETURN_ADAPTERS[fn] = _make_return_adapter(fn)
    return adapter


def _make_return_adapter(fn: Callable[..., Any]) -> TypeAdapter[Any]:
    annotation = inspect.signature(fn, eval_str=True).return_annotation
    if annotation is inspect.Signature.empty:
        raise TypeError(f"{name_of(fn)} has no return annotation: annotate what it returns")
    return TypeAdapter(annotation)


def output_schema_of(
    fn: Callable[..., Any], where: str, file: str, problems: list[Problem]
) -> dict[str, Any] | None:
    """The JSON schema of what an action or a query returns, by alias, once its models' fields
    are checked, or None with a problem. A field of the result itself may not start with
    `app_`, which is kept for Cliquet's own names."""
    try:
        adapter = return_adapter(fn)
        schema = adapter.json_schema(mode="serialization")
        twin = adapter.json_schema(mode="serialization", by_alias=False)
    except Exception as e:
        problems.append(Problem(where, f"its result can't be described as JSON: {e}"))
        return None
    _field_names(schema, twin, file, problems, result=True)
    refuse_files(schema, where, problems)
    return schema


# The keywords of a JSON schema whose value is a schema or a list of schemas, and those whose
# value maps keys to schemas. Any other keyword's value is data, such as a `default`, or words.
_SUBSCHEMAS = frozenset(
    {"items", "prefixItems", "additionalItems", "unevaluatedItems", "contains"}
    | {"additionalProperties", "unevaluatedProperties", "propertyNames"}
    | {"allOf", "anyOf", "oneOf", "not", "if", "then", "else", "contentSchema"}
)


_SCHEMA_MAPS = frozenset({"$defs", "definitions", "patternProperties", "dependentSchemas"})


def _properties(schema: Any, twin: Any) -> Iterator[tuple[dict[str, Any], str, str]]:
    """Each property of a JSON schema, at any depth, as the schema of its object, its key, and
    its field's Python name, read from `twin`: the same schema made with Python names
    (`by_alias=False`). So a key that differs from that name is an alias.

    The keys of `$defs` aren't properties: pydantic makes them from the models' names, in
    ASCII, for `$ref` to point at. A `dict`'s keys aren't either: they are data.
    """
    if not isinstance(schema, dict):
        return
    if not isinstance(twin, dict):
        twin = schema  # no Python names to read: each key stands for its own field
    for word, value in schema.items():
        other = twin.get(word)
        if word == "properties" and isinstance(value, dict):
            same = isinstance(other, dict) and len(other) == len(value)
            for (key, sub), name in zip(value.items(), other if same else value, strict=True):
                yield schema, key, name
                yield from _properties(sub, other.get(name) if same else None)
        elif word in _SCHEMA_MAPS and isinstance(value, dict):
            for key, sub in value.items():
                yield from _properties(sub, other.get(key) if isinstance(other, dict) else None)
        elif word in _SUBSCHEMAS:
            subs = value if isinstance(value, list) else [value]
            twins = other if isinstance(other, list) else [other]
            for i, sub in enumerate(subs):
                yield from _properties(sub, twins[i] if i < len(twins) else None)


def _field_names(
    schema: dict[str, Any],
    twin: dict[str, Any],
    file: str,
    problems: list[Problem],
    arguments: bool = False,
    result: bool = False,
) -> None:
    """Refuse a field of a model in a tool's schema, at any depth, whose key some MCP clients
    refuse: its alias, when it has one, or its name. With `arguments`, the top's properties
    are a function's arguments, which `_argument_names` checks with their Python names. With
    `result`, the top's properties are the fields of a result: one that starts with `app_`,
    which is kept for Cliquet's own names, is refused too.

    The problem names the model and the field, wherever the model is used, so it is said
    once for the file."""
    for holder, key, name in _properties(schema, twin):
        if arguments and holder is schema:
            continue
        title = holder.get("title")
        model = f"the model `{title}`" if isinstance(title, str) else "a model"
        what = f"the field of {model}"
        if key != name:
            what = f"the alias of the field `{name}` of {model}"
        if result and holder is schema and reserved(key):
            problems.append(
                Problem(
                    file,
                    f"`{key}` starts with {PREFIX}, {KEPT}. Rename {what}.",
                )
            )
        keep = keep_wording(_wording(holder, key))
        problem = name_problem(key, what, keep, longest=MAX_KEY, nested=True)
        if problem is not None:
            problems.append(Problem(file, problem))


def _wording(holder: dict[str, Any], key: str) -> str:
    """The words a client may show for a property of `holder`: its title, or its key's label."""
    prop = properties_of(holder).get(key)
    title = prop.get("title") if isinstance(prop, dict) else None
    return title if isinstance(title, str) else label(key)


# What a file argument's description ends with, for the agent: the reference to pass. It is
# kept in the manifest, so it holds on every server: one with no upload page refuses
# ask_for_file at an app's own address, and the person's endpoint relays it.
FILE_TOLD = (
    "A file the person uploads: pass the reference ask_for_file gave for it, so you never "
    "copy the file's contents."
)


# Why a file may be no part of a value, nor what a query or a view takes, nor any result.
_NESTED_FILE = (
    "a File is an action's own argument, such as `statement: File`, never part of a model, a "
    "list or a dict, nor what a query or a view takes, nor a result: the person uploads one file "
    "for one call"
)


def file_argument_of(
    schema: dict[str, Any] | None, where: str, problems: list[Problem]
) -> str | None:
    """The name of the action's argument that is a file, by its schema, or None. Its
    description says how to pass it. A file anywhere else in the arguments, or a second one,
    is refused."""
    properties = properties_of(schema)
    files = [name for name, one in properties.items() if is_file_schema(one)]
    others = {name: one for name, one in properties.items() if name not in files}
    if holds_file(others) or holds_file((schema or {}).get("$defs", {})):
        problems.append(Problem(where, _NESTED_FILE))
    if len(files) > 1:
        message = (
            f"it takes {len(files)} files ({', '.join(files)}), and an action takes one at most: "
            "split it into several actions, or let the person upload one file that holds them all"
        )
        problems.append(Problem(where, message))
    if len(files) != 1:
        return None
    told = properties[files[0]]
    told["description"] = " ".join(filter(None, [told.get("description", ""), FILE_TOLD]))
    return files[0]


def refuse_files(schema: dict[str, Any] | None, where: str, problems: list[Problem]) -> None:
    """Refuse a file in what a query or a view takes, or in what a function returns."""
    if holds_file(schema):
        problems.append(Problem(where, _NESTED_FILE))
