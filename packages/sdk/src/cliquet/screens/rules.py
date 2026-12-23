"""The rules of a screen: what each element may be and hold, then what they make together."""

import math
import re
from collections.abc import Iterator
from typing import Any

from cliquet import icons, vocabulary
from cliquet.words import listed

from .charts import chart_problem
from .checking import Checking
from .formats import DECIMAL, NUMBER_FORMATS, format_problem, unreadable
from .forms import FIELDS, form_problems, is_opener, link_problems
from .grids import grid_problem
from .tree import describe, elements, has_class, is_aria_named, is_named, role_of, shape_problem

# The columns a phone shows at once: a wider table scrolls, its rows' names pinned.
PHONE_COLUMNS = 3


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
            f"one of {listed(sorted(vocabulary.INPUT_TYPES))}."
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
        f"{listed(list(vocabulary.TONES))}.{instead.get(variant, '')}"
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
