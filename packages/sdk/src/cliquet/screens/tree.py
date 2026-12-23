"""A screen's HTML, parsed into a tree, and what the checks ask of the tree's elements."""

import re
from collections.abc import Iterator
from html.parser import HTMLParser
from typing import Any

from cliquet import vocabulary
from cliquet.errors import shortened

# A screen's size, checked before anything walks it: a sandbox may answer anything.
MAX_DEPTH = 48
MAX_NODES = 20_000
MAX_TEXT = 1_000_000
# Where whitespace between elements means nothing, so the tree leaves it out.
_NO_TEXT = frozenset(
    {"table", "thead", "tbody", "tfoot", "tr", "ul", "ol", "dl", "select", "optgroup"}
)
_KEEP_SPACES = frozenset({"pre", "textarea"})
# The whitespace HTML collapses: not a non-breaking space, which Python's `\s` matches.
_WHITESPACE = " \t\n\r\f"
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


def role_of(node: object) -> str:
    """An element's role, or "" for text or an element without one."""
    return node[1].get("role", "") if isinstance(node, list) else ""


def has_class(node: list[Any], name: str) -> bool:
    """Whether an element has this class."""
    return name in node[1].get("class", "").split()


def is_aria_named(attributes: dict[str, str]) -> bool:
    """Whether an element names itself for screen readers, with aria-label or aria-labelledby."""
    return bool(attributes.get("aria-label", "").strip() or attributes.get("aria-labelledby"))


def is_named(node: list[Any]) -> bool:
    """Whether a button or a link has a name a screen reader reads: its words, its
    `aria-label`, or no icon in place of the words."""
    if is_aria_named(node[1]) or text(node[2:]):
        return True
    return not any("data-icon" in one[1] for one, _ in elements(node[2:]))
