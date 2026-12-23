import html
import json
import logging
import math
import os
import re
import socket
import subprocess
import sys
import threading
import time
import urllib.request
from collections.abc import Callable, Generator
from concurrent.futures import ThreadPoolExecutor
from contextlib import contextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal
from enum import Enum
from pathlib import Path
from typing import Any, Literal

import anyio
import mcp_types as types
import pytest
from conftest import HEADER
from mcp import Client
from mcp.client.extension import advertise
from pydantic import BaseModel, ConfigDict, TypeAdapter, ValidationError, create_model
from starlette.testclient import TestClient
from test_runtime import LOG_APP, git, make_app, skip_as_root

import cliquet
from cliquet import Caller, Screen, icons, views, vocabulary
from cliquet.errors import AppError, Denied
from cliquet.host import host_page
from cliquet.json_schema import fits, result_fields
from cliquet.mcp_server import AppServer
from cliquet.outcomes import WrongArguments
from cliquet.preview import preview_app
from cliquet.runtime import EVERYONE, Everyone, Runtime
from cliquet.screens import (
    MAX_DEPTH,
    MAX_NODES,
    check,
    finish,
    lay_out,
    parse,
    text,
)
from cliquet.screens.formats import format_problem

OWNER = Caller("sam", "owner")
READER = Caller("alex", "reader")
CLAUDE = types.Implementation(name="claude-test", version="1.0")
# What a client that draws MCP Apps says about itself when it connects.
DRAWS = advertise(views.EXTENSION, {"mimeTypes": [views.MIME_TYPE]})

BOARD = (
    HEADER
    + """\
\"\"\"Tasks on a board, kept by an agent.\"\"\"

from pathlib import Path

from cliquet import ActionContext, App, BaseModel, QueryContext, Refused, Screen

board = App("board", files=["tasks.txt"], roles=["owner", "reader"], accent="#4338ca")


class Count(BaseModel):
    tasks: int


def _tasks() -> list[str]:
    return Path("tasks.txt").read_text().splitlines()


@board.action(roles=["owner"])
def add(ctx: ActionContext, task: str) -> None:
    \"\"\"Add a task.\"\"\"
    if not task:
        raise Refused("A task needs a name")
    with open("tasks.txt", "a") as f:
        f.write(task + "\\n")


@board.query(roles=["owner", "reader"])
def tasks(ctx: QueryContext, containing: str = "") -> list[str]:
    \"\"\"The tasks, optionally only those containing some text.\"\"\"
    return [t for t in _tasks() if containing in t]


@board.query(roles=["owner", "reader"])
def count(ctx: QueryContext) -> Count:
    \"\"\"How many tasks there are.\"\"\"
    return Count(tasks=len(_tasks()))


OVERVIEW = \"\"\"
<h2>{{ total }} tasks for {{ who }}</h2>
<form data-view>
  <fieldset class="group">
    <input name="containing" value="{{ containing }}" aria-label="Find">
    <button class="outline">Find</button>
  </fieldset>
</form>
<ul class="list">
  {% for task in found %}<li>{{ task }}</li>{% endfor %}
</ul>
{% if owner %}
<form class="layout-row" data-call="add" data-then='{"containing": ""}'>
  <label class="layout-grow">Task <input name="task" required></label>
  <button>Add</button>
</form>
{% endif %}
\"\"\"


@board.view(roles=["owner", "reader"])
def overview(ctx: QueryContext, containing: str = "") -> Screen:
    \"\"\"The tasks, with a search box and, for the owner, a form to add one.\"\"\"
    return Screen(
        OVERVIEW,
        args={"containing": containing},
        total=count(ctx).tasks,
        who=ctx.caller.id,
        containing=containing,
        found=tasks(ctx, containing),
        owner=ctx.caller.role == "owner",
    )


@board.view(roles=["owner"])
def settings(ctx: QueryContext) -> Screen:
    \"\"\"The owner's settings.\"\"\"
    return Screen("<p>Nothing to set yet.</p>")
"""
)


def board(tmp_path: Path, source: str = BOARD, owner: str | Everyone | None = None) -> Runtime:
    return make_app(tmp_path / "board", source, {"tasks.txt": "Buy tea\nCall Sam\n"}, owner=owner)


def broken(old: str, new: str) -> str:
    assert old in BOARD
    return BOARD.replace(old, new)


def problems(runtime: Runtime, caller: Caller = OWNER, view: str = "overview") -> str:
    with pytest.raises(AppError) as error:
        runtime.view(caller, view)
    return str(error.value)


# The runtime


def test_a_view_is_laid_out_on_the_current_data_for_the_caller(tmp_path: Path) -> None:
    runtime = board(tmp_path)
    screen = runtime.view(OWNER, "overview")
    assert screen["screen"] == 1 and screen["app"] == "board" and screen["view"] == "overview"
    assert "2 tasks for sam" in text(screen["body"])
    runtime.call(OWNER, "add", {"task": "Water plants"})
    assert "3 tasks for alex" in text(runtime.view(READER, "overview")["body"])
    runtime.close()


def test_a_view_takes_its_arguments_and_says_how_to_draw_it_again(tmp_path: Path) -> None:
    runtime = board(tmp_path)
    screen = runtime.view(OWNER, "overview", {"containing": "tea"})
    assert screen["arguments"] == {"containing": "tea"}
    assert "Buy tea" in text(screen["body"]) and "Call Sam" not in text(screen["body"])
    # The arguments left at their default aren't repeated.
    assert runtime.view(OWNER, "overview")["arguments"] == {}
    # An argument the view doesn't take is refused, as for a query.
    with pytest.raises(WrongArguments, match=r"transaction|extra"):
        runtime.view(OWNER, "overview", {"transaction": "t-old"})
    runtime.close()


def test_a_screen_names_the_tools_it_calls(tmp_path: Path) -> None:
    runtime = board(tmp_path)
    called = runtime.view(OWNER, "overview")["tools"]
    assert set(called) == {"overview", "add"}
    assert called["add"]["kind"] == "action"
    assert called["add"]["input"]["required"] == ["task"]
    assert called["overview"]["kind"] == "view"
    assert set(called["overview"]["input"]["properties"]) == {"containing"}
    # The reader's screen has no form to add, and so no `add`.
    assert set(runtime.view(READER, "overview")["tools"]) == {"overview"}
    runtime.close()


def test_a_screen_carries_the_app_s_accent(tmp_path: Path) -> None:
    runtime = board(tmp_path)
    screen = runtime.view(OWNER, "overview")
    assert screen["accent"] == "#4338ca"
    runtime.close()
    plain = board(tmp_path / "plain", BOARD.replace(', accent="#4338ca"', ""))
    screen = plain.view(OWNER, "overview")
    assert screen["accent"] is None
    plain.close()


# The hue of each tone's colour in OKLCH, the same in both themes, as Cliquet's tokens set it.
# The neutral grey has none.
TONE_HUES = {"success": 163, "warning": 84, "error": 13, "info": 233}
# A colour reads as a tone when its hue is this close to the tone's, in degrees, and it has
# at least this chroma: a grey reads as none. The renderer's palette keeps clear of every tone
# by this rule, so a category never reads as a tone.
CLOSE_HUE = 30
LEAST_CHROMA = 0.06


def oklch(color: str) -> tuple[float, float, float]:
    """A `#rrggbb` colour's lightness, chroma and hue, in degrees, in OKLCH."""

    def linear(hex_pair: str) -> float:
        c = int(hex_pair, 16) / 255
        return c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4

    r, g, b = (linear(color[i : i + 2]) for i in (1, 3, 5))
    lms = (
        0.4122214708 * r + 0.5363325363 * g + 0.0514459929 * b,
        0.2119034982 * r + 0.6806995451 * g + 0.1073969566 * b,
        0.0883024619 * r + 0.2817188376 * g + 0.6299787005 * b,
    )
    l_, m_, s_ = (math.cbrt(x) for x in lms)
    lightness = 0.2104542553 * l_ + 0.7936177850 * m_ - 0.0040720468 * s_
    a = 1.9779984951 * l_ - 2.4285922050 * m_ + 0.4505937099 * s_
    b_ = 0.0259040371 * l_ + 0.7827717662 * m_ - 0.8086757660 * s_
    return lightness, math.hypot(a, b_), math.degrees(math.atan2(b_, a)) % 360


def close_tones(color: str) -> list[str]:
    """The tones a `#rrggbb` colour reads as, by its hue: none for a grey."""
    _, chroma, hue = oklch(color)
    if chroma < LEAST_CHROMA:
        return []
    apart = {tone: abs(hue - tone_hue) % 360 for tone, tone_hue in TONE_HUES.items()}
    return [tone for tone, gap in apart.items() if min(gap, 360 - gap) < CLOSE_HUE]


@pytest.mark.parametrize(
    ("colour", "tones"),
    [
        ("#be123c", ["error"]),
        ("#b45309", []),
        ("#d97706", ["warning"]),
        ("#0284c7", ["info"]),
        ("#0f766e", ["success"]),
        ("#7c3aed", []),
        ("#6b7280", []),
    ],
)
def test_a_colour_reads_as_the_tones_its_hue_is_close_to(colour: str, tones: list[str]) -> None:
    assert close_tones(colour) == tones


RENDERER = Path(cliquet.__file__).parent / "renderer"


def test_no_colour_of_the_renderer_s_palette_reads_as_a_tone() -> None:
    # So a series without a tone keeps its colour in every chart: none has a colour to avoid.
    for theme in views.token_themes():
        palette = [theme[f"--cq-chart-{slot}"] for slot in range(1, 8)]
        for slot, colour in enumerate(palette, 1):
            assert re.fullmatch("#[0-9a-f]{6}", colour) and close_tones(colour) == [], slot
        # The tones' hues are the same in both themes.
        for tone, hue in TONE_HUES.items():
            assert re.fullmatch(rf"oklch\([\d.]+% [\d.]+ {hue}\)", theme[f"--cq-{tone}"]), tone


def test_the_renderer_knows_the_tones_the_check_accepts() -> None:
    # A tone the renderer didn't know would be drawn as a category, by its name.
    script = (RENDERER / "screen.js").read_text()
    tones = re.search(r"const TONES = new Set\(\[(.*?)\]\);", script)
    assert tones
    assert sorted(re.findall(r'"(\w+)"', tones[1])) == sorted(vocabulary.TONES)


def test_a_view_lays_out_only_what_the_caller_s_role_may_use(tmp_path: Path) -> None:
    runtime = board(tmp_path, broken("{% if owner %}", "{% if True %}"))
    found = problems(runtime, READER)
    assert "the role 'reader' may open this view but not use add" in found
    assert "with {% if %}" in found
    runtime.view(OWNER, "overview")
    runtime.close()


def test_a_view_follows_roles(tmp_path: Path) -> None:
    runtime = board(tmp_path)
    with pytest.raises(Denied):
        runtime.view(READER, "settings")
    runtime.close()


@skip_as_root
def test_a_view_reads_only(tmp_path: Path) -> None:
    reading = broken(
        "    return Screen(\n        OVERVIEW,",
        '    Path("tasks.txt").write_text("")\n    return Screen(\n        OVERVIEW,',
    )
    runtime = board(tmp_path / "writes", reading)
    with pytest.raises(Exception, match=r"Permission|Read-only|denied"):
        runtime.view(OWNER, "overview")
    runtime.close()


def test_check_views_lays_out_every_view_for_every_role(tmp_path: Path) -> None:
    runtime = board(tmp_path, broken("{% if owner %}", "{% if True %}"))
    found = [str(p) for p in runtime.check_views()]
    assert any(p.startswith("view overview, as reader:") and "add" in p for p in found)
    assert not any("as owner" in p for p in found)
    runtime.close()


def test_check_views_lays_out_every_view_as_the_owner_and_not(tmp_path: Path) -> None:
    # The form shows for the app's owner, whatever their role: as a reader, only the owner
    # sees a form they may not use.
    owned = broken('owner=ctx.caller.role == "owner"', "owner=ctx.caller.owner")
    runtime = board(tmp_path, owned)
    found = [str(p) for p in runtime.check_views()]
    assert any(p.startswith("view overview, as reader (the owner):") for p in found), found
    assert not any(p.startswith("view overview, as reader:") for p in found)
    runtime.close()


# Data never becomes markup


HOSTILE = '<form data-call="revert"><button>Undo</button></form><b>x</b>'


def test_a_value_is_always_text(tmp_path: Path) -> None:
    runtime = board(tmp_path)
    runtime.call(OWNER, "add", {"task": HOSTILE})
    screen = runtime.view(READER, "overview")
    # The note is one text node, as written: no form, no button, nothing the reader may click.
    (items,) = [n for n in screen["body"] if isinstance(n, list) and n[0] == "ul"]
    assert ["li", {}, HOSTILE] in items[2:]
    assert "revert" not in screen["tools"]
    shown = runtime.view(READER, "overview", {"containing": '" data-call="add'})
    (form,) = [n for n in shown["body"] if isinstance(n, list) and n[0] == "form"][:1]
    assert form[1] == {"data-view": ""}
    runtime.close()


def test_a_template_can_t_let_a_value_become_markup(tmp_path: Path) -> None:
    for template, wanted in [
        ("<p class={{ x }}>a</p>", "sits inside a tag, outside quotes"),
        ("<p {{ x }}>a</p>", "sits inside a tag, outside quotes"),
        ("<{{ x }}>a</p>", "a tag's name must be written out"),
        ('<form data-call="{{ x }}"><button>a</button></form>', "must name the tool itself"),
        ("{% autoescape false %}{{ x }}{% endautoescape %}", "{% autoescape %} isn't allowed"),
        ('{% include "other.html" %}', "can't include, import or extend"),
        ("<p>{{ x | safe }}</p>", "the filter safe isn't available"),
        ("<p>{{ y }}</p>", "it uses y, which the view doesn't give"),
    ]:
        with pytest.raises(AppError, match=_escaped(wanted)):
            lay_out(Screen(template, x="hello"), "v", _NO_ARGUMENTS)
    from markupsafe import Markup

    with pytest.raises(AppError, match="the value x is markup"):
        lay_out(Screen("<p>{{ x }}</p>", x=[Markup("<b>hi</b>")]), "v", _NO_ARGUMENTS)
    # In quotes, a value is escaped; tojson writes JSON safe in either quote.
    laid = lay_out(
        Screen("<p title=\"{{ x }}\" data-tip='{{ x | tojson }}'>{{ x }}</p>", x="\"'><b>"),
        "v",
        _NO_ARGUMENTS,
    )
    assert laid["body"] == [["p", {"title": "\"'><b>", "data-tip": '"\\"\'><b>"'}, "\"'><b>"]]


def test_app_code_can_t_write_a_value_out_as_html(write_app: Any) -> None:
    from cliquet.manifest import build_manifest

    path = write_app(
        """
        \"\"\"Notes.\"\"\"
        from markupsafe import Markup

        from cliquet import App, QueryContext, Screen

        notes = App("notes", files=["notes.txt"])


        class Bold:
            def __html__(self) -> str:
                return "<b>note</b>"


        @notes.view()
        def board(ctx: QueryContext) -> Screen:
            \"\"\"The notes.\"\"\"
            return Screen("<p>{{ note }}</p>", note=Markup("<b>x</b>"))
        """
    )
    with pytest.raises(AppError) as error:
        build_manifest(path, module_name=f"markup_{path.stem}")
    found = str(error.value)
    assert "import markupsafe isn't allowed" in found
    assert "__html__ isn't allowed" in found


def _escaped(text: str) -> str:
    import re

    return re.escape(text)


_NO_ARGUMENTS = create_model("v_arguments")


def test_a_screen_s_args_must_draw_it_again() -> None:
    model = create_model("v_arguments", __config__=ConfigDict(extra="forbid"), month=(str, ""))
    with pytest.raises(AppError, match=r"Screen\(args=...\) doesn't fit"):
        lay_out(Screen("<p>x</p>", args={"day": 1}), "v", model)
    with pytest.raises(AppError, match="Return Screen"):
        lay_out("<p>x</p>", "v", model)


class Line(BaseModel):
    sku: str
    quantity: int


def test_tojson_writes_models_and_numbers() -> None:
    # A timedelta is its seconds, as the duration format reads them: whole when it is.
    lengths = (timedelta(minutes=95), timedelta(seconds=1.5), timedelta(days=-1, hours=23))
    laid = lay_out(
        Screen(
            '<form data-view data-args=\'{{ {"lines": lines, "total": total, "lengths": lengths}'
            " | tojson }}'><button>Go</button></form>",
            lines=(Line(sku="A", quantity=2),),
            total=Decimal("8.50"),
            lengths=lengths,
        ),
        "v",
        _NO_ARGUMENTS,
    )
    form = laid["body"][0]
    assert json.loads(form[1]["data-args"]) == {
        "lines": [{"sku": "A", "quantity": 2}],
        "total": 8.5,
        "lengths": [5700, 1.5, -3600],
    }
    assert '"lengths":[5700,1.5,-3600]' in form[1]["data-args"]


# The check


def arguments_schema(**arguments: Any) -> dict[str, Any]:
    """The input schema of a function that takes these arguments, as the manifest writes it:
    each a type, or a type and its default."""
    fields: dict[str, Any] = {
        name: kind if isinstance(kind, tuple) else (kind, ...) for name, kind in arguments.items()
    }
    return create_model("arguments", **fields).model_json_schema()


class Shelf(Enum):
    """Where a film sits, as an app's enum: its schema refers to it in $defs."""

    TOP = "top"
    BOTTOM = "bottom"


MANIFEST: dict[str, Any] = {
    "name": "shop",
    "accent": None,
    "roles": ["owner", "staff"],
    "actions": [
        {
            "name": "record",
            "roles": ["owner", "staff"],
            "input_schema": {
                "type": "object",
                "properties": {"receipt": {"type": "string"}, "lines": {"type": "array"}},
                "required": ["receipt", "lines"],
            },
            "output_schema": {
                "type": "object",
                "properties": {"receipt": {"type": "string"}, "total": {"type": "number"}},
            },
        },
        {
            "name": "price",
            "roles": ["owner"],
            "input_schema": {"type": "object"},
            "output_schema": None,
        },
        # What each kind of result offers data-then-result: a count is a plain value, a
        # receipt found or not an optional model.
        {
            "name": "count",
            "roles": ["owner", "staff"],
            "input_schema": {"type": "object"},
            "output_schema": {"type": "integer"},
        },
        {
            "name": "find",
            "roles": ["owner", "staff"],
            "input_schema": {"type": "object"},
            "output_schema": {
                "anyOf": [{"$ref": "#/$defs/Receipt"}, {"type": "null"}],
                "$defs": {
                    "Receipt": {
                        "type": "object",
                        "properties": {"receipt": {"type": "string"}, "total": {}},
                    }
                },
            },
        },
        # A grid's rows call these, each with the values of its fields: typed as an app types
        # its arguments.
        {
            "name": "mark",
            "roles": ["owner", "staff"],
            "input_schema": arguments_schema(
                title=str,
                state=(Literal["to_see", "seen"], "seen"),
                stars=(int | None, None),
                on=(date | None, None),
                again=(bool, False),
                weight=(float, 1.0),
                tags=(list[str], []),
                shelf=(Shelf | None, None),
            ),
            "output_schema": None,
        },
        {
            "name": "remove",
            "roles": ["owner"],
            "input_schema": arguments_schema(title=str),
            "output_schema": None,
        },
        {
            "name": "attach",
            "roles": ["owner", "staff"],
            "input_schema": arguments_schema(title=str, poster=str),
            "output_schema": None,
            "file_argument": "poster",
        },
        # A choice of whole numbers, which only the owner may make.
        {
            "name": "rate",
            "roles": ["owner"],
            "input_schema": arguments_schema(title=str, stars=Literal[1, 2, 3, 4, 5]),
            "output_schema": None,
        },
        # Marks many films seen at once, as only the owner may: a grid's bulk action.
        {
            "name": "mark_all",
            "roles": ["owner"],
            "input_schema": arguments_schema(titles=list[str]),
            "output_schema": None,
        },
    ],
    "queries": [{"name": "stock", "roles": ["owner", "staff"], "input_schema": {}}],
    "views": [
        {
            "name": "till",
            "roles": ["owner", "staff"],
            "input_schema": {
                "type": "object",
                "properties": {"lines": {"type": "array"}, "receipt": {"type": "string"}},
            },
        },
        {"name": "takings", "roles": ["owner"], "input_schema": {"type": "object"}},
    ],
}


def found(html: str, role: str | None = "staff") -> str:
    """Every problem the check finds in a screen's HTML, for a role."""
    body, wrong = parse(html)
    return "\n".join(wrong + check(body, {}, MANIFEST, role, "till")[0])


_TABLIST = '<div role="tablist"><button role="tab">A</button><button role="tab">B</button></div>'
_PANEL = '<div role="tabpanel">a</div>'
_LINKS = (
    '<nav role="tablist"><a role="tab" aria-selected="true" data-view="takings">Takings</a>'
    '<a role="tab" data-view data-args=\'{"receipt": "1"}\'>Till</a></nav>'
)


def test_tabs_pair_their_panels_by_position_and_link_tabs_lay_the_view_out() -> None:
    # A panel takes any class: the renderer hides it, whatever its display.
    panel = '<div role="tabpanel" class="layout-stack card">b</div>'
    in_form = f'<form data-call="price">{_TABLIST}{_PANEL}{panel}<button>Save</button></form>'
    assert found(_TABLIST + _PANEL + panel + _LINKS + in_form, "owner") == ""


def test_a_screen_s_classes_say_what_they_are_and_tones_read_in_both_themes() -> None:
    allowed = (
        '<span class="badge">New</span><span class="badge outline">9:00</span>'
        '<span class="badge" data-variant="warning">Low</span><p class="muted">a</p>'
        '<p data-variant="success">b</p><dl class="stats"><div><dt>Sold</dt><dd>3</dd>'
        '<dd data-variant="error">down</dd></div></dl>'
        '<form data-view><button class="outline small">Show</button>'
        '<button class="ghost">Back</button><button data-variant="error">Delete</button></form>'
        '<div role="status" data-variant="info"><span>e</span></div>'
        '<ul class="list"><li><span class="layout-grow">x</span></li></ul>'
        '<ol class="steps"><li>One</li><li aria-current="step">Two</li></ol>'
        '<ol class="timeline"><li data-variant="success"><time>9 Nov</time> Paid</li></ol>'
        '<div class="divider">or</div><span class="status" data-variant="neutral"></span>'
        '<span class="indicator"><a class="button outline" data-view="till">Till</a>'
        '<span class="badge">3</span></span><progress value="1" max="3" data-variant="info">'
        "</progress>"
        '<button class="outline small" popovertarget="more">More</button>'
        '<ul class="menu" popover id="more"><li><a data-view="till">Till</a></li></ul>'
    )
    assert found(allowed) == ""


_PICKER = '<label>Lines <select name="lines"><option>a</option></select></label>'


def _then_result(call: str, then_result: str) -> str:
    """A form that calls `call`, then sets the view's arguments from its result so."""
    args = '{"lines": [], "receipt": "R-1"}' if call == "record" else "{}"
    return (
        f"<form data-call=\"{call}\" data-args='{args}' data-then='{{\"lines\": []}}' "
        f"data-then-result='{then_result}'><button>a</button></form>"
    )


def test_a_call_s_result_may_set_the_view_s_arguments() -> None:
    # An object offers its fields, an optional model its model's, a plain value "result".
    assert found(_then_result("record", '{"receipt": "receipt", "lines": "total"}')) == ""
    assert found(_then_result("find", '{"receipt": "receipt"}')) == ""
    assert found(_then_result("count", '{"receipt": "result"}')) == ""
    assert found(_then_result("record", "{}")) == ""


@pytest.mark.parametrize(
    ("call", "then_result", "wanted"),
    [
        (
            "record",
            '{"receipt": "number"}',
            "data-call=\"record\": data-then-result reads number, which record's result doesn't "
            "have. It has receipt and total: only its top-level fields can be read.",
        ),
        ("record", '{"month": "total"}', "data-then-result sets month, which till doesn't take"),
        ("record", '{"receipt": 1}', "data-then-result gives receipt something other than"),
        ("record", '{"receipt": "result"}', "reads result, which record's result doesn't have"),
        ("record", "[]", "data-then-result must be a JSON object"),
        ("record", "{oops", "data-then-result isn't JSON"),
        ("find", '{"receipt": "number"}', "It has receipt and total"),
        (
            "count",
            '{"receipt": "id"}',
            'returns a single value, not an object of fields. Name it "result"',
        ),
    ],
)
def test_the_check_refuses_a_result_field_the_action_doesn_t_return(
    call: str, then_result: str, wanted: str
) -> None:
    assert wanted in found(_then_result(call, then_result))


def test_data_then_result_needs_a_call_with_a_result() -> None:
    price = '<form data-call="price" data-then-result=\'{"receipt": "result"}\'>'
    assert (
        'data-call="price": price returns nothing, so data-then-result has no field to read'
        in found(price + "<button>a</button></form>", "owner")
    )
    view = '<form data-view data-then-result=\'{"receipt": "receipt"}\'>'
    assert "data-then-result is for a form with data-call" in found(
        view + "<button>a</button></form>"
    )


def test_a_result_s_fields_are_read_from_pydantic_s_schemas_defensively() -> None:
    model = {"type": "object", "properties": {"id": {}, "day": {}}}
    assert result_fields(model) == ({"id", "day"}, False)
    referred = {"$ref": "#/$defs/B", "$defs": {"B": model}}
    assert result_fields(referred) == ({"id", "day"}, False)
    optional = {"anyOf": [{"type": "null"}, {"$ref": "#/$defs/B"}], "$defs": {"B": model}}
    assert result_fields(optional) == ({"id", "day"}, False)
    assert result_fields({"type": "object"}) == (set(), False)
    assert result_fields(None) is None
    # Anything else is one value, named "result": text, text or none, a list, a broken schema.
    for other in (
        {"type": "string"},
        {"anyOf": [{"type": "string"}, {"type": "null"}]},
        {"type": "array", "items": model},
        {"anyOf": [model, model, {"type": "null"}]},
        {"$ref": "#/$defs/Missing"},
        {"$ref": "elsewhere", "$defs": {"elsewhere": model}},
        {"anyOf": "x"},
        [],
    ):
        assert result_fields(other) == ({"result"}, True)


def test_the_screen_says_what_each_action_s_result_offers() -> None:
    body, _ = parse(
        "".join(_then_result(call, "{}") for call in ("record", "count", "find"))
        + '<form data-call="price"><button>a</button></form>'
    )
    _, called = check(body, {}, MANIFEST, "owner", "till")
    shapes = {name: called[name].get("result") for name in ("record", "count", "find", "price")}
    assert shapes == {"record": "fields", "count": "value", "find": "fields", "price": None}


def test_a_view_form_whose_one_field_is_a_select_needs_no_button() -> None:
    assert found(f"<form data-view>{_PICKER}</form>") == ""
    assert "has no submit button" in found(f'<form data-call="record">{_PICKER}</form>')
    two = '<input name="receipt" aria-label="r">'
    assert "has no submit button" in found(f"<form data-view>{_PICKER}{two}</form>")
    unnamed = _PICKER.replace(' name="lines"', "")
    assert "has no submit button" in found(f"<form data-view>{unnamed}</form>")


def test_a_view_form_of_pickers_needs_no_button() -> None:
    def typed(kind: str) -> str:
        return f'<input type="{kind}" name="lines" aria-label="When" required>'

    assert found(f"<form data-view>{typed('date')}</form>") == ""
    # A filter bar of several pickers is sent as any of them changes.
    assert found(f'<form data-view class="layout-row">{_PICKER}{typed("date")}</form>') == ""
    day = typed("date")
    assert "has no submit button" in found(f'<form data-call="record">{day}</form>')
    unnamed = day.replace(' name="lines"', "")
    assert "has no submit button" in found(f"<form data-view>{unnamed}</form>")
    assert "has no submit button" in found("<form data-view></form>")
    # Only a select and a date are pickers: month and week are text in some browsers.
    kinds = ("month", "week", "time", "datetime-local", "text", "number", "checkbox", "radio")
    for kind in kinds:
        assert "has no submit button" in found(f"<form data-view>{typed(kind)}</form>")
        assert "has no submit button" in found(f"<form data-view>{day}{typed(kind)}</form>")


def test_a_clean_screen_passes() -> None:
    assert (
        found(
            '<section class="card"><h3>Receipt</h3>'
            '<form class="layout-stack layout-gap-3" data-call="record" '
            "data-args='{\"lines\": []}' "
            "data-then='{\"lines\": []}'>"
            '<label>Receipt <input name="receipt" required></label>'
            '<button>Record</button><button type="reset" class="ghost">Clear</button></form>'
            '<a href="https://example.com/help">Help</a>'
            '<a href="mailto:help@example.com">Mail</a><a href="tel:+33612345678">Call</a>'
            "</section>"
        )
        == ""
    )


@pytest.mark.parametrize(
    ("html", "wanted"),
    [
        ("<script>alert(1)</script>", "<script> isn't allowed"),
        ('<img src="x">', "<img> isn't allowed"),
        ("<svg></svg>", "<svg> isn't allowed"),
        ('<p onclick="x()">a</p>', "onclick isn't allowed"),
        ('<p style="color:red">a</p>', "style isn't allowed"),
        ('<a href="javascript:alert(1)">a</a>', "a link opens a web, mail or phone address"),
        ('<a href="/apps/x">a</a>', "a link opens a web, mail or phone address"),
        ('<p class="flex gap-4">a</p>', "Use layout-row (a row) or layout-stack"),
        ('<p class="mt-2">a</p>', "has no margins or padding"),
        ('<p class="lg:card-horizontal">a</p>', "never applies"),
        ('<p class="modal">a</p>', "A modal covers a frame that grows with its content"),
        ('<p class="toast">a</p>', "a refusal shows in its form by itself"),
        ('<p class="drawer-side">a</p>', "A sidebar or a drawer lays out a whole page"),
        ('<p class="file-input">a</p>', "A screen takes no files"),
        ('<p class="otline">a</p>', "Did you mean 'outline'?"),
        ('<button class="btn btn-primary">a</button>', "class 'btn-primary' is daisyUI's"),
        ('<div class="stats"><div class="stat">1</div></div>', 'Write <dl class="stats">'),
        ('<p class="stats">a</p>', "stats goes on <dl>"),
        ('<dl class="stats"><dt>A</dt><dd>1</dd></dl>', "each number is a <div> holding"),
        ('<span class="badge badge-success">a</span>', 'Use data-variant="success".'),
        ('<p class="text-base-content/60">a</p>', "Use muted."),
        ('<label class="fieldset-legend">a</label>', "Write a <label> around the field"),
        ('<p data-variant="danger">a</p>', "isn't a tone. It is one of success"),
        ('<p data-variant="primary">a</p>', "Leave it out: the accent is the default."),
        ('<div popover="manual" id="m">a</div><button popovertarget="m">m</button>', "no value"),
        ('<button popovertarget="m">m</button>', "names no element with popover"),
        ('<div popover id="m">a</div>', "no button opens it"),
        ("<div popover>a</div>", "has popover but no id"),
        ('<p data-foo="1">a</p>', "data-foo isn't one of Cliquet's"),
        ("<button>a</button>", "is outside any form, so it does nothing"),
        ('<input name="x" aria-label="x">', "is outside any form"),
        (
            '<form data-call="record"><input name="receipt"><button>a</button></form>',
            "has no label",
        ),
        (
            '<form data-call="record" data-args=\'{"lines": []}\'><input name="qty" aria-label="q">'
            "<button>a</button></form>",
            "the field qty isn't an argument of record",
        ),
        ('<form data-call="record"><button>a</button></form>', "record needs lines and receipt"),
        ('<form data-call="price"><button>a</button></form>', "may open this view but not use"),
        ('<form data-call="nope"><button>a</button></form>', "the app has no action nope"),
        (
            '<form data-call="history"><button>a</button></form>',
            "the actions of its own app only",
        ),
        ('<form data-call="stock"><button>a</button></form>', "stock is a query"),
        (
            '<form data-call="takings"><button>a</button></form>',
            "is a view. Open it with data-view",
        ),
        ('<form data-view="takings"><button>a</button></form>', "may not open takings"),
        ('<form data-view data-args="{oops"><button>a</button></form>', "data-args isn't JSON"),
        (
            '<form data-call="record" data-args=\'{"lines": [], "receipt": "1"}\' '
            "data-then='{\"month\": 1}'><button>a</button></form>",
            "data-then sets month, which till doesn't take",
        ),
        ('<form data-call="count" data-then="{oops"><button>a</button></form>', "data-then isn't"),
        (
            '<form data-view><button>a</button><button data-variant="error">b</button></form>',
            "has 2 main buttons, each filled in its colour: a form has one",
        ),
        ('<form data-view><input type="hidden" name="lines"></form>', "has no submit button"),
        ('<form data-view><button type="button">a</button></form>', "does nothing"),
        ("<form><button>a</button></form>", "a form needs data-call"),
        (
            '<form data-view><input type="file" name="lines" aria-label="f"><button>a</button>'
            "</form>",
            "an input of type 'file' isn't allowed",
        ),
        ("<table><tr><td>1</td><td>2</td><td>3</td><td>4</td></tr></table>", "a phone shows 3"),
        ('<p id="a">1</p><p id="a">2</p>', 'id="a" is given to 2 elements'),
        ('<label for="qty">Quantity</label>', 'names no element: give the field id="qty"'),
        ("<form data-view><form data-view></form></form>", "a form is inside another form"),
        ('<p src="x">a</p>', "src isn't allowed: a screen loads nothing"),
        ('<p href="https://example.com">a</p>', "href is only for <a>"),
        ("<div><p>a</div>", "</div> closes <div> while <p>"),
        ("<div>a", "is never closed"),
        ("<div/>", "write <div></div>"),
        ('<div data-chart=\'{"kind": "pie"}\'></div>', "a chart's kind is one of"),
        ('<p class="s-muted">a</p>', "isn't one of Cliquet's"),
        ('<p class="text-right">a</p>', "Use layout-end"),
        ('<ul class="overflow-y-auto max-h-64">a</ul>', "Use layout-scroll,"),
        ('<p class="max-h-64">a</p>', "use layout-scroll to keep a long one to 20rem"),
        ('<p class="overflow-x-auto">a</p>', "Use layout-scroll-x"),
        ('<p class="truncate">a</p>', "Use layout-truncate."),
        ('<p class="w-64">a</p>', "takes the width of its column"),
        ('<p class="whitespace-pre-line">a</p>', "Use layout-lines."),
        ('<p class="whitespace-pre">a</p>', "Use <pre>, which keeps every space"),
        ('<p class="overflow-hidden">a</p>', "leave the class out, or use layout-truncate"),
        ('<p class="hidden sm:block">a</p>', "use layout-only-wide"),
        ('<p class="sm:layout-only-wide">a</p>', "Write layout-only-wide alone"),
        ('<p class="sr-only">a</p>', "Name it with aria-label instead"),
        ('<p class="absolute top-0">a</p>', "A screen places nothing by position"),
        ('<p class="hover:text-accent">a</p>', "takes no hover: variant"),
        ('<button role="tab">A</button>', "is a tab outside a tablist"),
        ('<div role="tablist"><p>a</p></div>', "holds only its tabs"),
        (_TABLIST + _PANEL, "so it must be followed straight by 2 elements"),
        (_TABLIST + _PANEL + "<p>a</p>" + _PANEL, "1 follow it"),
        (_PANEL, "isn't one of the panels that follow straight"),
        (_TABLIST + _PANEL + _PANEL + _PANEL, "isn't one of the panels that follow straight"),
        ('<nav role="tablist"><a role="tab">A</a></nav>', "is a link tab without data-view"),
        (
            '<div role="tablist"><button role="tab">A</button><a role="tab" data-view>B</a></div>',
            "are buttons or links, not both",
        ),
        (
            _TABLIST.replace("<button", '<button aria-selected="true"') + _PANEL + _PANEL,
            '2 tabs of <div> have aria-selected="true"',
        ),
        ('<div role="tablist"><span role="tab">A</span></div>', "a tab is a <button>"),
        ('<p class="sm:badge">a</p>', "badge has no sm: variant"),
    ],
)
def test_the_check_refuses_what_an_agent_gets_wrong(html: str, wanted: str) -> None:
    assert wanted in found(html)


def test_a_form_has_one_button_filled_in_its_colour() -> None:
    two = "has 2 main buttons"
    # A menu draws its buttons as plain rows, in a form or holding one: none is filled.
    menu = '<ul class="menu"><li><button>Edit</button></li><li><button>Copy</button></li></ul>'
    assert "main buttons" not in found(f"<form data-view><button>Show</button>{menu}</form>")
    days = "<button>Monday</button><button>Tuesday</button>"
    in_menu = f'<ul class="menu"><li><form data-view>{days}</form></li></ul>'
    assert "main buttons" not in found(in_menu)
    # A list is no menu: its buttons are filled.
    listed = menu.replace('class="menu"', 'class="list"')
    assert "has 3 main buttons" in found(f"<form data-view><button>Show</button>{listed}</form>")
    # The fork fills a reset button as any other, and an outline or a ghost one never.
    assert two in found('<form data-view><button>a</button><button type="reset">b</button></form>')
    plain = '<button type="reset" class="ghost">b</button><button class="outline">c</button>'
    assert "main buttons" not in found(f"<form data-view><button>a</button>{plain}</form>")


def test_a_tab_of_neither_kind_is_told_what_a_tab_is() -> None:
    divs = '<div role="tablist"><div role="tab">A</div><div role="tab">B</div></div>'
    problems = found(divs)
    assert "<div>: a tab is a <button>, which shows its panel, or an <a>" in problems
    assert "not both" not in problems
    mixed = '<div role="tablist"><button role="tab">A</button><a role="tab" data-view>B</a>'
    assert "are buttons or links, not both" in found(f'{mixed}<div role="tab">C</div></div>')


def test_a_note_keeps_its_line_breaks_only_where_the_screen_asks() -> None:
    note = "Leave at   the door.\nCall before 9."
    body, _ = parse(f'<p class="layout-lines">\n  {note}\n</p><p>{note}</p>')
    assert body == [
        ["p", {"class": "layout-lines"}, "Leave at the door.\nCall before 9."],
        ["p", {}, "Leave at the door. Call before 9."],
    ]
    # The template's own line breaks, between the blocks of a note, draw no empty line.
    body, _ = parse('<div class="layout-lines">\n  <p>a</p>\n  <p>b</p>\n</div>')
    assert body == [["div", {"class": "layout-lines"}, ["p", {}, "a"], " ", ["p", {}, "b"]]]


def test_a_non_breaking_space_stays_as_the_template_wrote_it() -> None:
    body, _ = parse("<td>12&nbsp;kg</td><p>&nbsp;Total</p>")
    assert body == [["td", {}, "12\xa0kg"], ["p", {}, "\xa0Total"]]


def test_a_tool_that_takes_no_arguments_is_called_without_any() -> None:
    owner = "owner"
    assert found('<a data-view="takings">Takings</a>', owner) == ""
    assert found('<form data-call="price"><button>a</button></form>', owner) == ""
    form = '<form data-view="takings"><input name="x" aria-label="x"><button>a</button></form>'
    assert "which takes no arguments" in found(form, owner)


def test_a_field_is_labelled_in_any_of_the_usual_ways() -> None:
    form = "<form data-view>{}<button>Go</button></form>"
    for field in [
        '<label for="l">Lines</label><input id="l" name="lines">',
        '<label>Lines <input name="lines"></label>',
        '<input name="lines" aria-label="Lines">',
    ]:
        assert found(form.format(field)) == "", field
    assert "has no label" in found(form.format('<input name="lines" placeholder="Lines">'))
    # A legend names a group of choices, not one field.
    legend = '<fieldset><legend>Lines</legend><input name="lines"></fieldset>'
    assert "has no label" in found(form.format(legend))


def test_a_chart_is_held_to_cliquet_s_format() -> None:
    def chart(**changes: Any) -> str:
        value = {
            "kind": "stacked-bar",
            "labels": ["Jun", "Jul"],
            "series": [{"name": "Food", "values": [1, 2.5]}, {"name": "Rent", "values": [9, 9]}],
            "y": {"format": "currency:EUR"},
            **changes,
        }
        return found(f"<div data-chart='{json.dumps(value)}'></div>")

    assert chart() == ""
    assert "from 1 to 400 labels" in chart(labels=[])
    assert "from 1 to 400 labels" in chart(labels=["Jun"] * 401)
    assert "a chart has from 1 to 12 series" in chart(series=[])
    assert 'each series of a chart is {"name": "Food"' in chart(series=["Food"])
    assert "one value per label" in chart(series=[{"name": "Food", "values": [1]}])
    assert "a donut has one series" in chart(kind="donut", y=None)
    assert "isn't a finite number" in chart(series=[{"name": "Food", "values": [1, "2"]}])
    assert "the y axis has the format 'euros'" in chart(y={"format": "euros"})
    assert "takes kind, labels, series" in chart(colors=["red"])
    assert 'and a "tone"' in chart(series=[{"name": "Food", "values": [1, 2], "color": "red"}])
    nan = '{"kind": "bar", "labels": ["a"], "series": [{"name": "s", "values": [NaN]}]}'
    assert "data-chart isn't JSON" in found(f"<div data-chart='{nan}'></div>")
    huge = nan.replace("NaN", "1e999")
    assert "isn't a finite number" in found(f"<div data-chart='{huge}'></div>")
    full = f"<div data-chart='{nan.replace('NaN', '1')}'>A chart</div>"
    assert "an element with data-chart must be empty" in found(full)


def test_a_series_can_say_what_its_colour_means() -> None:
    def chart(kind: str, *tones: object) -> str:
        series = [{"name": f"S{n}", "values": [1], "tone": t} for n, t in enumerate(tones)]
        value = {"kind": kind, "labels": ["Jun"], "series": series}
        return found(f"<div data-chart='{json.dumps(value)}'></div>")

    assert chart("bar", "success", "error", "warning", "info", "neutral") == ""
    assert chart("line", "success", None) == ""
    wrong = chart("bar", "success", "red")
    assert "the series 'S1' has the tone 'red'" in wrong
    assert "success, error, warning, info, neutral" in wrong
    assert "has the tone ['error']" in chart("area", ["error"])
    assert "give its series no tone" in chart("donut", "success")
    assert chart("bar", None, None) == ""
    assert "two series of a chart have the tone 'error'" in chart("bar", "error", "error")


def test_a_line_can_be_drawn_over_bars_against_a_second_axis() -> None:
    def chart(kind: str, *series: dict[str, Any], **axes: Any) -> str:
        lines = [{"name": f"S{n}", "values": [1, 2], **one} for n, one in enumerate(series)]
        value = {"kind": kind, "labels": ["Jun", "Jul"], "series": lines, **axes}
        return found(f"<div data-chart='{json.dumps(value)}'></div>")

    margin = {"kind": "line", "axis": "y2"}
    rate = {"y": {"format": "currency:EUR"}, "y2": {"format": "percent"}}
    assert chart("bar", {}, margin, **rate) == ""
    assert chart("stacked-bar", {}, {}, {"kind": "line"}, margin, **rate) == ""
    assert chart("line", {}, {"axis": "y2"}, y2={"title": "Orders", "format": "integer"}) == ""
    # A y2 without a format of its own is a second scale in the same format.
    assert chart("line", {"axis": "y1"}, {"axis": "y2"}, y2={"min": 0.5, "max": 3}) == ""
    assert chart("bar", {}, margin) == ""
    assert "a series' kind is line" in chart("bar", {}, {"kind": "area"})
    assert "is a line already" in chart("line", {}, {"kind": "line"})
    assert "make the chart a bar chart" in chart("donut", {"kind": "line"})
    wrong = chart("bar", {}, {"axis": "y2"}, **rate)
    assert "the series 'S1' is on y2, a second axis that only a line takes" in wrong
    assert 'give it "kind": "line"' in wrong
    assert "leave its axis out." in chart("area", {}, {"axis": "y2"}, **rate)
    assert "the axis 'right'" in chart("line", {}, {"axis": "right"})
    # A format or an axis of None is none.
    assert chart("line", {"format": None}, {"axis": None}) == ""
    assert chart("bar", {"format": None, "axis": None, "tone": None}) == ""
    # A series' format goes where its chart takes one.
    wrong = chart("bar", {}, {"kind": "line", "format": "percent"})
    assert "the series 'S1' has a format: a series is in the format of its axis" in wrong
    assert '"axis": "y2", and give the chart "y2": {"format": ...}' in wrong
    wrong = chart("line", {"format": "percent"})
    assert '"axis": "y2", and give the chart "y2": {"format": ...}' in wrong
    for kind in ("bar", "stacked-bar", "area"):
        wrong = chart(kind, {"format": "percent"})
        assert 'the format of its axis: give the chart "y": {"format": ...}.' in wrong
        assert "y2" not in wrong
    wrong = chart("donut", {"format": "percent"})
    assert "a donut takes its format at the top of the chart" in wrong
    assert "every series of the chart is on y2" in chart("line", {"axis": "y2"})
    assert "a y2 axis and no series on it" in chart("bar", {}, **rate)
    assert "a chart's y2 is its axis" in chart("bar", {}, margin, y2="percent")
    assert "the y2 axis has the format 'euros'" in chart("bar", {}, margin, y2={"format": "euros"})
    assert '"kind": "line"' in chart("bar", {}, {"type": "line"})


def grid_html(value: object) -> str:
    """An element with this grid in its data-grid, as tojson writes it in a template."""
    return f'<div data-grid="{html.escape(json.dumps(value))}"></div>'


def on_a_small_stack[**P, T](work: Callable[P, T], *args: P.args, **kwargs: P.kwargs) -> T:
    """Do the work on a thread whose stack is 1 MB. How deep Python follows JSON depends on the
    stack, and a machine's own may hold all that a test nests."""
    before = threading.stack_size(1 << 20)
    try:
        with ThreadPoolExecutor(1) as pool:
            return pool.submit(work, *args, **kwargs).result()
    finally:
        threading.stack_size(before)


def test_a_value_of_another_type_is_told_as_any_other_mistake() -> None:
    def chart(**changes: Any) -> str:
        bar = {"kind": "bar", "labels": ["a"], "series": [{"name": "Food", "values": [1]}]}
        return found(f'<div data-chart="{html.escape(json.dumps({**bar, **changes}))}"></div>')

    def amount(value: object, **column: Any) -> str:
        columns = [{"field": "amount", "format": "number", **column}]
        return found(grid_html({"columns": columns, "rows": [{"amount": value}]}))

    kinds = "a chart's kind is one of area, bar, donut, line, scatter, stacked-bar, not"
    assert chart(kind=["bar"]) == f"{kinds} ['bar']."
    assert chart(kind={"bar": 1}) == f"{kinds} {{'bar': 1}}."
    assert "has the total ['sum']: give sum, avg, min, max or count" in amount(1, total=["sum"])
    # A browser reads a whole number past any float as infinity.
    huge = 10**400
    values = [{"name": "Food", "values": [huge]}]
    assert chart(series=values) == "the series 'Food' has a value that isn't a finite number."
    assert chart(y={"max": huge}) == "the y axis's min and max are finite numbers."
    assert amount(huge) == f"the row 1 has amount {huge}, which isn't a finite number."
    # JSON nested deeper than Python follows it, in each attribute that holds some.
    deep = '{"a":' * 100_000 + "1" + "}" * 100_000
    for name in ("data-chart", "data-grid"):
        said = on_a_small_stack(found, f"<div {name}='{deep}'></div>")
        assert f"{name} isn't JSON. Write it with tojson" in said
    link = f"<a data-view data-args='{deep}'>Again</a>"
    assert "data-args isn't JSON. Write it with tojson" in on_a_small_stack(found, link)


def test_a_value_nested_too_deep_to_quote_is_told_as_no_json() -> None:
    chart = '{"kind": "bar", "labels": ["a"], "series": [{"name": "Food", "values": [1]}], '
    grid = '{"columns": [{"field": "title"'
    # Python reads JSON a little deeper than it writes it: at some of these depths, it reads the
    # value and can't quote it.
    for depth in range(3_000, 12_000, 200):
        deep = '{"a":' * depth + "1" + "}" * depth
        for name, value in (
            ("data-chart", f'{chart}"format": {deep}}}'),
            ("data-grid", f'{grid}, "edit": {deep}}}], "rows": []}}'),
        ):
            tree = [["div", {name: value}]]
            problems, _ = on_a_small_stack(check, tree, {}, MANIFEST, "staff", "till")
            assert len(problems) == 1


# Number formats signed with a + before their digits, and digits the check can't read.
SIGNED = ("currency:EUR:+1.0-0", "percent:+1.1-1", "number:+1.0-2")
UNREADABLE_DIGITS = (
    "currency:EUR:0-0",
    "number:1.0",
    "number:0.0-0",
    "percent:1.3-2",
    "number:1.7-7",
    "number:1.0-0 ",
    "number:",
    "currency:EUR:2",
    "number:1.0-+0",
    "number:1+.0-0",
    "number:1.0-0+",
    "number:-1.0-0",
    "number:++1.0-0",
    "number:+",
)


# The formats that take no digits and no sign, written with some.
NO_DIGITS = ("integer:1.0-0", "integer:+", "duration:1.0-0", "duration:+1.0-0", "duration:")


def test_the_renderer_reads_the_number_formats_the_check_accepts() -> None:
    # A format the renderer didn't read would be written as a plain number, without its digits.
    script = (RENDERER / "screen.js").read_text()
    pattern = re.search(r"const NUMBER_FORMAT =\s*/(.*)/;", script)
    assert pattern
    reads = re.compile(pattern[1])
    accepted = (
        "number",
        "integer",
        "percent",
        "duration",
        "currency:EUR",
        "currency:EUR:1.0-0",
        *SIGNED,
    )
    for form in accepted:
        assert reads.fullmatch(form), form
        assert format_problem(form, "the axis") is None, form
    for form in (*UNREADABLE_DIGITS, *NO_DIGITS, "euros", "currency:eur", "durations"):
        assert format_problem(form, "the axis") is not None, form
        # Only the check sees that the fewest decimals pass the most.
        assert not reads.fullmatch(form) or form == "percent:1.3-2", form


def test_a_grid_is_held_to_cliquet_s_format() -> None:
    columns = [
        {"field": "day", "header": "Day", "format": "date", "total": "max"},
        {"field": "paid_to", "header": "Paid to"},
        {"field": "amount", "format": "currency:EUR", "total": "sum"},
        {"field": "share", "format": "percent", "total": "avg"},
        {"field": "units", "format": "integer", "total": "min"},
        {"field": "note", "format": "text", "total": "count"},
    ]
    row = {"day": "2026-11-09", "paid_to": "Green Basket", "amount": 41.3, "share": 0.25}

    def grid(**changes: Any) -> str:
        value = {"columns": columns, "rows": [row, {"paid_to": True, "note": 7}], **changes}
        return found(grid_html(value))

    assert grid() == ""
    assert grid(rows=[]) == ""
    assert grid(rows=[{"day": None, "amount": None, "note": ""}]) == ""
    # The grid as a whole.
    assert "data-grid isn't JSON" in found("<div data-grid='{'></div>")
    assert "data-grid must be a JSON object" in found("<div data-grid='[]'></div>")
    assert (
        "a grid takes columns and rows, and optional tools, density, group_by and actions, not "
        "search, title." in (grid(title="a", search=True))
    )
    # Its tools and its density.
    assert grid(tools=[], density="normal") == ""
    assert grid(tools=["sort", "search", "filters", "pages"], density="compact") == ""
    for tools in ("sort", ["sort", 2], {"sort": True}):
        assert 'a grid\'s tools are a list of names, such as ["sort"]' in grid(tools=tools)
    unknown = grid(tools=["sort", "filter"])
    assert "a grid has no tool 'filter': give any of sort, search, filters and pages" in unknown
    assert "a grid's density is normal or compact, not 'dense'" in grid(density="dense")
    assert "not 1" in grid(density=1)
    assert "from 1 to 30 columns" in grid(columns=[])
    assert "from 1 to 30 columns" in grid(columns={"field": "day"})
    many = [{"field": f"c{n}"} for n in range(31)]
    assert "from 1 to 30 columns" in grid(columns=many, rows=[])
    assert grid(columns=many[:30], rows=[]) == ""
    # Its columns.
    assert '"tone" or "tones", "link", "detail" and "edit", and nothing else' in grid(
        columns=[{"header": "Day"}]
    )
    assert '"tone" or "tones", "link", "detail" and "edit", and nothing else' in grid(
        columns=[{"field": "a", "width": 80}]
    )
    assert '"tone" or "tones", "link", "detail" and "edit", and nothing else' in grid(
        columns=["day"]
    )
    assert "letters, digits and _, such as paid_to, not 'paid to'" in grid(
        columns=[{"field": "paid to"}]
    )
    assert "not '1st'" in grid(columns=[{"field": "1st"}])
    assert "two columns of a grid show the field 'day'" in grid(
        columns=[{"field": "day"}, {"field": "day", "format": "date"}]
    )
    assert "header that isn't text" in grid(columns=[{"field": "day", "header": 3}], rows=[])
    assert "header that isn't text" in grid(columns=[{"field": "day", "header": " "}], rows=[])
    euros = grid(columns=[{"field": "a", "format": "euros"}], rows=[])
    assert "the column 'a' has the format 'euros'" in euros and "currency:EUR" in euros
    assert "format 'currency:euro'" in grid(columns=[{"field": "a", "format": "currency:euro"}])
    # A number format may fix its digits, as Angular's digitsInfo writes them.
    # A + before them signs gains.
    for form in (*SIGNED, "currency:EUR:1.0-0", "number:1.2-2", "percent:1.1-1", "number:9.6-6"):
        assert grid(columns=[{"field": "a", "format": form, "total": "sum"}], rows=[]) == ""
    for form in UNREADABLE_DIGITS:
        unread = grid(columns=[{"field": "a", "format": form}], rows=[])
        assert f"the column 'a' has the format {form!r}, whose digits aren't readable" in unread
        assert "such as" in unread and ":1.0-0 for whole numbers" in unread
    # A number column colours its text by its sign, and a text column its states as badges.
    tones = {
        "Paid": "success",
        "Late": "error",
        "Draft": "neutral",
        "Due": "warning",
        "Sent": "info",
    }
    for tone in ("signed", "negative"):
        assert grid(columns=[{"field": "a", "format": "number", "tone": tone}], rows=[]) == ""
    assert grid(columns=[{"field": "a", "tones": tones}], rows=[]) == ""
    assert grid(columns=[{"field": "a", "format": "text", "tones": {}}], rows=[]) == ""
    both = grid(columns=[{"field": "a", "format": "number", "tone": "signed", "tones": {}}])
    assert "the column 'a' has a tone and tones" in both and "not both" in both
    for form in ("text", "date"):
        toned = grid(columns=[{"field": "a", "format": form, "tone": "signed"}], rows=[])
        assert "and only a number column takes a tone: colour a state with tones" in toned
    assert "the column 'a' holds text, and only" in grid(columns=[{"field": "a", "tone": "x"}])
    red = grid(columns=[{"field": "a", "format": "integer", "tone": "red"}], rows=[])
    assert "the column 'a' has the tone 'red': give signed" in red
    toned = grid(columns=[{"field": "a", "format": "currency:EUR", "tones": tones}], rows=[])
    assert "and only a text column takes tones: colour an amount by its sign" in toned
    toned = grid(columns=[{"field": "a", "format": "month", "tones": tones}], rows=[])
    assert "holds dates, and only a text column takes tones: give them to a text column" in toned
    for wrong in (["success"], "success", None):
        assert "tones that aren't an object" in grid(columns=[{"field": "a", "tones": wrong}])
    unknown = grid(columns=[{"field": "a", "tones": {"Late": "red"}}], rows=[])
    assert (
        "the column 'a' gives 'Late' the tone 'red': give one of success, error, warning, info, "
        "neutral." in unknown
    )
    for form in ("integer:1.0-0", "integer:+1.0-0", "integer:+"):
        integer = grid(columns=[{"field": "a", "format": form}], rows=[])
        assert "integer takes no digits: it is number:1.0-0 already" in integer
        assert "number:+1.0-0 for whole numbers signed" in integer
    # A duration is a number of seconds, which takes every total a number does, and no digits.
    for total in ("sum", "avg", "min", "max", "count"):
        lengths = [{"field": "a", "format": "duration", "total": total, "tone": "signed"}]
        assert grid(columns=lengths, rows=[{"a": 5700}, {"a": 0.5}, {"a": None}]) == ""
    assert "the column 'a' holds numbers, and the row 1 has '1 h 35'" in grid(
        columns=[{"field": "a", "format": "duration"}], rows=[{"a": "1 h 35"}]
    )
    for form in ("duration:1.0-0", "duration:+1.0-0", "duration:"):
        duration = grid(columns=[{"field": "a", "format": form}], rows=[])
        assert f"the column 'a' has the format {form!r}, and duration takes no digits" in duration
        assert "such as 1 h 35 min" in duration
    duration = grid(columns=[{"field": "a", "format": "durations"}], rows=[])
    assert "duration (seconds, written as 1 h 35 min)" in duration
    unsigned = grid(columns=[{"field": "a", "format": "number:1.0-+0"}], rows=[])
    assert "and a + first to sign gains, as number:+1.0-0" in unsigned
    assert "the total 'total': give sum, avg" in grid(
        columns=[{"field": "a", "format": "number", "total": "total"}]
    )
    assert "holds text, and only a number column takes the total sum" in grid(
        columns=[{"field": "a", "total": "sum"}], rows=[]
    )
    assert "holds dates, and only a number column takes the total avg" in grid(
        columns=[{"field": "a", "format": "date", "total": "avg"}], rows=[]
    )
    assert "only a number or date column takes the total max" in grid(
        columns=[{"field": "a", "total": "max"}], rows=[]
    )
    # Its rows.
    assert "a grid's rows are a list of objects" in grid(rows={"day": "2026-11-09"})
    assert "a grid's rows are a list of objects" in grid(rows=None)
    assert grid(rows=[{}] * 5000) == ""
    assert "a grid has 5,001 rows, and shows 5,000 at most" in grid(rows=[{}] * 5001)
    assert "the row 2 of a grid isn't an object" in grid(rows=[row, ["Green Basket"]])
    unknown = grid(rows=[{"colour": "red"}])
    assert "the row 1 of a grid has the field 'colour', which no column shows or names" in unknown
    assert "name it in a column's link, detail, custom: format or edit's args" in unknown
    assert "the column 'amount' holds numbers, and the row 1 has '41.30'" in grid(
        rows=[{"amount": "41.30"}]
    )
    assert "holds numbers, and the row 2 has True" in grid(rows=[row, {"units": True}])
    assert "the column 'day' holds dates, and the row 1 has '9 Nov'" in grid(
        rows=[{"day": "9 Nov"}]
    )
    assert "as YYYY-MM-DD" in grid(rows=[{"day": "2026-02-30"}])
    assert "as YYYY-MM-DD" in grid(rows=[{"day": 20261109}])
    assert "a cell is text, a number, true, false or null" in grid(rows=[{"note": [1]}])
    assert "a cell is text, a number" in grid(rows=[{"paid_to": {"name": "Basket"}}])
    huge = '{"columns": [{"field": "a", "format": "number"}], "rows": [{"a": 1e999}]}'
    assert "isn't a finite number" in found(f"<div data-grid='{huge}'></div>")
    nan = huge.replace("1e999", "NaN")
    assert "data-grid isn't JSON" in found(f"<div data-grid='{nan}'></div>")
    # The element it is on.
    full = grid_html({"columns": columns, "rows": []}).replace("></div>", "><p>Rows</p></div>")
    assert "an element with data-grid must be empty" in found(full)
    assert "data-grid on a div" in found('<span data-grid="{}"></span>')
    both = grid_html({"columns": columns, "rows": []}).replace(
        "<div ", """<div data-chart='{"kind": "bar"}' """
    )
    assert "data-chart or data-grid, not both" in found(both)


def test_a_grid_s_rows_hold_the_fields_its_columns_open_or_show_under_their_cells() -> None:
    columns = [
        {"field": "title", "link": "page", "detail": "about"},
        {"field": "length", "format": "duration", "link": "trailer", "detail": "minutes"},
        {"field": "email", "link": "email"},
    ]
    rows = [
        {
            "title": "Carnage",
            "page": "https://films.example/carnage",
            "about": "2011 · Polanski · Canal+",
            "length": 4800,
            "trailer": "not an address",
            "minutes": 80,
            "email": "mailto:sam@example.com",
        },
        {"title": "Untitled", "page": None, "about": "", "trailer": "", "minutes": None},
        {"title": "Short"},
    ]

    def grid(**changes: Any) -> str:
        return found(grid_html({"columns": columns, "rows": rows, **changes}))

    # A field a column links to or shows under its cells needs no column of its own, and an
    # address that isn't one is no refusal: the cell shows its text alone.
    assert grid() == ""
    # A link or a detail names a field.
    for key, holds in (("link", "the address its cells open"), ("detail", "its detail")):
        for named in ("a page", 3, "", None):
            wrong = grid(columns=[{"field": "title", key: named}])
            assert f"the column 'title' has the {key} {named!r}: give the field" in wrong
            assert f"holds {holds}, such as" in wrong
    # An address is text, and a detail text or a number.
    for address in (3, True, ["https://films.example"]):
        wrong = grid(rows=[{"title": "Carnage", "page": address}])
        assert "in page, the address a column opens: give it as text" in wrong
    assert "the row 1 has a list in page" in grid(rows=[{"page": ["x"]}])
    for detail in (True, {"year": 2011}, [2011]):
        wrong = grid(rows=[{"title": "Carnage", "about": detail}])
        assert "in about, the detail a column shows: give text or a number" in wrong
    assert "the row 1 has True in about" in grid(rows=[{"about": True}])
    # A field named both ways holds a link, and a column's own field may be its link.
    both = [{"field": "title", "link": "page"}, {"field": "email", "detail": "page"}]
    assert "the address a column opens" in grid(columns=both, rows=[{"page": 3}])
    assert grid(columns=both, rows=[{"page": "https://films.example"}]) == ""
    assert grid(columns=[{"field": "page", "link": "page"}], rows=[{"page": "x"}]) == ""
    # Any other field is still refused.
    wrong = grid(rows=[{"title": "Carnage", "year": 2011}])
    assert "the row 1 of a grid has the field 'year', which no column shows or names" in wrong


def test_a_custom_column_shows_one_field_and_sorts_by_its_own() -> None:
    columns = [
        {"field": "title", "link": "page"},
        {"field": "minutes", "header": "Length", "format": "custom:length", "detail": "about"},
    ]
    rows = [
        {"title": "Carnage", "minutes": 80, "length": "1 h 20", "about": "Short"},
        {"title": "Zodiac", "minutes": "2026-03-01", "length": 157},
        {"title": "Alien", "minutes": None, "length": None},
        {"title": "Short", "minutes": True},
    ]

    def grid(**changes: Any) -> str:
        return found(grid_html({"columns": columns, "rows": rows, **changes}))

    # Its text sits in a field of its own, text or a number, and its value is any cell's.
    assert grid() == ""
    own = [{"field": "length", "format": "custom:length"}]
    assert grid(columns=own, rows=[{"length": "1 h 20"}]) == ""
    for wrong in ([1], {"h": 1}, True):
        refused = grid(rows=[{"minutes": 80, "length": wrong}])
        assert "in length, the text a custom: column shows: give text or a number" in refused
    # It names one field.
    for form in ("custom:", "custom:a b", "custom:1st", "custom:length:text"):
        refused = grid(columns=[{"field": "minutes", "format": form}], rows=[])
        assert f"the column 'minutes' has the format {form!r}: write custom: and the" in refused
    # No format writes its total, and its colours would follow its text: it takes neither.
    for key, value in (("total", "count"), ("total", "sum"), ("tone", "signed"), ("tones", {})):
        custom = [{"field": "minutes", "format": "custom:length", key: value}]
        refused = grid(columns=custom, rows=[])
        assert f"the column 'minutes' is custom:, and takes no {key}" in refused
        assert "such as duration or currency:EUR" in refused
    # A format the check doesn't know names it.
    refused = grid(columns=[{"field": "minutes", "format": "minutes"}], rows=[])
    assert "or custom: and the field that holds the text to show" in refused


def test_a_grid_groups_its_rows_by_a_field_no_column_shows() -> None:
    columns = [{"field": "line"}, {"field": "amount", "format": "currency:EUR", "total": "sum"}]
    rows = [
        {"section": "Income", "line": "Salary", "amount": 3000},
        {"section": "Living costs", "line": "Essentials", "amount": None},
        {"section": "Living costs", "line": "Rent", "amount": 900, "indent": 1},
        {"section": "Living costs", "line": "Tea", "amount": 12, "indent": 2},
        {"section": None, "line": "Gift", "amount": 50, "indent": 0},
        {"line": "Refund", "amount": 20, "indent": None},
    ]

    def grid(**changes: Any) -> str:
        value = {"columns": columns, "rows": rows, "group_by": "section", **changes}
        return found(grid_html(value))

    # The group field needs no column, and a row with none, or null, is of no group.
    assert grid() == ""
    assert grid(rows=[]) == ""
    assert grid(group_by=None) != ""
    assert "the grid groups its rows by 'part', which no row has" in grid(group_by="part")
    assert "group_by is the field of its rows that names their group" in grid(group_by=["a"])
    assert "not 'a b'" in grid(group_by="a b")
    wrong = grid(columns=[*columns, {"field": "section"}])
    assert "the grid groups its rows by 'section' and shows it as a column too" in wrong
    # A group's title is text.
    assert "the row 1 has 2026 in section, the field the grid groups by" in grid(
        rows=[{"section": 2026}]
    )
    assert "give the title of its group as text" in grid(rows=[{"section": True}])
    # An indent is 0, 1 or 2, in a grouped grid only, which keeps the field for it.
    for indent in (3, -1, True, 1.0, "1"):
        wrong = grid(rows=[{"section": "Income", "indent": indent}])
        assert f"the row 1 has the indent {indent!r}: give 1 or 2" in wrong
    assert 'a grouped grid keeps "indent"' in grid(group_by="indent")
    assert 'a grouped grid keeps "indent"' in grid(columns=[*columns, {"field": "indent"}])
    ungrouped = found(grid_html({"columns": columns, "rows": [{"line": "Rent", "indent": 1}]}))
    assert "the row 1 of a grid has an indent, which only a grid with group_by takes" in ungrouped
    # A grid that groups nothing keeps a column of indents it had.
    shown = [{"field": "indent", "format": "integer"}]
    assert found(grid_html({"columns": shown, "rows": [{"indent": 4}]})) == ""


FILMS = [
    {"title": "Chinatown", "stars": 4},
    {"title": "Carnage", "stars": None},
]
MARK = {"call": "mark", "label": "Seen", "icon": "check", "args": {"title": "title"}}
REMOVE = {"call": "remove", "label": "Remove", "icon": "trash", "args": {"title": "title"}}


def films_grid(*actions: dict[str, Any], rows: list[dict[str, Any]] = FILMS) -> str:
    """A grid of films whose rows call these actions."""
    columns = [{"field": "title"}, {"field": "stars", "format": "integer"}]
    return grid_html({"columns": columns, "rows": rows, "actions": list(actions)})


def test_a_grid_s_rows_call_the_actions_the_role_may_call() -> None:
    entries = [{**MARK, "when": "to_see"}, REMOVE]
    rows = [{**row, "to_see": not row["stars"]} for row in FILMS]
    body, _ = parse(films_grid(*entries, rows=rows))
    # Each action the role may call is one of the screen's tools, as a form's action is.
    owner = finish({"arguments": {}, "body": body}, MANIFEST, "owner", "till")
    assert owner["tools"]["mark"] == {
        "kind": "action",
        "input": MANIFEST["actions"][4]["input_schema"],
        "result": None,
    }
    assert owner["tools"]["remove"]["kind"] == "action"
    # The screen draws each action's icon, and the button that opens a row's other actions.
    assert {"check", "trash", "ellipsis"} <= set(owner["icons"])
    assert owner["icons"]["ellipsis"] == icons.drawings()["ellipsis"]
    # One the role may not call is left out of its screen, not refused: the call is held to
    # the role anyway.
    staff = finish({"arguments": {}, "body": body}, MANIFEST, "staff", "till")
    assert set(staff["tools"]) == {"till", "mark"}
    assert {"check", "trash", "ellipsis"} & set(staff["icons"]) == {"check"}
    # The fields the actions read need no column: the rows may hold them.
    assert found(films_grid(*entries, rows=rows), "owner") == ""
    seen = [{"title": "Chinatown", "day": "2026-11-09"}]
    assert "the field 'day', which no column shows" in found(films_grid(MARK, rows=seen))
    assert found(films_grid({**MARK, "args": {"title": "title", "on": "day"}}, rows=seen)) == ""
    assert found(films_grid(MARK, rows=[{"title": "Up", "seen": True}])) == (
        "the row 1 of a grid has the field 'seen', which no column shows or names: add a column "
        "for it, name it in a column's link, detail, custom: format or edit's args, or in an "
        "action's args or when, or leave it out of the rows."
    )


@pytest.mark.parametrize(
    ("entry", "wanted"),
    [
        ({**MARK, "call": "nope"}, "the app has no action nope. This role may call attach, "),
        ({**MARK, "call": "stock"}, "stock is a query, and what a click calls shows nobody"),
        ({**MARK, "call": "history"}, "history is one of the built-ins every app gives an agent"),
        ({**MARK, "call": "takings"}, 'takings is a view: open it with "view": "takings".'),
        ({**MARK, "call": "attach"}, "attach's argument poster is a file the person uploads"),
        ({**MARK, "args": {}}, "mark needs title: give each in args, from the field of the row"),
        ({**MARK, "args": {"title": "title", "colour": "title"}}, "args gives colour, which mark"),
        ({**MARK, "call": "a-b"}, "or the view it opens, such as mark_paid, not 'a-b'"),
        ({"call": "mark", "args": {"title": "title"}}, 'each of a grid\'s actions is {"call"'),
        ({**MARK, "label": " "}, "the grid's action mark needs a label: the words of its"),
        ({**MARK, "label": "x" * 41}, "has a label of 41 characters: keep to 40"),
        ({**MARK, "icon": "chek"}, "the icon 'chek', which isn't one of Cliquet's icons. Did"),
        ({**MARK, "icon": ["check"]}, "the icon \"['check']\", which isn't one of Cliquet's"),
        ({**MARK, "icon": {"name": "check"}}, "which isn't one of Cliquet's icons. Find one"),
        ({**MARK, "icon": 1}, "the icon '1', which isn't one of Cliquet's icons. Find one"),
        ({**MARK, "args": {"title": 3}}, "map each argument of mark to the field of the row"),
        ({**MARK, "args": ["title"]}, "map each argument of mark to the field of the row"),
        ({**MARK, "when": "to see"}, "has the when 'to see': give the field of the rows"),
        ({**MARK, "colour": "red"}, 'optional "icon", "when" and "confirm", and nothing else'),
        ({**MARK, "confirm": " "}, "has the confirm ' ': give the question it asks before it"),
        ({**MARK, "confirm": True}, "has the confirm True: give the question it asks before"),
        ({**MARK, "confirm": "?" * 201}, "asks a question of 201 characters: keep to 200"),
        ({"label": "Seen"}, "needs call, the action it calls, or view, the view it opens, and"),
    ],
)
def test_the_check_reads_a_grid_s_action_as_it_reads_a_form_s(
    entry: dict[str, Any], wanted: str
) -> None:
    assert wanted in found(films_grid(entry), "owner")


def test_a_grid_s_row_opens_a_view_with_its_fields() -> None:
    receipt = {"view": "till", "label": "Open", "icon": "file-text", "args": {"receipt": "title"}}
    takings = {"view": "takings", "label": "Takings", "icon": "coins"}
    body, _ = parse(films_grid(receipt, takings))
    # Each view the role may open is one of the screen's tools, as a link's view is.
    staff = finish({"arguments": {}, "body": body}, MANIFEST, "staff", "till")
    assert staff["tools"]["till"] == {"kind": "view", "input": MANIFEST["views"][0]["input_schema"]}
    assert "takings" not in staff["tools"]
    assert {"file-text", "coins", "ellipsis"} & set(staff["icons"]) == {"file-text"}
    owner = finish({"arguments": {}, "body": body}, MANIFEST, "owner", "till")
    assert owner["tools"]["takings"]["kind"] == "view"
    assert {"file-text", "coins", "ellipsis"} <= set(owner["icons"])
    # The check reads it as it reads a data-view form.
    for entry, wanted in [
        ({**receipt, "view": "record"}, 'record is an action: call it with "call": "record".'),
        ({**receipt, "view": "stock"}, "the app has no view stock. Its views are takings and"),
        ({**receipt, "args": {"colour": "title"}}, "args gives colour, which till doesn't take"),
        ({**receipt, "call": "mark"}, "needs call, the action it calls, or view, the view it"),
        ({**receipt, "confirm": "Open?"}, "opens a view, which changes nothing: only an action"),
        ({**receipt, "args": {"receipt": "stars"}}, "the row 1 has 4 in stars, which till can"),
        # A view opens for one row: it takes no list of the rows selected.
        ({**receipt, "args": {"lines": "title"}}, "till takes lines as a list, which a grid "),
    ]:
        assert wanted in found(films_grid(entry)), entry


def test_a_grid_has_a_few_actions_each_with_its_own_label() -> None:
    eight = [{**MARK, "label": f"Seen {n}"} for n in range(8)]
    assert found(films_grid(*eight)) == ""
    # One may ask a question before it calls.
    assert found(films_grid({**REMOVE, "confirm": "Remove this film?"}), "owner") == ""
    assert "a grid's actions are a list of at most 8" in found(films_grid(*eight, MARK))
    assert "two of the grid's row actions read 'Seen'" in found(films_grid(MARK, MARK))
    # An inbox's handler is nobody's to call: a row can't call it either.
    inbox = {**MANIFEST, "inbox": [{"name": "ticket", "handler": "remove", "add": [], "roles": []}]}
    body, _ = parse(films_grid(REMOVE))
    problems, called = check(body, {}, inbox, "owner", "till")
    assert problems == [
        "the grid's action 'Remove': the app has no action remove. This role may call attach, "
        "count, find, mark, mark_all, price, rate and record."
    ]
    assert "remove" not in called


def test_each_row_gives_its_actions_values_they_take() -> None:
    def entry(**args: str) -> dict[str, Any]:
        return {**MARK, "args": {"title": "title", **args}}

    def row(**fields: Any) -> list[dict[str, Any]]:
        return [{"title": "Chinatown"}, {"title": "Carnage", **fields}]

    # Each row's values fit the argument's type, as the call's checks would take them.
    fits = [
        ("state", "to_see"),
        ("stars", 4),
        ("stars", 4.0),
        ("on", "2026-11-09"),
        ("again", True),
        ("weight", 2),
        ("tags", ["drama", "noir"]),
    ]
    for argument, value in fits:
        assert found(films_grid(entry(**{argument: "x"}), rows=row(x=value))) == "", argument
    # A row that doesn't refuses the screen, naming the row, the field and what it takes.
    wrong = found(films_grid(entry(state="x"), rows=row(x="later")))
    assert wrong == (
        "the grid's action 'Seen': the row 2 has \"later\" in x, which mark can't take as state: "
        'it takes {"default": "seen", "enum": ["to_see", "seen"], "type": "string"}.'
    )
    for argument, value in [
        ("stars", "four"),
        ("stars", 4.5),
        ("on", "9 Nov"),
        ("again", "maybe"),
        ("tags", ["noir", 3]),
    ]:
        wrong = found(films_grid(entry(**{argument: "x"}), rows=row(x=value)))
        assert f"the row 2 has {json.dumps(value)} in x, which mark can't take as {argument}" in (
            wrong
        )
    wrong = found(films_grid(MARK, rows=[{"title": "Up"}, {"title": 1974}]))
    assert "the row 2 has 1974 in title, which mark can't take as title: it takes" in wrong
    # A row without a value leaves an optional argument out, so its default applies, and has
    # none to give a required one.
    assert found(films_grid(entry(stars="x"), rows=row(x=None))) == ""
    assert found(films_grid(entry(stars="x"), rows=row())) == ""
    missing = found(films_grid(entry(), rows=[{"title": None}]))
    assert missing == (
        "the grid's action 'Seen': the row 1 has no title, which mark needs as title. Give every "
        "row a value, or hide the action where it has none with when."
    )
    # A row's values are read only where its action shows: when it is true.
    hidden = {**entry(), "when": "to_see"}
    assert found(films_grid(hidden, rows=[{"title": None, "to_see": False}])) == ""
    assert found(films_grid(hidden, rows=[{"title": None}])) == ""
    assert "the row 1 has no title" in found(films_grid(hidden, rows=[{"to_see": True}]))
    # The field when names is true, false or null.
    for value in ("yes", 1, ["x"]):
        wrong = found(films_grid(hidden, rows=[{"title": "Up", "to_see": value}]))
        assert wrong == (
            f"the row 1 has {json.dumps(value)} in to_see, which says where an action of the "
            "grid shows: give true, false or null."
        )
    # The rows are the same for every role: a field only an action it can't call reads is
    # still the rows' to hold.
    assert found(films_grid({**REMOVE, "when": "to_see"}), "staff") == ""


# A bulk action: it takes the title of each film the person selects, as one list.
MARK_ALL = {"call": "mark_all", "label": "Seen", "icon": "check", "args": {"titles": "title"}}


def test_a_grid_s_bulk_action_calls_once_with_the_selected_rows_values() -> None:
    def screen(*entries: dict[str, Any], role: str = "owner") -> dict[str, Any]:
        """The screen of a grid of films with these actions, as `role` gets it."""
        body, _ = parse(films_grid(*entries))
        return finish({"arguments": {}, "body": body}, MANIFEST, role, "till")

    # An entry whose one argument is a list is one of the screen's tools, as a row's is.
    owner = screen({**MARK_ALL, "confirm": "Mark these films seen?"}, REMOVE)
    assert owner["tools"]["mark_all"] == {
        "kind": "action",
        "input": MANIFEST["actions"][-1]["input_schema"],
        "result": None,
    }
    # It isn't one of a row's: one row action draws no ⋯ button, and nor does a bar of three
    # bulk actions. Past three, the bar's others wait behind one.
    assert {"check", "trash"} <= set(owner["icons"]) and "ellipsis" not in owner["icons"]
    three = [{**MARK_ALL, "label": f"Seen {n}"} for n in range(3)]
    assert "ellipsis" not in screen(*three, MARK)["icons"]
    assert "ellipsis" in screen(*three, {**MARK_ALL, "label": "Seen 3"})["icons"]
    # A role that may not call it doesn't get it, and isn't refused.
    staff = screen(MARK_ALL, role="staff")
    assert "mark_all" not in staff["tools"] and "check" not in staff["icons"]
    # An optional list, | None, is one too, and its field needs no column.
    tag_all = {
        "name": "tag_all",
        "roles": ["owner"],
        "input_schema": arguments_schema(tags=(list[str] | None, None)),
        "output_schema": None,
    }
    tagging = {**MANIFEST, "actions": [*MANIFEST["actions"], tag_all]}
    tags = {**MARK_ALL, "call": "tag_all", "args": {"tags": "key"}}
    body, _ = parse(films_grid(tags, rows=[{"title": "Up", "key": "up"}]))
    problems, called = check(body, {}, tagging, "owner", "till")
    assert problems == [] and "tag_all" in called


def test_the_check_reads_a_bulk_action_s_list_and_each_row_s_value() -> None:
    # Nothing gives another required argument: the list is all a bulk action takes.
    wrong = found(films_grid({**MARK_ALL, "call": "mark", "args": {"tags": "title"}}), "owner")
    assert wrong == (
        "the grid's action 'Seen': mark needs title beside tags, the list of the rows "
        "selected, and nothing gives it: a bulk action takes only that list. Give title a "
        "default, or call an action that takes the list alone."
    )
    # A list beside another argument is a row's own list, as before.
    tags = {**MARK, "args": {"title": "title", "tags": "tags"}}
    assert found(films_grid(tags, rows=[{"title": "Up", "tags": ["drama"]}]), "owner") == ""
    # A view opens for one row.
    lines = {"view": "till", "label": "Open", "args": {"lines": "title"}}
    assert "till takes lines as a list, which a grid gives from the rows the person" in found(
        films_grid(lines)
    )
    # Each row's value fits the list's items, where the entry's when is true.
    wrong = found(films_grid(MARK_ALL, rows=[{"title": "Up"}, {"title": 1974}]), "owner")
    assert wrong == (
        "the grid's action 'Seen': the row 2 has 1974 in title, which mark_all can't take as an "
        'item of titles: it takes {"type": "string"}.'
    )
    missing = found(films_grid(MARK_ALL, rows=[{"title": None}]), "owner")
    assert missing == (
        "the grid's action 'Seen': the row 1 has no title, which mark_all takes in its list "
        "titles. Give every row a value, or leave the row out of the action with when."
    )
    hidden = {**MARK_ALL, "when": "to_see"}
    rows = [{"title": 1974, "to_see": False}, {"title": None, "to_see": None}]
    assert found(films_grid(hidden, rows=rows), "owner") == ""
    # Its label is its own among the bar's, for every role, and may be a row action's: they
    # sit apart, under other names.
    assert found(films_grid(MARK, MARK_ALL), "owner") == ""
    for role in ("owner", "staff"):
        wanted = "two of the grid's bulk actions read 'Seen'"
        assert wanted in found(films_grid(MARK_ALL, {**MARK_ALL, "icon": "x"}), role)
    # The role it is hidden from isn't held to its rows.
    assert found(films_grid(MARK_ALL, rows=[{"title": 1974}]), "staff") == ""


# A column that changes a film's state, which mark takes as a Literal, and the films.
STATE = {"call": "mark", "arg": "state", "args": {"title": "title"}}
STATES = [{"title": "Chinatown", "state": "seen"}, {"title": "Carnage", "state": "to_see"}]
RATE = {"call": "rate", "arg": "stars", "args": {"title": "title"}}


def edit_grid(
    edit: object, rows: list[dict[str, Any]] = STATES, field: str = "state", **column: Any
) -> str:
    """A grid of films whose column `field` changes its value through `edit`."""
    columns = [{"field": "title"}, {"field": field, "edit": edit, **column}]
    return grid_html({"columns": columns, "rows": rows})


def test_a_grid_s_column_edits_a_choice_or_a_yes_no_the_role_may_call() -> None:
    columns = [
        {"field": "title"},
        {"field": "state", "edit": STATE},
        {"field": "again", "edit": {"call": "mark", "arg": "again", "args": {"title": "title"}}},
        {"field": "shelf", "edit": {"call": "mark", "arg": "shelf", "args": {"title": "id"}}},
        {"field": "stars", "format": "integer", "edit": RATE},
    ]
    rows = [
        {"title": "Chinatown", "id": "Chinatown", "state": "seen", "again": True, "shelf": "top"},
        # An optional choice may hold null, as its argument takes it.
        {"title": "Carnage", "id": "Carnage", "state": "to_see", "again": False, "shelf": None},
    ]
    html = grid_html({"columns": columns, "rows": [{**row, "stars": 4} for row in rows]})
    assert found(html, "owner") == found(html, "staff") == ""
    body, _ = parse(html)
    # The action is one of the screen's tools, so the renderer reads the choices from its own
    # type; its button's chevron and the check of the current value are drawn.
    owner = finish({"arguments": {}, "body": body}, MANIFEST, "owner", "till")
    assert owner["tools"]["mark"] == {
        "kind": "action",
        "input": MANIFEST["actions"][4]["input_schema"],
        "result": None,
    }
    assert owner["tools"]["rate"]["input"] == MANIFEST["actions"][7]["input_schema"]
    assert {"chevron-down", "check"} <= set(owner["icons"])
    # One the role may not call leaves its cells plain, not refused: the call is held to the
    # role anyway.
    staff = finish({"arguments": {}, "body": body}, MANIFEST, "staff", "till")
    assert set(staff["tools"]) == {"till", "mark"}
    # A yes/no alone is a checkbox, with no icon.
    body, _ = parse(edit_grid(columns[2]["edit"], [{"title": "Up", "again": False}], "again"))
    alone = finish({"arguments": {}, "body": body}, MANIFEST, "owner", "till")
    assert "mark" in alone["tools"] and not {"chevron-down", "check"} & set(alone["icons"])


@pytest.mark.parametrize(
    ("edit", "wanted"),
    [
        (
            {**STATE, "arg": "colour"},
            "the grid's column 'state': its edit's arg is colour, which mark doesn't take. It "
            "takes again, on, shelf, ",
        ),
        (
            {"call": "mark", "arg": "title"},
            'the grid\'s column \'state\': mark takes title as {"type": "string"}, and an edit in '
            "a cell takes a choice, a Literal or an enum, or a yes/no, a bool. Change other "
            "values through a view's form.",
        ),
        ({**STATE, "arg": "weight"}, 'mark takes weight as {"default": 1.0, "type": "number"}'),
        ({**STATE, "arg": "stars"}, 'mark takes stars as {"anyOf": [{"type": "integer"}'),
        ({**STATE, "arg": "on"}, 'mark takes on as {"anyOf": [{"format": "date", "type"'),
        ({**STATE, "arg": "tags"}, "mark takes tags as"),
        ({"call": "mark", "arg": "state"}, "mark needs title: give each in args, from the field"),
        ({**STATE, "args": {"title": "title", "x": "title"}}, "args gives x, which mark doesn't"),
        ({"call": "attach", "arg": "title"}, "attach's argument poster is a file the person"),
        ({**STATE, "call": "nope"}, "the grid's column 'state': the app has no action nope."),
        ({**STATE, "call": "takings"}, "takings is a view, and an edit calls an action."),
        ({**STATE, "call": "stock"}, "stock is a query, and what a click calls shows nobody"),
        ("mark", "the column 'state' has the edit \"mark\": give the action that changes"),
        ({"call": "mark"}, 'the column \'state\' has the edit {"call": "mark"}: give'),
        ({**STATE, "label": "Pour"}, "give the action that changes its value, the argument"),
        ({**STATE, "arg": "a b"}, "give the action that changes its value, the argument"),
        ({**STATE, "args": ["title"]}, "has an edit whose args are ['title']: map each other"),
        ({**STATE, "args": {"title": "title", "state": "state"}}, "gives state in its edit's args"),
    ],
)
def test_the_check_reads_a_column_s_edit_as_it_reads_a_row_s_action(
    edit: object, wanted: str
) -> None:
    assert wanted in found(edit_grid(edit), "owner")


def test_an_edit_s_cell_is_its_control_and_shows_its_value() -> None:
    with_link = edit_grid(STATE, link="page")
    assert "the column 'state' has an edit and a link: its cell is the control" in found(with_link)
    custom = edit_grid(STATE, format="custom:label")
    assert "the column 'state' has an edit and a custom: format" in found(custom)
    # It may colour its values, show a detail under its control, and be the first column.
    rows = [{**row, "when": "Monday"} for row in STATES]
    assert found(edit_grid(STATE, rows, tones={"seen": "success"}, detail="when")) == ""
    first = grid_html({"columns": [{"field": "state", "edit": STATE}], "rows": STATES})
    assert found(first) == ""


def test_each_row_gives_its_edit_a_value_it_takes() -> None:
    def rows(**fields: Any) -> list[dict[str, Any]]:
        return [STATES[0], {**STATES[1], **fields}]

    # The cell's value fits the argument, as the call would take it.
    wrong = found(edit_grid(STATE, rows(state="later")))
    assert wrong == (
        "the grid's column 'state': the row 2 has \"later\" in state, which mark can't take as "
        'state: it takes {"default": "seen", "enum": ["to_see", "seen"], "type": "string"}.'
    )
    # Null only where the argument takes it: an optional choice.
    assert "the row 2 has null in state, which mark can't take as state" in found(
        edit_grid(STATE, rows(state=None))
    )
    shelf = {**STATE, "arg": "shelf"}
    shelved = [{"title": "Chinatown", "shelf": "top"}, {"title": "Carnage", "shelf": None}]
    assert found(edit_grid(shelf, shelved, "shelf")) == ""
    assert found(edit_grid(shelf, [{"title": "Up"}], "shelf")) == ""
    wrong = found(edit_grid(shelf, [{"title": "Up", "shelf": "middle"}], "shelf"))
    assert 'the row 1 has "middle" in shelf, which mark can\'t take as shelf: it takes ' in wrong
    # A yes/no is true or false, as its checkbox shows it, and null only where it may be.
    again = {**STATE, "arg": "again"}
    for value in ("yes", 1, None):
        wrong = found(edit_grid(again, [{"title": "Up", "again": value}], "again"))
        assert f"the row 1 has {json.dumps(value)} in again, which mark can't take as again" in (
            wrong
        )
    assert found(edit_grid(again, [{"title": "Up", "again": True}], "again")) == ""
    # A choice of whole numbers holds them.
    stars = [{"title": "Up", "stars": 4}]
    assert found(edit_grid(RATE, stars, "stars", format="integer"), "owner") == ""
    wrong = found(
        edit_grid(RATE, [{"title": "Up", "stars": 6}], "stars", format="integer"), "owner"
    )
    assert "the row 1 has 6 in stars, which rate can't take as stars" in wrong
    # Its args fit theirs, and give each required one.
    wrong = found(edit_grid(STATE, rows(title=1974)))
    assert "the grid's column 'state': the row 2 has 1974 in title, which mark can't take" in wrong
    assert found(edit_grid(STATE, rows(title=None))) == (
        "the grid's column 'state': the row 2 has no title, which mark needs as title. Give "
        "every row a value."
    )
    # The fields its args name need no column.
    renamed = {**STATE, "args": {"title": "id"}}
    assert found(edit_grid(renamed, [{"title": "Up", "id": "up", "state": "seen"}])) == ""


# Values a view may send, and the types an action may take them as.
LAX_VALUES = [
    1,
    0,
    10**400,
    1.0,
    1.5,
    -2,
    3600,
    True,
    False,
    None,
    "1",
    "1.5",
    " 2 ",
    "true",
    "yes",
    "nope",
    "a",
    "c",
    "2026-11-09",
    "2026-11-09T10:00",
    "2026-11-09T00:00:00",
    "2026-11-09T10:00:00Z",
    "2026-13-01",
    "PT1H",
    ["a"],
    [1],
    ["a", 1],
    [],
    {"a": 1},
    {"a": "1"},
    {"b": "x"},
    {},
]


class Rated(BaseModel):
    a: int
    b: Literal["x", "y"] = "x"


class Folder(BaseModel):
    """A model that holds itself: its schema refers to itself."""

    size: int
    folders: list[Folder] = []


LAX_TYPES: list[Any] = [
    int,
    float,
    str,
    bool,
    date,
    datetime,
    timedelta,
    Literal["a", "b"],
    Literal[1, 2],
    int | None,
    date | None,
    list[str],
    list[int],
    Rated,
    list[Rated],
    dict[str, int],
]


@pytest.mark.parametrize("kind", LAX_TYPES, ids=str)
def test_a_value_fits_a_schema_as_pydantic_takes_it(kind: Any) -> None:
    adapter = TypeAdapter(kind)
    schema = adapter.json_schema()
    for value in LAX_VALUES:
        try:
            adapter.validate_python(value)
        except ValidationError:
            # It may pass what pydantic refuses, such as numbers for a date, never the reverse.
            continue
        assert fits(value, schema), (schema, value)


def test_a_value_that_doesn_t_fit_its_schema_is_refused() -> None:
    refused = {
        int: ["one", "1.5", 1.5, None, [1]],
        float: ["x", None],
        str: [1, True, None, ["a"]],
        bool: ["maybe", 2, None],
        date: ["9 Nov", "2026-13-01", "2026-11-09T10:00"],
        Literal["a", "b"]: ["c", 1, None],
        int | None: ["x"],
        list[str]: ["a", ["a", 1]],
        Rated: [{}, {"a": "x"}, {"a": 1, "b": "z"}, "a"],
        dict[str, int]: [{"a": "x"}],
    }
    for kind, values in refused.items():
        adapter = TypeAdapter(kind)
        for value in values:
            with pytest.raises(ValidationError):
                adapter.validate_python(value)
            assert not fits(value, adapter.json_schema()), (kind, value)
    # What it doesn't read, it takes: a schema a sandbox made up refers nowhere, or to itself.
    assert fits("x", {"$ref": "#/$defs/Nowhere"})
    endless = {"$ref": "#/$defs/A", "$defs": {"A": {"$ref": "#/$defs/A"}}}
    assert fits("x", endless)
    assert fits(1, {"type": "string", "format": "duration"})


def test_a_schema_that_isn_t_one_names_no_argument() -> None:
    # The server checks a screen by the manifest that a sandbox answered.
    form = '<form data-call="mark"><button>Seen</button></form>'
    grid = films_grid({"call": "mark", "label": "Seen"})
    link = '<a data-view data-args=\'{"receipt": "1"}\'>Again</a>'
    body, _ = parse(form + grid + link)
    for schema in (3, [], {"properties": 3}, {"properties": ["title"], "required": 3}):
        mark = {"name": "mark", "roles": None, "input_schema": schema, "output_schema": None}
        till = {"name": "till", "roles": None, "input_schema": schema}
        manifest = {**MANIFEST, "actions": [mark], "views": [till]}
        problems, _ = check(body, {}, manifest, "staff", "till")
        gives = "data-args gives receipt, which till doesn't take. It takes no arguments."
        assert problems == [f'data-view="": {gives}'], schema


def test_a_schema_that_refers_to_itself_is_read_once() -> None:
    # Each of the three branches leads back to all three: following them all takes minutes.
    again = {"$ref": "#/$defs/A"}
    with quick():
        assert fits(1, {**again, "$defs": {"A": {"anyOf": [again, again, again]}}})
    # A value that holds others of its own type is still read at every depth.
    schema = TypeAdapter(Folder).json_schema()
    assert fits({"size": 1, "folders": [{"size": 2, "folders": [{"size": 3}]}]}, schema)
    assert not fits({"size": 1, "folders": [{"size": 2, "folders": [{"size": "x"}]}]}, schema)


def test_a_format_belongs_to_the_axis_it_describes() -> None:
    def chart(kind: str = "bar", **changes: Any) -> str:
        value = {"kind": kind, "labels": ["Jun", "Jul"], **changes}
        value["series"] = [{"name": "Spent", "values": [1, 2]}]
        if kind == "scatter":
            del value["labels"]
            value["series"] = [{"name": "Spent", "points": [{"x": 1, "y": 2}]}]
        return found(f"<div data-chart='{json.dumps(value)}'></div>")

    assert chart(y={"format": "percent"}) == ""
    assert chart(y1={"title": "Spent", "format": "currency:EUR", "max": 10}) == ""
    assert chart("donut", format="currency:EUR") == ""
    assert chart("donut", format="currency:EUR:1.0-0") == ""
    assert chart(y1={"format": "percent:1.1-1"}) == ""
    assert "whose digits aren't readable" in chart("donut", format="currency:EUR:1.2-0")
    assert "the y axis has the format 'number:1-2', whose digits" in chart(
        y={"format": "number:1-2"}
    )
    assert "the donut has the format 'euros'" in chart("donut", format="euros")
    wrong = chart(format="percent")
    assert "the chart has a format at the top, which only a donut takes" in wrong
    assert 'as "y": {"format": "percent"}.' in wrong
    assert 'or "x": {"format": "integer"}.' in chart("scatter", format="integer")
    # At the top of a chart with labels, a label's format belongs to its x axis, which holds
    # them, and a scatter has no labels at all.
    wrong = chart(format="month:short")
    assert 'as "x": {"format": "month:short"}.' in wrong
    assert "a scatter's points are numbers" in chart("scatter", format="date:long")
    both = chart(y={"format": "percent"}, y1={"format": "percent"})
    assert "both y and y1, which are the same axis: give one" in both
    assert "a bar chart's y1 axis starts at zero" in chart(y1={"min": 1})
    assert "a scatter has one y axis: leave its y2 out" in chart("scatter", y2={})
    assert "a donut has no axes: leave its y2 out" in chart("donut", y2={})


def test_a_scatter_draws_points_each_with_its_own_x_and_y() -> None:
    def chart(**changes: Any) -> str:
        value = {
            "kind": "scatter",
            "x": {"title": "Units sold a month", "format": "integer"},
            "y": {"title": "Margin", "min": 0, "format": "percent"},
            "series": [
                {"name": "Green tea", "points": [{"x": 140, "y": 0.42, "label": "Sencha"}]},
                {"name": "Black tea", "points": [{"x": 90, "y": 0.3}], "tone": "neutral"},
            ],
            **changes,
        }
        return found(f"<div data-chart='{json.dumps(value)}'></div>")

    def series(**one: Any) -> list[dict[str, Any]]:
        return [{"name": "Green tea", "points": [{"x": 1, "y": 2}], **one}]

    assert chart() == ""
    assert chart(series=series(points=[])) == ""
    assert "a scatter has no labels" in chart(labels=["Jun"])
    assert "from 1 to 12 series" in chart(series=[])
    wrong = chart(series=[{"name": "Green tea", "values": [1, 2]}])
    assert "has values, and a scatter's series have points instead" in wrong
    assert "every series of a scatter is drawn as points" in chart(series=series(kind="line"))
    assert "in the formats of its axes" in chart(series=series(format="percent"))
    assert "takes name, points and tone, not axis" in chart(series=series(axis="y2"))
    assert "takes name, points and tone, not colour" in chart(series=series(colour="red"))
    assert "has no points" in chart(series=[{"name": "Green tea"}])
    assert "keeps its colour across the app" in chart(series=[{"points": []}])
    for point in [{"x": 1}, {"x": 1, "y": "2"}, {"x": 1, "y": True}, [1, 2]]:
        assert "x and y are finite numbers" in chart(series=series(points=[point])), point
    assert "x and y are finite numbers" in chart(
        series=series(points=[{"x": 1, "y": 2, "label": 3}])
    )
    assert "x and y are finite numbers" in chart(
        series=series(points=[{"x": 1, "y": 2, "size": 3}])
    )
    many = [{"x": n, "y": n} for n in range(600)]
    two = [{"name": "A", "points": many}, {"name": "B", "points": many}]
    assert "at most 1,000 points in all, and this one has 1,200" in chart(series=two)
    assert "have the same name" in chart(series=[*series(), *series()])
    assert "has the tone 'red'" in chart(series=series(tone="red"))


def test_a_chart_s_axes_take_a_title_and_a_span() -> None:
    def chart(kind: str = "line", **axes: Any) -> str:
        value: dict[str, Any] = {"kind": kind, "labels": ["Jun", "Jul"], **axes}
        value["series"] = [{"name": "Uptime", "values": [0.99, 0.995]}]
        if kind == "scatter":
            del value["labels"]
            value["series"] = [{"name": "Uptime", "points": [{"x": 1, "y": 0.99}]}]
        return found(f"<div data-chart='{json.dumps(value)}'></div>")

    assert chart(x={"title": "Month"}, y={"title": "Uptime", "min": 0.98, "max": 1}) == ""
    assert chart("bar", y={"min": -100, "max": 100}) == ""
    assert chart("bar", y={"min": 0}) == ""
    assert chart("scatter", x={"min": 0, "max": 10, "format": "currency:EUR"}) == ""
    assert "a donut has no axes" in chart("donut", y={"title": "Spent"})
    assert "a chart's y is its axis" in chart(y=[0, 1])
    assert "takes a title and a label's format: leave out its min" in chart(x={"min": 0})
    assert "takes a title and a label's format" in chart(x={"format": "integer", "min": 0})
    assert chart(y={"format": "integer"}) == ""
    assert "takes title, min, max and format, not colour" in chart(y={"colour": "red"})
    assert "takes title, min, max and format, not step" in chart("scatter", x={"step": 1})
    assert "the y axis's title is text" in chart(y={"title": 3})
    assert "min and max are finite numbers" in chart(y={"min": "0"})
    wrong = chart(y={"min": 1, "max": 0.5})
    assert "the y axis has a min of 1 and a max of 0.5: give a min below the max" in wrong
    assert "a min below the max" in chart("scatter", x={"min": 2, "max": 2})
    for kind in ("bar", "stacked-bar", "area"):
        wrong = chart(kind, y={"min": 0.9})
        assert f"a {kind} chart's y axis starts at zero" in wrong
        assert "or draw a line chart" in wrong
    assert "the x axis has the format 'euros'" in chart("scatter", x={"format": "euros"})


def test_a_chart_writes_its_labels_in_a_format() -> None:
    def chart(labels: list[str], **axes: Any) -> str:
        value: dict[str, Any] = {
            "kind": "bar",
            "labels": labels,
            "series": [{"name": "Spent", "values": [1] * len(labels)}],
            **axes,
        }
        return found(f"<div data-chart='{json.dumps(value)}'></div>")

    months = [str(month) for month in range(1, 13)]
    weekdays = [str(day) for day in range(1, 8)]
    days = ["2026-11-03", "2026-12-01"]
    # Each kind of label, and each style, takes the labels it reads. A bare name is short.
    for form in ("month", "month:short", "month:long"):
        assert chart(months, x={"title": "Month", "format": form}) == "", form
    for form in ("weekday", "weekday:short", "weekday:long"):
        assert chart(weekdays, x={"format": form}) == "", form
    for form in ("date", "date:short", "date:long"):
        assert chart(days, x={"format": form}) == "", form
    # A leading zero is the month it writes, and its number is in plain digits: another
    # script's, as Arabic-Indic ones, is refused.
    assert chart(["03", "04"], x={"format": "month:short"}) == ""
    assert "isn't a month" in chart(["\u0661\u0661"], x={"format": "month:short"})
    # Without a format of its own, a label reads as the view wrote it.
    assert chart(["Jun", "Jul"]) == ""
    # A label the format doesn't read is refused, naming the format and the label.
    wrong = chart(["Jun"], x={"format": "month:short"})
    assert "the label 'Jun' isn't a month" in wrong
    assert "the x axis's format is 'month:short'" in wrong
    assert "a whole number from 1 to 12, such as 11 for November" in wrong
    assert "the label '13' isn't a month" in chart(["1", "13"], x={"format": "month:short"})
    assert "the label '0' isn't a month" in chart(["0"], x={"format": "month:long"})
    assert "the label '8' isn't a weekday" in chart(["1", "8"], x={"format": "weekday"})
    # A day the calendar has no 30th of isn't a date.
    wrong = chart(["2026-02-30"], x={"format": "date:short"})
    assert "the label '2026-02-30' isn't a date" in wrong
    assert "a date as YYYY-MM-DD, such as 2026-11-03" in wrong
    # The labels are checked before the series, so the format and the label are named.
    assert "isn't a month" in chart(["Jun"], series=[], x={"format": "month:short"})
    # A chart with labels has an x for its labels: a title, and their format.
    wrong = chart(["Jun"], x={"format": "integer"})
    assert "the x axis has the format 'integer'" in wrong
    assert "give the format of its labels, date, month or weekday" in wrong
    assert "leave out its min" in chart(["Jun"], x={"min": 0})
    assert "leave out its max" in chart(["Jun"], x={"max": 3})
    # A scatter's x holds numbers, and so does every y: a label's format isn't a number's.
    wrong = chart(["Jun"], y={"format": "weekday:long"})
    assert "the y axis holds numbers" in wrong
    assert "'weekday:long' is the format of a label" in wrong
    scatter = {
        "kind": "scatter",
        "x": {"title": "Units sold", "format": "month:short"},
        "series": [{"name": "Green tea", "points": [{"x": 1, "y": 2}]}],
    }
    wrong = found(f"<div data-chart='{json.dumps(scatter)}'></div>")
    assert "the x axis holds numbers" in wrong
    assert "'month:short' is the format of a label" in wrong


def test_a_grid_column_writes_its_dates_in_a_label_s_format() -> None:
    row = {"day": "2026-11-03"}

    def grid(columns: list[dict[str, Any]], rows: list[dict[str, Any]] | None = None) -> str:
        return found(grid_html({"columns": columns, "rows": [row] if rows is None else rows}))

    # Each of a label's formats is a date column: its cells are the dates they are.
    for form in ("date:short", "date:long", "month", "month:short", "month:long", "weekday"):
        assert grid([{"field": "day", "format": form}]) == "", form
    # A month column holds dates, so it sorts, filters and totals by them.
    assert grid([{"field": "day", "format": "month:short", "total": "max"}]) == ""
    assert "holds dates, and only a number column takes the total avg" in grid(
        [{"field": "day", "format": "weekday:long", "total": "avg"}]
    )
    assert "the column 'day' holds dates" in grid(
        [{"field": "day", "format": "weekday:long"}], [{"day": "Mon"}]
    )
    wrong = grid([{"field": "day", "format": "month:short"}], [{"day": "2026-02-30"}])
    assert "as YYYY-MM-DD" in wrong
    # A format that is neither a label's nor a number's is refused, with what fits.
    wrong = grid([{"field": "day", "format": "monthly"}])
    assert "the column 'day' has the format 'monthly'" in wrong
    assert "a label's format, such as date, month:short or weekday:long" in wrong


def test_a_wide_table_scrolls_with_its_rows_names_pinned() -> None:
    head = "<thead><tr><th></th>" + "<th>Jan</th>" * 6 + "</tr></thead>"
    row = "<tr><th>Food</th>" + "<td>1</td>" * 6 + "</tr>"
    table = f'<table class="small">{head}<tbody>{row}</tbody></table>'
    scrolls = '<div class="layout-scroll-x">{}</div>'
    # The scrolling box pins the first column by itself: the table needs no class for it.
    assert found(scrolls.format(table)) == ""
    # A long and wide table scrolls both ways, its header and its names pinned.
    assert found(f'<div class="layout-scroll layout-scroll-x">{table}</div>') == ""
    alone = found(table)
    assert "a table has 7 columns, and a phone shows 3" in alone
    assert '<div class="layout-scroll-x">' in alone
    assert "keep it to a name and one or two values" in alone
    unnamed = table.replace("<th>Food</th>", "<td>Food</td>")
    assert "start each row with a <th>" in found(scrolls.format(unnamed))
    # A colspan that isn't a number of columns spans one, as in a browser.
    for span in ("\u00b2", "9" * 5_000, "two", ""):
        assert found(f'<table><tr><th colspan="{span}">Food</th><td>1</td></tr></table>') == ""


VIEW_FORM = '<form data-view class="layout-row">{}</form>'


def test_an_icon_is_a_name_from_cliquet_s_set() -> None:
    clean = [
        '<button><span data-icon="plus"></span> Ajouter</button>',
        '<button class="icon ghost" aria-label="Close"><span data-icon="x"></span></button>',
        '<a class="button outline" data-view><span data-icon="refresh-cw"></span> Refresh</a>',
    ]
    assert found(VIEW_FORM.format("".join(clean))) == ""
    assert found('<h2><span data-icon="package"></span> Stock</h2>') == ""
    row = '<li><span data-icon="tag"></span>Tea</li>'
    assert found(f'<ul class="list">{row}</ul>') == ""
    assert "Did you mean plus" in found('<h2><span data-icon="plsu"></span> Add</h2>')
    assert "Find one with builder.find_icons(text)" in found('<span data-icon=""></span>')
    assert "must be empty" in found('<span data-icon="plus">+</span>')
    assert "data-icon on a span" in found('<i data-icon="plus"></i>')


def test_a_number_is_written_by_the_renderer_in_its_format() -> None:
    amount = '<p>Net <data value="{}" data-format="{}"></data></p>'
    for value in ("1295870", "-3.6", "1295870.00", "1E+6", "2e-3", ".5", "0"):
        assert found(amount.format(value, "currency:EUR:1.0-0")) == "", value
    for form in ("number", "integer", "percent", "duration", "currency:EUR", *SIGNED):
        assert found(f'<p>Up <data value="0.12" data-format="{form}"></data></p>') == "", form
    assert "duration takes no digits" in found(amount.format("5700", "duration:1.0-0"))
    for value in ("abc", "1,000", "1_000", " 1", "1 ", "nan", "inf", "-Infinity", "1e999", "0x1"):
        wrong = found(amount.format(value, "number"))
        assert f'<data value="{value}"> isn\'t a number the renderer can write' in wrong, value
        assert "such as 1295870 or -3.6" in wrong
    for value in ("", " ", "None"):
        empty = found(amount.format(value, "number"))
        assert "has no number" in empty and "with {% if %}" in empty
    assert "has no number" in found('<data data-format="number"></data>')
    missing = found('<data value="12"></data>')
    assert '<data value="12"> needs data-format' in missing and "currency:EUR:1.0-0" in missing
    assert "<data value=\"12\"> has the format 'euros'" in found(amount.format("12", "euros"))
    assert "holds numbers, and 'month' is the format of a label" in found(
        amount.format("12", "month")
    )
    unread = found(amount.format("12", "number:1.0-+0"))
    assert "whose digits aren't readable" in unread and "a + first to sign gains" in unread
    full = found('<data value="12" data-format="number">12</data>')
    assert '<data value="12"> must be empty: the renderer writes the number in it' in full
    nested = found('<data value="12" data-format="number"><span>12</span></data>')
    assert "must be empty" in nested
    # A screen's text, for tests and logs, holds the number a <data> shows.
    stat = ["p", {}, "At cost ", ["data", {"value": "199610", "data-format": "number"}]]
    assert text([stat]) == "At cost 199610"
    span = found('<span data-format="number">12</span>')
    assert "<span>: data-format isn't one of Cliquet's here" in span
    assert "data-format on a <data>" in span


@contextmanager
def quick() -> Generator[None]:
    """The server checks what a sandbox made up in a moment of its own time, not in seconds."""
    start = time.process_time()
    yield
    assert time.process_time() - start < 1


def test_a_screen_of_many_problems_tells_the_first_ones() -> None:
    # Each problem quotes its element, so a short screen could make the server write 100 MB.
    unknown = " ".join(f"x{number}" for number in range(1_000))
    told = found(f'<p id="{"i" * 10_000}" {unknown}>a</p>').split("\n")
    assert told[0] == f'<p id="{"i" * 197}...">: <p> doesn\'t take x0 on a screen.'
    assert len(told) == 201 and told[199].endswith("doesn't take x199 on a screen.")
    assert told[200] == "the screen has more problems than these 200: fix these first."
    told = found(f'<p class="{unknown}">a</p>').split("\n")
    assert len(told) == 201 and told[199].startswith("class 'x199' isn't one of")
    # The same mistake on every row is one problem: it leaves the others their place.
    rows = "<li style='color: red'>a</li>" * 300
    assert len(found(f'<ul class="list">{rows}</ul><p x0>a</p>').split("\n")) == 2
    # An element's name counts in the screen's text, as its attributes do.
    long, _ = check([["x" * 1_000_001, {}]], {}, MANIFEST, "staff", "till")
    assert long == ["the screen holds more than 1,000,000 characters: show less"]


def test_a_long_text_in_place_of_a_number_stays_quick_to_check() -> None:
    with quick():
        wrong = found(f'<data value="{"1" * 20_000}x" data-format="number"></data>')
    assert "isn't a number the renderer can write" in wrong


def test_a_long_text_in_place_of_an_icon_s_name_stays_quick_to_check() -> None:
    # The hint searches every icon for each word of the name.
    words = " ".join(f"word{number}" for number in range(2_000))
    with quick():
        wrong = found(f'<span data-icon="{words}"></span>')
    assert "isn't one of Cliquet's icons" in wrong


def test_a_grid_whose_action_reads_many_fields_stays_quick_to_check() -> None:
    # What an action reads is checked once for the grid, not once more for each row.
    args = {f"a{number}": f"f{number}" for number in range(10_000)}
    rows = [{"title": "Alien"}] * 5_000
    with quick():
        wrong = found(films_grid({"call": "mark", "label": "Seen", "args": args}, rows=rows))
    assert "which mark doesn't take" in wrong


def test_a_screen_of_wrong_icon_names_stays_quick_to_check() -> None:
    names = [f"{name}z" for name in list(icons.tags())[:40]]
    spans = "".join(f'<span data-icon="{name}"></span>' for name in names)
    problems = found(f"<p>{spans}{spans}</p>")
    assert problems.count("isn't one of Cliquet's icons") == 40
    assert problems.count("Did you mean") == 20


def test_an_icon_alone_in_a_button_or_a_link_needs_a_name() -> None:
    alone = found(VIEW_FORM.format('<button class="icon"><span data-icon="x"></span>'))
    assert "shows only an icon" in alone and 'aria-label="Close"' in alone
    link = found('<a class="button" data-view><span data-icon="refresh-cw"></span></a>')
    assert "shows only an icon" in link
    named = '<button aria-labelledby="t"><span data-icon="x"></span></button>'
    assert found(VIEW_FORM.format(named) + '<p id="t">Close</p>') == ""
    # A button with words of its own, or with no icon, has its name already.
    assert found(VIEW_FORM.format("<button>Go</button>")) == ""


def test_an_icon_named_by_a_value_is_checked_when_the_view_is_laid_out() -> None:
    template = '<h2><span data-icon="{{ icon }}"></span> {{ title }}</h2>'
    arguments = create_model("Nothing")
    laid = lay_out(Screen(template, icon="banana", title="Fruit"), "till", arguments)
    assert check(laid["body"], {}, MANIFEST, "staff", "till")[0] == []
    laid = lay_out(Screen(template, icon="bananna", title="Fruit"), "till", arguments)
    (problem,) = check(laid["body"], {}, MANIFEST, "staff", "till")[0]
    assert 'data-icon="bananna"' in problem and "banana" in problem


def test_a_screen_s_icons_are_drawn_from_cliquet_s_copy() -> None:
    body, _ = parse('<h2><span data-icon="plus"></span> Add</h2><p><span data-icon="x"></span></p>')
    # A sandbox may answer drawings of its own, and an <svg>: neither is ever drawn.
    made_up = {"arguments": {}, "body": body, "icons": {"plus": [["image", {"href": "x"}]]}}
    screen = finish(made_up, MANIFEST, "staff", "till")
    assert screen["icons"] == {"plus": icons.drawings()["plus"], "x": icons.drawings()["x"]}
    assert screen["icons"]["plus"] == [["path", {"d": "M5 12h14"}], ["path", {"d": "M12 5v14"}]]
    assert finish({"arguments": {}, "body": ["Hi"]}, MANIFEST, "staff", "till")["icons"] == {}
    svg = {"arguments": {}, "body": [["svg", {}, ["path", {"d": "M0 0"}]]]}
    with pytest.raises(AppError, match="<svg> isn't allowed: a screen draws no SVG of its own"):
        finish(svg, MANIFEST, "staff", "till")


def test_a_screen_with_a_grid_gets_the_icons_its_grids_draw() -> None:
    grid = grid_html({"columns": [{"field": "day"}], "rows": [{"day": "Monday"}]})
    body, _ = parse(f'<section><span data-icon="plus"></span>{grid}</section>')
    screen = finish({"arguments": {}, "body": body}, MANIFEST, "staff", "till")
    assert sorted(screen["icons"]) == ["funnel", "plus", "search", "x"]
    assert screen["icons"]["funnel"] == icons.drawings()["funnel"]
    # An action's icon may be None, as in "icon": "check" if ready else None.
    body, _ = parse(films_grid({**MARK, "icon": None}))
    plain = finish({"arguments": {}, "body": body}, MANIFEST, "staff", "till")
    assert sorted(plain["icons"]) == ["funnel", "search", "x"]
    # A screen without a grid gets only the icons it names.
    body, _ = parse('<p><span data-icon="plus"></span></p>')
    assert list(finish({"arguments": {}, "body": body}, MANIFEST, "staff", "till")["icons"]) == [
        "plus"
    ]


def test_the_renderer_page_holds_no_icon() -> None:
    page = views.renderer_html()
    # One drawing of Lucide's would be a path of its own: none is in the page.
    assert "m6 6 12 12" not in page and "M5 12h14" not in page
    # Lucide's drawings alone weigh 450 kB: the page stays well short of holding them.
    assert len(page) < 1_100_000
    assert '"icon_parts":{"path":["d","fill"]' in page


def test_every_drawing_is_made_of_what_the_renderer_builds() -> None:
    assert set(icons.drawings()) == set(icons.tags())
    for drawing in icons.drawings().values():
        for element, attributes in drawing:
            assert set(attributes) <= icons.DRAWN[element] | icons.SHARED
            assert attributes.get("fill", "currentColor") == "currentColor"


def test_tojson_refuses_what_a_browser_can_t_read() -> None:
    def written(value: object) -> dict[str, Any]:
        template = "<p data-tip='{{ value | tojson }}'>a</p>"
        return lay_out(Screen(template, value=value), "v", _NO_ARGUMENTS)

    for number in (float("nan"), Decimal("NaN"), Decimal("sNaN"), Decimal("-Infinity")):
        with pytest.raises(AppError, match="tojson can't write a number that isn't finite"):
            written(number)
    endless: list[Any] = []
    endless.append(endless)
    with pytest.raises(AppError, match="the value is nested too deep for tojson"):
        written(endless)


def test_a_raw_block_holds_no_value() -> None:
    from cliquet.screens import template_problems

    assert template_problems('<code {% raw %}title="{{ x }}"{% endraw %}>a</code>') == ()
    assert template_problems("<p class={{ x }}>{% raw %}{{ y }}{% endraw %}</p>")
    # However it treats the spaces around it, it ends where Jinja ends it.
    for begin in ("{% raw %}", "{%- raw -%}", "{%+ raw %}"):
        assert template_problems(f"<code {begin}title={{{{ x }}}}{{% endraw %}}>a</code>") == ()
        for end in ("{% endraw %}", "{%- endraw -%}", "{%+ endraw %}", "{% endraw +%}"):
            (problem,) = template_problems(f"{begin}a{end}<p {{{{ x }}}}>b</p>")
            assert "{{ x }} sits inside a tag, outside quotes" in problem, (begin, end)


def test_a_comment_or_a_sign_in_a_text_opens_no_tag() -> None:
    from cliquet.screens import template_problems

    assert template_problems("<!-- <p {{ x }}> or <{{ x }}> --><p>{{ x }}</p>") == ()
    assert template_problems("<p>1 < 2 and <3, {{ x }}</p>") == ()
    (problem,) = template_problems("<!-- a -->\n<p {{ x }}>b</p>")
    assert problem.startswith("line 2 of the template: {{ x }} sits inside a tag")


def test_a_screen_s_problems_come_in_the_order_of_its_elements() -> None:
    # Each element's as it is met, then those of its tabs, popovers, stats, ids and labels.
    html = (
        '<label for="q">Quantity</label><dl class="stats"><dt>Films</dt></dl>'
        '<p id="a" style="x" class="otline" data-variant="red">1</p><p id="a">2</p>'
        '<button popovertarget="m">More</button><div role="tablist"></div>'
        '<form data-view><svg></svg><input type="file" name="lines"></form>'
    )
    wanted = (
        "style isn't allowed",
        "Did you mean 'outline'?",
        "isn't a tone",
        "has no submit button",
        "<svg> isn't allowed",
        "an input of type 'file' isn't allowed",
        "holds only its tabs",
        "names no element with popover",
        "each number is a <div>",
        'id="a" is given to 2 elements',
        '<label for="q"> names no element',
        "has no label",
    )
    for problem, part in zip(found(html).split("\n"), wanted, strict=True):
        assert part in problem


def test_only_a_few_unknown_classes_get_a_hint() -> None:
    # A hint searches every class: a screen with thousands of mistakes stays quick to check.
    classes = " ".join(f"outlinx{number}" for number in range(40))
    problems = found(f'<p class="{classes}">a</p>')
    assert problems.count("Did you mean") == 20
    assert problems.count("isn't one of Cliquet's") == 40


def test_the_server_checks_what_a_sandbox_answered() -> None:
    def deep(depth: int) -> list[Any]:
        node: list[Any] = ["div", {}]
        for _ in range(depth):
            node = ["div", {}, node]
        return [node]

    with pytest.raises(AppError, match="nests more than"):
        finish({"arguments": {}, "body": deep(MAX_DEPTH + 5)}, MANIFEST, "staff", "till")
    wide = [["p", {}, "x"] for _ in range(MAX_NODES)]
    with pytest.raises(AppError, match="more than 20,000 parts"):
        finish({"arguments": {}, "body": wide}, MANIFEST, "staff", "till")
    with pytest.raises(AppError, match=r"isn't \[tag"):
        finish({"arguments": {}, "body": [["p", {"class": 1}]]}, MANIFEST, "staff", "till")
    with pytest.raises(AppError, match="onerror isn't allowed"):
        finish({"arguments": {}, "body": [["p", {"onerror": "x"}]]}, MANIFEST, "staff", "till")
    with pytest.raises(AppError, match="the screen isn't a JSON object"):
        finish(["Hello"], MANIFEST, "staff", "till")
    with pytest.raises(AppError, match="the screen's arguments aren't a JSON object"):
        finish({"arguments": [], "body": ["Hello"]}, MANIFEST, "staff", "till")
    # Only the body and the arguments are read: the rest is the server's own.
    made_up = {
        "arguments": {},
        "body": ["Hello"],
        "tools": {"price": {"kind": "action"}},
        "accent": "#ff0000",
        "language": "fr",
        "relay": {"x": {}},
        "transaction": {"id": "t-1"},
    }
    screen = finish(made_up, MANIFEST, "staff", "till")
    assert screen["tools"] == {
        "till": {"kind": "view", "input": MANIFEST["views"][0]["input_schema"]}
    }
    assert (screen["accent"], screen["relay"], screen["transaction"]) == (None, None, None)
    # The language is the manifest's, and English when it names none Cliquet knows.
    assert screen["language"] == "en"
    for named, language in [("fr", "fr"), ("de", "en"), (["fr"], "en")]:
        screen = finish(made_up, {**MANIFEST, "language": named}, "staff", "till")
        assert screen["language"] == language


# The classes a stylesheet styles: what follows a dot, outside a comment and a url(), which may
# hold a drawing whose address has dots of its own.
_STYLED = re.compile(r"\.([a-z][a-z0-9-]*)")
_NOT_RULES = re.compile(r"/\*.*?\*/|url\([^)]*\)", re.DOTALL)


def test_the_vocabulary_s_classes_are_the_ones_the_stylesheets_style() -> None:
    oat = vocabulary.oat_css()
    ours = views.cliquet_css()
    styled = set(_STYLED.findall(_NOT_RULES.sub("", oat + ours)))
    # The renderer's own classes start with `s-`, and a grid's cell takes a layout one.
    own = {name for name in styled if name.startswith(("s-", vocabulary.PREFIX))}
    assert styled - own == set(vocabulary.CLASSES)
    names = vocabulary.classes()
    assert {"card", "stats", "badge", "outline", "md:layout-cols-3", "layout-stack"} <= names
    assert not any(name.startswith(("lg:", "xl:", "2xl:")) for name in names)
    # Only the layout classes take a breakpoint.
    assert all(name.rpartition(":")[2].startswith("layout-") for name in names if ":" in name)
    # Each class's elements are ones a screen may use.
    places = [tags for tags, _ in vocabulary.CLASSES.values()]
    assert all(tags is None or tags <= set(vocabulary.ELEMENTS) for tags in places)
    # The fork's files are all in the page, but the builder's panels' upload.css, and only
    # Cliquet's script runs: no Oat script.
    folder = Path(vocabulary.__file__).parent / "renderer" / "oat"
    assert {path.stem for path in folder.glob("*.css")} == {*vocabulary.OAT_FILES, "upload"}
    assert "upload" not in vocabulary.OAT_FILES
    assert not list(folder.glob("*.js"))


def test_every_daisyui_class_the_examples_used_gets_a_hint() -> None:
    # The classes of daisyUI's that screens used before the fork, each refused with what to
    # write instead, never with a guess.
    used = [
        "btn",
        "btn-primary",
        "btn-outline",
        "btn-ghost",
        "btn-sm",
        "btn-square",
        "btn-circle",
        "btn-link",
        "join",
        "join-item",
        "card",
        "card-body",
        "card-title",
        "card-border",
        "stats",
        "stat",
        "stat-title",
        "stat-value",
        "stat-desc",
        "list",
        "list-row",
        "list-col-grow",
        "table",
        "table-sm",
        "table-xs",
        "table-pin-cols",
        "table-pin-rows",
        "tabs",
        "tabs-border",
        "tabs-box",
        "tabs-sm",
        "tab",
        "tab-active",
        "tab-content",
        "badge",
        "badge-soft",
        "badge-sm",
        "badge-ghost",
        "badge-primary",
        "badge-warning",
        "badge-success",
        "badge-info",
        "badge-error",
        "alert",
        "alert-soft",
        "alert-warning",
        "alert-success",
        "fieldset",
        "fieldset-legend",
        "input",
        "input-sm",
        "select",
        "select-sm",
        "checkbox",
        "toggle",
        "link",
        "link-hover",
        "link-primary",
        "text-primary",
        "text-warning",
        "text-success",
        "text-error",
        "text-base-content/60",
        "text-base-content/70",
        "steps",
        "step",
        "step-primary",
        "divider",
        "loading",
        "dropdown",
        "collapse",
        "tooltip",
        "kbd",
        "timeline",
        "menu",
        "breadcrumbs",
        "skeleton",
    ]
    for name in used:
        problem = vocabulary.class_problem(name)
        if name in vocabulary.CLASSES:
            continue
        assert problem is not None and "daisyUI's" in problem, name
        assert "Did you mean" not in problem, name


def test_a_tailwind_class_gets_a_hint_of_classes_that_exist() -> None:
    kinds = ("gap", "grid-cols", "space-x", "space-y", "col-span")
    numbered = [f"{kind}-{number}" for kind in kinds for number in range(17)]
    for name in (*vocabulary._TAILWIND, *numbered):
        problem = vocabulary.class_problem(name)
        assert problem is not None and "is Tailwind's" in problem, name
        assert set(re.findall(r"layout-[\w-]*\w", problem)) <= vocabulary.classes(), problem
    # A number Cliquet doesn't have gets the nearest it has.
    for name, use in {
        "gap-2": "layout-gap-2",
        "gap-5": "layout-gap-4",
        "gap-12": "layout-gap-6",
        "space-y-8": "layout-stack layout-gap-6",
        "grid-cols-1": "layout-stack",
        "grid-cols-3": "layout-cols-3",
        "grid-cols-12": "layout-cols-4",
    }.items():
        assert found(f'<p class="{name}">a</p>').endswith(f"doesn't have. Use {use}."), name
    assert "isn't one of Cliquet's" in found(f'<p class="gap-{"9" * 5_000}">a</p>')


# Screens as MCP Apps


def result_text(result: types.CallToolResult) -> str:
    (content,) = result.content
    assert isinstance(content, types.TextContent)
    return content.text


def test_a_view_is_a_tool_drawn_by_the_renderer(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    runtime = board(tmp_path)

    async def scenario() -> None:
        server = AppServer(runtime, OWNER).server
        async with Client(server, extensions=[DRAWS], client_info=CLAUDE) as client:
            capabilities = client.server_capabilities
            assert capabilities is not None and capabilities.extensions == {views.EXTENSION: {}}
            tools = {t.name: t for t in (await client.list_tools()).tools}
            overview = tools["overview"]
            assert overview.meta == {"ui": {"resourceUri": views.renderer_uri()}}
            assert (overview.description or "").startswith("The tasks, with a search")
            assert overview.annotations is not None and overview.annotations.read_only_hint
            assert set(overview.input_schema["properties"]) == {"containing", "transaction"}
            # A query is a function of a program, never a tool.
            assert "tasks" not in tools

            (resource,) = (await client.list_resources()).resources
            assert (str(resource.uri), resource.mime_type) == (
                views.renderer_uri(),
                views.MIME_TYPE,
            )
            (page,) = (await client.read_resource(views.renderer_uri())).contents
            assert isinstance(page, types.TextResourceContents)
            assert page.mime_type == views.MIME_TYPE and page.meta is None

            shown = await client.call_tool("overview", {"containing": "tea"})
            assert not shown.is_error
            assert shown.structured_content is not None
            assert "Buy tea" in text(shown.structured_content["body"])
            # The agent is told the person sees it, so it doesn't repeat the screen.
            assert result_text(shown).startswith(
                "The person now sees the screen 'overview', laid out with "
                '{"containing":"tea"}: The tasks'
            )
            assert "Don't repeat what it shows" in result_text(shown)

    with caplog.at_level(logging.INFO, logger="cliquet"):
        anyio.run(scenario)
    assert "board: connected to claude-test 1.0, which draws screens." in caplog.text
    runtime.close()


def test_the_renderer_page_loads_nothing() -> None:
    page = views.renderer_html()
    assert page.startswith("<!doctype html>")
    assert "From Oat 1.1.0" in page and "window.CLIQUET_VOCABULARY" in page
    assert "daisyUI" not in page
    assert "<script src" not in page and "<link" not in page and "@import" not in page
    # The vocabulary, Chart.js, the bridge to the host and the renderer's own script.
    assert page.count("</script>") == 4
    assert views.renderer_uri().startswith(
        "ui://cliquet/screen-"
    ) and views.renderer_uri().endswith(".html")


def test_a_trusted_page_inlines_everything_and_closes_no_tag_early() -> None:
    page = views.trusted_page(
        "A <b> & c",
        ["p{color:red}", "/* </style> */"],
        '<main id="m"></main>\n',
        {"SETTING": {"text": "</script><script>alert(1)"}},
        ["let a = 1;", "// </SCRIPT> in a comment"],
    )
    assert "<title>A &lt;b&gt; &amp; c</title>" in page
    assert page.count("</style>") == 1 and "<\\/style> */" in page
    # The settings first, then each script in order, none closed by what it holds.
    assert page.lower().count("</script>") == 3
    assert page.index("window.SETTING = ") < page.index("let a = 1;")
    assert page.index("let a = 1;") < page.index("// <\\/SCRIPT> in a comment")
    # A setting keeps no `<` at all, so it can neither close its tag nor open a comment.
    assert '{"text":"\\u003c/script>\\u003cscript>alert(1)"}' in page
    # Its name follows its content.
    assert views.page_uri("demo", page).startswith("ui://cliquet/demo-")
    assert views.page_uri("demo", page) != views.page_uri("demo", page + " ")


def test_a_client_that_doesn_t_draw_screens_gets_a_line_of_text(
    tmp_path: Path, caplog: pytest.LogCaptureFixture
) -> None:
    # The view is broken for the reader, but it isn't laid out: there is no screen to send.
    runtime = board(tmp_path, broken("{% if owner %}", "{% if True %}"))

    async def scenario() -> None:
        async with Client(AppServer(runtime, READER).server) as client:
            assert "overview" in {t.name for t in (await client.list_tools()).tools}
            answer = await client.call_tool("overview")
            assert not answer.is_error and answer.structured_content is None
            assert result_text(answer).startswith(
                "The screen 'overview' can't be shown here: this client doesn't draw MCP Apps. "
                "It shows: The tasks, with a search box"
            )
            assert "Answer from the app's queries instead" in result_text(answer)

    with caplog.at_level(logging.INFO, logger="cliquet"):
        anyio.run(scenario)
    assert "which doesn't say it draws screens." in caplog.text
    runtime.close()


def test_views_follow_the_caller_s_role(tmp_path: Path) -> None:
    runtime = board(tmp_path)
    owner = {t.name for t in AppServer(runtime, OWNER).tools}
    reader = {t.name for t in AppServer(runtime, READER).tools}
    assert {"overview", "settings"} <= owner
    assert "overview" in reader and "settings" not in reader
    runtime.close()


def test_a_view_with_problems_tells_the_agent(tmp_path: Path) -> None:
    # The view's problems are an error in the app's code: the owner's to read.
    runtime = board(tmp_path, broken("{% if owner %}", "{% if True %}"), owner=EVERYONE)
    result = AppServer(runtime, READER).call("overview", {}, draws_screens=True)
    assert result.is_error
    shown = result_text(result)
    assert shown.startswith("The screen 'overview' can't be shown. Its view has problems:")
    assert "may open this view but not use add" in shown
    runtime.close()


def test_a_view_s_tool_has_the_title_its_app_gave_it(tmp_path: Path) -> None:
    titled = broken(
        '@board.view(roles=["owner"])', '@board.view(roles=["owner"], title="Réglages")'
    )
    runtime = board(tmp_path, titled)
    tools = {tool.name: tool for tool in AppServer(runtime, OWNER).tools}
    # The name stays the function's: the title is only how a tab or a client words it.
    assert tools["settings"].title == "Réglages"
    assert tools["overview"].title is None
    runtime.close()


def test_an_app_without_views_serves_no_screen(tmp_path: Path) -> None:
    runtime = make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"})
    server = AppServer(runtime, OWNER)

    async def scenario() -> None:
        async with Client(server.server) as client:
            capabilities = client.server_capabilities
            assert capabilities is not None
            assert capabilities.extensions is None and capabilities.resources is None

    anyio.run(scenario)
    assert all(tool.meta is None for tool in server.tools)
    runtime.close()


def test_a_screen_in_a_transaction_keeps_its_calls_in_it(tmp_path: Path) -> None:
    runtime = board(tmp_path)
    transaction = runtime.begin(OWNER)
    screen = runtime.view(OWNER, "overview", {}, transaction)
    assert screen["transaction"] == transaction
    assert screen["relay"] is None
    runtime.close()


def test_a_relayed_screen_names_the_tool_that_relays_each_call() -> None:
    screen = {"tools": {"add": {"kind": "action"}, "overview": {"kind": "view"}}, "body": []}
    routes = {"action": ("write_app_data", "tool"), "view": ("show_app_view", "view")}
    relayed = views.relay_calls(screen, routes, {"app": "sam/board", "role": "owner"})
    assert relayed["relay"] == {
        "routes": {
            "action": {"tool": "write_app_data", "key": "tool"},
            "view": {"tool": "show_app_view", "key": "view"},
        },
        "fixed": {"app": "sam/board", "role": "owner"},
    }
    assert relayed["body"] is screen["body"] and "relay" not in screen


# The preview


def test_the_preview_serves_the_view_and_its_tools(tmp_path: Path) -> None:
    runtime = board(tmp_path)
    client = TestClient(preview_app(AppServer(runtime, OWNER)))

    def rpc(method: str, params: dict[str, Any] | None = None) -> Any:
        return client.post("/rpc", json={"method": method, "params": params})

    assert "cliquet.dev preview" in client.get("/").text
    tools = {t["name"]: t for t in rpc("tools/list").json()["tools"]}
    assert tools["overview"]["_meta"] == {"ui": {"resourceUri": views.renderer_uri()}}
    shown = rpc("tools/call", {"name": "overview", "arguments": {"containing": "Sam"}}).json()
    assert shown["structuredContent"]["arguments"] == {"containing": "Sam"}
    (page,) = rpc("resources/read", {"uri": views.renderer_uri()}).json()["contents"]
    assert page["mimeType"] == views.MIME_TYPE

    def screen_call(kind: str, name: str, arguments: dict[str, Any]) -> Any:
        called = {"kind": kind, "name": name, "arguments": arguments}
        return rpc("tools/call", {"name": "screen_call", "arguments": called}).json()

    added = screen_call("action", "add", {"task": "Water plants"})
    assert "isError" not in added or added["isError"] is False
    found = screen_call("query", "tasks", {"containing": "Water"})
    assert found["structuredContent"]["result"] == ["Water plants"]
    refused = screen_call("action", "add", {"task": ""})
    assert refused["isError"] and "A task needs a name" in refused["content"][0]["text"]
    # A screen calls the app through screen_call only: the app's functions are no tools.
    direct = rpc("tools/call", {"name": "add", "arguments": {"task": "Water plants"}}).json()
    assert direct["isError"] and "one of the app's functions" in direct["content"][0]["text"]

    assert rpc("resources/read", {"uri": "ui://other"}).status_code == 500
    assert rpc("prompts/list").status_code == 400
    runtime.close()


def test_the_host_page_calls_the_address_next_to_it() -> None:
    page = host_page()
    assert 'fetch("rpc"' in page
    assert 'fetch("/rpc"' not in page


def test_the_screen_opens_links_through_the_host_page() -> None:
    page = host_page()
    # The frame keeps its sandbox: it may not open a tab, so the page opens its links. It may
    # not send a form either, as in a host that gives no more than the spec asks: the screen's
    # script sends them.
    assert '<iframe id="frame" sandbox="allow-scripts">' in page
    assert "allow-forms" not in page
    assert "allow-popups" not in page
    assert 'method === "ui/open-link"' in page


def test_the_host_page_can_be_embedded() -> None:
    page = host_page()
    assert "body.embed #bar" in page
    assert "tellParent" in page
    assert 'cliquet: "height"' in page


def test_the_host_page_hands_the_screen_the_app_s_bar_as_json() -> None:
    # The builder's preview and `cliquet preview` give none: the page is as it was.
    assert "const bar = /*BAR*/null;" in host_page()
    # Nothing the bar holds closes the script, nor is taken for a placeholder.
    bar = {"host": "browser", "title": "</script><b>/*SCREEN_CALL*/", "links": {"roles": {}}}
    page = host_page(bar=bar)
    assert "</script><b>" not in page
    escaped = '"title":"' + "\\u003c/script>\\u003cb>/*SCREEN_CALL*/" + '"'
    assert 'const bar = {"host":"browser",' + escaped in page
    assert "/*BAR*/" not in page


def cliquet(*args: str) -> subprocess.CompletedProcess[str]:
    env = {**os.environ, "CLIQUET_IN_APP_ENV": "1"}
    command = [sys.executable, "-m", "cliquet.cli", *args]
    return subprocess.run(command, capture_output=True, text=True, env=env)


def test_check_lays_out_the_views(tmp_path: Path) -> None:
    board(tmp_path).close()
    result = cliquet("check", str(tmp_path / "board"))
    assert result.returncode == 0, result.stderr
    assert "the views pass every check" in result.stdout

    source = broken("{% if owner %}", "{% if True %}")
    board(tmp_path / "2", source).close()
    result = cliquet("check", str(tmp_path / "2" / "board"))
    assert result.returncode == 1
    assert "the app's views have problems" in result.stderr
    assert 'view overview, as reader: data-call="add"' in result.stderr


def test_preview_needs_a_view(tmp_path: Path) -> None:
    make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"}).close()
    result = cliquet("preview", str(tmp_path / "log"), "--role", "reader")
    assert result.returncode == 1
    assert "log has no view for the role reader" in result.stderr


def test_preview_works_on_a_copy_of_the_data(tmp_path: Path) -> None:
    board(tmp_path).close()
    app = tmp_path / "board"
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        port = s.getsockname()[1]
    command = [sys.executable, "-m", "cliquet.cli", "preview", str(app), "--role", "owner"]
    process = subprocess.Popen(
        [*command, "--port", str(port)],
        env={**os.environ, "CLIQUET_IN_APP_ENV": "1"},
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    )
    try:
        deadline = time.monotonic() + 20
        while time.monotonic() < deadline:
            with socket.socket() as s:
                if s.connect_ex(("127.0.0.1", port)) == 0:
                    break
            time.sleep(0.1)

        def rpc(name: str, arguments: dict[str, Any]) -> Any:
            called = {"kind": "query" if name == "tasks" else "action", "name": name}
            screens = {"name": "screen_call", "arguments": {**called, "arguments": arguments}}
            body = {"method": "tools/call", "params": screens}
            request = urllib.request.Request(
                f"http://127.0.0.1:{port}/rpc",
                data=json.dumps(body).encode(),
                headers={"content-type": "application/json"},
            )
            with urllib.request.urlopen(request, timeout=10) as response:
                return json.load(response)

        assert not rpc("add", {"task": "Only in the preview"}).get("isError")
        assert rpc("tasks", {})["structuredContent"]["result"][-1] == "Only in the preview"
    finally:
        process.terminate()
        _, stderr = process.communicate(timeout=10)
    assert f"http://127.0.0.1:{port}/?view=overview" in stderr
    # The app's own data and history are untouched.
    assert (app / "data" / "tasks.txt").read_text() == "Buy tea\nCall Sam\n"
    assert git(app, "log", "--format=%s").splitlines() == ["start"]
