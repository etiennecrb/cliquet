"""What a grid's actions and its columns' edits call or open: each held to what the caller's role
may use, and to the values that every row gives it.
"""

import json
from typing import Any

from cliquet import json_schema, tools
from cliquet.words import listed

from .checking import Checking, arguments_text

# How many of a grid's bulk actions its bar shows as buttons: the rest wait in a menu.
_BULK_SHOWN = 3
# The icon of the button that opens a row's other actions, past its first.
_MORE_ICON = "ellipsis"
# The icons of a cell that edits a choice: its button's, and the mark of the current value in
# its menu.
_EDIT_ICONS = ("chevron-down", "check")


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
            f"{name} needs {listed(missing)} beside {argument}, the list of the rows "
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
            f"args gives {listed(unknown)}, which {name} doesn't take. It takes "
            f"{arguments_text(takes.arguments)}."
        )
    missing = sorted(takes.required - given)
    if missing:
        return (
            f"{name} needs {listed(missing)}: give each in args, from the field of the "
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
    choices = listed(sorted(checking.usable.actions)) or "no action"
    return f"the app has no action {name}. This role may call {choices}."


def _no_view(name: str, checking: Checking) -> str:
    """Why a grid's action can't open `name`, which no role may open as a view."""
    if name in checking.actions:
        return f'{name} is an action: call it with "call": "{name}".'
    return f"the app has no view {name}. Its views are {listed(sorted(checking.views))}."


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


def _described(expected: object, schema: Any) -> str:
    """A schema as a refusal shows it: its JSON, without its title and description, the
    definition it refers to followed."""
    if isinstance(expected, dict) and isinstance(expected.get("$ref"), str):
        expected = json_schema.defined(expected["$ref"], schema) or expected
    if not isinstance(expected, dict):
        return "anything"
    shown = {key: one for key, one in expected.items() if key not in ("title", "description")}
    return json.dumps(shown, ensure_ascii=False)[:160]
