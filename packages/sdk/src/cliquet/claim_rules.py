"""The rules of claims that the SDK and the server share: a kind's name, a claim's lengths and
its limits, and how long an inbox item may wait. The SDK checks an app's kinds with them, and
the server checks them again, since the manifest comes from the sandbox."""

import re
from collections.abc import Collection, Mapping
from typing import Any, TypeIs

DEFAULT_MINUTES = 30
"""A claim's length, in minutes, when its kind gives none."""

DEFAULT_MAX_MINUTES = 120
"""The longest a claim may last, in minutes, when its kind gives no longest."""

MIN_MINUTES = 1
MAX_MINUTES = 24 * 60
"""The bounds of a kind's lengths, in minutes: from a minute to a day."""

MAX_KEYS = 50
"""The keys one claim may hold."""

MAX_LIVE = 1000
"""The claims an app may hold live at once."""

MAX_VALUE = 200
"""The longest value of a key, after its kind and the colon."""

KEY_VALUE_TEXT = (
    f"1 to {MAX_VALUE} characters on one line, with no space at either end nor two in a row"
)
"""What a key's value may be, as an answer says it."""

MAX_DROPPED = 1000
"""The dropped items an app keeps: one more is only counted."""

MAX_WAIT_MINUTES = 30 * 24 * 60
"""The longest an inbox item may wait before it needs someone, in minutes: 30 days."""

KIND_NAME = re.compile(r"[a-z][a-z0-9_]*")
"""A kind's name: a plain word, since a key is `<kind>:<value>`, such as `request:r-12`."""


def kind_name_problem(name: object) -> str | None:
    """Why `name` can't name a kind of claim, or None when it can."""
    if isinstance(name, str) and KIND_NAME.fullmatch(name):
        return None
    return (
        f"the kind's name {name!r} isn't a plain word. Name it with lower-case letters, digits "
        "and _, starting with a letter, such as 'request': a key is the name, a colon and a "
        "value, such as 'request:r-12'."
    )


def key_kind(key: str) -> str | None:
    """The kind a key is of, `request` for `request:r-12`, or None when its text can't name one,
    and so a folder."""
    kind = key.partition(":")[0]
    return kind if KIND_NAME.fullmatch(kind) else None


def is_wait_minutes(value: object) -> TypeIs[int]:
    """Whether an inbox kind's wait, in a manifest, is whole minutes from 0 to 30 days."""
    whole = isinstance(value, int) and not isinstance(value, bool)
    return whole and 0 <= value <= MAX_WAIT_MINUTES


def _length(value: object) -> TypeIs[int | None]:
    """Whether a kind's length, as its author gave it, is None or whole minutes in bounds."""
    if value is None:
        return True
    whole = isinstance(value, int) and not isinstance(value, bool)
    return whole and MIN_MINUTES <= value <= MAX_MINUTES


def lengths_problem(minutes: object, max_minutes: object) -> str | None:
    """Why a kind's lengths, as its author gave them, can't be, or None when they can. Either
    may be None, for its default."""
    if not _length(minutes):
        return _out_of_bounds("minutes", minutes)
    if not _length(max_minutes):
        return _out_of_bounds("max_minutes", max_minutes)
    resolved, longest = lengths(minutes, max_minutes)
    if resolved > longest:
        return (
            f"minutes={resolved} is longer than max_minutes={longest}, the longest a claim may "
            "last. Shorten minutes, or lengthen max_minutes."
        )
    return None


def _out_of_bounds(word: str, value: object) -> str:
    return (
        f"{word}={value!r} isn't a whole number of minutes from {MIN_MINUTES} to {MAX_MINUTES}, "
        f"a day. Give one within those, or leave {word} out."
    )


def lengths(minutes: int | None, max_minutes: int | None) -> tuple[int, int]:
    """A kind's length and its longest, with the defaults for those it doesn't give: 30 and 120
    minutes, or, when it gives one, a default that fits it."""
    if minutes is None:
        minutes = DEFAULT_MINUTES if max_minutes is None else min(DEFAULT_MINUTES, max_minutes)
    if max_minutes is None:
        max_minutes = max(DEFAULT_MAX_MINUTES, minutes)
    return minutes, max_minutes


def is_key_value(value: object) -> TypeIs[str]:
    """Whether `value` may follow a kind and a colon in a key: `KEY_VALUE_TEXT`. A commit's
    `App-Completed` trailer keeps such a value as it is, so whatever a claim holds can be
    completed."""
    return (
        isinstance(value, str)
        and 0 < len(value) <= MAX_VALUE
        and value.isprintable()
        and " ".join(value.split()) == value
    )


def key_arguments(action: Mapping[str, Any]) -> list[str]:
    """The arguments of an action from a manifest whose values make keys, by their names in its
    schema: those it claims, then those it completes, then an effect's key, each once."""
    effect = action.get("effect") or {}
    named = [*(action.get("claims") or {}), *(action.get("completes") or {}), effect.get("key")]
    return [name for name in dict.fromkeys(named) if name is not None]


def validated_values_cover(keyed: object, names: Collection[str], sent: dict[str, Any]) -> bool:
    """Whether `keyed`, the values an engine gives of the arguments `names` of an action once
    validated, those whose values make keys, can be trusted: text, of those arguments only, and
    one for each the call `sent` a value for. One sent as None, or left out, may have none, and
    makes no key."""
    if not isinstance(keyed, dict):
        return False
    given = {name for name in names if sent.get(name) is not None}
    text = all(isinstance(value, str) for value in keyed.values())
    return text and given <= set(keyed) <= set(names)


def is_text_schema(schema: Any, defs: Any) -> bool:
    """Whether an argument's JSON schema is plain text, so its value can be a key's as it is
    sent: a string, maybe with a pattern, or an enum of strings, itself or by `$ref`. Not
    `None`, nor a string with a format, such as a date or a file, whose text has several
    forms for one value."""
    if isinstance(schema, dict) and isinstance(schema.get("$ref"), str):
        name = schema["$ref"].removeprefix("#/$defs/")
        schema = defs.get(name) if isinstance(defs, dict) else None
    return isinstance(schema, dict) and schema.get("type") == "string" and "format" not in schema
