"""What a form or a link does: what it calls or lays out, and the arguments it gives."""

from typing import Any

from cliquet import json_schema, tools, vocabulary

from .checking import Checking, arguments_text
from .formats import json_object
from .tree import describe, elements, has_class, role_of

# The fields a person fills, as the check counts them.
FIELDS = frozenset({"input", "select", "textarea"})
# The fields that send a data-view form without a submit button as they change: a select and a
# date. The renderer's `pickerOf` takes the same.
_PICKERS = frozenset({"select", "input:date"})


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
