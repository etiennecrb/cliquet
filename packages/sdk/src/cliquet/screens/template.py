"""A view's template: its Jinja, where every value is escaped, and what it may not hold."""

import dataclasses
import json
import re
from collections.abc import Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from typing import Any

from jinja2 import (
    Environment,
    StrictUndefined,
    TemplateError,
    TemplateRuntimeError,
    TemplateSyntaxError,
    nodes,
)
from pydantic import BaseModel, ValidationError

from cliquet.errors import AppError, Problem

# The filters of Jinja's that would write a value out as HTML: Cliquet's environment has none.
_MARKUP_FILTERS = ("safe", "xmlattr", "urlize")


class Screen:
    """What a view returns: an HTML template, its values, and the arguments that draw it again.

    `template` is HTML written with Jinja against Cliquet's vocabulary: semantic HTML, a few
    classes, its `layout-` classes and `data-variant`. Every value is escaped, so data never
    becomes markup. `args` are the view's arguments that draw this screen again exactly as it
    is now, such as the lines of a receipt being built: after a click, the screen is laid out
    again with them. Leave out an argument that asks for something to happen, such as a line
    to add, or it would happen again.
    """

    __slots__ = ("args", "template", "values")

    def __init__(
        self, template: str, /, *, args: Mapping[str, Any] | None = None, **values: Any
    ) -> None:
        self.template = template
        self.args = dict(args or {})
        self.values = values

    def __repr__(self) -> str:
        return f"Screen({len(self.template)} characters, args={self.args!r})"


def _jsonable(value: Any, depth: int = 0) -> Any:
    """`value` as plain JSON data: models by their aliases, a Decimal as a number, a date as
    ISO text, a timedelta as its seconds."""
    if depth > 64:
        raise TypeError("the value is nested too deep for tojson")
    if value is None or isinstance(value, bool | int | float | str):
        return value
    if isinstance(value, Decimal):
        whole = value.is_finite() and value == value.to_integral_value()
        return int(value) if whole else float(value)
    if isinstance(value, datetime | date | time):
        return value.isoformat()
    if isinstance(value, timedelta):
        # A duration's seconds, as the duration format reads them.
        whole = value.days * 86400 + value.seconds
        return whole if not value.microseconds else value.total_seconds()
    if isinstance(value, BaseModel):
        return _jsonable(value.model_dump(mode="python", by_alias=True), depth + 1)
    if dataclasses.is_dataclass(value) and not isinstance(value, type):
        fields = {f.name: getattr(value, f.name) for f in dataclasses.fields(value)}
        return _jsonable(fields, depth + 1)
    if isinstance(value, Mapping):
        return {str(key): _jsonable(item, depth + 1) for key, item in value.items()}
    if isinstance(value, list | tuple | set | frozenset):
        return [_jsonable(item, depth + 1) for item in value]
    raise TypeError(f"tojson can't write a {type(value).__name__}")


def _tojson(value: Any) -> str:
    """`value` as JSON text, which the template escapes like any other value, so it is safe
    inside an attribute with either quote. A number that isn't finite, such as NaN, is
    refused: a browser can't read it."""
    try:
        return json.dumps(
            _jsonable(value), ensure_ascii=False, separators=(",", ":"), allow_nan=False
        )
    except ValueError:
        raise TemplateRuntimeError(
            "tojson can't write a number that isn't finite, such as NaN or infinity: a browser "
            "can't read it. Give a number, or None."
        ) from None
    except TypeError as error:
        raise TemplateRuntimeError(str(error)) from None


def _finalize(value: Any) -> Any:
    """What `{{ value }}` shows: nothing for None, rather than the word."""
    return "" if value is None else value


def _environment() -> Environment:
    """Cliquet's Jinja environment: every value escaped, a misspelled name an error, and no way
    to write a value out as HTML."""
    env = Environment(
        autoescape=True,
        undefined=StrictUndefined,
        finalize=_finalize,
        trim_blocks=True,
        lstrip_blocks=True,
        auto_reload=False,
    )
    for name in _MARKUP_FILTERS:
        env.filters.pop(name, None)
    env.filters["tojson"] = _tojson
    return env


_ENV = _environment()


@lru_cache(maxsize=256)
def _compiled(template: str) -> Any:
    return _ENV.from_string(template)


def render(screen: Screen, where: str) -> str:
    """The HTML a screen's template writes. Raises `AppError` for a mistake in the template;
    anything else the app's code raised goes on, as the app's failure."""
    try:
        return _compiled(screen.template).render(**screen.values)
    except TemplateError as error:
        raise AppError([Problem(where, _template_error(error, screen))]) from None


def _template_error(error: TemplateError, screen: Screen) -> str:
    """A template's mistake, in words that say what to change."""
    line = getattr(error, "lineno", None)
    at = f"line {line} of the template: " if line else "the template: "
    text = str(error.message or error)
    missing = re.fullmatch(r"'([^']+)' is undefined", text)
    if missing:
        given = ", ".join(sorted(screen.values)) or "nothing"
        return (
            f"{at}it uses {missing.group(1)}, which the view doesn't give. Pass it to Screen(...), "
            f"which gives {given}."
        )
    if "no filter named" in text.lower():
        name = re.search(r"'([^']+)'", text)
        if name and name.group(1) in _MARKUP_FILTERS:
            return (
                f"{at}the filter {name.group(1)} isn't available: a screen writes every value as "
                "text, so data never becomes markup. Write the HTML in the template itself."
            )
    return f"{at}{text}"


@lru_cache(maxsize=256)
def template_problems(template: str) -> tuple[str, ...]:
    """What in a template could let a value become markup, or reach outside the screen."""
    try:
        tree = _ENV.parse(template)
    except TemplateSyntaxError as error:
        return (f"line {error.lineno} of the template: {error.message}",)
    problems: list[str] = []
    if any(tree.find_all((nodes.EvalContextModifier, nodes.ScopedEvalContextModifier))):
        problems.append(
            "{% autoescape %} isn't allowed: a screen escapes every value, so data never "
            "becomes markup."
        )
    if any(tree.find_all((nodes.Include, nodes.Import, nodes.FromImport, nodes.Extends))):
        problems.append(
            "a template can't include, import or extend another: write it as one string. For a "
            "part used by several views, add a Python constant to each template, such as "
            "PARTS + TILL, and define a {% macro %} in it."
        )
    return tuple(problems + _tag_problems(template))


_JINJA = re.compile(r"\{\{.*?\}\}|\{%.*?%\}|\{#.*?#\}", re.DOTALL)
_ATTRIBUTE = re.compile(r"[A-Za-z][A-Za-z0-9_:.-]*")
# A `{% raw %}` block: what it holds is written out as it is, `{{ }}` included. Each end takes
# the signs Jinja takes there, for the whitespace around it.
_RAW = re.compile(r"\{%[-+]?\s*raw\s*-?%\}")
_END_RAW = re.compile(r"\{%[-+]?\s*endraw\s*[-+]?%\}")
_LITERAL_ONLY = frozenset({"data-call", "data-view"})


def _tag_problems(template: str) -> list[str]:
    """`{{ }}` where a value would be read as markup: in a tag, outside a quoted attribute
    value, or as a tag's name; and a tool named by a value."""
    scan = _TagScan(template)
    scan.run()
    return list(dict.fromkeys(scan.problems))


class _TagScan:
    """A walk through a template that follows its HTML, to know what is written where a piece of
    Jinja sits."""

    def __init__(self, template: str) -> None:
        self.template = template
        self.index = 0
        self.state = "text"  # text, tag, quoted or comment
        self.quote = ""  # what ends the quoted value
        self.attribute = ""  # the last one met in the tag
        self.problems: list[str] = []

    def run(self) -> None:
        """Walk to the end."""
        raw = False
        while self.index < len(self.template):
            # In a raw block, the HTML is followed, but nothing in it is a value.
            found = (_END_RAW if raw else _JINJA).match(self.template, self.index)
            if found is None:
                self._follow()
                continue
            if raw:
                raw = False
            elif _RAW.fullmatch(found[0]):
                raw = True
            else:
                self._check(found[0])
            self.index = found.end()

    def _tell(self, problem: str) -> None:
        line = self.template.count("\n", 0, self.index) + 1
        self.problems.append(f"line {line} of the template: {problem}")

    def _check(self, marker: str) -> None:
        """What a piece of Jinja may not do where it sits."""
        if self.state == "tag" and marker.startswith("{{"):
            self._tell(
                f"{marker} sits inside a tag, outside quotes, where a value could add attributes. "
                'Put it inside a quoted attribute value, such as class="{{ ... }}".'
            )
        named = self.state == "quoted" and self.attribute in _LITERAL_ONLY
        if named and not marker.startswith("{#"):
            self._tell(
                f"{self.attribute} must name the tool itself, such as "
                f'{self.attribute}="record_sale", not with {marker}. Lay out one form for each '
                "tool, with {% if %} around those a role may not use."
            )

    def _follow(self) -> None:
        """Follow the HTML past the next character, or the next few that go together."""
        char = self.template[self.index]
        passed = 1
        if self.state == "text":
            if self.template.startswith("<!--", self.index):
                self.state, passed = "comment", 4
            elif char == "<":
                self._open(self.template[self.index + 1 : self.index + 2])
        elif self.state == "comment":
            if self.template.startswith("-->", self.index):
                self.state, passed = "text", 3
        elif self.state == "quoted":
            if char == self.quote:
                self.state = "tag"
        elif char == ">":
            self.state = "text"
        elif char in "\"'":
            self.state, self.quote = "quoted", char
        elif name := _ATTRIBUTE.match(self.template, self.index):
            self.attribute, passed = name[0].lower(), len(name[0])
        self.index += passed

    def _open(self, after: str) -> None:
        """What a `<` opens, by the character after it: a tag, or nothing."""
        if after == "{":
            self._tell(
                "a tag's name must be written out, not made by Jinja: write <div>, <span> and so "
                "on."
            )
        elif after.isalpha() or after == "/":
            self.state, self.attribute = "tag", ""


def markup_problems(values: Mapping[str, Any]) -> list[str]:
    """A value that would be written out as HTML, such as `Markup(...)`: refused, so data never
    becomes markup."""
    seen = 0
    stack: list[tuple[str, Any]] = list(values.items())
    while stack and seen < 50_000:
        name, value = stack.pop()
        seen += 1
        if hasattr(value, "__html__"):
            return [
                f"the value {name} is markup ({type(value).__name__}). Pass plain text: a screen "
                "writes every value as text, and the template holds the HTML."
            ]
        if isinstance(value, str | bytes | int | float | Decimal | date | time):
            continue
        if isinstance(value, Mapping):
            stack += [(name, item) for item in value.values()]
        elif isinstance(value, list | tuple | set | frozenset):
            stack += [(name, item) for item in value]
        elif isinstance(value, BaseModel):
            stack += [(name, item) for item in value.__dict__.values()]
        elif dataclasses.is_dataclass(value) and not isinstance(value, type):
            stack += [(name, getattr(value, f.name)) for f in dataclasses.fields(value)]
    return []


def validation_lines(error: ValidationError) -> list[str]:
    """What is wrong with the arguments a screen gives, one line for each."""
    return [
        f"{'.'.join(str(part) for part in one['loc']) or 'args'}: {one['msg']}"
        for one in error.errors()
    ]
