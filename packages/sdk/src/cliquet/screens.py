"""Screens: what a view returns, how it is laid out, and how it is checked.

A view returns a `Screen`: an HTML template written with Jinja against Cliquet's vocabulary,
its values, and the arguments that draw it again. The worker renders it with Cliquet's own
Jinja environment, where every value is escaped, and parses the HTML into a tree: lists of
`[tag, {attributes}, ...children]` and strings. The browser builds that tree element by
element and never parses HTML. `check` holds the tree to the vocabulary and to the caller's
role: the worker runs it, and the runtime runs it again on what the sandbox answered, which
it doesn't trust. See the builder's views guide and the Screens principles in ARCHITECTURE.md.
"""

import dataclasses
import json
import math
import re
from collections.abc import Iterable, Iterator, Mapping
from datetime import date, datetime, time, timedelta
from decimal import Decimal
from functools import lru_cache
from html.parser import HTMLParser
from typing import Any, TypeGuard

from jinja2 import (
    Environment,
    StrictUndefined,
    TemplateError,
    TemplateRuntimeError,
    TemplateSyntaxError,
    nodes,
)
from pydantic import BaseModel, ValidationError

from cliquet import icons, json_schema, tools, vocabulary
from cliquet.errors import AppError, Problem, shortened

# The version of a screen's format, which the renderer page draws.
FORMAT = 1
# A screen's size, checked before anything walks it: a sandbox may answer anything.
MAX_DEPTH = 48
MAX_NODES = 20_000
MAX_TEXT = 1_000_000
# The columns a phone shows at once: a wider table scrolls, its rows' names pinned.
PHONE_COLUMNS = 3
_BARS = ("bar", "stacked-bar")
_CHART_KINDS = frozenset({*_BARS, "line", "area", "donut", "scatter"})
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
# A month or a weekday label: a whole number, which may keep a leading zero, as 03 for March.
_LABEL_NUMBER = re.compile(r"[0-9]{1,2}")
_CHART_KEYS = frozenset({"kind", "labels", "series", "format", "title", "x", "y", "y1", "y2"})
_SERIES_KEYS = frozenset({"name", "values", "tone", "kind", "axis", "format"})
_SCATTER_SERIES_KEYS = frozenset({"name", "points", "tone"})
# What a series of a chart with labels is, as the check says when one isn't.
_SERIES_SHAPE = (
    'each series of a chart is {"name": "Food", "values": [...]}, and a "tone" when its colour '
    'means something. A line over bars also takes "kind": "line", and "axis": "y2" to draw it '
    "against a second axis."
)
# A grid's columns: a field each, shown in the charts' formats, as text or as a date.
_GRID_KEYS = frozenset({"columns", "rows", "tools", "density", "group_by", "actions"})
# The tools a grid can show, and how close its rows sit.
_GRID_TOOLS = ("sort", "search", "filters", "pages")
_GRID_DENSITIES = ("normal", "compact")
_COLUMN_KEYS = frozenset(
    {"field", "header", "format", "total", "tone", "tones", "link", "detail", "edit"}
)
# What a column's edit takes: the action that changes its value, the argument that takes the
# new one, and the others, from the row's fields, as a grid's action takes them.
_EDIT_KEYS = frozenset({"call", "arg", "args"})
# What a column's link and detail name: a field of the rows, which no column needs to show, as a
# refusal says it with an example.
_SIDE_KEYS = {"link": ("the address its cells open", "page"), "detail": ("its detail", "about")}
# What each field a column names beside its own holds, as a refusal says it.
_SIDE_HOLDS = {
    "link": "the address a column opens",
    "detail": "the detail a column shows",
    "custom": "the text a custom: column shows",
}
# The format of a text column that shows the text of another field and sorts by its own value.
_CUSTOM = "custom:"
# What a column of each kind holds, as a refusal says it.
_HOLDS = {"number": "numbers", "date": "dates", "text": "text"}
# How a number column colours its cells by their sign: both signs, or the negatives only.
_CELL_TONES = ("signed", "negative")
_GRID_COLUMNS = 30
_GRID_ROWS = 5000
# What one of a grid's actions takes: the action it calls or the view it opens, its words and
# icon, the fields of the row it reads, and the question an action asks first, if any. A grid
# has a few, each with a short label and a short question.
_ACTION_KEYS = frozenset({"call", "view", "label", "icon", "args", "when", "confirm"})
_GRID_ACTIONS = 8
# How many of a grid's bulk actions its bar shows as buttons: the rest wait in a menu.
_BULK_SHOWN = 3
_ACTION_LABEL = 40
_CONFIRM = 200
# The field of a grouped grid's rows that sits a row in under the one above it, and how far.
_INDENT = "indent"
_INDENTS = (0, 1, 2)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
_ISO_DATE = re.compile(r"\d{4}-\d{2}-\d{2}")
# The totals a column's footer can show, by the kinds of column each fits.
_TOTALS = {
    "sum": ("number",),
    "avg": ("number",),
    "min": ("number", "date"),
    "max": ("number", "date"),
    "count": ("number", "date", "text"),
}
# The fields a person fills, as the check counts them.
FIELDS = frozenset({"input", "select", "textarea"})
# The fields that send a data-view form without a submit button as they change: a select and a
# date. The renderer's `pickerOf` takes the same.
_PICKERS = frozenset({"select", "input:date"})
# Where whitespace between elements means nothing, so the tree leaves it out.
_NO_TEXT = frozenset(
    {"table", "thead", "tbody", "tfoot", "tr", "ul", "ol", "dl", "select", "optgroup"}
)
_KEEP_SPACES = frozenset({"pre", "textarea"})
# The whitespace HTML collapses: not a non-breaking space, which Python's `\s` matches.
_WHITESPACE = " \t\n\r\f"
# The filters of Jinja's that would write a value out as HTML: Cliquet's environment has none.
_MARKUP_FILTERS = ("safe", "xmlattr", "urlize")
_ACCENT = re.compile(r"#[0-9a-f]{6}")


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


def lay_out(screen: object, view: str, arguments: type[BaseModel]) -> dict[str, Any]:
    """Render what a view returned, and parse it into a tree. Raises `AppError`.

    Returns `{"arguments": ..., "body": ...}`: the arguments that draw it again, as JSON, and
    the tree. `arguments` is the model of the view's arguments, which `args` must fit.
    """
    where = f"view {view}"
    if not isinstance(screen, Screen):
        found = type(screen).__name__
        message = f"it returned {found}. Return Screen(TEMPLATE, args={{...}}, **values)."
        raise AppError([Problem(where, message)])
    if not isinstance(screen.template, str):
        raise AppError([Problem(where, "Screen's template must be a string of HTML")])
    problems = list(template_problems(screen.template))
    problems += markup_problems(screen.values)
    try:
        given = arguments.model_validate(screen.args)
    except ValidationError as error:
        lines = "; ".join(validation_lines(error))
        problems.append(
            f"Screen(args=...) doesn't fit the view's own arguments, so the screen couldn't be "
            f"laid out again: {lines}"
        )
        given = None
    if problems:
        raise AppError([Problem(where, p) for p in problems])
    assert given is not None
    html = render(screen, where)
    body, parsed = parse(html)
    if parsed:
        raise AppError([Problem(where, p) for p in parsed])
    dumped = given.model_dump(mode="json", by_alias=True, exclude_defaults=True)
    return {"arguments": dumped, "body": body}


# The environment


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


# The template's own text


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


# The HTML, parsed


# What runs of whitespace in an element's text become one space: all of them, or all but
# line breaks in an element that shows them, as a note a person typed. None keeps them all.
# Either way, the whitespace at either end of a text, the template's own, becomes one space.
_SPACES = re.compile(f"[{_WHITESPACE}]+")
_SPACES_BUT_LINES = re.compile(f"[{_WHITESPACE.replace(chr(10), '')}]+")


def _spaces(
    tag: str, attributes: dict[str, str], parent: re.Pattern[str] | None
) -> re.Pattern[str] | None:
    """The whitespace an element's text loses, from its own tag and class, else its parent's."""
    if parent is None or tag in _KEEP_SPACES:
        return None
    if any(name.endswith("layout-lines") for name in attributes.get("class", "").split()):
        return _SPACES_BUT_LINES
    return parent


class _Parser(HTMLParser):
    """HTML to the tree, strictly: every element closed, in order, so that what the check
    reads and what the browser builds are the same."""

    def __init__(self) -> None:
        super().__init__(convert_charrefs=True)
        self.root: list[Any] = []
        # Each open element: its tag, its node, its line, and the whitespace its text loses.
        self.open: list[tuple[str, list[Any], int, re.Pattern[str] | None]] = [
            ("", self.root, 0, _SPACES)
        ]
        self.problems: list[str] = []

    def _add(self, node: Any) -> None:
        self.open[-1][1].append(node)

    def handle_starttag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        names = [name for name, _ in attrs]
        twice = sorted({name for name in names if names.count(name) > 1})
        if twice:
            self.problems.append(f"<{tag}> has {', '.join(twice)} twice: give each attribute once.")
        node: list[Any] = [tag, {name: value or "" for name, value in attrs}]
        self._add(node)
        if tag not in vocabulary.VOID:
            spaces = _spaces(tag, node[1], self.open[-1][3])
            self.open.append((tag, node, self.getpos()[0], spaces))

    def handle_startendtag(self, tag: str, attrs: list[tuple[str, str | None]]) -> None:
        if tag not in vocabulary.VOID:
            self.problems.append(
                f"write <{tag}></{tag}>, not <{tag}/>: only void elements close themselves."
            )
        self.handle_starttag(tag, attrs)
        if tag not in vocabulary.VOID:
            self.open.pop()

    def handle_endtag(self, tag: str) -> None:
        if tag in vocabulary.VOID:
            self.problems.append(f"</{tag}> closes nothing: <{tag}> has no end tag.")
            return
        top, _, line, _ = self.open[-1]
        if top == tag:
            self.open.pop()
            return
        if any(name == tag for name, _, _, _ in self.open[1:]):
            self.problems.append(
                f"</{tag}> closes <{tag}> while <{top}>, opened on line {line} of the screen's "
                f"HTML, is still open. Close <{top}> first."
            )
            while self.open[-1][0] != tag:
                self.open.pop()
            self.open.pop()
        else:
            self.problems.append(f"</{tag}> closes nothing: no <{tag}> is open.")

    def handle_data(self, data: str) -> None:
        spaces = self.open[-1][3]
        if spaces is not None:
            middle = data.strip(_WHITESPACE)
            if not middle:
                data = " " if data else ""
            else:
                start = " " * (data[0] in _WHITESPACE)
                end = " " * (data[-1] in _WHITESPACE)
                data = start + spaces.sub(" ", middle) + end
        siblings = self.open[-1][1]
        if siblings and isinstance(siblings[-1], str):
            siblings[-1] += data
        else:
            siblings.append(data)

    def handle_decl(self, decl: str) -> None:
        self.problems.append("leave out <!doctype>: write only what goes inside the screen.")

    def handle_pi(self, data: str) -> None:
        self.problems.append(f"<?{data[:20]}> isn't HTML a screen may use.")

    def unknown_decl(self, data: str) -> None:
        self.problems.append(f"<![{data[:20]}> isn't HTML a screen may use.")


def parse(html: str) -> tuple[list[Any], list[str]]:
    """The tree of a screen's HTML, and what is wrong with how it is written."""
    parser = _Parser()
    parser.feed(html)
    parser.close()
    for tag, _, line, _ in parser.open[1:]:
        parser.problems.append(
            f"<{tag}>, opened on line {line} of the screen's HTML, is never closed."
        )
    return _tidy(parser.root, ""), list(dict.fromkeys(parser.problems))


def _tidy(children: list[Any], parent: str) -> list[Any]:
    """Children without the whitespace that means nothing: at either end, and between the rows
    of a table or the items of a list."""
    kept: list[Any] = []
    for child in children:
        if isinstance(child, list):
            child[2:] = _tidy(child[2:], child[0])
            kept.append(child)
        elif (
            parent in _KEEP_SPACES
            or child.strip(_WHITESPACE)
            or (parent and parent not in _NO_TEXT)
        ):
            kept.append(child)
    if parent not in _KEEP_SPACES:
        if kept and isinstance(kept[0], str):
            kept[0] = kept[0].lstrip(_WHITESPACE)
        if kept and isinstance(kept[-1], str):
            kept[-1] = kept[-1].rstrip(_WHITESPACE)
        kept = [child for child in kept if child != ""]
    return kept


# The check


def text(body: list[Any]) -> str:
    """The text a screen shows, its words separated by spaces: for tests and for logs."""
    words: list[str] = []
    stack: list[Any] = list(reversed(body))
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            words.append(node)
        elif isinstance(node, list):
            # A <data> is empty: the number it shows is its value, before the renderer's format.
            if node[0] == "data" and isinstance(node[1], dict):
                words.append(str(node[1].get("value", "")))
            stack += reversed(node[2:])
    return re.sub(r"\s+", " ", " ".join(words)).strip()


def shape_problem(body: object) -> str | None:
    """What makes a tree something other than a screen, or too big to walk: checked first,
    without recursion, on whatever a sandbox answered."""
    if not isinstance(body, list):
        return f"the screen's body is {type(body).__name__}, not a list"
    stack: list[tuple[Any, int]] = [(node, 1) for node in body]
    count = 0
    size = 0
    while stack:
        node, depth = stack.pop()
        count += 1
        if count > MAX_NODES:
            return f"the screen has more than {MAX_NODES:,} parts: show less, or page through it"
        if depth > MAX_DEPTH:
            return f"the screen nests more than {MAX_DEPTH} levels deep"
        if isinstance(node, str):
            size += len(node)
        elif (
            isinstance(node, list)
            and len(node) >= 2
            and isinstance(node[0], str)
            and isinstance(node[1], dict)
            and all(isinstance(k, str) and isinstance(v, str) for k, v in node[1].items())
        ):
            size += len(node[0]) + sum(len(k) + len(v) for k, v in node[1].items())
            stack += [(child, depth + 1) for child in node[2:]]
        else:
            return "a part of the screen isn't [tag, {attributes}, ...children] or text"
        if size > MAX_TEXT:
            return f"the screen holds more than {MAX_TEXT:,} characters: show less"
    return None


def elements(body: list[Any]) -> Iterator[tuple[list[Any], list[list[Any]]]]:
    """Each element of a tree, in document order, with the elements around it, outermost first."""
    stack: list[tuple[Any, list[list[Any]]]] = [(node, []) for node in reversed(body)]
    while stack:
        node, around = stack.pop()
        if isinstance(node, list):
            yield node, around
            inside = [*around, node]
            stack += [(child, inside) for child in reversed(node[2:])]


def describe(node: list[Any]) -> str:
    """An element as the person reading a problem finds it in their template, a long value cut."""
    attributes = node[1]
    shown = [
        f'{key}="{shortened(attributes[key], 200)}"'
        for key in ("data-call", "data-view", "name", "id", "type", "class", "href")
        if key in attributes
    ][:2]
    return "<" + " ".join([node[0], *shown]) + ">"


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


def chart_problem(value: str) -> str | None:
    """What is wrong with a chart's `data-chart`, by Cliquet's chart format, or None."""
    chart, wrong = json_object(value, "data-chart")
    if chart is None:
        return wrong
    unknown = sorted(set(chart) - _CHART_KEYS)
    if unknown:
        return (
            "a chart takes kind, labels, series, format, title, x, y (or y1) and y2, not "
            f"{', '.join(unknown)}."
        )
    kind = chart.get("kind")
    if not isinstance(kind, str) or kind not in _CHART_KINDS:
        return f"a chart's kind is one of {', '.join(sorted(_CHART_KINDS))}, not {kind!r}."
    if "format" in chart and (wrong := _top_format_problem(chart["format"], kind)):
        return wrong
    if chart.get("y") is not None and chart.get("y1") is not None:
        return "the chart has both y and y1, which are the same axis: give one."
    for key in ("x", "y", "y1", "y2"):
        if wrong := _axis_problem(chart.get(key), key, kind):
            return wrong
    wrong = _scatter_problem(chart) if kind == "scatter" else _series_problem(chart, kind)
    if wrong:
        return wrong
    title = chart.get("title")
    if title is not None and not isinstance(title, str):
        return "a chart's title is text."
    return None


def _top_format_problem(form: object, kind: str) -> str | None:
    """What is wrong with a format at the top of a chart, which only a donut takes, or None."""
    if kind == "donut":
        return format_problem(form, "the donut")
    shown = json.dumps(form)
    if label_kind(form):
        # A label's format belongs to a chart's x axis, which holds its labels, and a scatter
        # has none.
        if kind == "scatter":
            return (
                f"the chart has the format {shown} at the top, which a scatter doesn't take: "
                "a scatter's points are numbers, so give its axes a number format."
            )
        axes = f'"x": {{"format": {shown}}}'
    else:
        axes = f'"y": {{"format": {shown}}}'
        if kind == "scatter":
            axes += f' or "x": {{"format": {shown}}}'
    return (
        "the chart has a format at the top, which only a donut takes: give it to the axis it "
        f"describes, as {axes}."
    )


def _series_problem(chart: dict[str, Any], kind: str) -> str | None:
    """What is wrong with the labels and series of a chart other than a scatter, or None."""
    labels = chart.get("labels")
    if not isinstance(labels, list) or not all(isinstance(one, str) for one in labels):
        return 'a chart\'s labels are a list of text, such as ["Jun", "Jul"].'
    if not labels or len(labels) > 400:
        return "a chart has from 1 to 400 labels."
    if wrong := _chart_labels_problem(labels, chart.get("x")):
        return wrong
    series, wrong = _series_of(chart, "chart", '{"name": ..., "values": [...]}')
    if series is None:
        return wrong
    names: set[str] = set()
    tones: set[str] = set()
    for one in series:
        if not isinstance(one, dict):
            return _SERIES_SHAPE
        if wrong := _one_series_problem(one, kind, names, tones):
            return wrong
        if not {"name", "values"} <= set(one) <= _SERIES_KEYS:
            return _SERIES_SHAPE
        wrong = (
            _values_problem(one, len(labels))
            or _line_problem(one, kind)
            or _series_axis_problem(one, kind)
        )
        if wrong:
            return wrong
    if kind == "donut" and len(series) != 1:
        return "a donut has one series: its labels are the slices."
    return _second_axis_problem(chart, series)


def _values_problem(series: dict[str, Any], count: int) -> str | None:
    """What is wrong with the values of a series, for a chart of `count` labels, or None."""
    name, values = series["name"], series["values"]
    if not isinstance(values, list) or len(values) != count:
        has = len(values) if isinstance(values, list) else "no"
        return (
            f"the series {name!r} has {has} values for {count} labels: give one value per label, "
            "0 where there is none."
        )
    if not all(value is None or is_number(value) for value in values):
        return f"the series {name!r} has a value that isn't a finite number."
    return None


def _line_problem(series: dict[str, Any], kind: str) -> str | None:
    """What is wrong with a series' kind, which draws it as a line over the bars of a chart of
    this `kind`, or None."""
    name, own = series["name"], series.get("kind")
    if own is None:
        return None
    if own != "line":
        return f"the series {name!r} has the kind {own!r}: a series' kind is line."
    if kind == "line":
        return f"the series {name!r} is a line already, in a line chart: leave its kind out."
    if kind not in _BARS:
        return (
            f"the series {name!r} has a kind, which only a bar chart's series take: to draw bars "
            'with a line, make the chart a bar chart and give the line "kind": "line".'
        )
    return None


def _series_axis_problem(series: dict[str, Any], kind: str) -> str | None:
    """What is wrong with the axis a series is drawn against, in a chart of this `kind`, or
    None: y, or y2 for a line."""
    # An axis of None is no axis, as a tone of None is no tone.
    name, axis = series["name"], "y" if series.get("axis") is None else series["axis"]
    if axis not in ("y", "y1", "y2"):
        return (
            f'the series {name!r} has the axis {axis!r}: give "y2" to draw it against the second '
            "axis, or leave its axis out."
        )
    if axis == "y2" and "line" not in (kind, series.get("kind")):
        fix = "leave its axis out"
        if kind in _BARS:
            fix = f'give it "kind": "line", or {fix}'
        return f"the series {name!r} is on y2, a second axis that only a line takes: {fix}."
    return None


def _second_axis_problem(chart: dict[str, Any], series: list[dict[str, Any]]) -> str | None:
    """What is wrong with how the series of a chart share its two axes, or None."""
    on_y2 = sum(one.get("axis") == "y2" for one in series)
    if on_y2 == len(series):
        return "every series of the chart is on y2: leave their axis out to draw them on y."
    if chart.get("y2") is not None and not on_y2:
        return (
            'the chart has a y2 axis and no series on it: give a line "axis": "y2", or leave '
            "y2 out."
        )
    return None


def grid_problem(value: str, checking: Checking) -> str | None:
    """What is wrong with a grid's `data-grid`, by Cliquet's grid format and for the role
    `checking` checks the screen for, or None. Each action of its rows and its cells that the
    role may call becomes one of the screen's tools."""
    grid, wrong = json_object(value, "data-grid")
    if grid is None:
        return wrong
    unknown = sorted(set(grid) - _GRID_KEYS)
    if unknown:
        return (
            f"a grid takes columns and rows, and optional tools, density, group_by and "
            f"actions, not {', '.join(unknown)}."
        )
    if wrong := _tools_problem(grid):
        return wrong
    columns = grid.get("columns")
    if not isinstance(columns, list) or not 1 <= len(columns) <= _GRID_COLUMNS:
        return (
            f"a grid has from 1 to {_GRID_COLUMNS} columns, each "
            '{"field": "day", "header": "Day", "format": "date"}.'
        )
    kinds: dict[str, str] = {}
    for column in columns:
        if wrong := _column_problem(column, kinds):
            return wrong
    if wrong := _actions_problem(grid.setdefault("actions", [])):
        return wrong
    side = _side_fields(grid)
    known = {*kinds, *side}
    # What a call reads of a row is checked with the call, by what it takes.
    side = {field: key for field, key in side.items() if key != "arg"}
    group = grid.get("group_by")
    if wrong := _group_problem(group, kinds):
        return wrong
    rows = grid.get("rows")
    if not isinstance(rows, list):
        return (
            'a grid\'s rows are a list of objects, one per record, such as {"day": "2026-11-09"}.'
        )
    if len(rows) > _GRID_ROWS:
        return (
            f"a grid has {len(rows):,} rows, and shows {_GRID_ROWS:,} at most: narrow them in the "
            "view, such as to a month, with an argument to choose another."
        )
    if (
        group is not None
        and rows
        and not any(isinstance(row, dict) and group in row for row in rows)
    ):
        return (
            f"the grid groups its rows by {group!r}, which no row has: give each row the title "
            f'of its group, such as {{"{group}": "Income"}}, or group by a field the rows have.'
        )
    for number, row in enumerate(rows, 1):
        if wrong := _row_problem(row, number, kinds, side, known, group):
            return wrong
    return row_actions_problem(grid["actions"], rows, checking) or row_edits_problem(
        columns, rows, checking
    )


def _is_name(value: object) -> TypeGuard[str]:
    """Whether a value names an argument, a field of the rows, an action or a view."""
    return isinstance(value, str) and _IDENTIFIER.fullmatch(value) is not None


def _gives_fields(args: object) -> TypeGuard[dict[str, str]]:
    """Whether a call's `args` maps names of arguments to the fields of the row that give them."""
    return isinstance(args, dict) and all(_is_name(one) for one in (*args, *args.values()))


def _custom_field(form: object) -> str | None:
    """What a custom: format says after its colon, the field whose text it shows, or None for
    another format."""
    if not isinstance(form, str) or not form.startswith(_CUSTOM):
        return None
    return form.removeprefix(_CUSTOM)


def _side_fields(grid: dict[str, Any]) -> dict[str, str]:
    """The fields a grid's rows may hold beside those its columns show, each with the key that
    names it: a column's link, the address its cells open, its detail, the line under them, or
    custom, the text a custom: column shows; or arg, a value a column's edit or an action
    calls with, or an action's when, which shows it on a row. A field named both ways holds a
    link, and a column's names win over a call's. The grid's columns and actions are checked
    already."""
    side: dict[str, str] = {}
    for column in grid["columns"]:
        named = {key: column[key] for key in _SIDE_KEYS if key in column}
        custom = _custom_field(column.get("format"))
        if custom is not None:
            named["custom"] = custom
        for key, field in named.items():
            if side.get(field) != "link":
                side[field] = key
        for field in column.get("edit", {}).get("args", {}).values():
            side.setdefault(field, "arg")
    for entry in grid["actions"]:
        if "when" in entry:
            side.setdefault(entry["when"], "when")
        for field in entry.get("args", {}).values():
            side.setdefault(field, "arg")
    return side


def _actions_problem(actions: object) -> str | None:
    """What is wrong with the shape of a grid's actions, or None: what each calls or opens, its
    words, its icon and the fields of the row it reads. What it names is checked with the
    rows."""
    if not isinstance(actions, list) or len(actions) > _GRID_ACTIONS:
        return (
            f"a grid's actions are a list of at most {_GRID_ACTIONS}, each "
            '{"call": "mark_paid", "label": "Paid", "args": {"invoice": "number"}}.'
        )
    for entry in actions:
        if not isinstance(entry, dict) or set(entry) - _ACTION_KEYS or "label" not in entry:
            return (
                'each of a grid\'s actions is {"call": "mark_paid", "label": "Paid", "args": '
                '{"invoice": "number"}}, or "view" in place of "call" to open a view, with an '
                'optional "icon", "when" and "confirm", and nothing else.'
            )
        if ("call" in entry) == ("view" in entry):
            return (
                f"the grid's action {entry['label']!r} needs call, the action it calls, or view, "
                "the view it opens, and only one of them."
            )
        name = entry["call"] if "call" in entry else entry["view"]
        if not _is_name(name):
            return (
                f"a grid's action names the action it calls or the view it opens, such as "
                f"mark_paid, not {name!r}."
            )
        label = entry["label"]
        if not isinstance(label, str) or not label.strip() or "\n" in label:
            return (
                f'the grid\'s action {name} needs a label: the words of its button, such as "Paid".'
            )
        where = f"the grid's action {label!r}"
        if len(label) > _ACTION_LABEL:
            return f"{where} has a label of {len(label)} characters: keep to {_ACTION_LABEL}."
        icon = entry.get("icon")
        if icon is not None and not (isinstance(icon, str) and icon in icons.tags()):
            return (
                f"{where} has the icon {str(icon)[:60]!r}, which isn't one of Cliquet's icons."
                f"{icons.suggestion(icon)} Find one with builder.find_icons(text)."
            )
        args = entry.get("args", {})
        if not _gives_fields(args):
            return (
                f"{where} has the args {args!r}: map each argument of {name} to the field of "
                'the row that gives it, such as {"invoice": "number"}.'
            )
        when = entry.get("when")
        if "when" in entry and not _is_name(when):
            return (
                f"{where} has the when {when!r}: give the field of the rows that is true where "
                'the action shows, such as "when": "unpaid".'
            )
        confirm = entry.get("confirm")
        if "confirm" in entry and "view" in entry:
            return (
                f"{where} opens a view, which changes nothing: only an action asks a question "
                "before it calls. Take confirm out."
            )
        if "confirm" in entry and not (isinstance(confirm, str) and confirm.strip()):
            return (
                f"{where} has the confirm {confirm!r}: give the question it asks before it "
                'calls, such as "Remove this film?".'
            )
        if isinstance(confirm, str) and len(confirm) > _CONFIRM:
            return (
                f"{where} asks a question of {len(confirm)} characters: keep to {_CONFIRM}, "
                "a line or two."
            )
    return None


class _Takes:
    """What the action or the view that a grid's row calls or opens takes, by its spec."""

    def __init__(self, spec: dict[str, Any]) -> None:
        self.name: str = spec["name"]
        self.schema: dict[str, Any] = spec["input_schema"]
        self.arguments = json_schema.properties_of(self.schema)
        self.required = json_schema.required_of(self.schema)
        # The argument that takes a file the person uploads, if any.
        self.upload: str | None = spec.get("file_argument")


def row_actions_problem(
    actions: list[dict[str, Any]], rows: list[dict[str, Any]], checking: Checking
) -> str | None:
    """What is wrong with what a grid's actions call or open, and with the values each row
    gives them, or None. Each action the role may call, and each view it may open, becomes one
    of the screen's tools, and one the app has but the role may not use is left out of its
    screen, not refused: one view serves several roles, and the call is held to the role
    anyway. An entry whose one argument is a list acts on the rows the person selects, at
    once: see `_bulk_problem`."""
    if wrong := _labels_problem(actions, checking):
        return wrong
    shown = bulk = 0
    for entry in actions:
        calls = "call" in entry
        name = entry["call" if calls else "view"]
        where = f"the grid's action {entry['label']!r}"
        tool = checking.usable_action(name) if calls else checking.usable_view(name)
        if tool is None:
            if name in (checking.actions if calls else checking.views):
                continue
            return f"{where}: {_no_action(name, checking) if calls else _no_view(name, checking)}"
        takes = _Takes((checking.usable.actions if calls else checking.usable.views)[name])
        items = _bulk_items(entry.get("args", {}), takes.schema)
        if items is None:
            wrong = _each_row_problem(entry, takes, rows)
            shown += 1
        else:
            wrong = _bulk_problem(entry, takes, items, rows)
            bulk += 1
        if wrong:
            return f"{where}: {wrong}"
        checking.called[name] = tool
        if entry.get("icon") is not None:
            checking.drawn.add(entry["icon"])
    if shown > 1 or bulk > _BULK_SHOWN:
        checking.drawn.add(_MORE_ICON)
    return None


def _labels_problem(actions: list[dict[str, Any]], checking: Checking) -> str | None:
    """What is wrong with the labels of a grid's actions, or None: each row action's is its
    own among the rows', and each bulk action's among the bar's. A row's and a bulk action's
    may be the same, as they sit apart under other names: "Seen" on the bar, "Seen:
    Chinatown" on a row. An action is bulk by its own type, for every role alike."""
    labels: set[tuple[bool, str]] = set()
    for entry in actions:
        schema = checking.inputs.get(entry["call"]) if "call" in entry else None
        bulk = schema is not None and _bulk_items(entry.get("args", {}), schema) is not None
        if (bulk, entry["label"]) in labels:
            kind = "bulk actions" if bulk else "row actions"
            return (
                f"two of the grid's {kind} read {entry['label']!r}: give each its own label, "
                "which a screen reader and a script's click tell them apart by."
            )
        labels.add((bulk, entry["label"]))
    return None


def _bulk_items(args: dict[str, str], schema: Any) -> object | None:
    """The schema of each item of the list an entry's one argument takes, which makes it a
    bulk entry, or None for an entry of each row."""
    if len(args) != 1:
        return None
    argument = json_schema.properties_of(schema).get(next(iter(args)))
    return json_schema.items_of(argument, schema)


def _bulk_problem(
    entry: dict[str, Any], takes: _Takes, items: object, rows: list[dict[str, Any]]
) -> str | None:
    """What is wrong with a bulk entry, or None: one whose `args` gives a list, which takes
    the field of each row the person selects, where its `when` is true, in one call. So it
    calls an action, which needs no other argument, and each row's value fits the list's
    items."""
    name = takes.name
    [(argument, field)] = entry["args"].items()
    if "view" in entry:
        return (
            f"{name} takes {argument} as a list, which a grid gives from the rows the person "
            "selects, and a view opens for one row. Call an action that takes the list, or open "
            "the view with one row's values."
        )
    missing = sorted(takes.required - {argument})
    if missing:
        return (
            f"{name} needs {tools.listed(missing)} beside {argument}, the list of the rows "
            f"selected, and nothing gives {'it' if len(missing) == 1 else 'them'}: a bulk "
            f"action takes only that list. Give {missing[0]} a default, or call an action "
            "that takes the list alone."
        )
    for number, row in enumerate(rows, 1):
        if "when" in entry and row.get(entry["when"]) is not True:
            continue
        value = row.get(field)
        if value is None:
            return (
                f"the row {number} has no {field}, which {name} takes in its list {argument}. "
                "Give every row a value, or leave the row out of the action with when."
            )
        if not json_schema.fits(value, items, takes.schema):
            return _unfit(takes, f"an item of {argument}", items, number, field, value)
    return None


def _each_row_problem(
    entry: dict[str, Any], takes: _Takes, rows: list[dict[str, Any]]
) -> str | None:
    """What is wrong with an entry that acts on one row, or None: the arguments it gives, by
    their names, then by their values in each row."""
    if wrong := _args_problem(takes, set(entry.get("args", {}))):
        return wrong
    for number, row in enumerate(rows, 1):
        if wrong := _row_arguments_problem(entry, takes, row, number):
            return wrong
    return None


def _args_problem(takes: _Takes, given: set[str]) -> str | None:
    """What is wrong with the arguments a grid's row gives an action or a view, by their
    names, or None: it takes them, they hold every one it requires, and none is the file it
    takes."""
    name, upload = takes.name, takes.upload
    if upload is not None and (upload in takes.required or upload in given):
        return (
            f"{name}'s argument {upload} is a file the person uploads, which a row can't give. "
            "Leave the action to agents, who ask for the file with ask_for_file."
        )
    unknown = sorted(given - set(takes.arguments))
    if unknown:
        return (
            f"args gives {tools.listed(unknown)}, which {name} doesn't take. It takes "
            f"{arguments_text(takes.arguments)}."
        )
    missing = sorted(takes.required - given)
    if missing:
        return (
            f"{name} needs {tools.listed(missing)}: give each in args, from the field of the "
            f'row that holds it, such as {{"{missing[0]}": "{missing[0]}"}}.'
        )
    return None


def row_edits_problem(
    columns: list[dict[str, Any]], rows: list[dict[str, Any]], checking: Checking
) -> str | None:
    """What is wrong with what a grid's columns' edits call, and with the values each row
    gives them, or None. Each edit's action the role may call becomes one of the screen's
    tools; one the role may not call leaves its cells plain, as a grid's action is left out."""
    for column in columns:
        edit = column.get("edit")
        if edit is None:
            continue
        field, name, arg = column["field"], edit["call"], edit["arg"]
        where = f"the grid's column {field!r}"
        tool = checking.usable_action(name)
        if tool is None:
            if name in checking.actions:
                continue
            return f"{where}: {_no_action(name, checking, edit=True)}"
        takes = _Takes(checking.usable.actions[name])
        if arg not in takes.arguments:
            return (
                f"{where}: its edit's arg is {arg}, which {name} doesn't take. It takes "
                f"{arguments_text(takes.arguments)}: give the one that takes the cell's new "
                "value."
            )
        if wrong := _args_problem(takes, {*edit.get("args", {}), arg}):
            return f"{where}: {wrong}"
        expected = takes.arguments[arg]
        edited = json_schema.edited(expected, takes.schema)
        if edited is None:
            return (
                f"{where}: {name} takes {arg} as {_described(expected, takes.schema)}, and an "
                "edit in a cell takes a choice, a Literal or an enum, or a yes/no, a bool. "
                "Change other values through a view's form."
            )
        for number, row in enumerate(rows, 1):
            value = row.get(field)
            # A yes/no is ticked by true alone: its cells are true, false or null.
            yes_no = edited == "yes/no" and value is not None and not isinstance(value, bool)
            if yes_no or not json_schema.fits(value, expected, takes.schema):
                return f"{where}: {_unfit(takes, arg, expected, number, field, value)}"
            if wrong := _row_arguments_problem(edit, takes, row, number, "Give every row a value."):
                return f"{where}: {wrong}"
        checking.called[name] = tool
        if edited == "choice":
            checking.drawn.update(_EDIT_ICONS)
    return None


def _no_action(name: str, checking: Checking, edit: bool = False) -> str:
    """Why a grid's action, or a column's `edit`, can't call `name`, which no role may call
    as an action."""
    if name in checking.views:
        if edit:
            return f"{name} is a view, and an edit calls an action."
        return f'{name} is a view: open it with "view": "{name}".'
    if name in checking.queries:
        return (
            f"{name} is a query, and what a click calls shows nobody its answer. Call the "
            "query in the view and lay its answer out."
        )
    if name in tools.BUILT_IN:
        return (
            f"a grid calls the actions of its own app only. {name} is one of the built-ins "
            "every app gives an agent."
        )
    choices = tools.listed(sorted(checking.usable.actions)) or "no action"
    return f"the app has no action {name}. This role may call {choices}."


def _no_view(name: str, checking: Checking) -> str:
    """Why a grid's action can't open `name`, which no role may open as a view."""
    if name in checking.actions:
        return f'{name} is an action: call it with "call": "{name}".'
    return f"the app has no view {name}. Its views are {tools.listed(sorted(checking.views))}."


def _row_arguments_problem(
    entry: dict[str, Any],
    takes: _Takes,
    row: dict[str, Any],
    number: int,
    fix: str = "Give every row a value, or hide the action where it has none with when.",
) -> str | None:
    """What is wrong with the values the row `number` gives the action or the view of one of
    its grid's actions, where it shows, or None. A row without a value leaves its argument
    out, so that its default applies, and one without a required value is refused with
    `fix`."""
    if "when" in entry and row.get(entry["when"]) is not True:
        return None
    for argument, field in entry.get("args", {}).items():
        value = row.get(field)
        if value is None:
            if argument in takes.required:
                return (
                    f"the row {number} has no {field}, which {takes.name} needs as {argument}. "
                    f"{fix}"
                )
            continue
        expected = takes.arguments.get(argument)
        if not json_schema.fits(value, expected, takes.schema):
            return _unfit(takes, argument, expected, number, field, value)
    return None


def _unfit(
    takes: _Takes, argument: str, expected: object, number: int, field: str, value: object
) -> str:
    """Why the row `number` can't give its `value` of `field` as `argument`, which the schema
    `expected` holds."""
    return (
        f"the row {number} has {json.dumps(value, ensure_ascii=False)[:60]} in {field}, which "
        f"{takes.name} can't take as {argument}: it takes {_described(expected, takes.schema)}."
    )


def arguments_text(names: Iterable[str]) -> str:
    """The arguments a function takes, as a refusal lists them."""
    return tools.listed(sorted(names)) or "no arguments"


def _described(expected: object, schema: Any) -> str:
    """A schema as a refusal shows it: its JSON, without its title and description, the
    definition it refers to followed."""
    if isinstance(expected, dict) and isinstance(expected.get("$ref"), str):
        expected = json_schema.defined(expected["$ref"], schema) or expected
    if not isinstance(expected, dict):
        return "anything"
    shown = {key: one for key, one in expected.items() if key not in ("title", "description")}
    return json.dumps(shown, ensure_ascii=False)[:160]


def _group_problem(group: object, kinds: dict[str, str]) -> str | None:
    """What is wrong with the field a grid groups its rows by, or None."""
    if group is None:
        return None
    if not _is_name(group):
        return (
            f"a grid's group_by is the field of its rows that names their group, such as "
            f"section, not {group!r}."
        )
    if _INDENT in (group, *kinds):
        return (
            'a grouped grid keeps "indent" for how far a row sits in: give its group or its '
            "column another field."
        )
    if group in kinds:
        return (
            f"the grid groups its rows by {group!r} and shows it as a column too: drop that "
            "column, as each group's title shows its value."
        )
    return None


def _tools_problem(grid: dict[str, object]) -> str | None:
    """What is wrong with a grid's tools or its density, or None."""
    tools = grid.get("tools", [])
    if not isinstance(tools, list) or not all(isinstance(tool, str) for tool in tools):
        return (
            'a grid\'s tools are a list of names, such as ["sort"], or [] for none: any of '
            "sort, search, filters and pages."
        )
    unknown = [tool for tool in tools if tool not in _GRID_TOOLS]
    if unknown:
        return (
            f"a grid has no tool {unknown[0]!r}: give any of sort, search, filters and pages, "
            "or [] for none."
        )
    density = grid.get("density", "normal")
    if density not in _GRID_DENSITIES:
        return f"a grid's density is normal or compact, not {density!r}."
    return None


def _column_problem(column: object, kinds: dict[str, str]) -> str | None:
    """What is wrong with one column of a grid, or None. Adds its field and its kind to
    `kinds`: number, date or text."""
    if not isinstance(column, dict) or "field" not in column or set(column) - _COLUMN_KEYS:
        return (
            'each column of a grid is {"field": "amount"}, with an optional "header", '
            '"format", "total", "tone" or "tones", "link", "detail" and "edit", and nothing '
            "else."
        )
    field = column["field"]
    if not _is_name(field):
        return f"a grid's field is a name of letters, digits and _, such as paid_to, not {field!r}."
    if wrong := _side_names_problem(column, field):
        return wrong
    if field in kinds:
        return f"two columns of a grid show the field {field!r}: give each field one column."
    header = column.get("header", field)
    if not isinstance(header, str) or not header.strip():
        return f"the column {field!r} has a header that isn't text: give it the words to show."
    kind, wrong = _column_kind(column, field)
    if kind is None:
        return wrong
    if wrong := _total_problem(column, field, kind) or _tone_problem(column, field, kind):
        return wrong
    if "edit" in column and (wrong := _edit_problem(column, field)):
        return wrong
    kinds[field] = kind
    return None


def _side_names_problem(column: dict[str, Any], field: str) -> str | None:
    """What is wrong with the fields a column names beside its own, for its link and its detail,
    or None."""
    for key, (holds, example) in _SIDE_KEYS.items():
        if key in column and not _is_name(column[key]):
            return (
                f"the column {field!r} has the {key} {column[key]!r}: give the field of the rows "
                f'that holds {holds}, such as "{key}": "{example}".'
            )
    return None


def _column_kind(column: dict[str, Any], field: str) -> tuple[str | None, str | None]:
    """The kind of a column by its format, number, date or text, or None and what is wrong with
    the format."""
    form = column.get("format", "text")
    if form == "text":
        return "text", None
    custom = _custom_field(form)
    if custom is not None:
        wrong = _custom_problem(column, field, custom)
        return (None, wrong) if wrong else ("text", None)
    if label_kind(form):
        # A date column, however much of the date it shows: a month column reads its cells as
        # the dates they are, so it sorts and filters by them.
        return "date", None
    if found := number_format(form):
        wrong = digits_problem(found, f"the column {field!r}")
        return (None, wrong) if wrong else ("number", None)
    return None, (
        f"the column {field!r} has the format {form!r}: give text, {NUMBER_FORMATS}, a label's "
        "format, such as date, month:short or weekday:long, or custom: and the field that holds "
        "the text to show, such as custom:priority."
    )


def _total_problem(column: dict[str, Any], field: str, kind: str) -> str | None:
    """What is wrong with the total that the footer of a column of this `kind` shows, or None."""
    total = column.get("total")
    if total is None:
        return None
    if not isinstance(total, str) or total not in _TOTALS:
        return (
            f"the column {field!r} has the total {total!r}: give sum, avg, min, max or count, or "
            "no total."
        )
    if kind not in _TOTALS[total]:
        fits = "a number column" if total in ("sum", "avg") else "a number or date column"
        return (
            f"the column {field!r} holds {_HOLDS[kind]}, and only {fits} takes the total {total}."
        )
    return None


def _edit_problem(column: dict[str, Any], field: str) -> str | None:
    """What is wrong with the shape of a column's edit, the action that changes its value, or
    None. What it calls is checked with the rows."""
    edit = column["edit"]
    if (
        not isinstance(edit, dict)
        or set(edit) - _EDIT_KEYS
        or not (_is_name(edit.get("call")) and _is_name(edit.get("arg")))
    ):
        return (
            f"the column {field!r} has the edit {json.dumps(edit, ensure_ascii=False)[:80]}: "
            "give the action that changes its value, the argument that takes the new one, and "
            'the others from the row\'s fields, such as {"call": "set_state", "arg": "state", '
            '"args": {"task": "id"}}.'
        )
    args = edit.get("args", {})
    if not _gives_fields(args):
        return (
            f"the column {field!r} has an edit whose args are {args!r}: map each other "
            f"argument of {edit['call']} to the field of the row that gives it, such as "
            '{"task": "id"}.'
        )
    if edit["arg"] in args:
        return (
            f"the column {field!r} gives {edit['arg']} in its edit's args, and its cell gives "
            "it already, as the new value: take it out of args."
        )
    if "link" in column or _custom_field(column.get("format")) is not None:
        taken = "a link" if "link" in column else "a custom: format"
        return (
            f"the column {field!r} has an edit and {taken}: its cell is the control that "
            "changes its value, and shows the value itself. Put the link or the text on "
            "another column."
        )
    return None


def _custom_problem(column: dict[str, object], field: str, shown: str) -> str | None:
    """What is wrong with a custom: column, which shows the text of the field `shown` and sorts
    by its own values, or None."""
    if not _is_name(shown):
        return (
            f"the column {field!r} has the format 'custom:{shown}': write custom: and the field "
            "of the rows that holds the text to show, such as custom:priority."
        )
    taken = [key for key in ("total", "tone", "tones") if key in column]
    if taken:
        return (
            f"the column {field!r} is custom:, and takes no {taken[0]}: no format writes its "
            "total, and its colours would follow the text it shows, not its value. Give it a "
            "number format, such as duration or currency:EUR, to total or colour it."
        )
    return None


def _tone_problem(column: dict[str, object], field: str, kind: str) -> str | None:
    """What is wrong with how a column of a grid colours its cells, or None: a number column's
    tone, by their sign, or a text column's tones, by their value."""
    holds = _HOLDS[kind]
    if "tone" in column and "tones" in column:
        return (
            f"the column {field!r} has a tone and tones: give an amount a tone, such as "
            '"signed", or a state its tones, such as {"Paid": "success"}, not both.'
        )
    if "tone" in column:
        if kind != "number":
            return (
                f"the column {field!r} holds {holds}, and only a number column takes a tone: "
                'colour a state with tones, such as {"Paid": "success", "Late": "error"}.'
            )
        if column["tone"] not in _CELL_TONES:
            return (
                f"the column {field!r} has the tone {column['tone']!r}: give signed, for positives "
                "in success and negatives in error, or negative, for the negatives only."
            )
    if "tones" in column:
        if kind != "text":
            # A number is coloured by its sign, and a date by neither.
            instead = (
                'colour an amount by its sign with "tone": "signed" or "negative"'
                if kind == "number"
                else "give them to a text column of states"
            )
            return (
                f"the column {field!r} holds {holds}, and only a text column takes tones: "
                f"{instead}."
            )
        tones = column["tones"]
        if not isinstance(tones, dict):
            return (
                f"the column {field!r} has tones that aren't an object: map each value to its "
                'tone, such as {"Paid": "success", "Late": "error"}.'
            )
        for value, tone in tones.items():
            if tone not in vocabulary.TONES:
                return (
                    f"the column {field!r} gives {value!r} the tone {tone!r}: give one of "
                    f"{', '.join(vocabulary.TONES)}."
                )
    return None


def _row_problem(
    row: object,
    number: int,
    kinds: dict[str, str],
    side: dict[str, str],
    known: set[str],
    group: str | None,
) -> str | None:
    """What is wrong with the row `number` of a grid, counted from 1, or None. `kinds` holds its
    columns' fields and `side` those named besides, each with what it holds, `known` is every
    field a row may have, and `group` is the field the grid groups its rows by, if any."""
    if not isinstance(row, dict):
        return (
            f"the row {number} of a grid isn't an object: give each row its cells by field, "
            'such as {"day": "2026-11-09", "amount": 12.5}.'
        )
    unknown = set(row) - known
    if group is not None:
        if wrong := _grouped_problem(row, number, group):
            return wrong
        unknown -= {group, _INDENT}
    elif _INDENT in unknown:
        return (
            f"the row {number} of a grid has an indent, which only a grid with group_by takes: "
            "group the rows, or leave indent out."
        )
    if unknown:
        return (
            f"the row {number} of a grid has the field {min(unknown)!r}, which no column shows "
            "or names: add a column for it, name it in a column's link, detail, custom: "
            "format or edit's args, or in an action's args or when, or leave it out of the rows."
        )
    if wrong := _side_problem(row, number, side):
        return wrong
    for field, cell in row.items():
        if cell is None or field not in kinds:
            continue
        kind = kinds[field]
        numeric = isinstance(cell, int | float) and not isinstance(cell, bool)
        if numeric and not is_number(cell):
            return f"the row {number} has {field} {cell!r}, which isn't a finite number."
        if kind == "number" and not numeric:
            return (
                f"the column {field!r} holds numbers, and the row {number} has {cell!r}: give a "
                "number, or null where there is none."
            )
        if kind == "date" and not (isinstance(cell, str) and is_iso_date(cell)):
            return (
                f"the column {field!r} holds dates, and the row {number} has {cell!r}: give it as "
                "YYYY-MM-DD, as tojson writes a date, or null where there is none."
            )
        if not (numeric or isinstance(cell, str | bool)):
            return (
                f"the row {number} has a {type(cell).__name__} in {field}: a cell is text, a "
                "number, true, false or null."
            )
    return None


def _side_problem(row: dict[str, object], number: int, side: dict[str, str]) -> str | None:
    """What is wrong with the fields of the row `number` that its grid's columns and actions
    name, or None: an address is text, a detail or a custom: column's text is text or a
    number, and an action's when is true or false."""
    for field, key in side.items():
        cell = row.get(field)
        if cell is None:
            continue
        if key == "when":
            if not isinstance(cell, bool):
                return (
                    f"the row {number} has {json.dumps(cell, ensure_ascii=False)[:60]} in "
                    f"{field}, which says where an action of the grid shows: give true, false "
                    "or null."
                )
            continue
        shown = (
            repr(cell) if isinstance(cell, bool | int | float | str) else f"a {type(cell).__name__}"
        )
        if key == "link" and not isinstance(cell, str):
            return (
                f"the row {number} has {shown} in {field}, {_SIDE_HOLDS[key]}: give it as text, "
                'such as "https://…", "mailto:…" or "tel:…", or null for none.'
            )
        if key != "link" and not (isinstance(cell, str) or is_number(cell)):
            return (
                f"the row {number} has {shown} in {field}, {_SIDE_HOLDS[key]}: give text or a "
                "number, or null for none."
            )
    return None


def _grouped_problem(row: dict[str, object], number: int, group: str) -> str | None:
    """What is wrong with the group or the indent of the row `number` of a grouped grid, or
    None."""
    title = row.get(group)
    if title is not None and not isinstance(title, str):
        return (
            f"the row {number} has {title!r} in {group}, the field the grid groups by: give the "
            "title of its group as text, or null for the rows of no group."
        )
    indent = row.get(_INDENT)
    if indent is not None and (type(indent) is not int or indent not in _INDENTS):
        return (
            f"the row {number} has the indent {indent!r}: give 1 or 2 to sit it in under the row "
            "above it, or 0 for none."
        )
    return None


def is_iso_date(text: str) -> bool:
    """Whether a text is a date written as YYYY-MM-DD."""
    if not _ISO_DATE.fullmatch(text):
        return False
    try:
        date.fromisoformat(text)
    except ValueError:
        return False
    return True


def _chart_labels_problem(labels: list[str], axis: object) -> str | None:
    """What is wrong with a chart's labels in the format its x axis gives them, or None."""
    form = axis.get("format") if isinstance(axis, dict) else None
    kind = label_kind(form)
    # No format is no rule, and another format is the axis's own problem.
    if kind is None or not isinstance(form, str):
        return None
    for label in labels:
        if not _label_fits(label, kind):
            return _label_refusal(label, form, kind)
    return None


def label_kind(form: object) -> str | None:
    """The kind of label a format names, such as date or month, or None for another format."""
    found = _LABEL_FORMAT.fullmatch(form) if isinstance(form, str) else None
    return found.group(1) if found else None


# What a label of each kind is, as the check says when one isn't: what it names, the numbers it
# runs from and to (None when a label isn't one), and what the x axis's format reads.
_LABEL_RULES = {
    "date": ("a date", None, "a date as YYYY-MM-DD, such as 2026-11-03"),
    "month": ("a month", (1, 12), "a whole number from 1 to 12, such as 11 for November"),
    "weekday": ("a weekday", (1, 7), "a whole number from 1 to 7, where 1 is Monday"),
}


def _label_fits(label: str, kind: str) -> bool:
    """Whether a label is what its kind reads: a date, a month or a weekday."""
    _, bounds, _ = _LABEL_RULES[kind]
    if bounds is None:
        return is_iso_date(label)
    low, high = bounds
    return bool(_LABEL_NUMBER.fullmatch(label)) and low <= int(label) <= high


def _label_refusal(label: str, form: str, kind: str) -> str:
    """What to say of a label the x axis's format doesn't read."""
    named, _, reads = _LABEL_RULES[kind]
    return (
        f"the label {label!r} isn't {named}: the x axis's format is {form!r}, which takes {reads}."
    )


def _scatter_problem(chart: dict[str, Any]) -> str | None:
    """What is wrong with the series of a scatter, or None."""
    if "labels" in chart:
        return "a scatter has no labels: each point has its own x and y. Leave labels out."
    example = '{"name": ..., "points": [{"x": 140, "y": 0.42}]}'
    series, wrong = _series_of(chart, "scatter", example)
    if series is None:
        return wrong
    names: set[str] = set()
    tones: set[str] = set()
    count = 0
    for one in series:
        if not isinstance(one, dict):
            return 'each series of a scatter is {"name": "Green tea", "points": [...]}.'
        if wrong := _one_series_problem(one, "scatter", names, tones):
            return wrong
        name = one["name"]
        if "values" in one:
            return (
                f"the series {name!r} has values, and a scatter's series have points instead, "
                'such as "points": [{"x": 140, "y": 0.42}].'
            )
        if "kind" in one:
            return f"the series {name!r} has a kind: every series of a scatter is drawn as points."
        if not set(one) <= _SCATTER_SERIES_KEYS:
            unknown = ", ".join(sorted(set(one) - _SCATTER_SERIES_KEYS))
            return f"the series {name!r} takes name, points and tone, not {unknown}."
        points = one.get("points")
        if not isinstance(points, list):
            return f'the series {name!r} has no points: give "points": [{{"x": 140, "y": 0.42}}].'
        count += len(points)
        if count > 1000:
            total = sum(
                len(other["points"])
                for other in series
                if isinstance(other, dict) and isinstance(other.get("points"), list)
            )
            return (
                f"a scatter has at most 1,000 points in all, and this one has {total:,}: show "
                "fewer, such as the largest or the latest."
            )
        for point in points:
            if (
                not isinstance(point, dict)
                or not {"x", "y"} <= set(point) <= {"x", "y", "label"}
                or not (is_number(point["x"]) and is_number(point["y"]))
                or not isinstance(point.get("label", ""), str)
            ):
                return (
                    f'a point of the series {name!r} isn\'t {{"x": 140, "y": 0.42}}: its x and '
                    'y are finite numbers, and it may have a "label" of text.'
                )
    return None


def _series_of(
    chart: dict[str, Any], what: str, example: str
) -> tuple[list[Any], None] | tuple[None, str]:
    """A chart's list of 1 to 12 series, or what is wrong with it."""
    series = chart.get("series")
    if isinstance(series, list) and 1 <= len(series) <= 12:
        return series, None
    return None, f"a {what} has from 1 to 12 series, each {example}."


def _one_series_problem(
    series: dict[str, Any], kind: str, names: set[str], tones: set[str]
) -> str | None:
    """What is wrong with a series' name or tone, given the series before it, or None."""
    name = series.get("name")
    if not isinstance(name, str) or not name:
        return "each series of a chart has a name, which keeps its colour across the app."
    if name in names:
        return "two series of a chart have the same name."
    names.add(name)
    if series.get("format") is not None:
        return _series_format_problem(name, kind, series.get("kind") == "line")
    tone = series.get("tone")
    if tone is None:
        return None
    if kind == "donut":
        return "a donut's slices are coloured by their labels: give its series no tone."
    if tone not in vocabulary.TONES:
        return (
            f"the series {name!r} has the tone {tone!r}: give one of "
            f"{', '.join(vocabulary.TONES)}, or no tone to colour it by its name."
        )
    if tone in tones:
        return (
            f"two series of a chart have the tone {tone!r}, and the same colour: "
            "give one of them another tone, or none."
        )
    tones.add(tone)
    return None


def _series_format_problem(name: str, kind: str, line: bool) -> str:
    """Where a series' format goes instead, by the kind of chart and of series it is."""
    wrong = f"the series {name!r} has a format: "
    if kind == "scatter":
        return wrong + (
            'a scatter\'s points are in the formats of its axes, such as "y": {"format": '
            '"percent"}.'
        )
    if kind == "donut":
        return wrong + (
            'a donut takes its format at the top of the chart, such as "format": "currency:EUR".'
        )
    if kind == "line" or line:
        return wrong + (
            "a series is in the format of its axis. To give a line a format of its own, put it "
            'on a second axis with "axis": "y2", and give the chart "y2": {"format": ...}.'
        )
    return wrong + ('a series is in the format of its axis: give the chart "y": {"format": ...}.')


def _axis_problem(axis: object, key: str, kind: str) -> str | None:
    """What is wrong with a chart's `x`, `y` (or `y1`) or `y2` axis, or None."""
    if axis is None:
        return None
    if kind == "donut":
        return f"a donut has no axes: leave its {key} out."
    if kind == "scatter" and key == "y2":
        return "a scatter has one y axis: leave its y2 out."
    if not isinstance(axis, dict):
        return f'a chart\'s {key} is its axis, such as {{"title": "Margin", "min": 0}}.'
    # The x axis of a chart with labels holds them; every other axis is a span of numbers.
    labels = key == "x" and kind != "scatter"
    if labels:
        if unknown := sorted(set(axis) - {"title", "format"}):
            return (
                f"the x axis of a {kind} chart holds its labels, so it takes a title and a "
                f"label's format: leave out its {', '.join(unknown)}."
            )
    elif unknown := sorted(set(axis) - {"title", "min", "max", "format"}):
        return f"a chart's {key} takes title, min, max and format, not {', '.join(unknown)}."
    title = axis.get("title")
    if title is not None and (not isinstance(title, str) or not title):
        return f'the {key} axis\'s title is text, such as "Margin".'
    low, high = axis.get("min"), axis.get("max")
    if not all(bound is None or is_number(bound) for bound in (low, high)):
        return f"the {key} axis's min and max are finite numbers."
    if low is not None and high is not None and low >= high:
        return f"the {key} axis has a min of {low} and a max of {high}: give a min below the max."
    first = key in ("y", "y1")
    if first and low is not None and low > 0 and kind in (*_BARS, "area"):
        return (
            f"a {kind} chart's {key} axis starts at zero, since a bar or an area cut short "
            "misrepresents its value: leave its min out, or draw a line chart."
        )
    if "format" in axis:
        if labels:
            return _label_problem(axis["format"])
        return format_problem(axis["format"], f"the {key} axis")
    return None


def _label_problem(form: object) -> str | None:
    """What is wrong with the format of a chart's labels, which its x axis gives them, or None."""
    if label_kind(form):
        return None
    return (
        f"the x axis has the format {form!r}: give the format of its labels, date, month or "
        "weekday, with :short or :long, such as month:short."
    )


def is_number(value: object) -> bool:
    """Whether a value is a finite number in JSON, and not a boolean."""
    if not isinstance(value, int | float) or isinstance(value, bool):
        return False
    try:
        return math.isfinite(value)
    except OverflowError:  # a whole number past any float, which a browser reads as infinity
        return False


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


# How many unknown classes of one screen get a "did you mean": the hint costs a search of every
# class, and a screen a sandbox made up may hold thousands.
_HINTS = 20
# How many problems a check tells, and what it says when there are others: each one quotes its
# element, so a short screen could make the server write a hundred times its size.
_MOST_PROBLEMS = 200
_MORE_PROBLEMS = f"the screen has more problems than these {_MOST_PROBLEMS}: fix these first."


class Checking:
    """One check of one screen for one role: what it found, and the tools it calls."""

    def __init__(self, manifest: dict[str, Any], role: str | None, view: str) -> None:
        self.role = role
        self.view = view
        self.usable = tools.access(manifest, role)
        self.views = {spec["name"] for spec in manifest["views"]}
        # A kind's handler is no caller's: a form naming it names an action the app lacks.
        self.actions = {spec["name"] for spec in manifest["actions"]} - tools.handlers(manifest)
        self.queries = {spec["name"] for spec in manifest["queries"]}
        # Each action's input schema, whichever role may call it.
        self.inputs = {spec["name"]: spec["input_schema"] for spec in manifest["actions"]}
        # Each problem once, in the order found.
        self.problems: dict[str, None] = {}
        self.called: dict[str, dict[str, Any]] = {}
        # The icons the screen's grids draw for their actions, beside those its tree names.
        self.drawn: set[str] = set()
        self._classes: dict[str, str | None] = {}
        self._icons: dict[str, str] = {}
        self._hinted = 0

    def tell(self, *problems: str) -> None:
        """Keep each problem, up to the last one a check tells."""
        for problem in problems:
            if len(self.problems) < _MOST_PROBLEMS:
                self.problems[problem] = None
            elif problem not in self.problems:
                self.problems[_MORE_PROBLEMS] = None

    def usable_action(self, name: str) -> dict[str, Any] | None:
        """The action `name` as the screen's tools list it, if the role may call it, else
        None."""
        spec = self.usable.actions.get(name)
        if spec is None:
            return None
        # What the renderer reads of the result for data-then-result: its fields, or the whole
        # value as `result`. It never guesses from the value.
        offers = json_schema.result_fields(spec.get("output_schema"))
        shape = None if offers is None else "value" if offers[1] else "fields"
        return {"kind": "action", "input": spec["input_schema"], "result": shape}

    def action(self, name: str) -> dict[str, Any] | None:
        """The action `name` as a form may call it, or None with a problem. A form calls
        actions only: what a query answers, the view itself lays out."""
        entry = self.usable_action(name)
        if entry is not None:
            self.called[name] = entry
            return entry
        if name in self.views:
            why = f'{name} is a view. Open it with data-view="{name}".'
        elif name in self.queries:
            why = (
                f"{name} is a query, and what a form calls shows nobody its answer. Call the "
                "query in the view and lay its answer out; a form with data-view lays the view "
                "out again with the arguments it needs."
            )
        elif name in tools.BUILT_IN:
            why = (
                f"a form calls the actions of its own app only. {name} is one of the built-ins "
                "every app gives an agent."
            )
        elif name in self.actions and self.role is None:
            why = f"the app's callers can't use {name}. Take the form out."
        elif name in self.actions:
            why = (
                f"the role {self.role!r} may open this view but not use {name}. Lay the form "
                "out only for the roles that may, with {% if %}."
            )
        else:
            choices = tools.listed(sorted(self.usable.actions)) or "no action"
            why = f"the app has no action {name}. This role may call {choices}."
        self.tell(f'data-call="{name}": {why}')
        return None

    def usable_view(self, name: str) -> dict[str, Any] | None:
        """The view `name` as the screen's tools list it, if the role may open it, else None."""
        spec = self.usable.views.get(name)
        return None if spec is None else {"kind": "view", "input": spec["input_schema"]}

    def open_view(self, name: str) -> dict[str, Any] | None:
        """The view `name` as a form or a link may lay it out, or None with a problem."""
        entry = self.usable_view(name)
        if entry is not None:
            self.called[name] = entry
            return entry
        if name in self.views:
            self.tell(
                f'data-view="{name}": the role {self.role!r} may not open {name}. Lay the link '
                "out only for the roles that may."
            )
        else:
            self.tell(
                f'data-view="{name}": the app has no view {name}. Its views are '
                f"{tools.listed(sorted(self.views))}."
            )
        return None

    def class_problem(self, name: str) -> str | None:
        """Why a class can't be used, worked out once per class of the screen."""
        if name not in self._classes:
            problem = vocabulary.class_problem(name, hint=self._hinted < _HINTS)
            self._hinted += problem is not None
            self._classes[name] = problem
        return self._classes[name]

    def icon_problem(self, name: str) -> str:
        """Why `name` isn't one of Cliquet's icons, worked out once per name of the screen."""
        if name not in self._icons:
            hint = icons.suggestion(name) if self._hinted < _HINTS else ""
            self._hinted += 1
            self._icons[name] = (
                f"data-icon=\"{name[:60]}\" isn't one of Cliquet's icons.{hint} Find one with "
                "builder.find_icons(text), by a word for what it stands for, such as delete, plus "
                "or money."
            )
        return self._icons[name]


def check(
    body: object, arguments: object, manifest: dict[str, Any], role: str | None, view: str
) -> tuple[list[str], dict[str, dict[str, Any]]]:
    """What breaks a screen's rules for a caller with `role`, and the tools it calls.

    The tools are each action a form or a grid calls, and each view a form, a link or a grid
    opens, the view itself included, each with its kind, its input schema and, for an action,
    what the renderer reads of its result.
    """
    checking = checked(body, arguments, manifest, role, view)
    return list(checking.problems), checking.called


def checked(
    body: object, arguments: object, manifest: dict[str, Any], role: str | None, view: str
) -> Checking:
    """The check of a screen for a caller with `role`: see `check`."""
    checking = Checking(manifest, role, view)
    shape = shape_problem(body)
    if shape is not None:
        checking.tell(shape)
        return checking
    assert isinstance(body, list)
    if not isinstance(arguments, dict):
        checking.tell("the screen's arguments aren't a JSON object")
        return checking
    checking.open_view(view)
    found = _Found(body)
    for node, around in elements(body):
        refused = vocabulary.element_problem(node[0])
        found.add(node, around, allowed=refused is None)
        if refused is not None:
            checking.tell(refused)
            continue
        _vocabulary_problems(node, checking)
        _control_problems(node, around, checking)
        if node[0] == "table" and (wrong := _wide_table_problem(node, around)):
            checking.tell(wrong)
        _drawn_problems(node, checking)
    _whole_screen_problems(found, checking)
    return checking


class _Found:
    """What the checks of the whole screen read, gathered from its elements on the way."""

    def __init__(self, body: list[Any]) -> None:
        self.ids: dict[str, int] = {}
        self.labelled_for: set[str] = set()
        self.fields: list[tuple[list[Any], list[list[Any]]]] = []
        self.tab_parts: list[list[Any]] = []
        self.popovers: list[list[Any]] = []
        self.stats: list[list[Any]] = []
        self._tablists: list[tuple[int, list[Any], list[Any]]] = []
        self._root = ["body", {}, *body]
        self._order = {id(self._root): -1}

    def add(self, node: list[Any], around: list[list[Any]], allowed: bool) -> None:
        """Keep what an element holds, inside those `around` it. One that isn't `allowed` is no
        field, and its id names nothing."""
        tag, attributes = node[0], node[1]
        self._order[id(node)] = len(self._order)
        role = role_of(node)
        if role == "tablist":
            parent = around[-1] if around else self._root
            self._tablists.append((self._order[id(parent)], node, parent))
        elif role in ("tab", "tabpanel"):
            self.tab_parts.append(node)
        if "popover" in attributes or "popovertarget" in attributes:
            self.popovers.append(node)
        if tag == "dl" and has_class(node, "stats"):
            self.stats.append(node)
        if not allowed:
            return
        if "id" in attributes:
            self.ids[attributes["id"]] = self.ids.get(attributes["id"], 0) + 1
        if tag == "label" and "for" in attributes:
            self.labelled_for.add(attributes["for"])
        if tag in FIELDS:
            self.fields.append((node, around))

    def tablists(self) -> list[tuple[list[Any], list[Any]]]:
        """Each tablist with its parent: those of one parent together, the parents in order."""
        found = sorted(self._tablists, key=lambda one: one[0])
        return [(node, parent) for _, node, parent in found]


def _whole_screen_problems(found: _Found, checking: Checking) -> None:
    """What is wrong between a screen's elements: its tabs, popovers, stats, ids and labels."""
    checking.tell(*_tab_problems(found.tablists(), found.tab_parts))
    checking.tell(*_popover_problems(found.popovers))
    checking.tell(*_stats_problems(found.stats))
    for name, count in found.ids.items():
        if count > 1:
            checking.tell(f'id="{name}" is given to {count} elements: an id names one element.')
    for name in sorted(found.labelled_for - set(found.ids)):
        checking.tell(f'<label for="{name}"> names no element: give the field id="{name}".')
    for node, around in found.fields:
        if not _labelled(node, around, found.labelled_for):
            checking.tell(
                f"{describe(node)} has no label. Wrap it in a <label> with its words, or put a "
                '<label for="…"> before it and give it that id, or give it aria-label. A '
                "placeholder isn't a label: it goes away as soon as the person types, and a "
                "<legend> names a group of choices, not one field."
            )


def _vocabulary_problems(node: list[Any], checking: Checking) -> None:
    """What of an element's attributes, classes and tone isn't in Cliquet's vocabulary."""
    tag, attributes = node[0], node[1]
    for name in attributes:
        if not vocabulary.allows(tag, name):
            checking.tell(_attribute_problem(node, name))
    for name in attributes.get("class", "").split():
        problem = checking.class_problem(name)
        if problem is None:
            problem = vocabulary.class_place_problem(name, tag)
        if problem is not None:
            checking.tell(problem)
    checking.tell(*_variant_problems(node))


def _control_problems(node: list[Any], around: list[list[Any]], checking: Checking) -> None:
    """What is wrong with an element that a person uses, inside those `around` it: a field, a
    button, a form or a link."""
    tag, attributes = node[0], node[1]
    in_form = any(one[0] == "form" for one in around)
    if tag == "input" and attributes.get("type", "text") not in vocabulary.INPUT_TYPES:
        checking.tell(
            f"{describe(node)}: an input of type {attributes['type']!r} isn't allowed. Use "
            f"one of {tools.listed(sorted(vocabulary.INPUT_TYPES))}."
        )
    # A tab or a popover's button opens something in the screen: it needs no form.
    if tag == "button" and not is_opener(node):
        kind = attributes.get("type", "submit")
        if kind not in vocabulary.BUTTON_TYPES:
            checking.tell(
                f"{describe(node)}: a button of type {kind!r} does nothing, since a screen "
                "runs no script of its own. Use a form with data-call or data-view, and a "
                "submit button."
            )
        elif not in_form:
            checking.tell(
                f"{describe(node)} is outside any form, so it does nothing. Put it in a "
                "<form> with data-call or data-view."
            )
    if tag in FIELDS and not in_form:
        choice = tag == "input" and attributes.get("type") in ("radio", "checkbox")
        if not choice:
            checking.tell(
                f"{describe(node)} is outside any form, so what is typed in it goes "
                "nowhere. Put it in a <form> with data-call or data-view."
            )
    if tag == "form":
        if in_form:
            checking.tell("a form is inside another form: close the first one before.")
        form_problems(node, around, checking)
    if tag == "a":
        link_problems(node, checking)
    if tag in ("button", "a") and not is_named(node):
        checking.tell(
            f"{describe(node)} shows only an icon, so a screen reader has no name to read. "
            'Give it aria-label, such as aria-label="Close", or words beside the icon.'
        )


def _drawn_problems(node: list[Any], checking: Checking) -> None:
    """What is wrong with what the renderer draws in an element: an icon, a number, a chart or
    a grid."""
    tag, attributes = node[0], node[1]
    if "data-icon" in attributes and vocabulary.allows(tag, "data-icon"):
        checking.tell(*_icon_problems(node, checking))
    if tag == "data":
        checking.tell(*_data_problems(node))
    if "data-chart" in attributes:
        wrong = _drawing_problem("data-chart", attributes["data-chart"], checking)
        if wrong is not None:
            checking.tell(wrong)
        if len(node) > 2:
            checking.tell(
                "an element with data-chart must be empty: the renderer draws the chart, and "
                "a table of its numbers for screen readers, in it."
            )
    if "data-grid" in attributes and vocabulary.allows(tag, "data-grid"):
        if "data-chart" in attributes:
            checking.tell(
                "an element takes data-chart or data-grid, not both: put the chart and the "
                "grid in a <div> each."
            )
        wrong = _drawing_problem("data-grid", attributes["data-grid"], checking)
        if wrong is not None:
            checking.tell(wrong)
        if len(node) > 2:
            checking.tell(
                "an element with data-grid must be empty: the renderer draws the table, its "
                "search, filters and pages in it."
            )


def _drawing_problem(name: str, value: str, checking: Checking) -> str | None:
    """What is wrong with a `data-chart` or a `data-grid`, or None."""
    try:
        return chart_problem(value) if name == "data-chart" else grid_problem(value, checking)
    except RecursionError:
        # Python reads JSON nested a little deeper than it writes it, as a refusal quotes a value.
        return unreadable(name)


def _attribute_problem(node: list[Any], name: str) -> str:
    tag = node[0]
    if name.startswith("on"):
        return f"{describe(node)}: {name} isn't allowed: a screen runs no script of its own."
    if name == "style":
        return (
            f"{describe(node)}: style isn't allowed: use Cliquet's classes, its layout- "
            "classes and data-variant."
        )
    if name in ("src", "srcset", "action", "formaction", "background", "poster"):
        return f"{describe(node)}: {name} isn't allowed: a screen loads nothing."
    if name == "href":
        return f"{describe(node)}: href is only for <a>, to a web or mail address."
    if name.startswith("data-"):
        return (
            f"{describe(node)}: {name} isn't one of Cliquet's here. A screen understands "
            "data-call, data-view, data-args, data-then and data-then-result on a form, "
            "data-view and data-args on a link, data-icon on a span, data-chart, data-grid on "
            "a div, data-format on a <data>, and data-variant, a tone, on any element."
        )
    return f"{describe(node)}: <{tag}> doesn't take {name} on a screen."


def _given(attributes: dict[str, str], checking: Checking) -> dict[str, Any]:
    """The fixed arguments an element's `data-args` gives, with a problem if it can't be read."""
    if "data-args" not in attributes:
        return {}
    found, wrong = json_object(attributes["data-args"], "data-args")
    if wrong:
        checking.tell(wrong)
    return found or {}


def _lay_out_problems(
    target: str, given: dict[str, Any], names: set[str], checking: Checking
) -> None:
    """What is wrong with laying out the view `target` with these fixed arguments and fields:
    a form's or a link's `data-view`."""
    entry = checking.open_view(target or checking.view)
    if entry is not None:
        takes = set(json_schema.properties_of(entry["input"]))
        where = f'data-view="{target}"'
        checking.tell(
            *_argument_problems(where, target or checking.view, takes, set(), given, names)
        )


def form_problems(form: list[Any], around: list[list[Any]], checking: Checking) -> None:
    """What is wrong with one form, inside the elements `around` it: what it calls, its
    arguments and its buttons."""
    attributes = form[1]
    calls, opens = "data-call" in attributes, "data-view" in attributes
    if calls == opens:
        checking.tell(
            "a form needs data-call (to call an action) or data-view (to lay a view out "
            "again), and only one of them."
        )
        return
    given = _given(attributes, checking)
    names, fields, buttons, filled = _form_parts(form, around)
    where = describe(form)
    # A data-view form whose every field is a named picker is sent as one changes, a typed date
    # once it is still. Not a text field: it changes when it loses focus, too late or too soon.
    # Not month or week: Firefox and Safari show them as plain text.
    picker = opens and bool(fields) and all(kind in _PICKERS for kind in fields)
    if not picker and "submit" not in buttons:
        checking.tell(
            f"{where} has no submit button, so it can never be sent. Add one, or, in a "
            'data-view form, make every field a named <select> or <input type="date">: the '
            "form is then sent as they change."
        )
    if filled > 1:
        checking.tell(
            f"{where} has {filled} main buttons, each filled in its colour: a form has one. Give "
            'the others class="outline" or class="ghost".'
        )
    if calls:
        _call_problems(attributes, given, names, checking)
        return
    for then in ("data-then", "data-then-result"):
        if then in attributes:
            checking.tell(
                f"{then} is for a form with data-call: data-view lays the view out with the "
                "form's own fields."
            )
    _lay_out_problems(attributes["data-view"], given, names, checking)


def _form_parts(
    form: list[Any], around: list[list[Any]]
) -> tuple[set[str], list[str], list[str], int]:
    """What a form, inside the elements `around` it, is made of: the names its fields and its
    buttons give, the kind of each field, such as select or input:date, or "" for one without
    a name, the type of each button that isn't there to open something, and how many of those
    are filled in their colour."""
    names: set[str] = set()
    fields: list[str] = []
    buttons: list[str] = []
    filled = 0
    for node, inside in elements(form[2:]):
        tag, name = node[0], node[1].get("name")
        if tag == "button" and not is_opener(node):
            buttons.append(node[1].get("type", "submit"))
            filled += _filled(node, [*around, form, *inside])
        if tag in FIELDS:
            kind = f"input:{node[1].get('type', 'text')}" if tag == "input" else tag
            fields.append(kind if name else "")
        if name and tag in (*FIELDS, "button"):
            names.add(name)
    return names, fields, buttons, filled


def _call_problems(
    attributes: dict[str, str], given: dict[str, Any], names: set[str], checking: Checking
) -> None:
    """What is wrong with the action a form's `data-call` calls, with these fixed arguments and
    fields, and with what the form sets on this view after the call."""
    tool = attributes["data-call"]
    entry = checking.action(tool)
    if "data-then" in attributes:
        then, wrong = json_object(attributes["data-then"], "data-then")
        if wrong:
            checking.tell(wrong)
        # data-then changes this view's arguments, after the call.
        if then:
            _view_argument_problems(f'data-call="{tool}"', then, "data-then sets", checking)
    if "data-then-result" in attributes:
        _then_result_problems(attributes["data-then-result"], tool, checking)
    if entry is not None:
        takes = set(json_schema.properties_of(entry["input"]))
        required = json_schema.required_of(entry["input"])
        upload = checking.usable.actions[tool].get("file_argument")
        if upload is not None and (upload in required or upload in names | set(given)):
            checking.tell(
                f'data-call="{tool}": its argument {upload} is a file the person uploads, '
                "and a form can't send one. Leave the action to agents, who ask for the file "
                "with ask_for_file."
            )
            required = required - {upload}
        # A form may also give the person's remark on the change, as `app_remark`.
        checking.tell(
            *_argument_problems(
                f'data-call="{tool}"', tool, takes | {tools.FORM_REMARK}, required, given, names
            )
        )


def _view_argument_problems(
    where: str, sets: dict[str, Any], giving: str, checking: Checking
) -> None:
    """The arguments a form sets on this view after its call that the view doesn't take."""
    this = checking.called.get(checking.view)
    if this is not None:
        takes = set(json_schema.properties_of(this["input"]))
        checking.tell(*_argument_problems(where, checking.view, takes, set(), sets, set(), giving))


def _then_result_problems(value: str, tool: str, checking: Checking) -> None:
    """What is wrong with a data-call form's data-then-result: the view's arguments it sets,
    each from a top-level field of the action's result."""
    where = f'data-call="{tool}"'
    sets, wrong = json_object(value, "data-then-result")
    if sets is None:
        checking.tell(str(wrong))
        return
    not_names = sorted(name for name, field in sets.items() if not isinstance(field, str))
    if not_names:
        checking.tell(
            f"{where}: data-then-result gives {tools.listed(not_names)} something other than "
            "the name of a field of the result. Write each as text, such as "
            '\'{"booking": "id"}\'.'
        )
    _view_argument_problems(where, sets, "data-then-result sets", checking)
    spec = checking.usable.actions.get(tool)
    if spec is None:
        return  # the form can't call it, and the check said why
    offers = json_schema.result_fields(spec.get("output_schema"))
    if offers is None:
        checking.tell(
            f"{where}: {tool} returns nothing, so data-then-result has no field to read. Take "
            f"it out, or have {tool} return what the view needs."
        )
        return
    fields, whole = offers
    unknown = sorted({field for field in sets.values() if isinstance(field, str)} - fields)
    if unknown and whole:
        checking.tell(
            f"{where}: data-then-result reads {tools.listed(unknown)}, but {tool} returns a "
            f'single value, not an object of fields. Name it "{json_schema.WHOLE_RESULT}" for the '
            "whole value."
        )
    elif unknown:
        has = tools.listed(sorted(fields)) or "no fields"
        checking.tell(
            f"{where}: data-then-result reads {tools.listed(unknown)}, which {tool}'s result "
            f"doesn't have. It has {has}: only its top-level fields can be read."
        )


def _argument_problems(
    where: str,
    tool: str,
    takes: set[str],
    required: set[str],
    given: dict[str, Any],
    names: set[str],
    giving: str = "data-args gives",
) -> list[str]:
    """Fields and fixed arguments a tool doesn't take, and arguments it needs that nothing
    gives. `giving` says where the fixed arguments come from."""
    problems: list[str] = []
    takes_listed = arguments_text(takes)
    wrong_fields = sorted(names - takes)
    if wrong_fields:
        problems.append(
            f"{where}: the field {tools.listed(wrong_fields)} isn't an argument of {tool}, "
            f"which takes {takes_listed}. Name each field after an argument."
        )
    wrong_args = sorted(set(given) - takes)
    if wrong_args:
        problems.append(
            f"{where}: {giving} {tools.listed(wrong_args)}, which {tool} doesn't take. It "
            f"takes {takes_listed}."
        )
    missing = sorted(required - names - set(given))
    if missing:
        problems.append(
            f"{where}: {tool} needs {tools.listed(missing)}, which neither a field nor "
            "data-args gives."
        )
    return problems


def link_problems(link: list[Any], checking: Checking) -> None:
    """What is wrong with one link: the address it opens, or the view it lays out."""
    attributes = link[1]
    if "href" in attributes and "data-view" in attributes:
        checking.tell("a link has an href or a data-view, not both.")
        return
    if "href" in attributes:
        href = attributes["href"].strip()
        if not href.lower().startswith(vocabulary.LINK_SCHEMES):
            checking.tell(
                f'<a href="{href[:60]}">: a link opens a web, mail or phone address, starting '
                "with https://, http://, mailto: or tel:. To open one of the app's views, write "
                'data-view="its_name".'
            )
    if "data-view" in attributes:
        _lay_out_problems(attributes["data-view"], _given(attributes, checking), set(), checking)
    elif "data-args" in attributes:
        checking.tell("data-args on a link needs data-view: the view it lays out.")


def _wide_table_problem(table: list[Any], around: list[list[Any]]) -> str | None:
    """What a table wider than a phone lacks to scroll with its rows' names in sight, or None."""
    columns = _columns(table)
    if columns <= PHONE_COLUMNS:
        return None
    missing = []
    if not around or not has_class(around[-1], "layout-scroll-x"):
        missing.append('put it in <div class="layout-scroll-x">')
    if not all([c[0] for c in _cells(row)][:1] == ["th"] for row in _body_rows(table)):
        missing.append("start each row with a <th> that names it")
    if not missing:
        return None
    return (
        f"a table has {columns} columns, and a phone shows {PHONE_COLUMNS}: {', '.join(missing)}"
        ", so it scrolls sideways with its rows' names in sight. Or keep it to a name and one or "
        "two values, or lay the rows out as a list."
    )


def role_of(node: object) -> str:
    """An element's role, or "" for text or an element without one."""
    return node[1].get("role", "") if isinstance(node, list) else ""


def _filled(button: list[Any], around: list[list[Any]]) -> bool:
    """Whether the fork fills a button in its colour, inside the elements `around` it: any but
    an outline or a ghost one, or one a menu draws as a plain row, as cliquet.css does for
    `.menu > li > button` and `.menu > li > form > button`."""
    if has_class(button, "outline") or has_class(button, "ghost"):
        return False
    up = list(reversed(around))
    row = 1 if up and up[0][0] == "form" else 0
    if len(up) < row + 2 or up[row][0] != "li":
        return True
    menu = up[row + 1]
    return menu[0] not in ("ul", "ol") or not has_class(menu, "menu")


def is_opener(node: list[Any]) -> bool:
    """Whether a button opens something in the screen, a tab's panel or a popover, rather
    than send its form: the renderer gives it `type="button"`."""
    return role_of(node) == "tab" or "popovertarget" in node[1]


def _tab_problems(tablists: list[tuple[list[Any], list[Any]]], parts: list[list[Any]]) -> list[str]:
    """What breaks a screen's tabs: each of its `tablists`, with the element around it, then
    the `parts` that have role="tab" or role="tabpanel", in order. A tablist of buttons is
    followed straight by one tab panel for each of its tabs, in order, which the renderer
    pairs and switches; a tablist of links lays the view out again, and has no panels."""
    problems = []
    paired: set[int] = set()
    in_lists: set[int] = set()
    for tablist, parent in tablists:
        tabs = [one for one in tablist[2:] if isinstance(one, list)]
        in_lists.update(id(one) for one in tabs)
        if not tabs or any(role_of(one) != "tab" for one in tabs):
            problems.append(
                f'{describe(tablist)} holds only its tabs, each with role="tab": put anything '
                f"else beside it. Write tabs as {vocabulary.TABS}, or link tabs as "
                f"{vocabulary.LINK_TABS}."
            )
            continue
        kinds = {one[0] for one in tabs}
        if kinds == {"button"}:
            problems += _button_tab_problems(tablist, tabs, parent, paired)
        elif kinds == {"a"}:
            problems += _link_tab_problems(tabs)
        elif {"button", "a"} <= kinds:
            problems.append(
                f"the tabs of {describe(tablist)} are buttons or links, not both: buttons "
                f"switch panels, {vocabulary.TABS}, and links lay the view out again, "
                f"{vocabulary.LINK_TABS}."
            )
        selected = sum(one[1].get("aria-selected") == "true" for one in tabs)
        if selected > 1:
            problems.append(
                f'{selected} tabs of {describe(tablist)} have aria-selected="true": give it to '
                "one, the tab shown."
            )
    for node in parts:
        role = role_of(node)
        if role == "tab" and id(node) not in in_lists:
            problems.append(
                f"{describe(node)} is a tab outside a tablist: put the tabs straight in an "
                f'element with role="tablist", as in {vocabulary.TABS}.'
            )
        elif role == "tab" and node[0] not in ("button", "a"):
            problems.append(
                f"{describe(node)}: a tab is a <button>, which shows its panel, or an <a> with "
                "data-view, which lays the view out again."
            )
        elif role == "tabpanel" and id(node) not in paired:
            problems.append(
                f"{describe(node)} isn't one of the panels that follow straight a tablist of "
                f"buttons, so no tab shows it. Write {vocabulary.TABS}."
            )
    return problems


def _button_tab_problems(
    tablist: list[Any], tabs: list[list[Any]], parent: list[Any], paired: set[int]
) -> list[str]:
    """What breaks a tablist of buttons: the panels that follow it straight in `parent`, one
    for each tab, which it adds to `paired`."""
    siblings = [child for child in parent[2:] if isinstance(child, list)]
    at = next(index for index, child in enumerate(siblings) if child is tablist)
    panels = siblings[at + 1 : at + 1 + len(tabs)]
    shown = [one for one in panels if role_of(one) == "tabpanel"]
    paired.update(id(one) for one in shown)
    if len(shown) == len(tabs) and panels == shown:
        return []
    return [
        f"{describe(tablist)} has {len(tabs)} tabs, so it must be followed straight by "
        f'{len(tabs)} elements with role="tabpanel", one for each tab in order: {len(shown)} '
        f"follow it. Write {vocabulary.TABS}."
    ]


def _link_tab_problems(tabs: list[list[Any]]) -> list[str]:
    """What breaks a tablist of links: each lays the view out again, so it has data-view."""
    return [
        f"{describe(one)} is a link tab without data-view: give it the view and the arguments "
        f"it lays out, as in {vocabulary.LINK_TABS}."
        for one in tabs
        if "data-view" not in one[1]
    ]


def _variant_problems(node: list[Any]) -> list[str]:
    """What is wrong with an element's tone, `data-variant`: one of the tones only."""
    variant = node[1].get("data-variant")
    if variant is None or variant in vocabulary.TONES:
        return []
    instead = {"danger": " Write error.", "primary": " Leave it out: the accent is the default."}
    return [
        f'{describe(node)}: data-variant="{variant[:40]}" isn\'t a tone. It is one of '
        f"{tools.listed(list(vocabulary.TONES))}.{instead.get(variant, '')}"
    ]


def _popover_problems(nodes: list[list[Any]]) -> list[str]:
    """What breaks a popover, among the elements with popover or popovertarget: a value other
    than auto, or a button that opens nothing."""
    problems = []
    popovers: dict[str, list[Any]] = {}
    opened: set[str] = set()
    for node in nodes:
        attributes = node[1]
        if "popover" in attributes:
            if attributes["popover"] not in ("", "auto"):
                problems.append(
                    f"{describe(node)}: popover takes no value here: write popover alone, which "
                    "closes it on a click elsewhere or on Escape."
                )
            if attributes.get("id"):
                popovers[attributes["id"]] = node
            else:
                problems.append(
                    f'{describe(node)} has popover but no id: give it one, such as id="more", '
                    'and its button popovertarget="more".'
                )
        if "popovertarget" in attributes:
            opened.add(attributes["popovertarget"])
    problems += [
        f'popovertarget="{name[:40]}" names no element with popover: give the element it opens '
        f'popover and id="{name[:40]}".'
        for name in sorted(opened - set(popovers))
    ]
    problems += [
        f'{describe(node)} has popover, but no button opens it: give one popovertarget="{name}".'
        for name, node in popovers.items()
        if name not in opened
    ]
    return problems


def _stats_problems(rows: list[list[Any]]) -> list[str]:
    """What breaks the rows of numbers, each a `<dl class="stats">`: each of its parts is a
    <div> of a <dt> and a <dd>."""
    problems = []
    for node in rows:
        for part in node[2:]:
            if not isinstance(part, list):
                continue
            inside = [one[0] for one in part[2:] if isinstance(one, list)]
            if part[0] != "div" or "dt" not in inside or "dd" not in inside:
                problems.append(
                    f"{describe(part)} in a stats: each number is a <div> holding its <dt>, its "
                    f"number in a <dd>, and maybe a second <dd>, as in {vocabulary.STATS}."
                )
    return problems


def _body_rows(table: list[Any]) -> Iterator[list[Any]]:
    """A table's rows outside its <thead>: its own, and those of its <tbody> and <tfoot>."""
    for child in table[2:]:
        if not isinstance(child, list):
            continue
        if child[0] == "tr":
            yield child
        elif child[0] in ("tbody", "tfoot"):
            yield from (row for row in child[2:] if isinstance(row, list) and row[0] == "tr")


def _cells(row: list[Any]) -> list[list[Any]]:
    """A table row's cells, th and td."""
    return [c for c in row[2:] if isinstance(c, list) and c[0] in ("th", "td")]


def has_class(node: list[Any], name: str) -> bool:
    """Whether an element has this class."""
    return name in node[1].get("class", "").split()


def _columns(table: list[Any]) -> int:
    """How many columns a table's first row spans."""
    for node, _ in elements(table[2:]):
        if node[0] == "tr":
            total = 0
            for cell in _cells(node):
                span = cell[1].get("colspan", "1")
                total += int(span) if re.fullmatch(r"[0-9]{1,4}", span) else 1
            return total
    return 0


def _labelled(node: list[Any], around: list[list[Any]], labelled_for: set[str]) -> bool:
    """Whether a field has a label a person and a screen reader see."""
    attributes = node[1]
    if node[0] == "input" and attributes.get("type") == "hidden":
        return True
    if is_aria_named(attributes):
        return True
    if attributes.get("id") in labelled_for:
        return True
    return any(one[0] == "label" for one in around)


def _icon_problems(span: list[Any], checking: Checking) -> list[str]:
    """What is wrong with an icon: a name that isn't in Cliquet's set, or something inside it."""
    name = span[1]["data-icon"]
    problems = []
    if name not in icons.tags():
        problems.append(checking.icon_problem(name))
    if len(span) > 2:
        problems.append(
            f'<span data-icon="{name[:60]}"> must be empty: the renderer draws the icon in it. '
            "Put the words beside it, in the button or the heading."
        )
    return problems


def _data_problems(data: list[Any]) -> list[str]:
    """What is wrong with a number a <data> writes: its value, its format, or what is inside."""
    attributes = data[1]
    value = attributes.get("value")
    shown = f'<data value="{(value or "")[:40]}">'
    problems = []
    # Jinja writes None as the word None: a missing amount, as an empty one is.
    if value is None or not value.strip() or value == "None":
        problems.append(
            f"{shown} has no number: give value the number to write, and lay the <data> out "
            "only when there is one, with {% if %}."
        )
    elif not DECIMAL.fullmatch(value) or not math.isfinite(float(value)):
        problems.append(
            f"{shown} isn't a number the renderer can write: give value a plain decimal "
            "number, such as 1295870 or -3.6, with no spaces or separators."
        )
    form = attributes.get("data-format")
    if form is None:
        problems.append(f"{shown} needs data-format, the format to write it in: {NUMBER_FORMATS}.")
    elif wrong := format_problem(form, shown):
        problems.append(wrong)
    if len(data) > 2:
        problems.append(
            f"{shown} must be empty: the renderer writes the number in it, in its format. Put "
            "the words beside it."
        )
    return problems


def is_aria_named(attributes: dict[str, str]) -> bool:
    """Whether an element names itself for screen readers, with aria-label or aria-labelledby."""
    return bool(attributes.get("aria-label", "").strip() or attributes.get("aria-labelledby"))


def is_named(node: list[Any]) -> bool:
    """Whether a button or a link has a name a screen reader reads: its words, its
    `aria-label`, or no icon in place of the words."""
    if is_aria_named(node[1]) or text(node[2:]):
        return True
    return not any("data-icon" in one[1] for one, _ in elements(node[2:]))


# The icons a data grid draws itself: its search's magnifier, its Filters button's funnel, and
# the cross that clears its search or removes one of its filters.
_GRID_ICONS = frozenset({"funnel", "search", "x"})
# The icon of the button that opens a row's other actions, past its first.
_MORE_ICON = "ellipsis"
# The icons of a cell that edits a choice: its button's, and the mark of the current value in
# its menu.
_EDIT_ICONS = ("chevron-down", "check")


def _drawings(body: list[Any], drawn: set[str]) -> dict[str, list[list[Any]]]:
    """The drawings of the icons a checked tree names, and of those its grids draw, from
    Cliquet's own copy: their tools' and `drawn`, their actions'."""
    drawings = icons.drawings()
    names = set(drawn)
    for one, _ in elements(body):
        if "data-icon" in one[1]:
            names.add(one[1]["data-icon"])
        if "data-grid" in one[1]:
            names |= _GRID_ICONS
    return {name: drawings[name] for name in sorted(names) if name in drawings}


def finish(raw: object, manifest: dict[str, Any], role: str | None, view: str) -> dict[str, Any]:
    """The screen a view laid out, checked for a caller with `role`, with what the app's own
    manifest says: the tools it calls, its accent and language, and the drawings of its icons,
    from Cliquet's own copy. Raises `AppError`.

    `raw` is what the engine answered, `{"arguments", "body"}`, which a sandbox may have made up:
    only those two are read from it.
    """
    where = f"view {view}"
    if not isinstance(raw, dict):
        raise AppError([Problem(where, "the screen isn't a JSON object")])
    body, arguments = raw.get("body"), raw.get("arguments")
    checking = checked(body, arguments, manifest, role, view)
    if checking.problems:
        raise AppError([Problem(where, p) for p in checking.problems])
    assert isinstance(body, list)
    accent = manifest.get("accent")
    language = manifest.get("language")
    return {
        "screen": FORMAT,
        "app": manifest["name"],
        "view": view,
        "arguments": arguments,
        "body": body,
        "tools": checking.called,
        "icons": _drawings(body, checking.drawn),
        "accent": accent if isinstance(accent, str) and _ACCENT.fullmatch(accent) else None,
        "language": language if language in vocabulary.LANGUAGES else "en",
        "transaction": None,
        "relay": None,
    }
