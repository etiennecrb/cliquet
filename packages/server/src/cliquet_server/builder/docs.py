"""What `docs` reads: the builder's guides and its example apps, whole, one part of them, or
the parts that hold every word of a search.

A guide's part is one of its sections, named by its heading, and reaches to the next heading of
the same level or above, so a section holds its subsections. A search looks at each heading's
own text, up to the next heading of any level, and at each file of the examples. It matches
plain words, without an index: six guides and three examples are read in a moment.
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
Guide = Literal["start", "app", "tests", "views", "instructions", "publishing"]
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
    """The parts of the guides and the examples, or of `topic` alone, that hold every word
    of `search`, each with the call that reads it and its lines that hold one."""
    words = search.lower().split()
    if not words:
        raise BuilderError('search takes one or more words, such as docs(search="data grid").')
    if part is not None:
        raise BuilderError("A search looks in every part: leave the part out, or the search.")
    if topic is not None and topic not in GUIDES + EXAMPLES:
        raise BuilderError(_no_topic(topic))
    found = []
    for call, lines, first in _places(topic):
        lowered = [line.lower() for line in lines]
        if not all(any(word in line for line in lowered) for word in words):
            continue
        every = [n for n, line in enumerate(lowered) if all(w in line for w in words)]
        some = [n for n, line in enumerate(lowered) if any(w in line for w in words)]
        # Where a line holds every word first, the heading's own, its first line, first of all.
        rank = (0 in every, len(every), len(some))
        found.append((rank, call, _matching(lines, first, every or some)))
    found.sort(key=lambda one: one[0], reverse=True)
    where = f"the {topic} {'example' if topic in EXAMPLES else 'guide'}" if topic else "the docs"
    if not found:
        return (
            f"Nothing in {where} holds every word of {search!r}. Search for fewer words or "
            "other ones, or read docs() for the steps."
        )
    said = [f"{len(found)} parts of {where} hold every word of {search!r}: read one with its call."]
    for _, call, lines in found[:MAX_FOUND]:
        said += ["", call, *lines]
    if len(found) > MAX_FOUND:
        said += ["", f"... and {len(found) - MAX_FOUND} more: add a word, or name a topic."]
    return "\n".join(said)


def call_of(topic: str, part: str | None = None) -> str:
    """How an answer or a guide points to a part of the docs: as the call that reads it."""
    given = [topic] if part is None else [topic, part]
    return f"docs({', '.join(json.dumps(one, ensure_ascii=False) for one in given)})"


@cache
def _places(topic: str | None) -> tuple[tuple[str, tuple[str, ...], int], ...]:
    """Where a search looks: each part's call, its lines and the number of its first line."""
    places = []
    for one_guide in (one for one in GUIDES if topic in (None, one)):
        lines = tuple(guide(one_guide).splitlines())
        marks = sections(one_guide)
        places.append((call_of(one_guide), lines[: marks[0].start if marks else None], 1))
        for mark in marks:
            call = call_of(one_guide, mark.heading.replace("`", ""))
            places.append((call, lines[mark.start : mark.own_end], mark.start + 1))
    for example in (one for one in EXAMPLES if topic in (None, one)):
        for path in example_files(example):
            places.append(
                (call_of(example, path), tuple(example_file(example, path).splitlines()), 1)
            )
    return tuple(places)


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
