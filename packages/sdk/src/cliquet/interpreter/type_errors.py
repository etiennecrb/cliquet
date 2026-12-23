"""The type check of a program against its functions' stubs, which refuses it before it runs: the
stubs, and its errors in the program's words."""

import json
import re
from collections.abc import Mapping
from typing import TYPE_CHECKING, Any, Final

from cliquet.execution import (
    ALIASES,
    Failed,
    Namespace,
    Signature,
)

if TYPE_CHECKING:
    import pydantic_monty

NOTHING_RAN: Final = "Nothing ran: fix the program, then send it again."
"""How the refusal of a program its type check refused ends: no call was made."""


class PlainDicts(Exception):
    """The type check refused a program only for plain dicts given where records go."""


def stubs_of(namespaces: tuple[Namespace, ...]) -> str:
    """The stubs a program is type-checked against: each namespace's, a namespace without
    stubs as `Any`, and the names of the exceptions every program has."""
    parts = ["from typing import Any"]
    for space in namespaces:
        parts.append(space.stubs if space.stubs is not None else f"{space.name}: Any")
    parts += [f"{alias} = {kind}" for alias, kind in ALIASES.items()]
    return "\n".join(parts) + "\n"


def source_line(code: str, line: Any) -> str | None:
    """The text of line `line` of the program, from 1, or None when it has no such line."""
    lines = code.splitlines()
    return lines[line - 1] if isinstance(line, int) and 0 < line <= len(lines) else None


# What the type checker says of an argument built as plain dicts, such as a list of literal dicts
# held in a variable, where a function of the stubs takes a record: it can't tell those dicts are
# the record. The first names what was expected, the second the record whose key it is.
_PLAIN_DICTS = (
    re.compile(
        r"^Argument to bound method `\w+\.\w+` is incorrect: "
        r"Expected `([^`]*)`, found `[^`]*\bdict\["
    ),
    re.compile(
        r"^Invalid argument to key \"[^\"]*\" with declared type `[^`]*` "
        r"on TypedDict `(\w+)`: value of type `[^`]*\bdict\["
    ),
)
# How the stubs declare a record: as a class, or with TypedDict's call for an awkward key.
_RECORD = re.compile(r"^(?:class (\w+)\(TypedDict|(\w+) = TypedDict\()", re.MULTILINE)


def _records(stubs: str) -> set[str]:
    """The names of the records the stubs declare."""
    return {one for found in _RECORD.findall(stubs) for one in found if one}


def _names_a_record(message: str, records: set[str]) -> bool:
    """Whether a type error says plain dicts were given where one of `records` goes."""
    for pattern in _PLAIN_DICTS:
        if (match := pattern.match(message)) is not None:
            return bool(set(re.findall(r"\w+", match[1])) & records)
    return False


# The type errors about which arguments a call gives, rather than their types: each also gets
# the call to write.
_ARGUMENTS = frozenset(
    {
        "too-many-positional-arguments",
        "parameter-already-assigned",
        "missing-argument",
        "unknown-argument",
    }
)
# How a type error names one of the stubs' methods, and the counts of too many positional
# arguments, `self` among them.
_METHOD = re.compile(r"bound method `(\w+\.\w+)`")
_COUNTS = re.compile(r"expected (\d+), got (\d+)")


def _in_program_words(
    message: str, code: Any, known: Mapping[str, Signature]
) -> tuple[str, str | None]:
    """A type error's message, naming a namespace's function as a program calls it and not
    counting `self`; and, for an error about which arguments a call gives, the call to
    write."""
    found = _METHOD.search(message)
    signature = known.get(found[1]) if found is not None else None
    if found is None or signature is None:
        return message, None
    counts = _COUNTS.search(message)
    if code == "too-many-positional-arguments" and counts is not None:
        expected, got = int(counts[1]) - 1, int(counts[2]) - 1
        message = (
            f"Too many positional arguments to `{signature.shown}`: expected {expected}, got {got}"
        )
    else:
        message = message.replace(found[0], f"`{signature.shown}`")
    return message, signature.call_it_as() if code in _ARGUMENTS else None


def not_fitting(
    error: pydantic_monty.MontyTypingError,
    code: str,
    stubs: str,
    known: Mapping[str, Signature],
) -> Failed:
    """A program the type check refused, before it made any call: its first error's line,
    and every error but plain dicts given for the stubs' records, which each call checks, in
    the program's words (`_in_program_words`), with the call to write for each function
    called with arguments it doesn't take. Raises `PlainDicts` when those are all it found:
    the program may then run unchecked."""
    try:
        found = json.loads(error.display())
    except ValueError:
        return Failed("TypeError", str(error), None, None)
    found = [one for one in found if isinstance(one, dict)] if isinstance(found, list) else []
    errors = [one for one in found if one.get("severity", "error") == "error"]
    records = _records(stubs)
    fitting = [
        one
        for one in errors
        if one.get("code") == "invalid-argument-type"
        and _names_a_record(str(one.get("message")), records)
    ]
    if errors and len(fitting) == len(errors):
        raise PlainDicts
    errors = [one for one in errors if one not in fitting] or found
    if not errors:
        return Failed("TypeError", str(error), None, None)
    said, hints = [], []
    for one in errors:
        row = (one.get("location") or {}).get("row")
        text, hint = _in_program_words(str(one.get("message")), one.get("code"), known)
        said.append(f"line {row}: {text}" if row else text)
        if hint is not None and hint not in hints:
            hints.append(hint)
    first = (errors[0].get("location") or {}).get("row")
    syntax = any(one.get("code") == "invalid-syntax" for one in errors)
    source = source_line(code, first)
    source = None if source is None else source.strip()
    message = "\n".join([*said, *hints, NOTHING_RAN])
    return Failed("SyntaxError" if syntax else "TypeError", message, first, source)
