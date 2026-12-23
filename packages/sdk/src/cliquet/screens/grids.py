"""Cliquet's grid format: what a `data-grid` may hold, its columns, its rows and its actions.

What its actions and its edits call is checked in `grid_calls`.
"""

import json
import re
from typing import Any, TypeGuard

from cliquet import icons, vocabulary

from .checking import Checking
from .formats import (
    NUMBER_FORMATS,
    digits_problem,
    is_iso_date,
    is_number,
    json_object,
    label_kind,
    number_format,
)
from .grid_calls import row_actions_problem, row_edits_problem

_GRID_KEYS = frozenset({"columns", "rows", "tools", "density", "group_by", "actions"})
# The tools a grid can show, and how close its rows sit.
_GRID_TOOLS = ("sort", "search", "filters", "pages")
_GRID_DENSITIES = ("normal", "compact")
# A grid's columns: a field each, shown in the charts' formats, as text or as a date.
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
_ACTION_LABEL = 40
_CONFIRM = 200
# The field of a grouped grid's rows that sits a row in under the one above it, and how far.
_INDENT = "indent"
_INDENTS = (0, 1, 2)
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*")
# The totals a column's footer can show, by the kinds of column each fits.
_TOTALS = {
    "sum": ("number",),
    "avg": ("number",),
    "min": ("number", "date"),
    "max": ("number", "date"),
    "count": ("number", "date", "text"),
}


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
    """What is wrong with the shape of a grid's actions, or None. What each names is checked
    with the rows."""
    if not isinstance(actions, list) or len(actions) > _GRID_ACTIONS:
        return (
            f"a grid's actions are a list of at most {_GRID_ACTIONS}, each "
            '{"call": "mark_paid", "label": "Paid", "args": {"invoice": "number"}}.'
        )
    for entry in actions:
        if wrong := _action_problem(entry):
            return wrong
    return None


def _action_problem(entry: object) -> str | None:
    """What is wrong with the shape of one of a grid's actions, or None: what it calls or opens,
    its words, its icon and the fields of the row it reads."""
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
        return f'the grid\'s action {name} needs a label: the words of its button, such as "Paid".'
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
    return _confirm_problem(entry, where)


def _confirm_problem(entry: dict[str, Any], where: str) -> str | None:
    """What is wrong with the question a grid's action asks before it calls, or None."""
    if "confirm" not in entry:
        return None
    if "view" in entry:
        return (
            f"{where} opens a view, which changes nothing: only an action asks a question "
            "before it calls. Take confirm out."
        )
    confirm = entry["confirm"]
    if not (isinstance(confirm, str) and confirm.strip()):
        return (
            f"{where} has the confirm {confirm!r}: give the question it asks before it "
            'calls, such as "Remove this film?".'
        )
    if len(confirm) > _CONFIRM:
        return (
            f"{where} asks a question of {len(confirm)} characters: keep to {_CONFIRM}, "
            "a line or two."
        )
    return None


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
