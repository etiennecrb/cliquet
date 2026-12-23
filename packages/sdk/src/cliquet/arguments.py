"""What is wrong with the arguments a function was given, in words an agent can act on."""

import re
from collections.abc import Sequence
from typing import Any, get_args

from pydantic_core.core_schema import ErrorType

from cliquet.words import listed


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
            line = missing_text(path, takes.get(path))
        else:
            line = _wrong_value(path, kind, error["msg"], takes.get(path))
        if line not in lines:
            lines.append(line)
    if unknown:
        lines.insert(0, unknown_text(name, unknown, list(takes)))
    return "\n".join(lines)


def unknown_text(name: str, unknown: list[str], takes: list[str]) -> str:
    """The sentences for arguments a tool doesn't take, and those it takes."""
    return f"{name} doesn't take {listed(unknown)}. {takes_text(takes)}"


def takes_text(takes: list[str]) -> str:
    """The sentence that says which arguments a tool takes."""
    return f"It takes {listed(takes) if takes else 'no arguments'}."


def missing_text(key: str, description: str | None) -> str:
    """The sentence for a required argument left out, with its description if it has one."""
    if description is None or not description.strip():
        return f"{key} is required."
    return f"{key} is required: {_lowered(description)}"


def value_problem(key: str, value: object, schema: dict[str, Any]) -> str | None:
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


def _lowered(sentence: str) -> str:
    """A description, as the end of a sentence with its full stop: "The id." becomes "the
    id.". A first word in capitals, such as "SKU" or "I", keeps them."""
    sentence = sentence.strip()
    first = sentence.split(maxsplit=1)[0] if sentence else ""
    if not (first.isupper() and (len(first) > 1 or first == "I")):
        sentence = sentence[:1].lower() + sentence[1:]
    return sentence if sentence.endswith((".", "!", "?")) else f"{sentence}."
