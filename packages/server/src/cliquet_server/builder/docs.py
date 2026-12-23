"""What `docs` reads: the builder's guides and its example apps, whole, one part of them, or
the parts that hold every word of a search.

A guide's part is one of its sections, named by its heading, and reaches to the next heading of
the same level or above, so a section holds its subsections. A search looks at each heading's
own text, up to the next heading of any level, and at each file of the examples. It matches
plain words, whatever their case, without an index: the guides and examples are read in a
moment. When no part holds every word, it answers those that hold the most of them.

Within one guide, a search answers the guide's outline, each part found under its heading. Across
all the docs, it answers the parts found by guide, then by example, each under its headings'
path. Within an example, it answers the files found.
"""

import importlib.resources
import json
import re
from dataclasses import dataclass
from functools import cache
from pathlib import Path
from typing import Literal, get_args

from cliquet.errors import shortened
from cliquet.scaffold import set_sdk_source

from .drafts import check_path
from .errors import BuilderError

# What docs reads: its schema lists them.
Guide = Literal[
    "start", "app", "tests", "views", "instructions", "publishing", "routines", "charts"
]
Example = Literal["meeting-rooms", "environments", "ledger"]
Topic = Literal[Guide, Example]
GUIDES: tuple[str, ...] = get_args(Guide)
EXAMPLES: tuple[str, ...] = get_args(Example)

# At most this many parts in one search's answer, and lines of each.
MAX_FOUND = 20
MAX_LINES = 5
_FENCE = re.compile(r"^(```|~~~)")
_HEADING = re.compile(r"^(#{2,6}) +(.+?) *#*$")


@dataclass(frozen=True)
class Section:
    """One heading of a guide: its level, 2 for `##`, its text, and its lines in the guide."""

    level: int
    heading: str
    start: int
    # Where it ends with its subsections, and where its own text does, at the next heading.
    end: int
    own_end: int


@dataclass(frozen=True)
class _Place:
    """A part a search looks in: a guide's opening or section, or an example's file."""

    topic: str
    call: str
    lines: tuple[str, ...]
    # The number of its first line, and for a section, its level and the headings down to it.
    first: int
    level: int = 0
    path: tuple[str, ...] = ()


@dataclass(frozen=True)
class _Found:
    """A place that answers a search, how well, and its lines that do."""

    place: _Place
    # How many of the search's words it holds.
    held: int
    # What orders it among those that hold as many.
    rank: tuple[bool, int, int]
    lines: list[str]


@cache
def guide(topic: str) -> str:
    """The whole text of one guide."""
    if topic not in GUIDES:
        raise BuilderError(_no_topic(topic))
    path = importlib.resources.files("cliquet_server.builder") / "guides" / f"{topic}.md"
    return path.read_text(encoding="utf-8")


def read(topic: str | None = None, part: str | None = None, search: str | None = None) -> str:
    """What `docs` answers: the start guide by default, a guide or one of its sections, an
    example's files or one of them, or, with `search`, the parts that hold its every word."""
    if search is not None:
        return _search(search, topic, part)
    topic = topic or "start"
    if topic in EXAMPLES:
        return example_file(topic, part) if part is not None else "\n".join(example_files(topic))
    text = guide(topic)
    if part is None:
        return text
    lines = text.splitlines(keepends=True)
    found = [one for one in sections(topic) if _same(one.heading, part)]
    if not found:
        headings = "\n".join(f"- {one.heading}" for one in sections(topic))
        raise BuilderError(
            f"The {topic} guide has no section {shortened(part, 80)!r}. Its sections are:\n"
            f"{headings}\nName one as {call_of(topic, '<heading>')}, or leave the part out for "
            "the whole guide."
        )
    return "".join(lines[found[0].start : found[0].end])


@cache
def sections(topic: str) -> tuple[Section, ...]:
    """A guide's sections, in order, each heading outside a block of code."""
    lines = guide(topic).splitlines()
    marks: list[tuple[int, int, str]] = []
    fenced = False
    for number, line in enumerate(lines):
        if _FENCE.match(line):
            fenced = not fenced
            continue
        heading = None if fenced else _HEADING.match(line)
        if heading is not None:
            marks.append((number, len(heading.group(1)), heading.group(2)))
    found = []
    for index, (start, level, heading) in enumerate(marks):
        later = marks[index + 1 :]
        end = next((one[0] for one in later if one[1] <= level), len(lines))
        own_end = later[0][0] if later else len(lines)
        found.append(Section(level, heading, start, end, own_end))
    return tuple(found)


@cache
def example_files(example: str) -> tuple[str, ...]:
    """The files of an example, in the order the guide names them."""
    folder = _example_folder(example)
    names = ["app.py", "instructions.md"]
    for part in ("tests", "data"):
        base = folder / part
        if base.is_dir():
            names += [
                f"{part}/{path.relative_to(base).as_posix()}"
                for path in sorted(base.rglob("*"))
                if path.is_file() and "__pycache__" not in path.parts
            ]
    return tuple(names)


@cache
def example_file(example: str, path: str) -> str:
    """One file of an example, its app.py with no SDK source of the repository's own."""
    folder = _example_folder(example)
    check_path(path)
    target = folder / path
    if not target.is_file():
        raise BuilderError(
            f"{path} isn't in the {example} example. It has:\n" + "\n".join(example_files(example))
        )
    text = target.read_text(encoding="utf-8")
    return set_sdk_source(text, None) if path == "app.py" else text


def _search(search: str, topic: str | None, part: str | None) -> str:
    """The parts of the guides and the examples, or of `topic` alone, that hold every word of
    `search`, or else the most of them, each with the call that reads it and its lines."""
    words = list(dict.fromkeys(search.lower().split()))
    if not words:
        raise BuilderError('search takes one or more words, such as docs(search="data grid").')
    if part is not None:
        raise BuilderError("A search looks in every part: leave the part out, or the search.")
    if topic is not None and topic not in GUIDES + EXAMPLES:
        raise BuilderError(_no_topic(topic))
    places = _places(topic)
    found = _best(places, words)
    if not found:
        return (
            f"Nothing in {_where(topic)} holds every word of {search!r}. Search for fewer words "
            "or other ones, or read docs() for the steps."
        )
    head = _head(search, topic, len(places), found, len(words))
    if topic in GUIDES:
        return "\n".join(_outline(head, places, {one.place.call: one.lines for one in found}))
    return "\n".join(_by_topic(head, found, named=topic is None))


def _best(places: tuple[_Place, ...], words: list[str]) -> list[_Found]:
    """The places that hold the most of the words, the best answer first: none when no place
    holds any."""
    scored = [_scored(place, words) for place in places]
    most = max(one.held for one in scored)
    best = [one for one in scored if one.held == most and most > 0]
    return sorted(best, key=lambda one: one.rank, reverse=True)


def _scored(place: _Place, words: list[str]) -> _Found:
    """How well a place answers a search, with its lines that hold every word, or else one of
    them."""
    lowered = [line.lower() for line in place.lines]
    held = sum(any(word in line for line in lowered) for word in words)
    every = [n for n, line in enumerate(lowered) if all(w in line for w in words)]
    some = [n for n, line in enumerate(lowered) if any(w in line for w in words)]
    # Where a line holds every word first, the heading's own, its first line, first of all.
    rank = (0 in every, len(every), len(some))
    return _Found(place, held, rank, _matching(place.lines, place.first, every or some))


def _where(topic: str | None) -> str:
    """What a search looks in, as its answer says it."""
    if topic is None:
        return "the docs"
    return f"the {topic} {'example' if topic in EXAMPLES else 'guide'}"


def _head(search: str, topic: str | None, places: int, found: list[_Found], words: int) -> str:
    """The head of a search's answer: how many parts it found, of how many `places` in a guide,
    and how many of its `words` they hold."""
    count, held = len(found), found[0].held
    every = held == words
    hold = "holds" if count == 1 else "hold"
    # What it looked in is said once, in the head's first clause.
    if topic in GUIDES:
        whose = f"the {topic} guide's" if every else "its"
        some = f"{count} of {whose} {places} parts"
    else:
        some = f"{count} part{'' if count == 1 else 's'}"
        some += f" of {_where(topic)}" if every else ""
    if every:
        return f"{some} {hold} every word of {search!r}"
    return (
        f"Nothing in {_where(topic)} holds every word of {search!r}; {some} {hold} {held} of the "
        f"{words}"
    )


def _by_topic(head: str, found: list[_Found], *, named: bool) -> list[str]:
    """The parts found, those of each topic together, after its name when `named`: a section
    under its headings' path."""
    said = [f"{head}: read one with its call."]
    shown = found[:MAX_FOUND]
    for topic in GUIDES + EXAMPLES:
        hits = [one for one in shown if one.place.topic == topic]
        if hits and named:
            said += ["", f"In {_where(topic)}:"]
        for one in hits:
            path = [" \u203a ".join((topic, *one.place.path))] if topic in GUIDES else []
            said += ["", *path, one.place.call, *one.lines]
    if len(found) > MAX_FOUND:
        said += ["", f"... and {len(found) - MAX_FOUND} more: add a word, or name a topic."]
    return said


def _outline(head: str, places: tuple[_Place, ...], found: dict[str, list[str]]) -> list[str]:
    """A guide's outline, each heading marked by its level, with the call and the lines of each
    part found under its heading."""
    said = [f"{head}. Its outline, with the call and the lines of each part found:", ""]
    for place in places:
        if place.path:
            said.append(f"{'#' * place.level} {place.path[-1]}")
        else:
            # The guide's opening, under its title.
            said.append(next(iter(place.lines), place.call))
        if place.call in found:
            said += [f"  {place.call}", *found[place.call]]
    return said


def call_of(topic: str, part: str | None = None) -> str:
    """How an answer or a guide points to a part of the docs: as the call that reads it."""
    given = [topic] if part is None else [topic, part]
    return f"docs({', '.join(json.dumps(one, ensure_ascii=False) for one in given)})"


@cache
def _places(topic: str | None) -> tuple[_Place, ...]:
    """Where a search looks, in the order of the guides, then of the examples."""
    guides = (_guide_places(one) for one in GUIDES if topic in (None, one))
    examples = (_example_places(one) for one in EXAMPLES if topic in (None, one))
    return tuple(place for places in (*guides, *examples) for place in places)


def _guide_places(topic: str) -> list[_Place]:
    """A guide's opening, then each of its sections, with its own text alone."""
    lines = tuple(guide(topic).splitlines())
    marks = sections(topic)
    places = [_Place(topic, call_of(topic), lines[: marks[0].start if marks else None], 1)]
    above: list[Section] = []
    for mark in marks:
        above = [*(one for one in above if one.level < mark.level), mark]
        places.append(
            _Place(
                topic,
                call_of(topic, mark.heading.replace("`", "")),
                lines[mark.start : mark.own_end],
                mark.start + 1,
                mark.level,
                tuple(one.heading for one in above),
            )
        )
    return places


def _example_places(example: str) -> list[_Place]:
    """An example's files."""
    return [
        _Place(example, call_of(example, path), tuple(example_file(example, path).splitlines()), 1)
        for path in example_files(example)
    ]


def _matching(lines: tuple[str, ...], first: int, chosen: list[int]) -> list[str]:
    """The chosen lines of a part, each after its number in the guide or the file, whose
    first line is `first`: `MAX_LINES` at most."""
    shown = [f"  {first + n}: {shortened(lines[n].strip(), 200)}" for n in chosen[:MAX_LINES]]
    if len(chosen) > MAX_LINES:
        shown.append(f"  ... and {len(chosen) - MAX_LINES} more lines")
    return shown


def plain(heading: str) -> str:
    """A heading's words, whatever their case or code marks: what names its section. A guide's
    headings each have their own, or the second of two would be out of reach."""
    return " ".join(heading.replace("`", "").strip(" #").lower().split())


def _same(heading: str, part: str) -> bool:
    """Whether a part names this heading."""
    return plain(heading) == plain(part)


def _no_topic(topic: str) -> str:
    """Why docs refuses a topic, with those it takes."""
    return (
        f"docs has no topic {shortened(topic, 40)!r}. The guides are {', '.join(GUIDES)}, and "
        f"the examples {', '.join(EXAMPLES)}."
    )


def _example_folder(example: str) -> Path:
    if example not in EXAMPLES:
        raise BuilderError(_no_topic(example))
    # The examples ship in this package, beside the guides.
    return Path(str(importlib.resources.files("cliquet_server.builder") / "examples")) / example
