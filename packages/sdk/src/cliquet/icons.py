"""Cliquet's icons: Lucide's, by name, for an app's tile (`App(..., icon=...)`) and for a
screen (`<span data-icon="plus"></span>`).

They are vendored from Lucide by `scripts/vendor-icons.py`, in two files the renderer page
never inlines: each name's tags, to check a name and search the set, and each drawing. The
runtime adds to a screen the drawings of the icons it names, from this copy, never from what
the app's code answered. The renderer draws them, and the server draws an app's tile.
"""

import json
from functools import cache
from importlib.resources import files
from string import punctuation
from typing import Any

from cliquet import vocabulary

LUCIDE = "1.68.0"
# What Lucide's drawings are made of, on a 24 by 24 frame: the vendoring script refuses an icon
# drawn with anything else, and the renderer and the server draw these and nothing else.
DRAWN: dict[str, frozenset[str]] = {
    "path": frozenset({"d"}),
    "circle": frozenset({"cx", "cy", "r"}),
    "ellipse": frozenset({"cx", "cy", "rx", "ry"}),
    "rect": frozenset({"x", "y", "width", "height", "rx", "ry"}),
    "line": frozenset({"x1", "y1", "x2", "y2"}),
    "polyline": frozenset({"points"}),
    "polygon": frozenset({"points"}),
}
# A few parts are filled with the stroke's colour, such as a dot: `fill="currentColor"`.
SHARED = frozenset({"fill"})


def _vendored(kind: str) -> Any:
    return json.loads((files("cliquet") / "renderer" / f"lucide-{LUCIDE}{kind}.json").read_text())


@cache
def tags() -> dict[str, tuple[str, ...]]:
    """Every icon's name, with the words Lucide files it under."""
    return {name: tuple(words) for name, words in _vendored("").items()}


@cache
def drawings() -> dict[str, list[list[Any]]]:
    """Every icon's drawing, by name: its parts as `[element, {attribute: value}]`."""
    return _vendored("-drawings")


def suggestion(name: object) -> str:
    """A "Did you mean" with the icons most like `name`, to follow a refusal: those spelt like
    it, then those that hold it in their name or tags. Empty when none is."""
    if not isinstance(name, str):
        return ""
    close = vocabulary.closest(name, tags(), n=3)
    close = (close + [found for found in find_icons(name) if found not in close])[:5]
    return f" Did you mean {', '.join(close)}?" if close else ""


def icon_problem(name: str) -> str | None:
    """Why `name` isn't an icon an app may take, with the closest names, or None."""
    if isinstance(name, str) and name in tags():
        return None
    return (
        f"icon={name!r} isn't one of Lucide's icons.{suggestion(name)} Find one with "
        "builder.find_icons(text), by a word for the app's subject, such as film or money."
    )


# A word shorter than this counts in a search only when the search has no longer one.
_SHORTEST = 3
# How many words of a search count, since each is looked for in every icon: a screen a sandbox
# made up may name an icon by a whole text.
_MOST_WORDS = 20


def find_icons(text: str) -> list[str]:
    """The icons whose name or tags hold any word of `text`: those that hold every word first,
    then by how many they hold, and among those, the ones whose name holds a word first, then
    those that list one sooner among their tags, which Lucide lists from the closest. Past its
    first 20 words, a text isn't read."""
    # "film, money" is film and money, but a search of "€" or "&" finds the icons filed under it.
    words = list(dict.fromkeys(word.strip(punctuation) or word for word in text.lower().split()))
    # A short word, such as "or", is held by many icons: it counts only when it is all there is.
    words = ([word for word in words if len(word) >= _SHORTEST] or words)[:_MOST_WORDS]
    ranked = []
    for name, found in tags().items():
        held = [rank for word in words if (rank := _rank(word, name, found)) is not None]
        if held:
            ranked.append((-len(held), min(held), name))
    return [name for *_, name in sorted(ranked)]


def _rank(word: str, name: str, found: tuple[str, ...]) -> int | None:
    """-1 when the icon's name holds `word`, else the first of its tags that does, or None."""
    if word in name:
        return -1
    return next((index for index, tag in enumerate(found) if word in tag), None)


def for_renderer() -> dict[str, list[str]]:
    """What an icon's parts may be, as the renderer page builds them: each element, with its
    attributes."""
    return {element: sorted(names | SHARED) for element, names in DRAWN.items()}
