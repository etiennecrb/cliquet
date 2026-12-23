"""JSON read from an attribute, and the formats that numbers and labels are shown in."""

import json
import math
import re
from datetime import date
from typing import Any

# A number format, and the digits it may take after a colon, as Angular's digitsInfo writes them:
# {minIntegerDigits}.{minFractionDigits}-{maxFractionDigits}, such as currency:EUR:1.0-0, with a
# + before them for a sign on gains, such as currency:EUR:+1.0-0. A duration is a number of
# seconds, written as a length of time, such as 1 h 35 min: it takes no digits, as integer.
_NUMBER_FORMAT = re.compile(
    r"(number|integer|percent|duration|currency:[A-Z]{3})(?::(.*))?", re.DOTALL
)
_DIGITS = re.compile(r"(\+?)([1-9])\.([0-6])-([0-6])")
# The number formats, as a refusal names them.
NUMBER_FORMATS = (
    "number, integer, percent, duration (seconds, written as 1 h 35 min) or currency: and a "
    "currency's code, such as currency:EUR, each but integer and duration with optional digits, "
    "such as currency:EUR:1.0-0, or currency:EUR:+1.0-0 to sign gains"
)
# A number as a <data>'s value writes it: decimal, with an exponent if any, as Decimal's 1E+6.
DECIMAL = re.compile(r"[-+]?(?:[0-9]+(?:\.[0-9]*)?|\.[0-9]+)(?:[eE][-+]?[0-9]+)?")
# A label's format: the kind of label a chart's x axis or a grid's column shows, and how much of
# it, short unless it says long. A bare name is short, so month is month:short.
_LABEL_FORMAT = re.compile(r"^(date|month|weekday)(?::(short|long))?$")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")


def _not_json(constant: str) -> Any:
    """Refuse NaN and infinity, which Python reads as JSON but a browser doesn't."""
    raise ValueError(f"{constant} isn't JSON")


def unreadable(what: str) -> str:
    """What to say of the attribute `what`, whose text can't be read as JSON."""
    return (
        f"{what} isn't JSON. Write it with tojson, such as "
        f"{what}='{{{{ {{\"lines\": lines}} | tojson }}}}'."
    )


def json_object(value: str, what: str) -> tuple[dict[str, Any] | None, str | None]:
    """The JSON object that the attribute `what` holds, or None and what is wrong with it."""
    try:
        found = json.loads(value, parse_constant=_not_json)
    except ValueError, RecursionError:
        return None, unreadable(what)
    if not isinstance(found, dict):
        return None, f'{what} must be a JSON object, such as {{"lines": []}}.'
    return found, None


def is_number(value: object) -> bool:
    """Whether a value is a finite number in JSON, and not a boolean."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # a whole number past any float, which a browser reads as infinity
        return False


def is_iso_date(text: str) -> bool:
    """Whether a text is a date written as YYYY-MM-DD."""
    if not _ISO_DATE.fullmatch(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def label_kind(form: object) -> str | None:
    """The kind of label a format names, such as date or month, or None for another format."""
    found = _LABEL_FORMAT.fullmatch(form) if isinstance(form, str) else None
    return found.group(1) if found else None


def number_format(form: object) -> re.Match[str] | None:
    """A number format, such as currency:EUR, read as its base and its digits, or None."""
    return _NUMBER_FORMAT.fullmatch(form) if isinstance(form, str) else None


def digits_problem(found: re.Match[str], what: str) -> str | None:
    """What is wrong with the digits a number format takes after its colon, or None."""
    form = found[0]
    base, digits = found.groups()
    if digits is None:
        return None
    if base == "integer":
        return (
            f"{what} has the format {form!r}, and integer takes no digits: it is number:1.0-0 "
            "already, so write integer, or number with the digits you want, such as "
            "number:+1.0-0 for whole numbers signed."
        )
    if base == "duration":
        return (
            f"{what} has the format {form!r}, and duration takes no digits and no sign: write "
            "duration, which writes a number of seconds as its two largest units, such as "
            "1 h 35 min."
        )
    read = _DIGITS.fullmatch(digits)
    if read is None or int(read[3]) > int(read[4]):
        return (
            f"{what} has the format {form!r}, whose digits aren't readable: write the fewest "
            "integer digits (1 to 9), then the fewest and most decimals (0 to 6), such as "
            f"{base}:1.0-0 for whole numbers or {base}:1.2-2 for two decimals, and a + first "
            f"to sign gains, as {base}:+1.0-0."
        )
    return None


def format_problem(form: object, what: str) -> str | None:
    """What is wrong with an axis's or a donut's number format, or None."""
    if found := number_format(form):
        return digits_problem(found, what)
    if label_kind(form):
        return (
            f"{what} holds numbers, and {form!r} is the format of a label: give {NUMBER_FORMATS}."
        )
    return f"{what} has the format {form!r}: give {NUMBER_FORMATS}."
