"""Making a screen: `lay_out` renders what a view returned into a tree, and `finish` checks the
tree and adds what the app's manifest says. The runtime finishes again what a sandbox answered.
"""

import re
from typing import Any

from pydantic import BaseModel, ValidationError

from cliquet import icons, vocabulary
from cliquet.errors import AppError, Problem

from .rules import checked
from .template import Screen, markup_problems, render, template_problems, validation_lines
from .tree import elements, parse

# The version of a screen's format, which the renderer page draws.
FORMAT = 1
_ACCENT = re.compile(r"#[0-9a-f]{6}")
# The icons a data grid draws itself: its search's magnifier, its Filters button's funnel, and
# the cross that clears its search or removes one of its filters.
_GRID_ICONS = frozenset({"funnel", "search", "x"})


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
