"""The renderer page in a real browser, handed screens straight, as a host would.

The server checks every screen before it reaches a browser, so these tests also hand the
renderer screens the server would refuse: the script must build none of what isn't allowed.
"""

import json
import threading
from collections.abc import Iterator
from contextlib import closing
from enum import Enum
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from typing import Any

import pytest
from conftest import needs_browser
from pydantic import create_model
from test_script import wait_for

from cliquet import icons, vocabulary
from cliquet.screenshot import Browser, find_browser
from cliquet.views import renderer_html

pytestmark = [pytest.mark.browser, pytest.mark.slow, needs_browser]

# A host for the renderer: it hands the frame `window.screens[view]` for each view laid out,
# answers each other call with `window.answers[tool]`, or "done", and keeps every call and
# notification: in `window.sent` as the frame sent it, and in `window.calls` as the call of the
# app it makes, through `screen_call` or a relay's tool. Its capabilities add
# `window.capabilities`. While `window.holding`, the nth call waits for `window.release(n)`.
# Each screen carries `window.appBars[role]` in its `_meta`, for the role a call names, else
# `window.appBar`, when there is one.
HOST = """\
<!doctype html>
<html><head><meta charset="utf-8"><title>Host</title></head>
<body>
<iframe id="frame" sandbox="allow-scripts allow-same-origin"
        style="width: 100%; height: 900px; border: 0"></iframe>
<script>
"use strict";
const frame = document.getElementById("frame");
window.calls = [];
window.sent = [];
window.answers = {};
window.screens = {};
window.contexts = [];
window.links = [];
window.notes = [];
window.capabilities = {};
window.holding = false;
window.appBar = null;
window.appBars = {};
const held = new Map();
window.release = (n) => held.get(n)();
const send = (message) => frame.contentWindow.postMessage(message, "*");
function withBar(result, role) {
  const bar = window.appBars[role] || window.appBar;
  return bar ? {...result, _meta: {"cliquet/bar": bar}} : result;
}
function result(name, args, role) {
  if (window.screens[name]) {
    const screen = {...window.screens[name], arguments: args};
    return withBar({content: [{type: "text", text: "shown"}], structuredContent: screen}, role);
  }
  return window.answers[name] || {content: [{type: "text", text: "done"}]};
}
async function answer({method, params}) {
  if (method === "ui/initialize") {
    return {protocolVersion: params.protocolVersion, hostInfo: {name: "host", version: "0"},
            hostCapabilities: {serverTools: {}, openLinks: {}, ...window.capabilities},
            hostContext: {theme: "light", displayMode: "inline"}};
  }
  if (method === "tools/call") {
    const n = window.calls.length;
    const given = params.arguments || {};
    window.sent.push({tool: params.name, arguments: given});
    const name = params.name === "screen_call" ? given.name : given.tool;
    const args = given.arguments || {};
    window.calls.push({tool: name, arguments: args});
    if (window.holding) await new Promise((go) => held.set(n, go));
    return result(name, args, given.role);
  }
  if (method === "ui/update-model-context") { window.contexts.push(params); return {}; }
  if (method === "ui/open-link") { window.links.push(params.url); return {}; }
  throw new Error("no " + method);
}
window.addEventListener("message", async (event) => {
  const message = event.data;
  if (event.source !== frame.contentWindow || !message || message.jsonrpc !== "2.0") return;
  if (message.method === "ui/notifications/initialized") {
    const first = window.screens[window.first];
    send({jsonrpc: "2.0", method: "ui/notifications/tool-result", params:
          withBar({content: [], structuredContent: first})});
  } else if (message.method && message.id !== undefined) {
    try {
      send({jsonrpc: "2.0", id: message.id, result: await answer(message)});
    } catch (error) {
      send({jsonrpc: "2.0", id: message.id, error: {code: -32603, message: String(error)}});
    }
  } else if (message.method) {
    window.notes.push(message);
  }
});
window.start = async (first) => {
  window.first = first;
  frame.srcdoc = await (await fetch("renderer.html")).text();
};
</script>
</body></html>
"""


def screen(view: str, body: list[Any], **extra: Any) -> dict[str, Any]:
    """A screen as the server sends one."""
    properties = {"note": {"type": "string"}, "day": {"type": "string"}}
    input_schema = {"type": "object", "properties": properties}
    tools = {
        view: {"kind": "view", "input": input_schema},
        "add": {
            "kind": "action",
            "input": {
                "type": "object",
                "properties": {"task": {"type": "string"}, "count": {"type": "integer"}},
                "required": ["task"],
            },
        },
    }
    return {
        "screen": 1,
        "app": "board",
        "view": view,
        "label": view.capitalize(),
        "arguments": {},
        "body": body,
        "tools": tools,
        "accent": "#4338ca",
        "transaction": None,
        "relay": None,
        **extra,
    }


@pytest.fixture
def host() -> Iterator[str]:
    """The host page and the renderer, served on this machine."""
    pages = {"/": HOST.encode(), "/renderer.html": renderer_html().encode()}

    class Pages(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = pages.get(self.path.split("?")[0], b"")
            self.send_response(200 if body else 404)
            self.send_header("Content-Type", "text/html; charset=utf-8")
            self.send_header("Content-Length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: object) -> None:
            return None

    server = ThreadingHTTPServer(("127.0.0.1", 0), Pages)
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield f"http://127.0.0.1:{server.server_address[1]}/"
    finally:
        server.shutdown()
        server.server_close()


@pytest.fixture
def browser() -> Iterator[Browser]:
    path = find_browser()
    assert path is not None
    with closing(Browser(path)) as opened:
        yield opened


def show(
    browser: Browser,
    host: str,
    screens: dict[str, dict[str, Any]],
    first: str,
    width: int = 768,
    sandbox: str | None = None,
    setup: str | None = None,
) -> None:
    """Open the host with these screens, and wait until the first one is drawn and laid out
    again, as a frame that opens does. `sandbox` replaces the frame's, which is the least the
    MCP Apps spec lets a host give. `setup` runs in the host before the frame opens."""
    browser.visit(host, width)
    if sandbox is not None:
        browser.evaluate(f"frame.sandbox = {json.dumps(sandbox)}")
    if setup is not None:
        browser.evaluate(setup)
    browser.evaluate(f"window.screens = {json.dumps(screens)}")
    browser.evaluate(f"window.start({json.dumps(first)})")
    wait_for(browser, "window.calls.length >= 1")
    wait_for(browser, "frame.contentDocument.querySelector('#screen *') !== null")


DOC = "frame.contentDocument"


def set_theme(browser: Browser, theme: str) -> None:
    """Tell the screen the host's theme is now `theme`, and wait for it to wear it: until its
    colours, which a button eases from one theme's to the other's, have stopped changing."""
    browser.evaluate(
        'send({jsonrpc: "2.0", method: "ui/notifications/host-context-changed", '
        f'params: {{theme: "{theme}"}}}})'
    )
    wait_for(browser, f"{DOC}.documentElement.dataset.theme === '{theme}'")
    wait_for(browser, f"!{DOC}.getAnimations().some((a) => 'transitionProperty' in a)")


def submit(browser: Browser, selector: str) -> None:
    """Press the submit button of the form `selector` finds, as a person would."""
    browser.evaluate(f"{DOC}.querySelector({json.dumps(selector)} + ' button').click()")


def test_a_hostile_tree_is_never_built(browser: Browser, host: str) -> None:
    hostile = [
        ["img", {"src": "x", "onerror": "window.parent.pwned = 1"}],
        ["a", {"href": "javascript:window.parent.pwned = 2", "class": "link"}, "Run"],
        ["div", {"onclick": "window.parent.pwned = 3", "style": "color: red", "class": "card"}],
        ["script", {}, "window.parent.pwned = 4"],
        ["svg", {"onload": "window.parent.pwned = 5"}],
        ["iframe", {"srcdoc": "<script>parent.parent.pwned = 6</script>"}],
        ["form", {"action": "https://example.com", "data-call": "add"}, ["button", {}, "Go"]],
        ["p", {}, "<b>not bold</b>"],
    ]
    show(browser, host, {"board": screen("board", hostile)}, "board")
    document = "frame.contentDocument.getElementById('screen')"
    tags = browser.evaluate(f"[...{document}.querySelectorAll('*')].map(e => e.tagName)")
    assert not {"IMG", "SCRIPT", "SVG", "IFRAME"} & set(tags)
    attributes = browser.evaluate(
        f"[...{document}.querySelectorAll('*')].flatMap(e => [...e.attributes].map(a => a.name))"
    )
    assert not {"onerror", "onclick", "onload", "style", "src", "srcdoc", "href", "action"} & set(
        attributes
    )
    assert browser.evaluate(f"{document}.querySelector('p').textContent") == "<b>not bold</b>"
    assert browser.evaluate(f"{document}.querySelector('p b')") is None
    browser.evaluate(f"{document}.querySelector('a').click()")
    browser.evaluate(
        f"{document}.querySelector('.card') && {document}.querySelector('.card').click()"
    )
    # The form's call goes out after anything those clicks could have set off.
    submit(browser, "form")
    wait_for(browser, "window.calls.some(c => c.tool === 'add')")
    assert browser.evaluate("window.pwned") is None
    assert browser.evaluate("window.links") == []


def test_a_call_carries_its_transaction_relay_and_a_fresh_request_id(
    browser: Browser, host: str
) -> None:
    form = [
        "form",
        {"data-call": "add", "data-args": '{"count": 2}', "data-then": '{"note": "added"}'},
        ["input", {"name": "task", "aria-label": "Task", "value": "Tea"}],
        ["button", {}, "Add"],
    ]
    fixed = {"app": "sam/board", "role": "staff"}
    board = screen("board", [form], transaction="t-0123", relay={"routes": {}, "fixed": fixed})
    show(browser, host, {"board": board}, "board")
    sent = wait_for(browser, "window.sent.length >= 1 && window.sent")
    # When the frame opens, the view is laid out again, through screen_call, in the
    # transaction, which goes beside the call's own arguments.
    assert sent[0] == {
        "tool": "screen_call",
        "arguments": {
            "app": "sam/board",
            "role": "staff",
            "transaction": "t-0123",
            "kind": "view",
            "name": "board",
            "arguments": {},
        },
    }
    for _ in range(2):
        submit(browser, "form")
        wait_for(browser, f"window.sent.length >= {len(sent) + 2}")
        sent = browser.evaluate("window.sent")
    writes = [call for call in sent if call["arguments"]["kind"] == "action"]
    assert len(writes) == 2
    assert {key: writes[0]["arguments"][key] for key in ("app", "role", "name")} == {
        **fixed,
        "name": "add",
    }
    first, second = (call["arguments"] for call in writes)
    assert first["arguments"] == {"task": "Tea", "count": 2}
    assert first["transaction"] == "t-0123"
    assert first["request_id"] != second["request_id"]
    # After the call, the view is laid out again, its arguments changed by data-then.
    after = sent[sent.index(writes[0]) + 1]["arguments"]
    assert (after["kind"], after["name"], after["transaction"]) == ("view", "board", "t-0123")
    assert after["arguments"] == {"note": "added"}


def test_a_later_result_outlives_the_refresh_of_the_first(browser: Browser, host: str) -> None:
    link = ["a", {"id": "away", "data-view": "three"}, "Three"]
    screens = {
        name: screen(name, [["p", {"id": "name"}, name], link]) for name in ("one", "two", "three")
    }
    show(browser, host, screens, "one", setup="window.holding = true")
    # The host hands on a second result while the first one's view is refreshed.
    hand_on = (
        "send({jsonrpc: '2.0', method: 'ui/notifications/tool-result', "
        "params: {content: [], structuredContent: window.screens.two}})"
    )
    browser.evaluate(f"{hand_on}; {release(0)}")
    wait_handled(browser)
    name = f"{DOC}.getElementById('name').textContent"
    assert browser.evaluate(name) == "two"
    # A view the person asked for is still drawn.
    browser.evaluate(f"{DOC}.getElementById('away').click()")
    wait_for(browser, "window.calls.length === 2")
    browser.evaluate(f"{hand_on}; {release(1)}")
    wait_handled(browser)
    assert browser.evaluate(name) == "three"


def test_a_screen_of_the_app_s_own_server_calls_its_screen_call(
    browser: Browser, host: str
) -> None:
    form = [
        "form",
        {"data-call": "add"},
        ["input", {"name": "task", "value": "Tea"}],
        ["button", {}, "Add"],
    ]
    show(browser, host, {"board": screen("board", [form])}, "board")
    wait_for(browser, "window.sent.length >= 1")
    submit(browser, "form")
    sent = wait_for(browser, "window.sent.length >= 3 && window.sent")
    assert [call["tool"] for call in sent] == ["screen_call"] * 3
    add = sent[1]["arguments"]
    # Nothing fixed: the server that showed it is the app's own.
    assert set(add) == {"kind", "name", "arguments", "request_id"}
    assert (add["kind"], add["name"], add["arguments"]["task"]) == ("action", "add", "Tea")


def test_a_relay_s_route_sends_its_kind_of_call_to_its_own_tool(
    browser: Browser, host: str
) -> None:
    # As the builder's preview does: every call to its preview_call, naming the app's tool.
    route = {"tool": "preview_call", "key": "tool"}
    relay = {"routes": {"action": route, "view": route}, "fixed": {"preview": "p1"}}
    form = [
        "form",
        {"data-call": "add"},
        ["input", {"name": "task", "value": "Tea"}],
        ["button", {}, "Add"],
    ]
    show(browser, host, {"board": screen("board", [form], relay=relay)}, "board")
    wait_for(browser, "window.sent.length >= 1")
    submit(browser, "form")
    sent = wait_for(browser, "window.sent.length >= 3 && window.sent")
    assert [call["tool"] for call in sent] == ["preview_call"] * 3
    add = sent[1]["arguments"]
    assert (add["preview"], add["tool"], add["arguments"]["task"]) == ("p1", "add", "Tea")


def test_a_call_s_result_sets_the_view_s_arguments(browser: Browser, host: str) -> None:
    def form(call: str, then_result: str) -> list[Any]:
        then = '{"note": "added", "day": "mon"}'
        attributes = {"id": call, "data-call": call, "data-then": then}
        return ["form", {**attributes, "data-then-result": then_result}, ["button", {}, "Go"]]

    board = screen(
        "board",
        # data-then sets note and day, then the result's id wins on note, and its field gone,
        # null, clears day. A plain value is the whole result, named "result".
        [form("add", '{"note": "id", "day": "gone"}'), form("count", '{"note": "result"}')],
        arguments={"day": "sun"},
    )
    board["tools"]["add"] = {"kind": "action", "input": {"type": "object"}, "result": "fields"}
    board["tools"]["count"] = {"kind": "action", "input": {"type": "object"}, "result": "value"}
    show(browser, host, {"board": board}, "board")
    for tool, result in {"add": {"id": "B-0007", "gone": None}, "count": 3}.items():
        structured = {"commit": "c0ffee", "files": ["tasks.csv"], "result": result}
        browser.evaluate(f"window.answers.{tool} = {{structuredContent: {json.dumps(structured)}}}")
    laid_out = {"add": {"note": "B-0007"}, "count": {"note": 3, "day": "mon"}}
    for tool, arguments in laid_out.items():
        before = browser.evaluate("window.calls.length")
        submit(browser, f"#{tool}")
        wait_for(browser, f"window.calls.length >= {before + 2}")
        wait_for(browser, f"!{DOC}.querySelector('form[aria-busy]')")
        calls = browser.evaluate("window.calls")[before:]
        # The view is laid out once after the call, with the result's field as its argument.
        assert [call["tool"] for call in calls] == [tool, "board"]
        assert calls[1]["arguments"] == arguments
    body = [
        [
            "form",
            {"data-call": "add", "id": "one"},
            ["input", {"name": "task", "aria-label": "Task"}],
            ["button", {}, "Add"],
        ],
    ]
    show(browser, host, {"board": screen("board", body)}, "board")
    browser.evaluate(
        "window.answers.add = {isError: true, "
        "content: [{type: 'text', text: 'Refused: A task needs a name'}]}"
    )
    browser.evaluate(f"{DOC}.querySelector('input').value = 'Typed'")
    submit(browser, "#one")
    alert = wait_for(browser, f"{DOC}.querySelector('#one [role=alert]')?.textContent")
    assert alert == "A task needs a name"
    assert browser.evaluate(f"{DOC}.querySelector('input').value") == "Typed"


# Whether the bar along the top of the screen shows that a click works, and what the host was
# told of it instead.
WORKING = f"!{DOC}.querySelector('.s-working').hidden"
TOLD = (
    "window.notes.filter(n => n.method === 'cliquet/notifications/working')"
    ".map(n => n.params.working)"
)


def test_a_slow_click_shows_a_bar_along_the_top_of_the_screen(browser: Browser, host: str) -> None:
    form = [
        "form",
        {"data-call": "add"},
        ["input", {"name": "task", "aria-label": "Task", "value": "Tea"}],
        ["button", {}, "Add"],
    ]
    link = ["a", {"data-view": "", "data-args": '{"note": "again"}'}, "Again"]
    board = screen("board", [form, link])
    show(browser, host, {"board": board}, "board", setup="window.holding = true")
    # Each change of the bar, as it happens.
    browser.evaluate(
        f"window.bar = []; new MutationObserver(() => window.bar.push({WORKING}))"
        f".observe({DOC}.querySelector('.s-working'), {{attributes: true}})"
    )

    # A link's layout shows the bar until it is drawn. The layout the frame asked for when it
    # opened still runs, and shows nothing: it is Cliquet's, not a click.
    browser.evaluate(f"{DOC}.querySelector('a').click()")
    wait_for(browser, f"window.calls.length === 2 && {WORKING}")
    browser.evaluate("window.release(1)")
    wait_for(browser, f"!{WORKING}")
    assert browser.evaluate("window.bar") == [True, False]

    # A form's call, then its layout: one bar from the click until the screen is drawn again,
    # beside the button's own spinner.
    submit(browser, "form")
    wait_for(browser, f"window.calls.length === 3 && {WORKING}")
    assert browser.evaluate(f"{DOC}.querySelector('form button[aria-busy=true]') !== null")
    browser.evaluate("window.release(2)")
    wait_for(browser, "window.calls.length === 4")
    browser.evaluate("window.release(3)")
    wait_for(browser, f"!{WORKING}")
    assert browser.evaluate("window.bar") == [True, False, True, False]
    # A host that didn't ask is told nothing.
    assert browser.evaluate(TOLD) == []


def test_a_host_that_shows_a_click_works_is_told_instead(browser: Browser, host: str) -> None:
    # Cliquet's own app page shows it along the top of its window, which a long screen in a
    # frame as tall as itself can't do.
    link = ["a", {"data-view": "", "data-args": '{"note": "again"}'}, "Again"]
    setup = "window.holding = true; window.capabilities = {cliquetShowsWork: true}"
    show(browser, host, {"board": screen("board", [link])}, "board", setup=setup)

    browser.evaluate(f"{DOC}.querySelector('a').click()")
    wait_for(browser, f"{TOLD}.length === 1")
    assert not browser.evaluate(WORKING)
    browser.evaluate("window.release(1)")
    wait_for(browser, f"{TOLD}.length === 2")
    assert browser.evaluate(TOLD) == [True, False]
    assert not browser.evaluate(WORKING)


def refusing(tool: str, words: str) -> str:
    """The script that makes the host refuse each call of `tool`, in these words."""
    refusal = {"isError": True, "content": [{"type": "text", "text": f"Refused: {words}"}]}
    return f"window.answers.{tool} = {json.dumps(refusal)}"


def answer_in_turn(browser: Browser, *calls: int) -> None:
    """Let these held calls answer in this order, the frame handling each before the next."""
    for n in calls:
        browser.evaluate(release(n))
        wait_handled(browser)


# The one form of a screen, and the alert it shows.
FORM = f"{DOC}.querySelector('form')"
FORM_ALERT = f"{FORM}.querySelector('[role=alert]')?.textContent"
AGAIN = ["a", {"id": "again", "data-view": ""}, "Again"]


def test_a_form_sent_while_its_view_is_refreshed_stays_until_its_answer(
    browser: Browser, host: str
) -> None:
    # The layout the frame asks for when it opens may take seconds, such as when the app's
    # sandbox starts again: a person has the time to fill a form and to send it.
    board = screen("board", [TASK_FORM])
    show(browser, host, {"board": board}, "board", setup="window.holding = true")
    browser.evaluate(f"{FORM}.querySelector('input').value = 'Tea'")
    submit(browser, "form")
    wait_for(browser, "window.calls.length === 2")
    answer_in_turn(browser, 0)
    # The form isn't drawn again under the call: its button can't be pressed a second time.
    button = f"{FORM}.querySelector('button')"
    assert browser.evaluate(f"{button}.disabled && {button}.getAttribute('aria-busy')") == "true"
    browser.evaluate(f"window.holding = false; {release(1)}")
    wait_for(browser, f"!{button}.disabled")
    assert browser.evaluate(f"{FORM}.querySelector('input').value") == ""
    tools = [call["tool"] for call in browser.evaluate("window.calls")]
    assert tools == ["board", "add", "board"]


@pytest.mark.parametrize("answers", [(0, 1), (1, 0)], ids=["refresh-first", "refusal-first"])
def test_a_refusal_shows_in_its_form_once_the_view_is_refreshed(
    browser: Browser, host: str, answers: tuple[int, int]
) -> None:
    board = screen("board", [TASK_FORM])
    show(browser, host, {"board": board}, "board", setup="window.holding = true")
    browser.evaluate(refusing("add", "Tea is there already"))
    browser.evaluate(f"{FORM}.querySelector('input').value = 'Tea'")
    browser.evaluate(f"{FORM}.dataset.opened = ''")
    submit(browser, "form")
    wait_for(browser, "window.calls.length === 2")
    answer_in_turn(browser, *answers)
    # The refreshed view's form says why, with the text still in it.
    assert browser.evaluate(f"{FORM}.dataset.opened === undefined")
    assert browser.evaluate(FORM_ALERT) == "Tea is there already"
    assert browser.evaluate(f"{FORM}.querySelector('input').value") == "Tea"
    assert browser.evaluate(f"{FORM}.querySelector('button').disabled") is False
    assert [call["tool"] for call in browser.evaluate("window.calls")] == ["board", "add"]


def test_a_call_s_answer_goes_to_the_form_laid_out_meanwhile(browser: Browser, host: str) -> None:
    # The first of two alike: the answer never goes to the other.
    form = ["form", {"data-call": "add"}, *TASK_FORM[2:]]
    show_laid_out(browser, host, {"board": screen("board", [form, form, AGAIN])}, "board", 390)
    browser.evaluate(f"window.holding = true; {refusing('add', 'Tea is there already')}")

    # A link followed while the form's call runs draws the form again, with what was typed.
    def send_and_follow() -> int:
        """Send the form, then follow the link, whose view is drawn: the call still to answer."""
        call = browser.evaluate("window.calls.length")
        submit(browser, "form")
        browser.evaluate(f"{DOC}.getElementById('again').click()")
        wait_for(browser, f"window.calls.length === {call + 2}")
        answer_in_turn(browser, call + 1)
        return call

    browser.evaluate(f"{FORM}.querySelector('input').value = 'Tea'")
    answer_in_turn(browser, send_and_follow())
    assert browser.evaluate(FORM_ALERT) == "Tea is there already"
    # Kept, the call clears the form, so that the text isn't sent twice.
    browser.evaluate("delete window.answers.add")
    call = send_and_follow()
    answer_in_turn(browser, call)
    wait_for(browser, f"window.calls.length === {call + 3}")
    answer_in_turn(browser, call + 2)
    assert browser.evaluate(f"[{FORM}.querySelector('input').value, {FORM_ALERT}]") == ["", None]


@pytest.mark.parametrize("answers", [(1, 0), (0, 1)], ids=["view-first", "refusal-first"])
def test_a_refusal_shows_at_the_top_of_a_view_followed_meanwhile(
    browser: Browser, host: str, answers: tuple[int, int]
) -> None:
    board = screen("board", [TASK_FORM, ["a", {"id": "away", "data-view": "other"}, "Other"]])
    other = screen("other", [["p", {"id": "there"}, "There"]])
    show_laid_out(browser, host, {"board": board, "other": other}, "board", 390)
    browser.evaluate(f"window.holding = true; {refusing('add', 'Tea is there already')}")
    browser.evaluate(f"{FORM}.querySelector('input').value = 'Tea'")
    before = browser.evaluate("window.calls.length")
    submit(browser, "form")
    browser.evaluate(f"{DOC}.getElementById('away').click()")
    wait_for(browser, f"window.calls.length === {before + 2}")
    answer_in_turn(browser, *[before + n for n in answers])
    top = f"[...{DOC}.getElementById('screen').children].map((part) => part.textContent)"
    assert browser.evaluate(top) == ["Tea is there already", "There"]
    # The view is asked for once.
    tools = [call["tool"] for call in browser.evaluate(f"window.calls.slice({before})")]
    assert tools == ["add", "other"]


def test_a_choice_made_while_a_call_runs_is_laid_out_after_it(browser: Browser, host: str) -> None:
    options = [["option", {}, "2026"], ["option", {}, "2025"]]
    year = {"class": "select", "name": "note", "id": "year", "aria-label": "Year"}
    then = {"data-call": "add", "data-then": '{"day": "monday"}'}
    body = [
        ["form", then, ["button", {}, "Add"]],
        ["form", {"data-view": ""}, ["select", year, *options]],
    ]
    show_laid_out(browser, host, {"board": screen("board", body)}, "board", 390)
    before = browser.evaluate("window.calls.length")
    browser.evaluate("window.holding = true")
    submit(browser, "form")
    browser.evaluate(fill("year", ["2025"]))
    wait_for(browser, f"window.calls.length === {before + 2}")
    # The call ends first. The year is laid out again, with what the call changed, and the
    # form's data-then beside it.
    answer_in_turn(browser, before)
    wait_for(browser, f"window.calls.length === {before + 3}")
    answer_in_turn(browser, before + 1, before + 2)
    wait_idle(browser)
    assert calls_since(browser, before) == [
        {},
        {"note": "2025"},
        {"note": "2025", "day": "monday"},
    ]


@pytest.mark.parametrize("answers", [(1, 0), (0, 1)], ids=["view-first", "call-first"])
def test_a_link_followed_while_a_call_runs_opens_its_view_with_its_own_arguments(
    browser: Browser, host: str, answers: tuple[int, int]
) -> None:
    form = ["form", {"data-call": "add", "data-then": '{"note": "added"}'}, ["button", {}, "Add"]]
    away = {"id": "away", "data-view": "other", "data-args": '{"day": "monday"}'}
    board = screen("board", [form, ["a", away, "Other"]])
    other = screen("other", [["p", {"id": "there"}, "There"]])
    show_laid_out(browser, host, {"board": board, "other": other}, "board", 390)
    before = browser.evaluate("window.calls.length")
    browser.evaluate("window.holding = true")
    submit(browser, "form")
    browser.evaluate(f"{DOC}.getElementById('away').click()")
    wait_for(browser, f"window.calls.length === {before + 2}")
    answer_in_turn(browser, *[before + n for n in answers])
    wait_for(browser, f"window.calls.length === {before + 3}")
    answer_in_turn(browser, before + 2)
    # The form's data-then is for the view it was on, which may take arguments this one doesn't.
    assert browser.evaluate(f"{DOC}.getElementById('there') !== null")
    monday = {"tool": "other", "arguments": {"day": "monday"}}
    calls = browser.evaluate(f"window.calls.slice({before})")
    assert calls == [{"tool": "add", "arguments": {}}, monday, monday]


def test_a_link_tab_keeps_its_role_and_is_followed(browser: Browser, host: str) -> None:
    def tab(name: str) -> list[Any]:
        args = json.dumps({"note": name})
        attributes = {"role": "tab", "id": name, "data-view": "", "data-args": args}
        return ["a", attributes, name.title()]

    tabs = ["nav", {"role": "tablist"}, tab("one"), tab("two")]
    plain = ["a", {"id": "plain", "data-view": "", "data-args": '{"note": "plain"}'}, "Plain"]
    show(browser, host, {"board": screen("board", [tabs, plain])}, "board")
    roles = (
        f"[...{DOC}.querySelectorAll('a')].map((a) => [a.id, a.getAttribute('role'), a.tabIndex])"
    )
    # A tab stays one of its tablist's tabs for screen readers; a plain link becomes a link.
    assert browser.evaluate(roles) == [["one", "tab", 0], ["two", "tab", 0], ["plain", "link", 0]]

    # Either is followed by a click or by Enter, as a real link is.
    press_enter(browser, "#two")
    wait_for(browser, "window.calls.length === 2")
    browser.evaluate(f"{DOC}.getElementById('one').click()")
    wait_for(browser, "window.calls.length === 3")
    assert calls_since(browser, 1) == [{"note": "two"}, {"note": "one"}]


def test_a_link_opens_a_web_mail_or_phone_address_through_the_host(
    browser: Browser, host: str
) -> None:
    addresses = {
        "web": "https://example.com/films",
        "mail": "mailto:sam@example.com",
        "phone": "tel:+33612345678",
        "script": "javascript:alert(1)",
    }
    links = [["a", {"id": name, "href": href}, name] for name, href in addresses.items()]
    show(browser, host, {"board": screen("board", [["p", {}, *links]])}, "board")
    for name in ("web", "mail", "phone", "script"):
        browser.evaluate(f"{DOC}.getElementById('{name}').click()")
    press_enter(browser, "#phone")
    wait_for(browser, "window.links.length === 4")
    # A link that would run in the page opens nothing, and keeps no role of a link.
    assert browser.evaluate("window.links") == [*list(addresses.values())[:3], addresses["phone"]]
    assert browser.evaluate(f"{DOC}.getElementById('script').getAttribute('role')") is None


def press_enter(browser: Browser, selector: str) -> None:
    """Press Enter in the field `selector` finds, as a person's keyboard does."""
    browser.evaluate(f"{DOC}.querySelector({json.dumps(selector)}).focus()")
    browser.press("Enter")


# A form whose button names a value, and which needs its field.
TASK_FORM = [
    "form",
    {"data-call": "add", "id": "one"},
    ["input", {"name": "task", "aria-label": "Task", "required": ""}],
    ["button", {"name": "count", "value": "3"}, "Add three"],
]
ADDS = "window.calls.filter(c => c.tool === 'add')"


@pytest.mark.parametrize("forms", [False, True], ids=["without-allow-forms", "with-allow-forms"])
def test_a_form_is_sent_once_whatever_the_frame_allows(
    browser: Browser, host: str, forms: bool
) -> None:
    # A host's frame may leave out `allow-forms`, which the spec doesn't require: the browser
    # then sends no form. The script sends each one itself, once, with or without it.
    sandbox = "allow-scripts allow-forms allow-same-origin" if forms else None
    show(browser, host, {"board": screen("board", [TASK_FORM])}, "board", sandbox=sandbox)
    field = f"{DOC}.querySelector('#one input')"

    # Enter in the field presses the form's first button, whose name and value go with it.
    browser.evaluate(f"{field}.value = 'Tea'")
    press_enter(browser, "#one input")
    wait_for(browser, f"{ADDS}.length === 1")
    wait_for(browser, f"!{DOC}.querySelector('#one button').disabled")
    browser.evaluate(f"{field}.value = 'Milk'")
    submit(browser, "#one")
    wait_for(browser, f"{ADDS}.length === 2")
    wait_for(browser, f"!{DOC}.querySelector('#one button').disabled")

    sent = [call["arguments"] for call in browser.evaluate(ADDS)]
    assert [(call["task"], call["count"]) for call in sent] == [("Tea", 3), ("Milk", 3)]
    # Each press sent one call, then one layout: the browser sent nothing more.
    tools = [call["tool"] for call in browser.evaluate("window.calls")]
    assert tools == ["board", "add", "board", "add", "board"]


def test_a_long_whole_number_keeps_its_digits(browser: Browser, host: str) -> None:
    field = ["input", {"name": "count", "aria-label": "Parcel"}]
    post = {"data-call": "add", "data-args": '{"task": "Post"}'}
    board = screen("board", [["form", post, field, ["button", {}, "Post"]]])
    show(browser, host, {"board": board}, "board")
    wait_for(browser, "window.calls.length === 1")
    # Past 2 ** 53, JavaScript's numbers skip some: the text goes, which the action reads whole.
    sent = {"42": 42, "-9007199254740991": 1 - 2**53, "123456789012345678": "123456789012345678"}
    for typed in sent:
        browser.evaluate(f"{FORM}.querySelector('input').value = '{typed}'")
        submit(browser, "form")
        wait_idle(browser)
    assert [call["arguments"]["count"] for call in browser.evaluate(ADDS)] == [*sent.values()]


def test_a_form_with_a_missing_field_is_not_sent(browser: Browser, host: str) -> None:
    show(browser, host, {"board": screen("board", [TASK_FORM])}, "board")

    submit(browser, "#one")
    press_enter(browser, "#one input")

    # The calls arrive in order: a call from the empty form would come before this one.
    browser.evaluate(f"{DOC}.querySelector('#one input').value = 'Tea'")
    submit(browser, "#one")
    wait_for(browser, f"{ADDS}.length >= 1")
    assert [call["arguments"]["task"] for call in browser.evaluate(ADDS)] == ["Tea"]


# A tablist of three buttons, then a panel for each, in order. The second panel sets its own
# display, which never shows it while its tab isn't selected.
TABS: list[Any] = [
    [
        "div",
        {"role": "tablist", "aria-label": "Section"},
        ["button", {"role": "tab", "id": "a"}, "A"],
        ["button", {"role": "tab", "id": "b"}, "B"],
        ["button", {"role": "tab", "id": "c"}, "C"],
    ],
    ["div", {"role": "tabpanel"}, "First"],
    ["div", {"role": "tabpanel", "class": "layout-stack card"}, "Second"],
    ["div", {"role": "tabpanel", "class": "layout-row"}, "Third"],
]
# The tab selected, and the words of every panel that shows.
SHOWN_TAB = f"""[
  {DOC}.querySelector('[role=tab][aria-selected=true]').id,
  ...[...{DOC}.querySelectorAll('[role=tabpanel]')].filter((p) => p.offsetHeight).map(
    (p) => p.textContent)]"""


def test_what_the_person_did_survives_a_new_layout(browser: Browser, host: str) -> None:
    body = [
        [
            "form",
            {"data-view": ""},
            ["input", {"name": "note", "aria-label": "Note"}],
            ["button", {}, "Show"],
        ],
        [
            "form",
            {"data-call": "add"},
            ["input", {"name": "task", "aria-label": "Task"}],
            ["button", {}, "Add"],
        ],
        *TABS,
        ["details", {}, ["summary", {}, "More"], "Hidden"],
    ]
    show(browser, host, {"board": screen("board", body)}, "board")
    before = len(browser.evaluate("window.calls"))
    browser.evaluate(
        f"{DOC}.querySelector('[name=task]').value = 'Half typed';"
        f"{DOC}.getElementById('b').click();"
        f"{DOC}.querySelector('details').open = true;"
        f"{DOC}.querySelector('[name=note]').value = 'look'"
    )
    submit(browser, "form")
    wait_for(browser, f"window.calls.length > {before}")
    wait_for(browser, f"{DOC}.querySelector('[name=note]').value === ''")
    # The view was laid out again with the note; the rest is as the person left it.
    assert browser.evaluate("window.calls.at(-1)") == {
        "tool": "board",
        "arguments": {"note": "look"},
    }
    assert browser.evaluate(f"{DOC}.querySelector('[name=task]').value") == "Half typed"
    assert browser.evaluate(SHOWN_TAB) == ["b", "Second"]
    assert browser.evaluate(f"{DOC}.querySelector('details').open") is True


# What each form's task field holds.
TASKS = f"[...{DOC}.querySelectorAll('[name=task]')].map((field) => field.value)"


@pytest.mark.parametrize("hidden", [False, True], ids=["in-its-arguments", "in-a-hidden-field"])
def test_what_was_typed_for_a_record_never_goes_to_another(
    browser: Browser, host: str, hidden: bool
) -> None:
    def record(count: int) -> list[Any]:
        """A record's form, which names it in its arguments or in a hidden field."""
        attributes = {"data-call": "add"}
        fields = [["input", {"name": "task", "id": f"task-{count}", "aria-label": "Task"}]]
        if hidden:
            fields.append(["input", {"type": "hidden", "name": "count", "value": str(count)}])
        else:
            attributes["data-args"] = json.dumps({"count": count})
        return ["form", attributes, *fields, ["button", {}, "Add"]]

    def board(*counts: int) -> dict[str, Any]:
        again = ["a", {"id": "again", "data-view": ""}, "Again"]
        return screen("board", [again, *[record(count) for count in counts]])

    show_laid_out(browser, host, {"board": board(1, 2, 3)}, "board", 390)
    browser.evaluate(f"{DOC}.getElementById('task-2').value = 'Call back'")
    # Once record 1 is gone, the text typed for record 2 is in its form still, now the first;
    # and once record 2 is, it is gone with it.
    for counts, typed in [((2, 3), ["Call back", ""]), ((3,), [""])]:
        browser.evaluate(
            f"window.screens.board = {json.dumps(board(*counts))}; "
            f"{DOC}.getElementById('again').click()"
        )
        wait_for(browser, f"{TASKS}.length === {len(counts)}")
        assert browser.evaluate(TASKS) == typed


def test_a_form_whose_list_grows_keeps_what_was_typed(browser: Browser, host: str) -> None:
    # A till adds a line to the receipt at each layout, and its form carries them all.
    def till(*lines: str) -> dict[str, Any]:
        args = json.dumps({"lines": [{"sku": sku, "quantity": 1} for sku in lines]})
        field = ["input", {"name": "task", "aria-label": "Receipt"}]
        receipt = ["form", {"data-call": "add", "data-args": args}, field, ["button", {}, "Record"]]
        add = ["a", {"id": "again", "data-view": ""}, "Add to receipt"]
        return screen("board", [add, receipt, ["p", {"id": "lines"}, str(len(lines))]])

    show_laid_out(browser, host, {"board": till("TEA")}, "board", 390)
    browser.evaluate(
        f"{DOC}.querySelector('[name=task]').value = 'R-0012'; "
        f"window.screens.board = {json.dumps(till('TEA', 'MILK'))}; "
        f"{DOC}.getElementById('again').click()"
    )
    wait_for(browser, f"{DOC}.getElementById('lines').textContent === '2'")
    assert browser.evaluate(TASKS) == ["R-0012"]


def test_things_alike_are_found_again_by_their_place(browser: Browser, host: str) -> None:
    # Two forms of one action, with two fields of one name each; and three details, of which
    # one has an id, which finds it wherever it goes.
    field = ["input", {"name": "task", "aria-label": "Task"}]
    form = ["form", {"data-call": "add"}, field, field, ["button", {}, "Add"]]
    more = ["details", {}, ["summary", {}, "More"], "Hidden"]
    own = ["details", {"id": "own"}, ["summary", {}, "Own"], "Hidden"]
    body = [["a", {"id": "again", "data-view": ""}, "Again"], form, form, more, more]
    show_laid_out(browser, host, {"board": screen("board", [*body, own])}, "board", 390)
    opened = f"[...{DOC}.querySelectorAll('details')]"
    browser.evaluate(
        f"{DOC}.querySelectorAll('[name=task]').forEach((one, at) => {{ one.value = `${{at}}`; }});"
        f"[1, 2].forEach((at) => {{ {opened}[at].open = true; }}); "
        f"window.screens.board = {json.dumps(screen('board', [own, *body]))}; "
        f"{DOC}.getElementById('again').click()"
    )
    wait_for(browser, f"{opened}[0].id === 'own'")
    assert browser.evaluate(TASKS) == ["0", "1", "2", "3"]
    assert browser.evaluate(f"{opened}.map((one) => one.open)") == [True, False, True]


def test_tabs_show_one_panel_at_a_time_by_click_and_by_key(browser: Browser, host: str) -> None:
    # A tablist of buttons, then its panels in order: the renderer pairs them by place, as the
    # check asks, and a panel's own display never shows it while its tab isn't selected.
    form = ["form", {"data-call": "add", "id": "form"}, *TABS]
    show(browser, host, {"board": screen("board", [form])}, "board")
    assert browser.evaluate(SHOWN_TAB) == ["a", "First"]
    pairs = f"""[...{DOC}.querySelectorAll('[role=tab]')].map((tab) => [
      tab.getAttribute('aria-controls'),
      {DOC}.getElementById(tab.getAttribute('aria-controls')).getAttribute('aria-labelledby'),
      tab.type, tab.tabIndex])"""
    assert browser.evaluate(pairs) == [
        ["s-panel-0-0", "a", "button", 0],
        ["s-panel-0-1", "b", "button", -1],
        ["s-panel-0-2", "c", "button", -1],
    ]
    # A click shows its panel, and never sends the form the tabs sit in.
    browser.evaluate(f"{DOC}.getElementById('b').click()")
    assert browser.evaluate(SHOWN_TAB) == ["b", "Second"]
    browser.evaluate(f"{DOC}.getElementById('b').focus()")
    # The arrows move along the tabs, round from the last to the first; Home and End go to
    # an end. The tab reached has the focus, and shows its panel.
    for key, wanted in [
        ("ArrowRight", ["c", "Third"]),
        ("ArrowRight", ["a", "First"]),
        ("ArrowLeft", ["c", "Third"]),
        ("Home", ["a", "First"]),
        ("End", ["c", "Third"]),
    ]:
        browser.press(key)
        assert browser.evaluate(SHOWN_TAB) == wanted, key
        assert browser.evaluate(f"{DOC}.activeElement.id") == wanted[0]
    assert browser.evaluate("window.calls.length") == 1
    # A tab the layout selects shows first.
    chosen = json.loads(json.dumps(TABS))
    chosen[0][3][1]["aria-selected"] = "true"
    show(browser, host, {"board": screen("board", chosen)}, "board")
    assert browser.evaluate(SHOWN_TAB) == ["b", "Second"]


def test_the_keys_and_the_layout_pass_over_a_disabled_tab(browser: Browser, host: str) -> None:
    # The layout selects a disabled tab: the first tab enabled shows instead.
    tabs = json.loads(json.dumps(TABS))
    tabs[0][2][1].update({"disabled": "", "aria-selected": "true"})
    tabs[0][4][1]["disabled"] = ""
    show(browser, host, {"board": screen("board", tabs)}, "board")
    assert browser.evaluate(SHOWN_TAB) == ["b", "Second"]
    tab_order = f"[...{DOC}.querySelectorAll('[role=tab]')].map((tab) => tab.tabIndex)"
    assert browser.evaluate(tab_order) == [-1, 0, -1]
    # Only b is enabled: every key stays on it, and its panel stays shown.
    browser.evaluate(f"{DOC}.getElementById('b').focus()")
    for key in ["ArrowRight", "ArrowLeft", "Home", "End"]:
        browser.press(key)
        assert browser.evaluate(SHOWN_TAB) == ["b", "Second"], key
        assert browser.evaluate(f"{DOC}.activeElement.id") == "b"
    # With c enabled, the arrows go round between b and c, past a.
    browser.evaluate(f"{DOC}.getElementById('c').disabled = false")
    for key, wanted in [("ArrowRight", "c"), ("ArrowRight", "b"), ("ArrowLeft", "c")]:
        browser.press(key)
        assert browser.evaluate(f"{DOC}.activeElement.id") == wanted, key
    browser.press("Home")
    assert browser.evaluate(SHOWN_TAB) == ["b", "Second"]


def test_a_spinner_shows_on_the_button_that_sent_the_form_only(browser: Browser, host: str) -> None:
    form = [
        "form",
        {"data-call": "add", "class": "layout-stack"},
        ["input", {"name": "task", "aria-label": "Task", "value": "Tea"}],
        ["button", {"id": "send"}, "Add"],
        ["button", {"type": "reset", "class": "ghost", "id": "other"}, "Clear"],
    ]
    show(browser, host, {"board": screen("board", [form])}, "board", setup="window.holding = true")
    spinner = f"""[...{DOC}.querySelectorAll('#screen *')].filter((element) => {{
      const before = {DOC}.defaultView.getComputedStyle(element, '::before');
      return before.content !== 'none' && before.animationName === 'spin';
    }}).map((element) => element.id || element.tagName)"""
    assert browser.evaluate(spinner) == []
    submit(browser, "form")
    wait_for(browser, "window.calls.length === 2")
    assert browser.evaluate(spinner) == ["send"]
    assert browser.evaluate(f"{DOC}.getElementById('send').disabled") is True
    browser.evaluate("window.release(1)")
    wait_for(browser, "window.calls.length === 3")
    browser.evaluate("window.release(2)")
    wait_for(browser, f"!{DOC}.querySelector('form[aria-busy]')")
    assert browser.evaluate(spinner) == []


# The text and background colours of each element of the screen whose id starts with probe, as
# [red, green, blue]: its colour, and the backgrounds of the page and every element down to it,
# each laid over the ones beneath, as the browser blends them. The browser resolves the
# tokens' oklch and color-mix colours.
PROBED_COLOURS = f"""(() => {{
  const view = {DOC}.defaultView;
  const probe = document.createElement('canvas').getContext('2d', {{willReadFrequently: true}});
  const paint = (colour) => {{
    probe.fillStyle = colour;
    probe.fillRect(0, 0, 1, 1);
    return [...probe.getImageData(0, 0, 1, 1).data.slice(0, 3)];
  }};
  return [...{DOC}.querySelectorAll('[id^=probe]')].map((element) => {{
    probe.clearRect(0, 0, 1, 1);
    paint('#fff');
    let background;
    const chain = [];
    for (let node = element; node; node = node.parentElement) chain.unshift(node);
    for (const node of chain) background = paint(view.getComputedStyle(node).backgroundColor);
    return [paint(view.getComputedStyle(element).color), background];
  }});
}})()"""


def contrast(text: list[int], background: list[int]) -> float:
    """WCAG's contrast ratio of two sRGB colours, from 1 to 21."""

    def luminance(rgb: list[int]) -> float:
        channels = [c / 255 for c in rgb]
        linear = [c / 12.92 if c <= 0.04045 else ((c + 0.055) / 1.055) ** 2.4 for c in channels]
        return 0.2126 * linear[0] + 0.7152 * linear[1] + 0.0722 * linear[2]

    lighter, darker = sorted([luminance(text), luminance(background)], reverse=True)
    return (lighter + 0.05) / (darker + 0.05)


# Each part that takes a tone, plain and in each tone: text, a soft badge, an outlined badge,
# an alert, and a button filled, outlined and ghost, with the accent's own badge and button
# among the plain ones. Each reads at 4.5:1 in both themes, on the page and in a card.
_TONED: list[tuple[str, dict[str, str]]] = [
    ("span", {}),
    ("span", {"class": "badge"}),
    ("span", {"class": "badge outline"}),
    ("div", {"role": "status"}),
    ("button", {}),
    ("button", {"class": "outline"}),
    ("button", {"class": "ghost"}),
]


def test_every_tone_reads_on_every_part_in_both_themes(browser: Browser, host: str) -> None:
    probes = [("span", {"class": "muted"}), ("small", {"class": "muted"})]
    for tag, attributes in _TONED:
        probes.append((tag, attributes))
        probes += [(tag, {**attributes, "data-variant": tone}) for tone in vocabulary.TONES]
    body: list[Any] = []
    for n, (tag, attributes) in enumerate(probes):
        node: list[Any] = [tag, {**attributes, "id": f"probe-{n}"}, "Abc"]
        if tag == "button":
            node = ["form", {"data-view": ""}, node]
        body.append(["section", {"class": "card"}, node] if n % 2 else node)
    # The default accent: an app's own is checked against white when it is set.
    show(browser, host, {"board": screen("board", body, accent=None)}, "board")
    weak = []
    for theme in ["light", "dark"]:
        set_theme(browser, theme)
        wait_for(browser, f"{DOC}.getAnimations().length === 0")
        for probe, (text, background) in zip(probes, browser.evaluate(PROBED_COLOURS), strict=True):
            if (ratio := contrast(text, background)) < 4.5:
                weak.append((theme, *probe, round(ratio, 2)))
    assert not weak, "\n".join(map(str, weak))


def test_a_popover_opens_by_its_button_and_upward_near_the_frame_s_end(
    browser: Browser, host: str
) -> None:
    menu = [
        "ul",
        {"class": "menu", "popover": "", "id": "more"},
        *[["li", {}, ["a", {"data-view": "", "data-args": "{}"}, f"Item {n}"]] for n in range(4)],
    ]
    button = ["button", {"class": "outline small", "popovertarget": "more", "id": "open"}, "More"]
    filler = ["p", {}, "Text"]
    body = [*([filler] * 12), button, menu]
    # A phone's frame, as tall as its screen: the button sits at its end.
    setup = "frame.style.height = '520px'"
    show(browser, host, {"board": screen("board", body)}, "board", 390, setup=setup)
    places = f"""(() => {{
      const button = {DOC}.getElementById('open').getBoundingClientRect();
      const menu = {DOC}.getElementById('more').getBoundingClientRect();
      return [{DOC}.getElementById('more').matches(':popover-open'), button.top, button.bottom,
        menu.top, menu.bottom, {DOC}.defaultView.innerHeight, menu.left >= 0,
        menu.right <= {DOC}.defaultView.innerWidth];
    }})()"""
    assert browser.evaluate(places)[0] is False
    browser.evaluate(f"{DOC}.getElementById('open').click()")
    wait_for(browser, f"{DOC}.getElementById('more').matches(':popover-open')")
    _, top, bottom, menu_top, menu_bottom, height, left, right = browser.evaluate(places)
    # No room under the button: the menu opens above it, inside the frame.
    assert bottom + 100 > height
    assert menu_bottom <= top and menu_top >= 0 and left and right
    # Near the top, it opens under its button.
    show(browser, host, {"board": screen("board", [button, menu, *([filler] * 12)])}, "board", 390)
    browser.evaluate(f"{DOC}.getElementById('open').click()")
    wait_for(browser, f"{DOC}.getElementById('more').matches(':popover-open')")
    _, top, bottom, menu_top, menu_bottom, height, left, right = browser.evaluate(places)
    assert menu_top >= bottom and menu_bottom <= height
    # A click on an item lays the view out, as any link does, and the menu closes with it.
    browser.evaluate(f"{DOC}.querySelector('#more a').click()")
    wait_for(browser, "window.calls.length === 2")


def test_a_popover_with_two_buttons_opens_by_the_one_pressed(browser: Browser, host: str) -> None:
    menu = ["ul", {"class": "menu", "popover": "", "id": "more"}, ["li", {}, "Item"]]
    first = ["button", {"class": "outline small", "popovertarget": "more", "id": "top"}, "More"]
    second = ["button", {"class": "ghost small", "popovertarget": "more", "id": "end"}, "More"]
    body = [first, *([["p", {}, "Text"]] * 8), second, menu]
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    # How far the menu is from each button, once it is open.
    near = f"""(() => {{
      const middle = (id) => {{
        const box = {DOC}.getElementById(id).getBoundingClientRect();
        return (box.top + box.bottom) / 2;
      }};
      return {DOC}.getElementById('more').matches(':popover-open') &&
        [Math.abs(middle('more') - middle('top')), Math.abs(middle('more') - middle('end'))];
    }})()"""
    # By the toggle's source, then, where the browser gives none, by the button pressed last.
    no_source = "ToggleEvent.prototype, 'source', {get: () => null}); true"
    for setup in ["", f"Object.defineProperty(frame.contentWindow.{no_source}"]:
        if setup:
            browser.evaluate(setup)
        for pressed, other in [("end", "top"), ("top", "end")]:
            browser.evaluate(f"{DOC}.getElementById('{pressed}').click()")
            to_top, to_end = wait_for(browser, near)
            distance = {"top": to_top, "end": to_end}
            assert distance[pressed] < 60 < distance[other], (setup, pressed)
            browser.evaluate(f"{DOC}.getElementById('more').hidePopover()")
            wait_for(browser, f"!{DOC}.getElementById('more').matches(':popover-open')")


def test_a_long_part_scrolls_and_a_long_line_is_cut_short(browser: Browser, host: str) -> None:
    rows = [["li", {}, f"Movement {n}"] for n in range(40)]
    name = "A product whose name is far too long to fit on one line of a phone " * 3
    cells = [["td", {"class": "layout-truncate"}, name], ["td", {"class": "layout-end"}, "12"]]
    body = [
        ["ul", {"class": "list layout-scroll", "id": "history"}, *rows],
        ["table", {"id": "stock"}, ["tbody", {}, ["tr", {}, *cells]]],
        [
            "div",
            {"class": "layout-scroll-x", "id": "steps"},
            ["p", {"class": "layout-nowrap"}, name],
        ],
    ]
    show(browser, host, {"board": screen("board", body)}, "board")
    history = f"{DOC}.getElementById('history')"
    # 20rem of a 16-pixel rem, then the rest scrolls.
    assert browser.evaluate(f"{history}.clientHeight") == 320
    assert browser.evaluate(f"{history}.scrollHeight > {history}.clientHeight") is True
    # The cut-short cell takes the room the amount leaves, so the table keeps to its width.
    stock = f"{DOC}.getElementById('stock')"
    assert browser.evaluate(f"{stock}.scrollWidth <= {stock}.parentElement.clientWidth") is True
    cell = f"{stock}.querySelector('td')"
    assert browser.evaluate(f"{cell}.scrollWidth > {cell}.clientWidth") is True
    steps = f"{DOC}.getElementById('steps')"
    assert browser.evaluate(f"{steps}.scrollWidth > {steps}.clientWidth") is True


def test_a_row_of_stats_fits_a_phone_with_its_numbers_whole(browser: Browser, host: str) -> None:
    # Three and four numbers in one row, as the views guide asks, each as short as it says,
    # at a phone's width and at a conversation's.
    def stats(row: str, numbers: list[tuple[str, str]]) -> list[Any]:
        parts = [["div", {}, ["dt", {}, title], ["dd", {}, value]] for title, value in numbers]
        return ["dl", {"class": "stats", "id": row}, *parts]

    body = [
        stats("three", [("Over a year", "+€1.5M"), ("Costs", "€9.1k"), ("Balance", "+€32k")]),
        stats(
            "four", [("Sales", "€7.8k"), ("Costs", "€9.1k"), ("Stock", "€1.2k"), ("Margin", "42%")]
        ),
    ]
    for width in [380, 390, 768]:
        show(browser, host, {"board": screen("board", body)}, "board", width=width)
        for row in ["three", "four"]:
            found = browser.evaluate(f"""(() => {{
              const row = {DOC}.getElementById('{row}');
              const values = [...row.querySelectorAll('dd')];
              const tops = new Set([...row.children].map((part) => part.offsetTop));
              return [row.scrollWidth <= row.clientWidth,
                row.getBoundingClientRect().right <= {DOC}.documentElement.clientWidth,
                values.every((v) => v.scrollWidth <= v.clientWidth), tops.size];
            }})()""")
            assert found == [True, True, True, 1], (width, row)


def test_a_part_shows_on_a_phone_or_from_480_pixels_wide(browser: Browser, host: str) -> None:
    body = [
        ["span", {"class": "layout-only-narrow", "id": "short"}, "Qty"],
        ["span", {"class": "layout-only-wide md:layout-row", "id": "long"}, "Quantity"],
        ["p", {"class": "layout-lines", "id": "note"}, "Leave at the door.\nCall before 9."],
    ]
    shown = f"[...{DOC}.querySelectorAll('span')].filter(e => e.offsetWidth).map(e => e.id)"
    for width, wanted in [(390, ["short"]), (768, ["long"])]:
        show(browser, host, {"board": screen("board", body)}, "board", width)
        assert browser.evaluate(shown) == wanted
    # The note's line break shows: two lines of text, not one.
    note = f"{DOC}.getElementById('note')"
    line = f"parseFloat(getComputedStyle({note}).lineHeight)"
    assert browser.evaluate(f"{note}.offsetHeight >= 2 * {line}") is True


def test_a_wide_table_scrolls_with_only_its_rows_names_pinned(browser: Browser, host: str) -> None:
    months = ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sep", "Oct", "Nov", "Dec"]
    head = ["tr", {}, ["th", {}, "Category"], *[["th", {}, month] for month in months]]
    rows = [
        ["tr", {}, ["th", {}, name], *[["td", {}, f"€{n}00"] for n in range(12)]]
        for name in ["Food", "Rent"]
    ]
    table = ["table", {"class": "small"}, ["thead", {}, head], ["tbody", {}, *rows]]
    body = [["div", {"class": "layout-scroll-x", "id": "wide"}, table]]
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    # Where each cell of the header and of the first row starts, from the scrolling box's left.
    places = f"""(() => {{
      const box = {DOC}.getElementById('wide');
      const left = (cell) => Math.round(cell.getBoundingClientRect().left
        - box.getBoundingClientRect().left);
      return [...box.querySelectorAll('tr')].slice(0, 2).map(
        (row) => [...row.children].map(left));
    }})()"""
    (header, first) = browser.evaluate(places)
    assert browser.evaluate(f"{DOC}.getElementById('wide').scrollWidth > 390") is True
    browser.evaluate(f"{DOC}.getElementById('wide').scrollLeft = 150")
    (scrolled_header, scrolled_first) = browser.evaluate(places)
    # The names that start the rows stay; every other cell, the header's months too, moves.
    assert scrolled_header[0] == header[0] and scrolled_first[0] == first[0]
    moved = zip(header[1:] + first[1:], scrolled_header[1:] + scrolled_first[1:], strict=True)
    assert all(after == before - 150 for before, after in moved)


def test_a_filter_bar_lines_its_button_up_with_the_labelled_field(
    browser: Browser, host: str
) -> None:
    field = [
        "label",
        {"class": "layout-grow"},
        "Category",
        ["select", {"name": "note", "id": "field"}, ["option", {}, "Food"]],
    ]
    button = ["button", {"class": "outline", "id": "button"}, "Show"]
    body = [["form", {"class": "layout-row layout-bottom", "data-view": ""}, field, button]]
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    bottom = f"(id) => Math.round({DOC}.getElementById(id).getBoundingClientRect().bottom)"
    field_bottom, button_bottom = browser.evaluate(f"['field', 'button'].map({bottom})")
    assert field_bottom == button_bottom


def fill(id: str, values: list[str], typed: bool = False) -> str:
    """The script that gives the field with this id each of these values in turn: as typing
    does, a key and then the change it makes, or as a select or a calendar does, the change."""
    return (
        f"((id, values, typed) => {{ const field = {DOC}.getElementById(id);"
        " for (const value of values) {"
        " if (typed) field.dispatchEvent(new KeyboardEvent('keydown', {key: '2', bubbles: true}));"
        " field.value = value; field.dispatchEvent(new Event('change', {bubbles: true})); } })"
        f"({json.dumps(id)}, {json.dumps(values)}, {json.dumps(typed)})"
    )


def release(*calls: int) -> str:
    """The script that lets these held calls answer, in this order."""
    return "; ".join(f"window.release({n})" for n in calls)


def calls_since(browser: Browser, n: int) -> list[dict[str, Any]]:
    """The arguments of the calls made since the first `n`."""
    return [call["arguments"] for call in browser.evaluate(f"window.calls.slice({n})")]


def wait_handled(browser: Browser) -> None:
    """Wait until the frame has handled every answer sent so far: a probe posted now comes after
    them, so once it is seen they were handled."""
    browser.evaluate(
        "window.probed = false; frame.contentWindow.addEventListener('message', (event) => {"
        " if (event.data === 'probe') window.probed = true; });"
        " frame.contentWindow.postMessage('probe', '*')"
    )
    wait_for(browser, "window.probed === true")


def wait_idle(browser: Browser) -> None:
    """Wait until no form's call or layout is running."""
    wait_for(browser, f"!{DOC}.querySelector('form[aria-busy]')")


def test_a_select_alone_in_a_view_form_lays_the_view_out_as_it_changes(
    browser: Browser, host: str
) -> None:
    def year(id: str) -> list[Any]:
        attributes = {"class": "select", "name": "note", "id": id, "aria-label": "Year"}
        return ["select", attributes, ["option", {}, "2026"], ["option", {}, "2025"]]

    alone = ["form", {"data-view": "", "data-args": '{"count": 2}'}, year("alone")]
    shown = ["form", {"data-view": ""}, year("shown"), ["button", {"class": "outline"}, "Show"]]
    show(browser, host, {"board": screen("board", [alone, shown])}, "board", 390)
    # The select alone is as wide as its options; the one beside a button takes its column.
    width = f"(id) => {DOC}.getElementById(id).getBoundingClientRect().width"
    alone_width, shown_width = browser.evaluate(f"['alone', 'shown'].map({width})")
    assert alone_width < 120 < shown_width
    before = len(browser.evaluate("window.calls"))

    # A select beside a submit button waits for it; one alone lays the view out at once, once.
    browser.evaluate(fill("shown", ["2025"]))
    browser.evaluate(fill("alone", ["2025"]))
    wait_for(browser, f"window.calls.length > {before}")
    wait_for(browser, f"!{DOC}.querySelector('form').hasAttribute('aria-busy')")
    submit(browser, "form:has(#shown)")
    wait_for(browser, f"window.calls.length > {before + 1}")
    assert browser.evaluate(f"window.calls.slice({before})") == [
        {"tool": "board", "arguments": {"count": 2, "note": "2025"}},
        {"tool": "board", "arguments": {"count": 2, "note": "2025"}},
    ]


def test_a_select_s_latest_choice_is_laid_out_and_a_refused_one_undone(
    browser: Browser, host: str
) -> None:
    options = [["option", {}, "2026"], ["option", {}, "2025"], ["option", {}, "2024"]]
    attributes = {"class": "select", "name": "note", "id": "year", "aria-label": "Year"}
    board = screen("board", [["form", {"data-view": ""}, ["select", attributes, *options]]])
    show(browser, host, {"board": board}, "board", setup="window.holding = true")
    browser.evaluate(release(0))

    # A second choice while the first is laid out isn't lost: the latest is the one drawn.
    browser.evaluate(fill("year", ["2025"]))
    wait_for(browser, "window.calls.length === 2")
    browser.evaluate(fill("year", ["2024"]))
    wait_for(browser, "window.calls.length === 3")
    # The first choice's answer, overtaken, leaves the second as the person made it.
    browser.evaluate(release(1))
    wait_handled(browser)
    assert browser.evaluate(f"{DOC}.getElementById('year').value") == "2024"
    browser.evaluate(release(2))
    wait_idle(browser)
    assert calls_since(browser, 1) == [{"note": "2025"}, {"note": "2024"}]
    told = browser.evaluate("window.contexts.at(-1).content[0].text")
    assert 'the arguments {"note":"2024"}' in told

    # A refused choice goes back to the one the screen shows, so it can be made again.
    browser.evaluate(
        "window.holding = false; delete window.screens.board; window.answers.board = "
        "{isError: true, content: [{type: 'text', text: 'Refused: no such year.'}]}"
    )
    browser.evaluate(fill("year", ["2025"]))
    wait_for(browser, f"{DOC}.querySelector('.s-problem') !== null")
    wait_for(browser, f"{DOC}.querySelector('select').value === '2026'")


def date_input(id: str, name: str = "note", required: bool = True, **attrs: str) -> list[Any]:
    """A date field set to 1 November 2026, with these attributes too."""
    attributes = {
        "class": "input",
        "type": "date",
        "name": name,
        "id": id,
        "value": "2026-11-01",
        "aria-label": "Day",
        **({"required": ""} if required else {}),
        **attrs,
    }
    return ["input", attributes]


def date_field(id: str, required: bool = True, **attrs: str) -> list[Any]:
    """A day picker: a named date field, alone in a `data-view` form."""
    form = {"data-view": "", "data-args": '{"count": 2}'}
    return ["form", form, date_input(id, required=required, **attrs)]


def typing(day: str) -> list[str]:
    """The dates a date field holds as this day's year is typed into it, digit by digit."""
    year, rest = day[:4], day[4:]
    return [year[:n].zfill(4) + rest for n in range(1, 5)]


def show_laid_out(
    browser: Browser, host: str, screens: dict[str, dict[str, Any]], first: str, width: int
) -> None:
    """Show these screens, and wait until the layout the frame asks for when it opens is drawn
    too: it would replace a form whose date waits to be laid out."""
    show(browser, host, screens, first, width, setup="window.holding = true")
    browser.evaluate(f"{DOC}.querySelector('form').dataset.replayed = ''; {release(0)}")
    wait_for(browser, f"!{DOC}.querySelector('form[data-replayed]')")
    browser.evaluate("window.holding = false")


def test_a_date_alone_in_a_view_form_lays_the_view_out_typed_once_or_picked_at_once(
    browser: Browser, host: str
) -> None:
    # A date that isn't required may be emptied: that lays nothing out either.
    body = [date_field("typed", max="2027-12-31"), date_field("emptied", required=False)]
    show_laid_out(browser, host, {"board": screen("board", body)}, "board", 390)
    # The date alone is as wide as the date, not its column.
    assert browser.evaluate(f"{DOC}.getElementById('typed').offsetWidth") < 200
    # Nothing is drawn again, so each form stays as the steps leave it.
    browser.evaluate("window.holding = true")
    before = len(browser.evaluate("window.calls"))
    # Timers of the same length fire in the order they were set: a layout for an earlier
    # digit, or for the emptied date, would be called before the last date's.
    browser.evaluate(
        f"{fill('emptied', ['2026-11-02', ''], typed=True)}; "
        f"{fill('typed', typing('2026-11-28'), typed=True)}"
    )
    wait_for(browser, f"window.calls.length > {before}")
    assert calls_since(browser, before) == [{"count": 2, "note": "2026-11-28"}]

    # A date picked in the calendar goes at once: before a date typed just before it, in the
    # other form. Tabbing into its field doesn't type into it. One past `max` goes nowhere,
    # and shows no bubble.
    tab = "new KeyboardEvent('keydown', {key: 'Tab', bubbles: true})"
    browser.evaluate(
        f"{fill('emptied', ['2026-11-30'], typed=True)}; "
        f"{DOC}.getElementById('typed').dispatchEvent({tab}); "
        f"{fill('typed', ['2030-01-01', '2026-12-03'])}"
    )
    wait_for(browser, f"window.calls.length === {before + 3}")
    assert calls_since(browser, before) == [
        {"count": 2, "note": "2026-11-28"},
        {"count": 2, "note": "2026-12-03"},
        {"count": 2, "note": "2026-11-30"},
    ]
    browser.evaluate(f"window.holding = false; {release(before, before + 1, before + 2)}")
    wait_idle(browser)


def test_a_date_waiting_to_be_laid_out_gives_way_to_newer_layouts(
    browser: Browser, host: str
) -> None:
    board = screen("board", [date_field("day")])
    show_laid_out(browser, host, {"board": board}, "board", 768)
    browser.evaluate("window.holding = true")

    # A date typed while the last one is laid out overtakes it: the older one isn't drawn
    # under the person's fingers, and the newer one is laid out once still.
    browser.evaluate(fill("day", ["2026-11-28"], typed=True))
    wait_for(browser, "window.calls.length === 2")
    browser.evaluate(f"{fill('day', ['2026-12-01'], typed=True)}; {release(1)}")
    wait_idle(browser)
    assert browser.evaluate(f"{DOC}.getElementById('day').value") == "2026-12-01"
    wait_for(browser, "window.calls.length === 3")
    browser.evaluate(release(2))
    wait_idle(browser)
    assert calls_since(browser, 1) == [
        {"count": 2, "note": "2026-11-28"},
        {"count": 2, "note": "2026-12-01"},
    ]

    # A link followed before the date is still lays another screen out: the date is dropped.
    # The other screen's own date comes later, so it would come after the dropped one.
    link = ["a", {"class": "link", "id": "away", "data-view": "other"}, "Other"]
    browser.evaluate(
        "window.holding = false; "
        f"window.screens.board.body.push({json.dumps(link)}); "
        f"window.screens.other = {json.dumps(screen('other', [date_field('there')]))}"
    )
    browser.evaluate(fill("day", ["2026-12-02"], typed=True))
    wait_for(browser, f"{DOC}.getElementById('away') !== null")
    browser.evaluate(
        f"{fill('day', ['2026-12-03'], typed=True)}; {DOC}.getElementById('away').click()"
    )
    wait_for(browser, f"{DOC}.getElementById('there') !== null")
    browser.evaluate(fill("there", ["2026-12-04"], typed=True))
    wait_for(browser, "window.calls.length === 6")
    assert browser.evaluate("window.calls.slice(4)") == [
        {"tool": "other", "arguments": {}},
        {"tool": "other", "arguments": {"count": 2, "note": "2026-12-04"}},
    ]


def test_a_typed_date_outlives_a_layout_of_the_same_screen(browser: Browser, host: str) -> None:
    refresh = ["a", {"class": "link", "id": "refresh", "data-view": ""}, "Refresh"]
    board = screen("board", [date_field("day"), refresh])
    show_laid_out(browser, host, {"board": board}, "board", 390)

    # The same screen laid out again while a typed date waits keeps the date in its field, so
    # the date is still laid out once still.
    browser.evaluate(
        f"{fill('day', typing('2026-11-28'), typed=True)}; {DOC}.getElementById('refresh').click()"
    )
    wait_for(browser, "window.calls.length === 3")
    assert calls_since(browser, 1) == [{}, {"count": 2, "note": "2026-11-28"}]


def test_a_form_of_pickers_lays_the_view_out_with_all_of_them(browser: Browser, host: str) -> None:
    options = [["option", {}, "a"], ["option", {}, "b"]]
    select = ["select", {"class": "select", "name": "note", "id": "note", "aria-label": "Note"}]
    pickers = ["form", {"class": "layout-row", "data-view": ""}, [*select, *options]]
    pickers.append(date_input("day", name="day"))
    body = [pickers, date_field("other")]
    show_laid_out(browser, host, {"board": screen("board", body)}, "board", 390)
    before = len(browser.evaluate("window.calls"))
    browser.evaluate("window.holding = true")

    # A select chosen while a date waits goes at once, with the date as it is: before the
    # other form's date, typed first, which waits until it is still.
    browser.evaluate(
        f"{fill('other', ['2026-11-30'], typed=True)}; "
        f"{fill('day', typing('2026-11-28'), typed=True)}; {fill('note', ['b'])}"
    )
    wait_for(browser, f"window.calls.length === {before + 2}")
    # The date typed next is laid out once still, with the select. The date the select sent
    # waits no more: it would have been called before.
    browser.evaluate(fill("day", typing("2026-12-05"), typed=True))
    wait_for(browser, f"window.calls.length === {before + 3}")
    browser.evaluate(f"window.holding = false; {release(before, before + 1, before + 2)}")
    wait_idle(browser)
    assert calls_since(browser, before) == [
        {"note": "b", "day": "2026-11-28"},
        {"count": 2, "note": "2026-11-30"},
        {"note": "b", "day": "2026-12-05"},
    ]


def test_a_date_typed_after_two_choices_overtakes_the_second_s_layout(
    browser: Browser, host: str
) -> None:
    options = [["option", {}, year] for year in ("2026", "2025", "2024")]
    select = ["select", {"class": "select", "name": "note", "id": "note", "aria-label": "Year"}]
    pickers = ["form", {"data-view": ""}, [*select, *options], date_input("day", name="day")]
    show_laid_out(browser, host, {"board": screen("board", [pickers])}, "board", 390)
    browser.evaluate(f"window.holding = true; {fill('note', ['2025'])}")
    wait_for(browser, "window.calls.length === 2")
    browser.evaluate(fill("note", ["2024"]))
    wait_for(browser, "window.calls.length === 3")

    # The first choice's answer is dropped, while the second's layout still runs. It isn't
    # drawn under the person's fingers either, and the date is laid out once still.
    answer_in_turn(browser, 1)
    browser.evaluate(f"{fill('day', ['2026-12-05'], typed=True)}; {release(2)}")
    wait_handled(browser)
    assert browser.evaluate(f"{DOC}.getElementById('day').value") == "2026-12-05"
    wait_for(browser, "window.calls.length === 4")
    assert calls_since(browser, 1) == [
        {"note": "2025", "day": "2026-11-01"},
        {"note": "2024", "day": "2026-11-01"},
        {"note": "2024", "day": "2026-12-05"},
    ]


# The screen's chart as Chart.js draws it, in a script's `chart`, or undefined.
FIND_CHART = f"""
  const canvas = {DOC}.querySelector('[data-chart] canvas');
  const chart = canvas && frame.contentWindow.Chart.getChart(canvas);"""
# The colours of each chart of the screen as Chart.js draws them, as [red, green, blue]: one per
# series, or per slice of a donut. An area's fading fill isn't one colour, and is left out.
CHART_COLOURS = f"""(() => {{
  const canvases = [...{DOC}.querySelectorAll('[data-chart] canvas')];
  const charts = canvases.map((canvas) => frame.contentWindow.Chart.getChart(canvas));
  if (!charts.length || !charts.every(Boolean)) return null;
  const rgb = (colour) => colour.match(/\\d+/g).slice(0, 3).map(Number);
  return charts.map((chart) => chart.data.datasets.flatMap((d) =>
    [d.backgroundColor].flat().filter((c) => typeof c === 'string').map(rgb)));
}})()"""
# The colour of each series of the screen's first chart.
SERIES_COLOURS = f"({CHART_COLOURS} ?? [null])[0]"
# A CSS colour of the frame's page as [red, green, blue].
PAGE_COLOUR = f"""((name) => {{
  const value = getComputedStyle({DOC}.documentElement).getPropertyValue(name).trim();
  const probe = document.createElement('canvas').getContext('2d', {{willReadFrequently: true}});
  probe.fillStyle = value;
  probe.fillRect(0, 0, 1, 1);
  return [...probe.getImageData(0, 0, 1, 1).data.slice(0, 3)];
}})"""


def test_a_series_tone_gives_it_the_tone_s_colour_in_both_themes(
    browser: Browser, host: str
) -> None:
    chart = {
        "kind": "bar",
        "labels": ["Jun", "Jul"],
        "series": [
            {"name": "Income", "values": [3200, 3100], "tone": "success"},
            {"name": "Spending", "values": [2800, 2950], "tone": "error"},
            {"name": "Savings", "values": [400, 150], "tone": "neutral"},
            {"name": "Food", "values": [600, 640]},
        ],
    }
    body = [["div", {"data-chart": json.dumps(chart)}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    neutral = {}
    for theme in ["light", "dark"]:
        set_theme(browser, theme)
        income, spending, savings, food = wait_for(browser, SERIES_COLOURS)
        assert income == browser.evaluate(f"{PAGE_COLOUR}('--cq-success')")
        assert spending == browser.evaluate(f"{PAGE_COLOUR}('--cq-error')")
        # The neutral grey stands apart from the page, as the near-black neutral of a solid
        # fill wouldn't on the dark one.
        page = browser.evaluate(f"{PAGE_COLOUR}('--cq-screen-bg')")
        assert sum(abs(a - b) for a, b in zip(savings, page, strict=True)) > 150
        assert food not in (income, spending, savings)
        neutral[theme] = savings
    assert neutral["light"] != neutral["dark"]


def test_a_category_keeps_its_colour_in_every_chart_whatever_its_tones(
    browser: Browser, host: str
) -> None:
    # Extras is a slice of a donut, then a series beside each tone: its colour never changes,
    # since no colour of the palette reads as a tone, so none is avoided.
    donut = {
        "kind": "donut",
        "labels": ["Rent", "Extras", "Food"],
        "series": [{"name": "Spending", "values": [900, 120, 400]}],
    }
    charts = [donut] + [
        {
            "kind": "bar",
            "labels": ["Jun", "Jul"],
            "series": [
                {"name": "Toned", "values": [3200, 3100], "tone": tone},
                {"name": "Extras", "values": [100, 120]},
            ],
        }
        for tone in vocabulary.TONES
    ]
    body = [["div", {"data-chart": json.dumps(chart)}] for chart in charts]
    show(browser, host, {"board": screen("board", body)}, "board")
    names = [f"'--cq-chart-{slot}'" for slot in range(1, 8)]
    names += [
        f"'--cq-{tone}'" if tone != "neutral" else "'--cq-chart-neutral'"
        for tone in vocabulary.TONES
    ]
    for theme in ["light", "dark"]:
        set_theme(browser, theme)
        (_, extras, _), *bars = wait_for(browser, CHART_COLOURS)
        palette = browser.evaluate(f"[{', '.join(names)}].map({PAGE_COLOUR})")
        assert extras in palette[:7]
        for tone, colour, (toned, other) in zip(vocabulary.TONES, palette[7:], bars, strict=True):
            assert (toned, other) == (colour, extras), (theme, tone)


def test_a_category_never_takes_the_app_s_accent(browser: Browser, host: str) -> None:
    # The violet accent looks like the palette's violet: two categories would look the same.
    names = ["Rent", "Extras", "Food", "Travel", "Gifts", "Books", "Tea"]
    chart = {
        "kind": "bar",
        "labels": ["Jun", "Jul"],
        "series": [{"name": name, "values": [40, 42]} for name in names],
    }
    body = [["div", {"data-chart": json.dumps(chart)}]]
    show(browser, host, {"board": screen("board", body, accent="#7c3aed")}, "board")
    for theme in ["light", "dark"]:
        set_theme(browser, theme)
        colours = wait_for(browser, SERIES_COLOURS)
        assert browser.evaluate(f"{PAGE_COLOUR}('--color-primary')") not in colours
        assert len({tuple(colour) for colour in colours}) == len(names)


# What Chart.js drew for the screen's chart: each series' type and axis, and each axis' place,
# the last tick it wrote and its title.
CHART_LAYOUT = f"""(() => {{{FIND_CHART}
  if (!chart) return null;
  const types = chart.data.datasets.map(
    (d, i) => [chart.getDatasetMeta(i).type, d.yAxisID, chart.getDatasetMeta(i).order]);
  const axes = Object.fromEntries(['y', 'y2'].filter((id) => chart.scales[id]).map((id) => {{
    const scale = chart.scales[id];
    const title = scale.options.title;
    return [id, [scale.position, scale.ticks.at(-1).label, title.display ? title.text : null]];
  }}));
  const legend = chart.legend.legendItems.map((item) => item.text);
  return {{types, axes, legend}};
}})()"""


# Click the legend's items in turn, `ctrl` with each the list marks, and give which series are
# shown after each click.
LEGEND_CLICKS = f"""((clicks) => {{{FIND_CHART}
  if (!chart) return null;
  const legend = chart.options.plugins.legend;
  const shown = () => chart.data.datasets.map((_, i) => chart.isDatasetVisible(i));
  return clicks.map(([at, ctrl]) => {{
    const item = chart.legend.legendItems.find((one) => one.datasetIndex === at);
    legend.onClick({{native: {{ctrlKey: ctrl, metaKey: false}}}}, item, chart.legend);
    return shown();
  }});
}})"""


def test_a_click_on_the_legend_shows_its_series_alone(browser: Browser, host: str) -> None:
    chart = {
        "kind": "line",
        "labels": ["Jun", "Jul"],
        "series": [{"name": name, "values": [1, 2]} for name in ["Food", "Rent", "Tea"]],
    }
    body = [["div", {"data-chart": json.dumps(chart)}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, CHART_LAYOUT)
    clicks = [[1, False], [2, True], [1, True], [2, False], [0, False], [0, True]]
    shown = browser.evaluate(f"{LEGEND_CLICKS}({json.dumps(clicks)})")
    assert shown == [
        [False, True, False],  # Rent alone
        [False, True, True],  # Ctrl adds Tea
        [False, False, True],  # and takes Rent away
        [True, True, True],  # Tea was alone: all again
        [True, False, False],  # Food alone
        [True, True, True],  # taking the last one away shows them all
    ]


def test_a_line_over_bars_has_its_own_axis_and_format(browser: Browser, host: str) -> None:
    chart = {
        "kind": "stacked-bar",
        "labels": ["Jun", "Jul"],
        "series": [
            {"name": "Food", "values": [400, 500]},
            {"name": "Rent", "values": [900, 900]},
            {"name": "Margin", "values": [0.31, 0.28], "kind": "line", "axis": "y2"},
        ],
        "y1": {"format": "currency:EUR"},
        "y2": {"title": "Margin", "format": "percent", "max": 1},
    }
    body = [["div", {"data-chart": json.dumps(chart)}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    drawn = wait_for(browser, CHART_LAYOUT)
    assert [t[:2] for t in drawn["types"]] == [["bar", "y"], ["bar", "y"], ["line", "y2"]]
    # The line is drawn last, over the bars.
    assert drawn["types"][2][2] < drawn["types"][0][2]
    assert drawn["legend"] == ["Food", "Rent", "Margin"]
    # y1 is y: the bars' axis, on the left. y2 is on the right, with its own title and format.
    (left, money, none), (right, rate, title) = drawn["axes"]["y"], drawn["axes"]["y2"]
    assert (left, right) == ("left", "right")
    assert (none, title) == (None, "Margin")
    # The bars stack to 1,400 on the left.
    assert money.startswith("€") and float(money[1:].rstrip("K")) >= 1.4
    # The margin is in percent on the right, up to the 100% its span covers.
    assert rate == "100%"
    cells = browser.evaluate(f"[...{DOC}.querySelectorAll('td')].map(c => c.textContent)")
    assert cells == ["€400.00", "€900.00", "31%", "€500.00", "€900.00", "28%"]


def test_lines_on_the_bars_axis_are_never_stacked(browser: Browser, host: str) -> None:
    chart = {
        "kind": "stacked-bar",
        "labels": ["Jun", "Jul"],
        "series": [
            {"name": "Food", "values": [400, 500]},
            {"name": "Rent", "values": [900, 900]},
            {"name": "Budget", "values": [1200, 1200], "kind": "line"},
            {"name": "Target", "values": [1000, 1000], "kind": "line"},
        ],
    }
    body = [["div", {"data-chart": json.dumps(chart)}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    # Where each line's points are, and where 1,200 and 1,000 are on the axis they share: two
    # lines are stacked neither on the bars nor on each other.
    drawn = f"""(() => {{{FIND_CHART}
      if (!chart) return null;
      const y = chart.scales.y;
      const points = [2, 3].map((i) => chart.getDatasetMeta(i).data.map((p) => Math.round(p.y)));
      const at = [1200, 1000].map((v) => Math.round(y.getPixelForValue(v)));
      return [points, at, Object.keys(chart.scales)];
    }})()"""
    points, (budget, target), scales = wait_for(browser, drawn)
    assert points == [[budget, budget], [target, target]]
    assert "y2" not in scales


PLUS = [["path", {"d": "M5 12h14"}], ["path", {"d": "M12 5v14"}]]
# What the computed style of an element of the frame says, for each property.
STYLE = f"""((selector, ...names) => {{
  const style = getComputedStyle({DOC}.querySelector(selector));
  return names.map((name) => style.getPropertyValue(name));
}})"""


def test_an_icon_takes_the_colour_and_size_of_its_text_in_both_themes(
    browser: Browser, host: str
) -> None:
    button = ["button", {}, ["span", {"data-icon": "plus"}], " Ajouter"]
    body = [["form", {"data-view": ""}, button]]
    show(browser, host, {"board": screen("board", body, icons={"plus": PLUS})}, "board")
    paths = browser.evaluate(
        f"[...{DOC}.querySelectorAll('button svg path')].map(p => p.getAttribute('d'))"
    )
    assert paths == ["M5 12h14", "M12 5v14"]
    assert browser.evaluate(f"{DOC}.querySelector('button').innerText.trim()") == "Ajouter"
    colours = {}
    for theme in ["light", "dark"]:
        set_theme(browser, theme)
        text, size = browser.evaluate(f"{STYLE}('button', 'color', 'font-size')")
        stroke, width, height = browser.evaluate(
            f"{STYLE}('button svg', 'stroke', 'width', 'height')"
        )
        assert stroke == text
        assert width == height == size
        colours[theme] = text
    assert colours["light"] != colours["dark"]


def test_an_icon_alone_in_a_square_button_is_a_quarter_larger(browser: Browser, host: str) -> None:
    close = [
        "button",
        {"class": "icon small", "aria-label": "Close"},
        ["span", {"data-icon": "plus"}],
    ]
    body = [["form", {"data-view": ""}, close]]
    show(browser, host, {"board": screen("board", body, icons={"plus": PLUS})}, "board")
    (size,) = browser.evaluate(f"{STYLE}('button', 'font-size')")
    width, height = browser.evaluate(f"{STYLE}('button svg', 'width', 'height')")
    assert width == height == f"{float(size.removesuffix('px')) * 1.25:g}px"


def test_only_the_shapes_of_an_icon_are_drawn(browser: Browser, host: str) -> None:
    hostile = [
        ["path", {"d": "M5 12h14", "onload": "window.parent.pwned = 1", "style": "x"}],
        ["image", {"href": "https://example.com/x.png"}],
        ["script", {}, "window.parent.pwned = 2"],
        ["foreignObject", {}],
        ["circle", {"cx": "1", "cy": "1", "r": "1", "fill": "url(https://example.com/x)"}],
        ["use", {"href": "#x"}],
        "text",
    ]
    body = [
        ["h2", {}, ["span", {"data-icon": "plus"}], " Ajouter"],
        ["p", {}, ["span", {"data-icon": "x"}], " Not sent"],
    ]
    show(browser, host, {"board": screen("board", body, icons={"plus": hostile})}, "board")
    drawn = browser.evaluate(
        f"[...{DOC}.querySelectorAll('#screen svg *')]"
        ".map(e => [e.tagName, ...[...e.attributes].map(a => a.name)])"
    )
    assert drawn == [["path", "d"], ["circle", "cx", "cy", "r"]]
    # An icon the server sent no drawing for is left empty.
    assert browser.evaluate(f"{DOC}.querySelector('p svg')") is None
    assert browser.evaluate("window.pwned") is None


# The value axis of the screen's chart: its lowest and highest value, and every tick it wrote.
VALUE_AXIS = f"""(() => {{{FIND_CHART}
  if (!chart) return null;
  const y = chart.scales.y;
  return {{min: y.min, max: y.max, ticks: y.ticks.map((t) => t.label)}};
}})()"""


def test_a_line_fits_its_axis_to_a_narrow_band(browser: Browser, host: str) -> None:
    def chart(kind: str) -> list[Any]:
        """A chart of monthly uptime near 100%, in percent."""
        spec = {
            "kind": kind,
            "labels": ["Jul", "Aug", "Sep", "Oct"],
            "series": [{"name": "Uptime", "values": [0.991, 0.995, 0.993, 0.999]}],
            "y": {"format": "percent"},
        }
        return [["div", {"data-chart": json.dumps(spec)}]]

    screens = {kind: screen(kind, chart(kind)) for kind in ("line", "bar")}
    show(browser, host, screens, "line")
    line = wait_for(browser, VALUE_AXIS)
    # The axis spans about the values, and no two ticks read the same.
    assert 0.98 <= line["min"] <= 0.991 and 0.999 <= line["max"] <= 1.01
    assert len(set(line["ticks"])) == len(line["ticks"]) > 2
    show(browser, host, screens, "bar")
    bar = wait_for(browser, VALUE_AXIS)
    # A bar's length is its value, so its axis starts at zero.
    assert bar["min"] == 0


CATEGORIES = ["Food", "Rent", "Leisure"]


def expenses_grid(count: int, *, wide: bool = False) -> dict[str, Any]:
    """A grid of `count` made-up expenses: a shop, a day, a category and an amount, with
    four more columns of figures when it is `wide`."""
    columns: list[dict[str, Any]] = [
        {"field": "paid_to", "header": "Paid to"},
        {"field": "day", "header": "Day", "format": "date"},
        {"field": "category"},
        {"field": "amount", "header": "Amount", "format": "currency:EUR", "total": "sum"},
    ]
    if wide:
        columns += [{"field": f"q{n}", "header": f"Q{n}", "format": "integer"} for n in range(4)]
    rows = [
        {
            "paid_to": f"Shop {n}",
            "day": f"2026-{1 + n % 12:02d}-{1 + n % 28:02d}",
            "category": CATEGORIES[n % 3],
            "amount": n + 1.5,
            **({f"q{q}": 1000 * n + q for q in range(4)} if wide else {}),
        }
        for n in range(count)
    ]
    return {"columns": columns, "rows": rows}


def euros(amount: float) -> str:
    """An amount as the grid writes it."""
    return f"€{amount:,.2f}"


GRID = f"{DOC}.querySelector('.s-grid')"
# The text of each cell of the grid's body, row by row.
GRID_ROWS = (
    f"[...{GRID}.querySelectorAll('tbody tr')].map((r) => [...r.children].map((c) => "
    "c.textContent))"
)
# The text of each cell of the grid's footer.
GRID_TOTALS = f"[...{GRID}.querySelectorAll('tfoot td, tfoot th')].map((c) => c.textContent)"
# Where the grid's rows are among its pages, as it says.
GRID_SHOWN = f"{GRID}.querySelector('.s-grid-shown').textContent"
# How each header of the grid says its rows are sorted.
GRID_SORT = f"[...{GRID}.querySelectorAll('thead th')].map((th) => th.getAttribute('aria-sort'))"


def shown(first: int, last: int, rows: int) -> str:
    """Where a grid's rows are among its pages, as it says, such as 1 to 25 of 42."""
    return f"{first}\N{EN DASH}{last} of {rows}"


def press(browser: Browser, text: str) -> None:
    """Press the grid's button that reads or is labelled `text`, or tick its box labelled so."""
    found = browser.evaluate(f"""(() => {{
      const all = [...{GRID}.querySelectorAll('button, label.s-grid-choice')];
      const one = all.find((e) => e.textContent.trim() === {json.dumps(text)}
        || e.getAttribute('aria-label') === {json.dumps(text)});
      if (!one) return false;
      (one.tagName === 'LABEL' ? one.querySelector('input') : one).click();
      return true;
    }})()""")
    assert found, f"no {text!r} in the grid"


def enter(browser: Browser, text: str, legend: str | None = None, label: str = "") -> None:
    """Type `text` in the grid's search, or in the field `label` of its filter `legend`."""
    browser.evaluate(f"""(() => {{
      const legend = {json.dumps(legend)};
      let field = {GRID}.querySelector('input[type=search]');
      if (legend) {{
        const set = [...{GRID}.querySelectorAll('fieldset')].find(
          (f) => f.querySelector('legend').textContent === legend);
        field = [...set.querySelectorAll('label')].find(
          (l) => l.textContent.trim() === {json.dumps(label)}).querySelector('input');
      }}
      field.value = {json.dumps(text)};
      field.dispatchEvent(new Event('input', {{bubbles: true}}));
    }})()""")


def test_a_grid_sorts_searches_filters_and_pages_its_rows(browser: Browser, host: str) -> None:
    grid = expenses_grid(42)
    amounts = [row["amount"] for row in grid["rows"]]
    body = [["div", {"data-grid": json.dumps(grid), "aria-label": "Expenses"}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    rows = browser.evaluate(GRID_ROWS)
    assert len(rows) == 25
    # A date reads as people write it, an amount in its currency, a header without one as
    # its field.
    assert rows[0] == ["Shop 0", "1 Jan 2026", "Food", "€1.50"]
    assert browser.evaluate(f"{GRID}.querySelectorAll('thead th')[2].textContent") == "Category"
    assert browser.evaluate(GRID_SHOWN) == shown(1, 25, 42)
    assert browser.evaluate(GRID_TOTALS) == ["Total", "", "", euros(sum(amounts))]
    # Every control is a button or a labelled field, so a keyboard and a screen reader reach it.
    assert browser.evaluate(
        f"[...{GRID}.querySelectorAll('thead th')].every((th) => "
        "th.querySelector('button[type=button]'))"
    )
    assert browser.evaluate(
        f"[...{GRID}.querySelectorAll('input')].every((i) => "
        "i.labels.length || i.getAttribute('aria-label'))"
    )

    # A header's arrow shows only once it sorts, on the side away from where its values line
    # up: after a text's header, before a number's.
    arrow = f"[...{GRID}.querySelectorAll('.s-grid-arrow')].map((a) => getComputedStyle(a).opacity)"
    assert browser.evaluate(arrow) == ["0"] * 4
    after = (
        f"[...{GRID}.querySelectorAll('.s-grid-sort')].map((b) => "
        "b.querySelector('.s-grid-arrow').getBoundingClientRect().left"
        " > b.getBoundingClientRect().left + 1)"
    )
    assert browser.evaluate(after) == [True, True, True, False]
    # A header sorts up, then down, then as the view sent the rows.
    press(browser, "Amount")
    assert browser.evaluate(GRID_SORT) == ["none", "none", "none", "ascending"]
    # Its arrow fades in.
    wait_for(browser, f"{arrow}[3] === '1'")
    assert browser.evaluate(GRID_ROWS)[0][3] == "€1.50"
    press(browser, "Amount")
    assert browser.evaluate(GRID_SORT)[3] == "descending"
    assert browser.evaluate(GRID_ROWS)[0][3] == "€42.50"
    press(browser, "Amount")
    assert browser.evaluate(GRID_SORT) == ["none"] * 4
    assert browser.evaluate(GRID_ROWS) == rows
    # Dates sort by day, not by their words, and text as people sort it: Shop 2 before Shop 10.
    press(browser, "Day")
    press(browser, "Day")
    assert browser.evaluate(GRID_ROWS)[0][1] == "24 Dec 2026"
    press(browser, "Paid to")
    names = [row[0] for row in browser.evaluate(GRID_ROWS)]
    assert names[:12] == [f"Shop {n}" for n in range(12)]
    press(browser, "Paid to")
    press(browser, "Paid to")

    # Pages, 25 rows each.
    press(browser, "Next")
    assert browser.evaluate(GRID_SHOWN) == shown(26, 42, 42)
    assert len(browser.evaluate(GRID_ROWS)) == 17
    disabled = (
        f"['Previous', 'Next'].map((t) => [...{GRID}.querySelectorAll('button')]"
        ".find((b) => b.getAttribute('aria-label') === t).disabled)"
    )
    # Two pages need no buttons to go straight to the first or the last.
    assert browser.evaluate(f"{GRID}.querySelectorAll('.s-grid-page').length") == 2
    assert browser.evaluate(disabled) == [False, True]
    press(browser, "Previous")
    assert browser.evaluate(disabled) == [True, False]

    # The search matches any cell's shown text, whatever its case.
    enter(browser, "shop 4")
    assert [row[0] for row in browser.evaluate(GRID_ROWS)] == ["Shop 4", "Shop 40", "Shop 41"]
    assert browser.evaluate(GRID_SHOWN) == shown(1, 3, 3)
    # Rows that fit on one page show no page buttons.
    assert browser.evaluate(f"{GRID}.querySelector('.s-grid-pager .group').offsetHeight") == 0
    assert browser.evaluate(GRID_TOTALS)[3] == euros(amounts[4] + amounts[40] + amounts[41])

    # The filters open behind their button, and narrow the search's rows further.
    toggle = f"[...{GRID}.querySelectorAll('button')].find((b) => b.textContent === 'Filters')"
    assert browser.evaluate(f"{toggle}.getAttribute('aria-expanded')") == "false"
    press(browser, "Filters")
    assert browser.evaluate(f"{toggle}.getAttribute('aria-expanded')") == "true"
    assert browser.evaluate(f"{GRID}.querySelector('.s-grid-panel').offsetHeight > 0")
    # A category is ticked from its values, as it has few of them.
    press(browser, "Rent")
    assert [row[0] for row in browser.evaluate(GRID_ROWS)] == ["Shop 4", "Shop 40"]
    assert browser.evaluate(f"{toggle}.textContent") == "Filters"
    # Its badge counts the panel's filters, not the search, which shows its own words.
    assert browser.evaluate(f"{toggle}.querySelector('.badge').dataset.count") == "1"
    press(browser, "Clear filters")
    assert browser.evaluate(GRID_SHOWN) == shown(1, 25, 42)
    assert browser.evaluate(f"{GRID}.querySelector('input[type=search]').value") == ""
    assert browser.evaluate(f"{GRID}.querySelectorAll('input:checked').length") == 0

    # A number is filtered from and to. The totals add up every row that passes, on every page.
    enter(browser, "2", "Amount", "From")
    assert browser.evaluate(GRID_SHOWN) == shown(1, 25, 41)
    assert browser.evaluate(GRID_TOTALS)[3] == euros(sum(amounts[1:]))
    enter(browser, "20", "Amount", "To")
    assert browser.evaluate(GRID_SHOWN) == shown(1, 18, 18)
    enter(browser, "", "Amount", "From")
    enter(browser, "", "Amount", "To")
    # A date too, and a text with too many values to tick is matched by what it contains.
    enter(browser, "2026-12-01", "Day", "From")
    assert {row[1][-8:] for row in browser.evaluate(GRID_ROWS)} == {"Dec 2026"}
    enter(browser, "", "Day", "From")
    enter(browser, "shop 3", "Paid to", "Contains")
    assert browser.evaluate(GRID_SHOWN) == shown(1, 11, 11)

    # No row matches: the grid says so, with a way to clear the filters.
    enter(browser, "nothing like it")
    assert browser.evaluate(GRID_ROWS) == [["No row matches. Clear filters"]]
    assert browser.evaluate(f"{GRID}.querySelector('.s-grid-pager').offsetHeight") == 0
    browser.evaluate(f"{GRID}.querySelector('tbody button').click()")
    assert browser.evaluate(GRID_SHOWN) == shown(1, 25, 42)
    # The grid is drawn with the classes a screen has, and its own: no daisyUI.
    used = browser.evaluate(
        f"[...new Set([...{GRID}.querySelectorAll('[class]')].flatMap((e) => [...e.classList]))]"
    )
    own = [name for name in used if not name.startswith(("s-", vocabulary.PREFIX))]
    assert own and set(own) <= set(vocabulary.CLASSES), own


def test_a_long_grid_goes_straight_to_its_first_and_last_pages(browser: Browser, host: str) -> None:
    body = [["div", {"data-grid": json.dumps(expenses_grid(80))}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    press(browser, "Last page")
    assert browser.evaluate(GRID_SHOWN) == shown(76, 80, 80)
    press(browser, "Previous")
    assert browser.evaluate(GRID_SHOWN) == shown(51, 75, 80)
    press(browser, "First page")
    assert browser.evaluate(GRID_SHOWN) == shown(1, 25, 80)
    # Narrowed to two pages, the grid hides the buttons to its ends.
    enter(browser, "food")
    assert browser.evaluate(GRID_SHOWN) == shown(1, 25, 27)
    pages = f"[...{GRID}.querySelectorAll('.s-grid-page')].filter((b) => b.offsetWidth).length"
    assert browser.evaluate(pages) == 2


def test_a_page_button_that_turns_off_hands_the_focus_to_the_other_side(
    browser: Browser, host: str
) -> None:
    body = [["div", {"data-grid": json.dumps(expenses_grid(80))}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # Four pages: each button, and the one with the focus once it is pressed.
    turns = [
        ("Next", "Next"),
        ("Last page", "Previous"),
        ("Previous", "Previous"),
        ("Next", "Previous"),
        ("First page", "Next"),
        ("Next", "Next"),
        ("Previous", "Next"),
    ]
    for name, focused in turns:
        browser.evaluate(f"{GRID}.querySelector('.s-grid-page[aria-label=\"{name}\"]').focus()")
        press(browser, name)
        assert browser.evaluate(f"{DOC}.activeElement.ariaLabel") == focused, name


def test_a_range_s_fields_say_its_column_s_least_and_most_values(
    browser: Browser, host: str
) -> None:
    columns = [
        {"field": "amount", "format": "currency:EUR"},
        {"field": "share", "format": "percent"},
        {"field": "day", "format": "date:short"},
    ]
    rows = [
        {"amount": 4.5, "share": 0.255, "day": "2026-12-01"},
        {"amount": 120, "share": 0.07, "day": "2026-11-03"},
    ]
    grid = {"columns": columns, "rows": rows, "tools": ["filters"]}
    body = [["div", {"data-grid": json.dumps(grid)}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    fields = (
        f"[...{GRID}.querySelectorAll('.s-grid-panel input')]"
        ".map((i) => [i.type, i.placeholder, i.min, i.max])"
    )
    # A percent as people write it, 7 and never 7.000000000000001, and a date as its limits.
    assert browser.evaluate(fields) == [
        ["number", "4.5", "", ""],
        ["number", "120", "", ""],
        ["number", "7", "", ""],
        ["number", "25.5", "", ""],
        ["date", "", "2026-11-03", "2026-12-01"],
        ["date", "", "2026-11-03", "2026-12-01"],
    ]


def test_a_small_grid_only_sorts_and_writes_every_cell_as_text(browser: Browser, host: str) -> None:
    grid = expenses_grid(3)
    grid["rows"][1]["paid_to"] = "<b>Bold</b>"
    empty = {**grid, "rows": []}
    body = [["div", {"data-grid": json.dumps(grid)}], ["div", {"data-grid": json.dumps(empty)}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # No search, filters or pages for three rows.
    assert browser.evaluate(f"{GRID}.querySelectorAll('input, .s-grid-pager').length") == 0
    assert [row[0] for row in browser.evaluate(GRID_ROWS)] == ["Shop 0", "<b>Bold</b>", "Shop 2"]
    assert browser.evaluate(f"{DOC}.querySelector('#screen b')") is None
    press(browser, "Amount")
    press(browser, "Amount")
    assert [row[3] for row in browser.evaluate(GRID_ROWS)] == ["€3.50", "€2.50", "€1.50"]
    # A grid without rows says so.
    second = f"{DOC}.querySelectorAll('.s-grid')[1]"
    assert browser.evaluate(f"{second}.querySelector('tbody').textContent") == "No rows"


GRID_TOOLS = ["sort", "search", "filters", "pages"]
# Which of its tools the grid shows: headers that sort, a search, a Filters button and pages.
GRID_TOOLS_SHOWN = f"""(() => ({{
  sort: {GRID}.querySelectorAll('thead button.s-grid-sort').length > 0,
  search: !!{GRID}.querySelector('input[type=search]'),
  filters: [...{GRID}.querySelectorAll('button')].some((b) => b.textContent === 'Filters'),
  pages: !!{GRID}.querySelector('.s-grid-pager'),
}}))()"""


@pytest.mark.parametrize("left_out", GRID_TOOLS)
def test_a_grid_shows_only_the_tools_it_lists(browser: Browser, host: str, left_out: str) -> None:
    # Five rows, which show sort alone when the grid lists no tools.
    grid = {**expenses_grid(5), "tools": [tool for tool in GRID_TOOLS if tool != left_out]}
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-grid": json.dumps(grid)}]])},
        "board",
    )
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert browser.evaluate(GRID_TOOLS_SHOWN) == {tool: tool != left_out for tool in GRID_TOOLS}
    if left_out == "sort":
        # Its headers are words alone, which say nothing of a sort.
        assert browser.evaluate(f"{GRID}.querySelector('thead th').textContent") == "Paid to"
        assert browser.evaluate(GRID_SORT) == [None] * 4
    if left_out == "pages":
        # Its count is said to a screen reader alone, as its search changes the rows.
        count = f"{GRID}.querySelector('.s-grid-shown')"
        assert browser.evaluate(f"{count}.getAttribute('aria-live')") == "polite"
        assert browser.evaluate(f"{count}.offsetWidth <= 1") is True
        enter(browser, "shop 4")
        assert browser.evaluate(GRID_SHOWN) == shown(1, 1, 1)
    if left_out == "search":
        press(browser, "Filters")
        enter(browser, "shop 3", "Paid to", "Contains")
        assert browser.evaluate(GRID_ROWS)[0][0] == "Shop 3"
    if left_out == "filters":
        enter(browser, "rent")
        assert browser.evaluate(GRID_SHOWN) == shown(1, 2, 2)


def test_a_grid_without_pages_or_tools_shows_every_row(browser: Browser, host: str) -> None:
    unpaged = {**expenses_grid(42), "tools": ["sort", "search"]}
    bare = {**expenses_grid(42), "tools": []}
    body = [["div", {"data-grid": json.dumps(unpaged)}], ["div", {"data-grid": json.dumps(bare)}]]
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # Every row, in the grid's box, which scrolls down past a phone's height.
    assert len(browser.evaluate(GRID_ROWS)) == 42
    assert browser.evaluate(GRID_SHOWN) == shown(1, 42, 42)
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    assert browser.evaluate(f"{box}.scrollHeight > {box}.clientHeight + 200") is True
    press(browser, "Amount")
    press(browser, "Amount")
    assert browser.evaluate(GRID_ROWS)[0][3] == "€42.50"
    # A search that matches nothing is said aloud too.
    enter(browser, "nothing at all")
    assert browser.evaluate(f"{GRID}.querySelector('.s-grid-shown').hidden") is False
    assert browser.evaluate(GRID_SHOWN) == "No row matches."
    enter(browser, "")
    # No tools: the table alone, with no count, even for a screen reader.
    second = f"{DOC}.querySelectorAll('.s-grid')[1]"
    assert browser.evaluate(f"{second}.querySelectorAll('tbody tr').length") == 42
    assert browser.evaluate(f"{second}.childElementCount") == 1
    assert browser.evaluate(f"{second}.querySelectorAll('button, input').length") == 0


def test_a_compact_grid_is_as_tall_as_a_small_table(browser: Browser, host: str) -> None:
    grid = expenses_grid(12)
    # Without totals, as the plain table has no footer.
    columns = [{k: v for k, v in c.items() if k != "total"} for c in grid["columns"]]
    grid.update(columns=columns, tools=["sort"], density="compact")
    cells = [[str(row[c["field"]]) for c in columns] for row in grid["rows"]]
    table = [
        "table",
        {"class": "small"},
        ["thead", ["tr", *[["th", c.get("header", c["field"])] for c in columns]]],
        ["tbody", *[["tr", *[["td", cell] for cell in row]] for row in cells]],
    ]
    body = [["div", {"data-grid": json.dumps(grid)}], table]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    heights = browser.evaluate(
        f"[...{DOC}.querySelectorAll('table')].map((t) => t.getBoundingClientRect().height)"
    )
    assert len(heights) == 2 and abs(heights[0] - heights[1]) <= 1, heights
    # Every row, with no search and no pages.
    assert len(browser.evaluate(GRID_ROWS)) == 12
    assert browser.evaluate(f"{GRID}.querySelectorAll('input, .s-grid-pager').length") == 0
    # A grid of normal density keeps its taller rows.
    normal = [["div", {"data-grid": json.dumps({**grid, "density": "normal"})}]]
    show(browser, host, {"board": screen("board", normal)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    taller = browser.evaluate(f"{GRID}.querySelector('table').getBoundingClientRect().height")
    assert taller > heights[0] + 50


def test_a_wide_grid_scrolls_sideways_with_its_first_column_pinned(
    browser: Browser, host: str
) -> None:
    body = [["div", {"data-grid": json.dumps(expenses_grid(30, wide=True))}]]
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    # The page keeps to the phone's width: only the grid's own box scrolls.
    assert browser.evaluate(f"{DOC}.documentElement.scrollWidth") <= 390
    assert browser.evaluate(f"{box}.scrollWidth > {box}.clientWidth + 150") is True
    # The search and the Filters button share a row that fits.
    assert browser.evaluate(f"{GRID}.querySelector('.s-grid-bar').scrollWidth <= 390") is True
    places = f"""(() => {{
      const box = {box};
      const left = (cell) => Math.round(cell.getBoundingClientRect().left
        - box.getBoundingClientRect().left);
      return [...box.querySelectorAll('tr')].slice(0, 2).map((row) => [...row.children].map(left));
    }})()"""
    header, first = browser.evaluate(places)
    browser.evaluate(f"{box}.scrollLeft = 150")
    wait_for(
        browser,
        f"{GRID}.classList.contains('s-grid') && {box}.classList.contains('s-grid-scrolled')",
    )
    # A sign shows on the right while more columns wait there.
    assert browser.evaluate(f"{box}.classList.contains('s-grid-more')") is True
    scrolled_header, scrolled_first = browser.evaluate(places)
    # The first column stays; every other cell, the header's too, moves.
    assert scrolled_header[0] == header[0] and scrolled_first[0] == first[0]
    moved = zip(header[1:] + first[1:], scrolled_header[1:] + scrolled_first[1:], strict=True)
    assert all(after == before - 150 for before, after in moved)


def test_a_grid_in_the_tab_a_person_chose_keeps_its_scroll(browser: Browser, host: str) -> None:
    form = ["form", {"data-view": ""}, ["button", {"class": "outline"}, "Refresh"]]
    tabs = json.loads(json.dumps(TABS))
    tabs[2] = ["div", {"role": "tabpanel"}, ["div", {"data-grid": json.dumps(expenses_grid(42))}]]
    show(browser, host, {"board": screen("board", [form, *tabs])}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    browser.evaluate(f"{DOC}.getElementById('b').click()")
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    browser.evaluate(f"{box}.scrollTop = 120")
    wait_for(browser, f"{box}.scrollTop === 120")
    # The layout selects the first tab, which hides the grid until the person's own shows again.
    browser.evaluate(f"window.left = {GRID}")
    submit(browser, "form")
    wait_for(browser, f"{GRID} !== window.left")
    assert browser.evaluate(f"[{box}.offsetHeight > 0, {box}.scrollTop]") == [True, 120]


def test_a_long_grid_keeps_its_header_and_totals_in_sight(browser: Browser, host: str) -> None:
    form = ["form", {"data-view": ""}, ["button", {"class": "outline"}, "Refresh"]]
    body = [form, ["div", {"data-grid": json.dumps(expenses_grid(42))}]]
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    # A page of 25 rows is taller than a phone shows: it scrolls down in the grid's own box,
    # since the frame grows to its content and the host's page scrolls it.
    assert browser.evaluate(f"{box}.scrollHeight > {box}.clientHeight + 200") is True
    assert browser.evaluate(f"{box}.clientHeight < 600") is True
    places = f"""(() => {{
      const box = {box}.getBoundingClientRect();
      const top = (cell) => Math.round(cell.getBoundingClientRect().top - box.top);
      const bottom = (cell) => Math.round(box.bottom - cell.getBoundingClientRect().bottom);
      const header = [...{GRID}.querySelectorAll('thead th')].map(top);
      const totals = [...{GRID}.querySelectorAll('tfoot :is(th, td)')].map(bottom);
      const first = top({GRID}.querySelector('tbody th'));
      return {{header, totals, first}};
    }})()"""
    before = browser.evaluate(places)
    browser.evaluate(f"{box}.scrollTop = 300")
    wait_for(browser, f"{box}.scrollTop === 300")
    after = browser.evaluate(places)
    # The rows move up under the header, which stays at the box's top, every cell of it; the
    # totals stay at its bottom.
    assert after["first"] < before["first"] - 250
    assert after["header"] == before["header"] and set(after["header"]) <= {0, 1}
    assert len(set(after["totals"])) == 1 and after["totals"][0] <= 2
    # The view laid out again leaves the rows where the person scrolled them.
    calls = browser.evaluate("window.calls.length")
    submit(browser, "form")
    wait_for(browser, f"window.calls.length > {calls}")
    wait_for(browser, f"{box}.scrollTop === 300")
    # Another page is read from its top.
    press(browser, "Next")
    wait_for(browser, f"{GRID_SHOWN} === {json.dumps(shown(26, 42, 42))}")
    assert browser.evaluate(f"{box}.scrollTop") == 0


# A made-up household's lines of spending, under the heading each sits in.
ESSENTIALS = ["Rent", "Energy", "Water", "Groceries", "Insurance", "Transport"]
EXTRAS = ["Books", "Cinema", "Concerts", "Gifts", "Restaurants", "Travel"]


def statement_grid() -> dict[str, Any]:
    """A grid of a made-up statement: 15 lines of income, 15 of living costs, with Essentials
    and Extras as headings over the lines indented under them, and 15 of savings."""
    columns = [
        {"field": "line", "header": "Line"},
        {"field": "kind", "header": "Kind"},
        {"field": "amount", "header": "Amount", "format": "currency:EUR", "total": "sum"},
    ]
    kinds = ["Fixed", "Variable"]
    rows: list[dict[str, Any]] = [
        {"section": "Income", "line": f"Client {n}", "kind": kinds[n % 2], "amount": 100 * n}
        for n in range(1, 16)
    ]
    for heading, lines in (("Essentials", ESSENTIALS), ("Extras", EXTRAS)):
        rows.append({"section": "Living costs", "line": heading, "amount": None})
        for n, line in enumerate(lines):
            rows.append(
                {
                    "section": "Living costs",
                    "line": line,
                    "kind": kinds[n % 2],
                    "amount": 10 + n,
                    "indent": 1,
                }
            )
            # Groceries has a line of its own under it.
            if line == "Groceries":
                rows.append(
                    {"section": "Living costs", "line": "Market", "kind": "Variable", "amount": 5}
                )
                rows[-1]["indent"] = 2
    rows += [
        {"section": "Savings", "line": f"Fund {n}", "kind": "Fixed", "amount": n}
        for n in range(1, 16)
    ]
    return {"columns": columns, "rows": rows, "group_by": "section"}


# The titles of the grid's groups it shows now, in order.
GRID_TITLES = f"[...{GRID}.querySelectorAll('tr.s-grid-title')].map((r) => r.textContent)"
# The text of the first cell of each row of the grid's body that is a row of data.
GRID_LINES = (
    f"[...{GRID}.querySelectorAll('tbody tr:not(.s-grid-title, .s-grid-subtotal)')]"
    ".map((r) => r.firstChild.textContent)"
)
# The text of each cell of the grid's subtotals.
GRID_SUBTOTALS = (
    f"[...{GRID}.querySelectorAll('tr.s-grid-subtotal')].map((r) => "
    "[...r.children].map((c) => c.textContent))"
)


def test_a_grouped_grid_pins_its_titles_and_totals_each_group(browser: Browser, host: str) -> None:
    grid = statement_grid()
    amounts = {
        title: sum(row["amount"] or 0 for row in grid["rows"] if row["section"] == title)
        for title in ("Income", "Living costs", "Savings")
    }
    compact = {**grid, "density": "compact", "tools": []}
    # A long title, a group named with a dash, and rows with no group or an empty one.
    titled = {
        "columns": [
            {"field": "line"},
            *[{"field": f"q{n}", "format": "currency:EUR"} for n in range(5)],
        ],
        "rows": [
            {"section": section, "line": line, **{f"q{n}": 123456 for n in range(5)}}
            for section, line in (
                ("Everything spent on the house", "Rent"),
                ("—", "Dashed"),
                (None, "Loose"),
                ("", "Blank"),
            )
        ],
        "group_by": "section",
        "tools": [],
    }
    body = [["div", {"data-grid": json.dumps(g)}] for g in (grid, compact, titled)]
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # The titles pin under the header once the script has measured it, as the frame is next
    # drawn: a busy browser may not have drawn it yet.
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    wait_for(browser, f"{box}.style.getPropertyValue('--s-grid-head') !== ''")
    # Each group is a body of its own, titled, and its subtotal follows its last row. The page
    # counts rows of data alone: a group it cuts has its subtotal where it ends.
    assert browser.evaluate(f"{GRID}.querySelectorAll('tbody').length") == 2
    assert browser.evaluate(GRID_TITLES) == ["Income", "Living costs"]
    assert browser.evaluate(GRID_SUBTOTALS) == [["Total Income", "", euros(amounts["Income"])]]
    assert browser.evaluate(GRID_SHOWN) == shown(1, 25, 45)
    assert browser.evaluate(GRID_TOTALS) == ["Total", "", euros(sum(amounts.values()))]
    # A line sits in from its heading, and by less in a compact grid.
    indents = f"""[...{DOC}.querySelectorAll('.s-grid')].slice(0, 2).map((g) => ['Essentials',
      'Rent', 'Market'].map((line) => [...g.querySelectorAll('tbody th')]
      .find((th) => th.textContent === line)).map((th) => th && parseFloat(
        getComputedStyle(th).paddingLeft)))"""
    (_, rent, _), (heading, small, market) = browser.evaluate(indents)
    assert heading < small < market and small < rent
    assert (
        browser.evaluate(
            f"[...{DOC}.querySelectorAll('.s-grid')][1].querySelectorAll('.s-grid-subtotal').length"
        )
        == 3
    )

    # A group's title stays just under the header while its rows scroll under it.
    pinned = f"""(() => {{
      const box = {GRID}.querySelector('.s-grid-scroll');
      const header = {GRID}.querySelector('thead th').getBoundingClientRect();
      const cell = {DOC}.elementFromPoint(header.left + 20, header.bottom + 2).closest('th, td');
      const row = cell.closest('tr');
      return {{title: row.classList.contains('s-grid-title') ? row.textContent : null,
               gap: cell.getBoundingClientRect().top - header.bottom, top: box.scrollTop}};
    }})()"""
    assert browser.evaluate(pinned) == {"title": "Income", "gap": 0, "top": 0}
    browser.evaluate(f"{box}.scrollTop = 300")
    wait_for(browser, f"{box}.scrollTop === 300")
    after = browser.evaluate(pinned)
    assert after["title"] == "Income" and abs(after["gap"]) <= 1
    # Past the next group's title, that one is pinned instead.
    browser.evaluate(f"""(() => {{
      const box = {box};
      const title = {GRID}.querySelectorAll('tr.s-grid-title')[1];
      box.scrollTop += title.getBoundingClientRect().top - box.getBoundingClientRect().top + 120;
    }})()""")
    wait_for(browser, f"{box}.scrollTop > 400")
    after = browser.evaluate(pinned)
    assert after["title"] == "Living costs" and abs(after["gap"]) <= 1

    # The next page titles the group it cut again, and gives its subtotal, over all its rows.
    press(browser, "Next")
    assert browser.evaluate(GRID_TITLES) == ["Living costs", "Savings"]
    assert browser.evaluate(GRID_LINES)[0] == "Cinema"
    assert browser.evaluate(GRID_SUBTOTALS) == [
        ["Total Living costs", "", euros(amounts["Living costs"])],
        ["Total Savings", "", euros(amounts["Savings"])],
    ]
    press(browser, "Previous")

    # A filter hides rows, and the subtotals follow; a group with no row left is hidden.
    press(browser, "Filters")
    press(browser, "Variable")
    variable = [row for row in grid["rows"] if row.get("kind") == "Variable"]
    assert browser.evaluate(GRID_SHOWN) == shown(1, len(variable), len(variable))
    assert browser.evaluate(GRID_TITLES) == ["Income", "Living costs"]
    assert browser.evaluate(GRID_SUBTOTALS) == [
        [f"Total {title}", "", euros(sum(r["amount"] for r in variable if r["section"] == title))]
        for title in ("Income", "Living costs")
    ]
    press(browser, "Clear filters")

    # A search matches a group's title too.
    enter(browser, "living")
    assert browser.evaluate(GRID_TITLES) == ["Living costs"]
    assert browser.evaluate(GRID_SHOWN) == shown(1, 15, 15)
    # A sort keeps a line under its heading: the headings sort among themselves, and the
    # lines under each among themselves.
    press(browser, "Line")
    press(browser, "Line")
    extras = sorted(EXTRAS, reverse=True)
    essentials = sorted(ESSENTIALS, reverse=True)
    at = essentials.index("Groceries") + 1
    essentials[at:at] = ["Market"]
    assert browser.evaluate(GRID_LINES) == ["Extras", *extras, "Essentials", *essentials]
    enter(browser, "")
    # A sort never moves a group, and sorts the rows within each.
    press(browser, "Amount")
    press(browser, "Amount")
    assert browser.evaluate(GRID_TITLES) == ["Income", "Living costs"]
    assert browser.evaluate(GRID_LINES)[:3] == ["Client 15", "Client 14", "Client 13"]

    # A long title reads across its row, past the first column, which keeps its width. Rows
    # with no group, or an empty one, share one titled with a dash, apart from a group named so.
    third = f"{DOC}.querySelectorAll('.s-grid')[2]"
    assert browser.evaluate(f"""[...{third}.querySelectorAll('tr.s-grid-title')]
      .map((r) => r.textContent)""") == ["Everything spent on the house", "—", "—"]
    assert browser.evaluate(f"""[...{third}.querySelectorAll('tbody')].map((b) =>
      [...b.querySelectorAll('tr:not(.s-grid-title) > th')].map((th) => th.textContent))""") == [
        ["Rent"],
        ["Dashed"],
        ["Loose", "Blank"],
    ]
    browser.evaluate(f"{third}.scrollIntoView()")
    sideways = f"{third}.querySelector('.s-grid-scroll')"
    title = f"""(() => {{
      const th = {third}.querySelector('tr.s-grid-title > th'), words = th.firstChild;
      const text = words.getBoundingClientRect();
      const end = {DOC}.elementFromPoint(text.right - 2, (text.top + text.bottom) / 2);
      return {{first: {third}.querySelector('tbody tr:not(.s-grid-title) > th').offsetWidth,
               text: text.width, whole: words.scrollWidth <= words.clientWidth,
               seen: th.contains(end), left: text.left - {sideways}.getBoundingClientRect().left}};
    }})()"""
    found = browser.evaluate(title)
    assert found["first"] < found["text"] and found["whole"] and found["seen"], found
    # It stays in sight as the columns scroll sideways under it.
    browser.evaluate(f"{sideways}.scrollLeft = 100")
    wait_for(browser, f"{sideways}.scrollLeft === 100")
    assert browser.evaluate(title) == found


def test_a_grid_writes_every_decimal_its_numbers_have(browser: Browser, host: str) -> None:
    grid = {
        "columns": [
            {"field": "environment"},
            {"field": "uptime", "format": "percent", "total": "avg"},
            {"field": "minutes", "format": "number", "total": "avg"},
            {"field": "cost", "format": "currency:EUR", "total": "sum"},
        ],
        "rows": [
            {"environment": "Prod", "uptime": 0.99998, "minutes": 99.975, "cost": 12.5},
            {"environment": "Staging", "uptime": 0.99975, "minutes": 0.1 + 0.2, "cost": 0.125},
            {"environment": "Dev", "uptime": 1, "minutes": 3, "cost": 7},
        ],
    }
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-grid": json.dumps(grid)}]])},
        "board",
    )
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # An uptime is never rounded up to 100%: an SLA reads in its last decimals. A float's
    # leftovers from arithmetic are not decimals, and a currency keeps its cents.
    assert browser.evaluate(GRID_ROWS) == [
        ["Prod", "99.998%", "99.975", "€12.50"],
        ["Staging", "99.975%", "0.3", "€0.125"],
        ["Dev", "100%", "3", "€7.00"],
    ]
    # An average has one decimal more than its most precise value.
    assert browser.evaluate(GRID_TOTALS) == ["Total", "Avg 99.991%", "Avg 34.425", "€19.625"]


def test_a_grid_writes_its_numbers_in_the_digits_their_format_gives(
    browser: Browser, host: str
) -> None:
    grid = {
        "columns": [
            {"field": "line"},
            {"field": "whole", "format": "currency:EUR:1.0-0", "total": "sum"},
            {"field": "cents", "format": "currency:EUR:1.2-2", "total": "sum"},
            {"field": "up_to_two", "format": "number:1.0-2", "total": "avg"},
            {"field": "share", "format": "percent:1.1-1", "total": "avg"},
            {"field": "code", "format": "number:3.0-0"},
        ],
        "rows": [
            {"line": "Sales", "whole": 1295870.4, "cents": 12, "up_to_two": 1.234, "share": 0.255},
            {"line": "Refunds", "whole": -3.6, "cents": 0.125, "up_to_two": 2, "share": 0.1},
            {"line": "Fees", "whole": 0.5, "cents": 7.5, "up_to_two": 0.1 + 0.2, "share": 1},
        ],
    }
    for row, code in zip(grid["rows"], (7, 42, 1234), strict=True):
        row["code"] = code
    body = [["div", {"data-grid": json.dumps(grid)}]]
    screens = {"board": screen("board", body), "french": screen("french", body, language="fr")}
    show(browser, host, screens, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # Each number is rounded to the nearest of its digits, half away from zero.
    assert browser.evaluate(GRID_ROWS) == [
        ["Sales", "€1,295,870", "€12.00", "1.23", "25.5%", "007"],
        ["Refunds", "-€4", "€0.13", "2", "10.0%", "042"],
        ["Fees", "€1", "€7.50", "0.3", "100.0%", "1,234"],
    ]
    # A total is in its column's digits, an average too.
    assert browser.evaluate(GRID_TOTALS) == [
        "Total",
        "€1,295,867",
        "€19.63",
        "Avg 1.18",
        "Avg 45.2%",
        "",
    ]
    show(browser, host, screens, "french")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    spaced = browser.evaluate(f"{GRID_ROWS}[0][1]").replace("\u202f", " ").replace("\u00a0", " ")
    assert spaced == "1 295 870 €"


def test_a_grid_signs_its_gains_when_its_digits_start_with_a_plus(
    browser: Browser, host: str
) -> None:
    grid = {
        "columns": [
            {"field": "line"},
            {"field": "gain", "format": "currency:EUR:+1.0-0", "total": "sum"},
            {"field": "change", "format": "percent:+1.1-1"},
        ],
        "rows": [
            {"line": "Shares", "gain": 1295870.4, "change": 0.124},
            {"line": "Bonds", "gain": -3.6, "change": -0.05},
            {"line": "Cash", "gain": 0.2, "change": 0},
        ],
    }
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-grid": json.dumps(grid)}]])},
        "board",
    )
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # A value that rounds to zero takes no sign.
    assert browser.evaluate(GRID_ROWS) == [
        ["Shares", "+€1,295,870", "+12.4%"],
        ["Bonds", "-€4", "-5.0%"],
        ["Cash", "€0", "0.0%"],
    ]
    assert browser.evaluate(GRID_TOTALS) == ["Total", "+€1,295,867", ""]


def spaced(value: Any) -> Any:
    """What the grid or a chart wrote, with a language's unbreakable spaces as plain ones."""
    if isinstance(value, str):
        return value.replace("\u202f", " ").replace("\u00a0", " ")
    if isinstance(value, list):
        return [spaced(one) for one in value]
    return value


# A long line about a film, cut short on a phone.
AMELIE = "2001 · Jean-Pierre Jeunet · Audrey Tautou, Mathieu Kassovitz · Prime Video"
# Films with their pages, a line about each, and their reviews: an address that is no link, or
# none, shows its text alone.
FILMS: dict[str, Any] = {
    "columns": [
        {"field": "title", "header": "Film", "link": "page", "detail": "about"},
        {"field": "status"},
        {"field": "rating", "format": "number:1.1-1", "link": "reviews"},
    ],
    "rows": [
        {
            "title": "Carnage",
            "page": "https://films.example/carnage",
            "about": "2011 · Polanski · Canal+",
            "status": "Seen",
            "rating": 3.6,
            "reviews": "https://reviews.example/carnage",
        },
        {
            "title": "Zodiac",
            "page": "not an address",
            "about": "2007",
            "status": "To see",
            "rating": 4.2,
            "reviews": None,
        },
        {"title": "Alien", "page": "javascript:alert(1)", "about": "", "status": "To see"},
        {
            "title": "Amélie",
            "page": None,
            "about": AMELIE,
            "status": "Seen",
            "rating": 4.1,
            "reviews": "mailto:critic@example.com",
        },
    ],
    "tools": ["sort", "search", "filters"],
}
# The film of each row of the grid, as its first cell writes it above its detail.
GRID_FILMS = (
    f"[...{GRID}.querySelectorAll('tbody tr')].map((r) => r.children[0].firstChild.textContent)"
)


def test_a_grid_cell_opens_its_link_and_shows_its_detail_under_it(
    browser: Browser, host: str
) -> None:
    body = [["div", {"data-grid": json.dumps(FILMS)}]]
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # A cell links to its row's address, in any format; one that isn't a link shows its text.
    links = f"[...{GRID}.querySelectorAll('tbody a')]"
    assert browser.evaluate(f"{links}.map((a) => [a.textContent, a.getAttribute('role')])") == [
        ["Carnage", "link"],
        ["3.6", "link"],
        ["4.1", "link"],
    ]
    assert browser.evaluate(GRID_FILMS) == ["Carnage", "Zodiac", "Alien", "Amélie"]
    # It opens through the host, by a click or by Enter.
    browser.evaluate(f"{links}[0].click()")
    browser.evaluate(f"{links}[2].focus()")
    browser.evaluate(
        f"{links}[2].dispatchEvent(new KeyboardEvent('keydown', {{key: 'Enter', bubbles: true}}))"
    )
    wait_for(browser, "window.links.length === 2")
    assert browser.evaluate("window.links") == [
        "https://films.example/carnage",
        "mailto:critic@example.com",
    ]
    # The detail is a small muted line under the text, cut short on a phone, and the cell's
    # title holds both whole. A link's title says where it goes.
    details = f"[...{GRID}.querySelectorAll('tbody small.muted.s-grid-detail')]"
    assert browser.evaluate(f"{details}.map((d) => d.textContent)") == [
        "2011 · Polanski · Canal+",
        "2007",
        AMELIE,
    ]
    # Whether a detail of middling length fits depends on the font: a short one never is cut.
    cut = f"{details}.map((d) => d.scrollWidth > d.clientWidth)"
    assert browser.evaluate(cut)[1:] == [False, True]
    titles = f"[...{GRID}.querySelectorAll('tbody th')].map((th) => th.getAttribute('title'))"
    assert browser.evaluate(titles) == [None, None, None, f"Amélie\n{AMELIE}"]
    assert browser.evaluate(f"{links}.map((a) => a.title)") == [
        "https://films.example/carnage",
        "https://reviews.example/carnage",
        "mailto:critic@example.com",
    ]
    # The search reads the details...
    enter(browser, "polanski")
    assert browser.evaluate(GRID_FILMS) == ["Carnage"]
    enter(browser, "")
    # ...but a filter reads its cells alone, and the sort too.
    press(browser, "Filters")
    enter(browser, "polanski", "Film", "Contains")
    assert browser.evaluate(f"{GRID}.querySelector('.s-grid-empty') !== null")
    enter(browser, "", "Film", "Contains")
    press(browser, "Film")
    assert browser.evaluate(GRID_FILMS) == ["Alien", "Amélie", "Carnage", "Zodiac"]


def test_a_linked_cell_with_a_long_text_titles_its_link_with_both(
    browser: Browser, host: str
) -> None:
    long = "The Discreet Charm of the Bourgeoisie"
    grid = {
        "columns": [{"field": "title", "link": "page", "detail": "about"}],
        "rows": [{"title": long, "page": "https://films.example/charm", "about": "1972"}],
    }
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-grid": json.dumps(grid)}]])},
        "board",
    )
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody a'))")
    cell = f"{GRID}.querySelector('tbody th')"
    assert browser.evaluate(f"{cell}.title") == f"{long}\n1972"
    link = f"{cell}.querySelector('a').title"
    assert browser.evaluate(link) == f"{long}\n1972\nhttps://films.example/charm"


def test_a_custom_column_shows_one_field_and_sorts_by_its_own(browser: Browser, host: str) -> None:
    grid = {
        "columns": [
            {"field": "title", "header": "Film"},
            {"field": "minutes", "header": "Length", "format": "custom:length"},
            {"field": "seen", "header": "Seen", "format": "custom:seen_text", "total": "count"},
        ],
        "rows": [
            {"title": "Carnage", "minutes": 80, "length": "1 h 20", "seen": "2026-03-01"},
            {"title": "Zodiac", "minutes": 157, "length": "2 h 37", "seen": "2025-12-24"},
            {"title": "Short", "minutes": 9, "length": "9 min", "seen": None},
            {"title": "Alien", "minutes": None, "length": "", "seen": "2026-01-10"},
        ],
        "tools": ["sort", "search", "filters"],
    }
    seen = {"2026-03-01": "1 March", "2025-12-24": "Christmas", None: "Not yet"}
    for row in grid["rows"]:
        row["seen_text"] = seen.get(row["seen"], "10 Jan")
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-grid": json.dumps(grid)}]])},
        "board",
    )
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # Its cells show the other field's text, as text: on the left, with no total.
    assert browser.evaluate(GRID_ROWS) == [
        ["Carnage", "1 h 20", "1 March"],
        ["Zodiac", "2 h 37", "Christmas"],
        ["Short", "9 min", "Not yet"],
        ["Alien", "", "10 Jan"],
    ]
    ends = f"[...{GRID}.querySelectorAll('tbody td')].map((c) => c.className)"
    assert set(browser.evaluate(ends)) == {""}
    assert browser.evaluate(f"{GRID}.querySelector('tfoot')") is None

    def films() -> list[str]:
        return [row[0] for row in browser.evaluate(GRID_ROWS)]

    # It sorts by its own value, numbers as numbers and dates as dates, and an empty value
    # last either way: not by the words it shows.
    press(browser, "Length")
    assert films() == ["Short", "Carnage", "Zodiac", "Alien"]
    press(browser, "Length")
    assert films() == ["Zodiac", "Carnage", "Short", "Alien"]
    press(browser, "Seen")
    assert films() == ["Zodiac", "Alien", "Carnage", "Short"]
    press(browser, "Seen")
    assert films() == ["Carnage", "Alien", "Zodiac", "Short"]
    # The search and the filters read the text it shows.
    enter(browser, "christmas")
    assert films() == ["Zodiac"]
    enter(browser, "")
    press(browser, "Filters")
    enter(browser, "2 h", "Length", "Contains")
    assert films() == ["Zodiac"]


# Films and their lengths in seconds, as tojson writes a timedelta.
LENGTHS = {
    "Short": 45,
    "Feature": 5700,
    "Almost an hour": 3599.6,
    "Series": 187200,
    "Trailer": 150,
}


def test_a_grid_writes_lengths_of_time_and_filters_them_in_minutes(
    browser: Browser, host: str
) -> None:
    grid = {
        "columns": [
            {"field": "film"},
            {"field": "length", "format": "duration", "total": "sum"},
            {"field": "mean", "header": "Mean", "format": "duration", "total": "avg"},
        ],
        "rows": [{"film": f, "length": s, "mean": s} for f, s in LENGTHS.items()],
        "tools": ["sort", "filters"],
    }
    body = [["div", {"data-grid": json.dumps(grid)}]]
    screens = {"board": screen("board", body), "french": screen("french", body, language="fr")}
    show(browser, host, screens, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # Its two largest units, rounded to the smaller: 3599.6 s carries up to an hour.
    lengths = ["45 s", "1 h 35 min", "1 h", "2 d 4 h", "2 min 30 s"]
    assert spaced(browser.evaluate(GRID_ROWS)) == [
        [film, length, length] for film, length in zip(LENGTHS, lengths, strict=True)
    ]
    # Totals are durations too, and an average rounds to its smaller unit.
    assert spaced(browser.evaluate(GRID_TOTALS)) == ["Total", "2 d 7 h", "Avg 10 h 56 min"]
    # A duration is a number: on the right, and sorted by its value.
    ends = f"[...{GRID}.querySelectorAll('tbody tr > :nth-child(2)')].map((c) => c.className)"
    assert set(browser.evaluate(ends)) == {"layout-end layout-nowrap"}
    press(browser, "Length")
    films = [row[0] for row in browser.evaluate(GRID_ROWS)]
    assert films == ["Short", "Trailer", "Almost an hour", "Feature", "Series"]
    # Its range is typed in minutes, which its fields say, and its chip writes durations.
    press(browser, "Filters")
    placeholders = (
        f"[...{GRID}.querySelectorAll('fieldset')].find((f) => f.textContent.startsWith("
        "'Length')).querySelectorAll('input')"
    )
    assert browser.evaluate(f"[...{placeholders}].map((i) => i.placeholder)") == [
        "0 min",
        "3120 min",
    ]
    enter(browser, "59", "Length", "From")
    enter(browser, "100", "Length", "To")
    films = [row[0] for row in browser.evaluate(GRID_ROWS)]
    assert films == ["Almost an hour", "Feature"]
    chip = f"{GRID}.querySelector('.s-grid-chip').textContent"
    assert spaced(browser.evaluate(chip)) == "Length: 59 min\N{EN DASH}1 h 40 min"
    # In French, a day is a jour.
    show(browser, host, screens, "french")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert spaced(browser.evaluate(f"{GRID_ROWS}[3][1]")) == "2 j 4 h"
    assert spaced(browser.evaluate(GRID_TOTALS))[1] == "2 j 7 h"


def test_a_stat_s_duration_reads_the_same_on_a_phone(browser: Browser, host: str) -> None:
    length = ["data", {"value": "187200", "data-format": "duration"}]
    body = [["dl", {"class": "stats"}, ["div", {}, ["dt", {}, "Watched"], ["dd", {}, length]]]]
    values = f"[...{DOC}.querySelectorAll('dd')].map((v) => v.innerText)"
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    assert spaced(browser.evaluate(values)) == ["2 d 4 h"]
    show(browser, host, {"board": screen("board", body)}, "board", 768)
    assert spaced(browser.evaluate(values)) == ["2 d 4 h"]


# The text of each <data> of the screen, as the page shows it.
DATA_TEXT = f"[...{DOC}.querySelectorAll('data')].map((d) => d.innerText)"


@pytest.mark.parametrize(
    ("value", "form", "language", "written"),
    [
        ("1295870.4", "number", "en", "1,295,870.4"),
        ("1295870.456", "number:1.0-2", "en", "1,295,870.46"),
        ("1295870.6", "integer", "en", "1,295,871"),
        ("1E+6", "integer", "en", "1,000,000"),
        ("0.12", "percent", "en", "12%"),
        ("0.255", "percent:1.1-1", "en", "25.5%"),
        ("1295870", "currency:EUR", "en", "€1,295,870.00"),
        ("1295870.4", "currency:EUR:1.0-0", "en", "€1,295,870"),
        ("-3.6", "currency:EUR:1.0-0", "en", "-€4"),
        ("1295870", "currency:EUR:+1.0-0", "en", "+€1,295,870"),
        ("0.124", "percent:+1.1-1", "en", "+12.4%"),
        ("-0.124", "percent:+1.1-1", "en", "-12.4%"),
        ("0.001", "number:+1.0-2", "en", "0"),
        ("1295870.4", "currency:EUR:1.0-0", "fr", "1 295 870 €"),
        ("0.12", "percent", "fr", "12 %"),
        # A duration is seconds, written as its two largest units that aren't zero.
        ("5700", "duration", "en", "1 h 35 min"),
        ("3570", "duration", "en", "59 min 30 s"),
        ("3599.6", "duration", "en", "1 h"),
        ("86399.6", "duration", "en", "1 d"),
        ("86460", "duration", "en", "1 d"),
        ("59.6", "duration", "en", "1 min"),
        ("45", "duration", "en", "45 s"),
        ("0", "duration", "en", "0 s"),
        ("-0.4", "duration", "en", "0 s"),
        ("-5700", "duration", "en", "-1 h 35 min"),
        ("1E+8", "duration", "en", "1,157 d 10 h"),
        ("183600", "duration", "fr", "2 j 3 h"),
        ("1E+8", "duration", "fr", "1 157 j 10 h"),
    ],
)
def test_a_number_is_written_in_its_format_and_the_app_s_language(
    browser: Browser, host: str, value: str, form: str, language: str, written: str
) -> None:
    body = [["p", {}, "Up ", ["data", {"value": value, "data-format": form}], " this year"]]
    show(browser, host, {"board": screen("board", body, language=language)}, "board")
    shown = wait_for(browser, f"{DATA_TEXT}[0] || null")
    assert shown.replace("\u202f", " ").replace("\u00a0", " ") == written
    # Outside a stat's value, the number is written once, as text.
    assert browser.evaluate(f"{DOC}.querySelector('data').children.length") == 0


def test_a_stat_s_number_is_short_on_a_phone_and_whole_from_480_pixels(
    browser: Browser, host: str
) -> None:
    def stat(title: str, value: str, form: str) -> list[Any]:
        number = ["data", {"value": value, "data-format": form}]
        return [
            "div",
            {},
            ["dt", {}, title],
            ["dd", {}, number],
            ["dd", {}, "At cost ", ["data", {"value": value, "data-format": form}]],
        ]

    body = [
        [
            "dl",
            {"class": "stats", "id": "row"},
            stat("Net worth", "1295870", "currency:EUR:1.0-0"),
            stat("Since January", "96000.5", "currency:EUR:+1.0-0"),
            stat("Over a year", "-3.6", "currency:EUR:+1.0-0"),
        ]
    ]
    values = f"[...{DOC}.querySelectorAll('dd:first-of-type')].map((v) => v.innerText)"
    descs = f"[...{DOC}.querySelectorAll('dd + dd')].map((v) => v.innerText)"
    show(browser, host, {"board": screen("board", body)}, "board", 390)
    # Below a thousand, a short number is the whole one: compact would only round it otherwise.
    assert browser.evaluate(values) == ["€1.3M", "+€96K", "-€4"]
    # Only a stat's value is short: its description is written whole.
    assert browser.evaluate(descs) == ["At cost €1,295,870", "At cost +€96,001", "At cost -€4"]
    show(browser, host, {"board": screen("board", body)}, "board", 768)
    assert browser.evaluate(values) == ["€1,295,870", "+€96,001", "-€4"]
    # A <data> elsewhere is whole on a phone too, in a <dd> of another list included.
    other = [
        [
            "dl",
            {},
            ["dt", {}, "Net"],
            ["dd", {}, ["data", {"value": "1295870", "data-format": "integer"}]],
        ]
    ]
    show(browser, host, {"board": screen("board", other)}, "board", 390)
    assert browser.evaluate(f"{DOC}.querySelector('dd').innerText") == "1,295,870"


# A CSS colour as [red, green, blue], whatever notation it is in.
AS_RGB = """((value) => {
  const probe = document.createElement('canvas').getContext('2d', {willReadFrequently: true});
  probe.fillStyle = value;
  probe.fillRect(0, 0, 1, 1);
  return [...probe.getImageData(0, 0, 1, 1).data.slice(0, 3)];
})"""
# Each cell of the grid's body and footer, by its column's field: its text colour, the classes
# of its badge, if any, and the badge's background.
GRID_TONES = f"""(() => {{
  const fields = [...{GRID}.querySelectorAll('thead th')].map((th) => th.textContent);
  const rows = [...{GRID}.querySelectorAll('tbody tr, tfoot tr')];
  return rows.map((row) => Object.fromEntries([...row.children].map((cell, at) => {{
    const badge = cell.querySelector('.badge');
    const style = (e) => frame.contentWindow.getComputedStyle(e);
    return [fields[at], {{
      text: cell.textContent,
      colour: {AS_RGB}(style(cell).color),
      badge: badge && [badge.className, badge.dataset.variant],
      background: badge && {AS_RGB}(style(badge).backgroundColor),
    }}];
  }})));
}})()"""


def test_a_grid_colours_amounts_by_their_sign_and_states_as_soft_badges(
    browser: Browser, host: str
) -> None:
    grid = {
        "columns": [
            {"field": "line", "header": "Line"},
            {"field": "amount", "header": "Amount", "format": "currency:EUR", "total": "sum"},
            {"field": "result", "header": "Result", "format": "integer", "tone": "negative"},
            {
                "field": "status",
                "header": "Status",
                "tones": {"Paid": "success", "Late": "error", "Draft": "neutral"},
            },
        ],
        "rows": [
            {"line": "Sencha", "amount": 120, "result": 5, "status": "Paid"},
            {"line": "Assam", "amount": -80.5, "result": -3, "status": "Late"},
            {"line": "Rooibos", "amount": 0, "result": 0, "status": "Draft"},
            {"line": "Oolong", "amount": -60, "result": 2, "status": "Sent"},
        ],
    }
    grid["columns"][1]["tone"] = "signed"
    # Words in each tone, and plain, as a screen writes them: a cell's colours are theirs.
    inks = [
        ["span", {"id": "success", "data-variant": "success"}, "a"],
        ["span", {"id": "error", "data-variant": "error"}, "b"],
        ["span", {"id": "plain"}, "c"],
    ]
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-grid": json.dumps(grid)}], *inks])},
        "board",
    )
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    colours = {}
    for theme in ["light", "dark"]:
        browser.evaluate(
            'send({jsonrpc: "2.0", method: "ui/notifications/host-context-changed", '
            f'params: {{theme: "{theme}"}}}})'
        )
        wait_for(browser, f"{DOC}.documentElement.dataset.theme === '{theme}'")
        success, error, plain = browser.evaluate(f"""['success', 'error', 'plain'].map(
          (id) => {AS_RGB}(frame.contentWindow.getComputedStyle(
            {DOC}.getElementById(id)).color))""")
        page = browser.evaluate(f"{PAGE_COLOUR}('--cq-screen-bg')")
        *rows, totals = browser.evaluate(GRID_TONES)
        # Income in green, spending in red, zero plain, each number with its own minus.
        amounts = [(row["Amount"]["text"], row["Amount"]["colour"]) for row in rows]
        assert amounts == [
            ("€120.00", success),
            ("-€80.50", error),
            ("€0.00", plain),
            ("-€60.00", error),
        ]
        # The total takes its column's tone.
        assert (totals["Amount"]["text"], totals["Amount"]["colour"]) == ("-€20.50", error)
        # Negative colours only the negatives.
        assert [row["Result"]["colour"] for row in rows] == [plain, error, plain, plain]
        # A state in the map is a soft badge of its tone, neutral a plain soft one, and the
        # others plain text. The cell's text is still its value.
        assert [row["Status"]["badge"] for row in rows] == [
            ["badge", "success"],
            ["badge", "error"],
            ["badge", "neutral"],
            None,
        ]
        assert [row["Status"]["text"] for row in rows] == ["Paid", "Late", "Draft", "Sent"]
        for row in rows[:3]:
            assert row["Status"]["background"] != page
        colours[theme] = rows[0]["Status"]["background"]
    assert colours["light"] != colours["dark"]
    # A sign is the number's as its cell shows it: a sum of float noise, or a value its digits
    # round to zero, is a plain zero, without a minus.
    noise = {
        "columns": [
            {"field": "line"},
            {"field": "net", "format": "currency:EUR", "tone": "signed", "total": "sum"},
            {"field": "units", "format": "number:1.0-0", "tone": "negative"},
        ],
        "rows": [
            {"line": "A", "net": 0.1, "units": -0.4},
            {"line": "B", "net": 0.2, "units": 1},
            {"line": "C", "net": -0.3, "units": 2},
        ],
    }
    show(
        browser,
        host,
        {"noise": screen("noise", [["div", {"data-grid": json.dumps(noise)}]])},
        "noise",
    )
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    *rows, totals = browser.evaluate(GRID_TONES)
    assert (rows[0]["Units"]["text"], rows[0]["Units"]["colour"]) == (
        "0",
        rows[1]["Units"]["colour"],
    )
    assert (totals["Net"]["text"], totals["Net"]["colour"]) == ("€0.00", rows[1]["Units"]["colour"])
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-grid": json.dumps(grid)}]])},
        "board",
    )
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # Sorting, search and filters still read the values.
    press(browser, "Amount")
    assert [row[0] for row in browser.evaluate(GRID_ROWS)] == [
        "Assam",
        "Oolong",
        "Rooibos",
        "Sencha",
    ]


def test_a_grid_speaks_the_app_s_language(browser: Browser, host: str) -> None:
    grid = expenses_grid(42)
    grid["columns"].append({"field": "paid", "header": "Payé"})
    for n, row in enumerate(grid["rows"]):
        row["paid"] = n % 2 == 0
    body = [["div", {"data-grid": json.dumps(grid)}]]
    screens = {
        "board": screen("board", body, language="fr"),
        "other": screen("other", body, language="de"),
    }

    def plain(script: str) -> Any:
        """What `script` gives, with French's narrow and unbreakable spaces as plain ones."""
        found = browser.evaluate(f"JSON.stringify({script})")
        return json.loads(found.replace("\u00a0", " ").replace("\u202f", " "))

    show(browser, host, screens, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert browser.evaluate(f"{DOC}.documentElement.lang") == "fr"
    assert plain(GRID_ROWS)[1] == ["Shop 1", "2 févr. 2026", "Rent", "2,50 €", "Non"]
    assert plain(GRID_TOTALS) == ["Total", "", "", "924,00 €", ""]
    search = f"{GRID}.querySelector('input[type=search]')"
    assert browser.evaluate(f"{search}.placeholder") == "Rechercher…"
    assert browser.evaluate(GRID_SHOWN) == "1\N{EN DASH}25 sur 42"
    # A number is found as a person types it, with a plain space.
    enter(browser, "2,50 €")
    names = [row[0] for row in browser.evaluate(GRID_ROWS)]
    assert names == ["Shop 1", "Shop 11", "Shop 21", "Shop 31", "Shop 41"]
    enter(browser, "")
    press(browser, "Suivante")
    assert browser.evaluate(GRID_SHOWN) == "26\N{EN DASH}42 sur 42"
    press(browser, "Filtres")
    press(browser, "Oui")
    assert browser.evaluate(GRID_SHOWN) == "1\N{EN DASH}21 sur 21"
    enter(browser, "nothing at all")
    assert browser.evaluate(GRID_ROWS) == [["Aucune ligne ne correspond. Effacer les filtres"]]
    # A language the renderer doesn't know reads as English.
    show(browser, host, screens, "other")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert browser.evaluate(f"{DOC}.documentElement.lang") == "en"
    assert browser.evaluate(f"{GRID_ROWS}[1]") == ["Shop 1", "2 Feb 2026", "Rent", "€2.50", "No"]


# The drawings the server sends beside a screen with a grid.
GRID_ICONS = {name: icons.drawings()[name] for name in ("funnel", "search", "x")}
# The words of each chip of the grid's filters on, and its name for a screen reader.
GRID_CHIPS = (
    f"[...{GRID}.querySelectorAll('.s-grid-chip')].map((c) => "
    "[c.textContent, c.getAttribute('aria-label')])"
)
BAR_WORDS: dict[str, dict[str, Any]] = {
    "en": {
        "search": "Search…",
        "clear": "Clear the search",
        "filters": "Filters",
        "chips": "Filters on",
        "remove": "Remove",
        "fields": ("From", "To", "Contains"),
        "on": ["Filters, 4 on", "Filters, 2 on", "Filters, 1 on"],
        "shown": [
            "Paid to: “shop 3”",
            "Day: ≥ 1 Dec 2026",
            "Category: Food, Rent",
            "Amount: €2.00\N{EN DASH}€20.00",
        ],
    },
    "fr": {
        "search": "Rechercher…",
        "clear": "Effacer la recherche",
        "filters": "Filtres",
        "chips": "Filtres actifs",
        "remove": "Retirer",
        "fields": ("De", "À", "Contient"),
        "on": ["Filtres, 4 actifs", "Filtres, 2 actifs", "Filtres, 1 actif"],
        "shown": [
            "Paid to : « shop 3 »",
            "Day : ≥ 1 déc. 2026",
            "Category : Food, Rent",
            "Amount : 2,00 €\N{EN DASH}20,00 €",
        ],
    },
}


def click(browser: Browser, script: str) -> None:
    """Click the middle of what `script` finds in the frame, as a person would: the frame's
    own script may move the focus only after a person's click."""
    x, y = browser.evaluate(f"""(() => {{
      const outer = frame.getBoundingClientRect(), r = ({script}).getBoundingClientRect();
      return [outer.left + r.left + r.width / 2, outer.top + r.top + r.height / 2];
    }})()""")
    browser.click(x, y)


@pytest.mark.parametrize("language", ["en", "fr"])
def test_a_grid_s_bar_clears_its_search_and_shows_each_filter_on(
    browser: Browser, host: str, language: str
) -> None:
    said = BAR_WORDS[language]
    body = [["div", {"data-grid": json.dumps(expenses_grid(42))}]]
    screens = {"board": screen("board", body, language=language, icons=GRID_ICONS)}

    def plain(script: str) -> Any:
        """What `script` gives, with the language's unbreakable spaces as plain ones."""
        found = browser.evaluate(f"JSON.stringify({script})")
        return json.loads(found.replace("\u00a0", " ").replace("\u202f", " "))

    def seen(script: str) -> bool:
        """Whether what `script` finds takes room on the screen."""
        return browser.evaluate(f"(({script}).getBoundingClientRect().width > 1)")

    show(browser, host, screens, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    search = f"{GRID}.querySelector('input[type=search]')"
    clear = f"{GRID}.querySelector('.s-grid-search button')"
    toggle = f"{GRID}.querySelector('.s-grid-toggle')"
    # The search has a magnifier before it, and a button that clears it once it holds text.
    assert browser.evaluate(f"{search}.placeholder") == said["search"]
    assert browser.evaluate(f"{GRID}.querySelector('.s-grid-search').firstChild.tagName") == "svg"
    assert browser.evaluate(f"{clear}.getAttribute('aria-label')") == said["clear"]
    assert not seen(clear)
    enter(browser, "shop 4")
    assert seen(clear) and seen(f"{clear}.querySelector('svg')")
    assert len(browser.evaluate(GRID_ROWS)) == 3
    click(browser, clear)
    assert browser.evaluate(f"{search}.value") == ""
    assert len(browser.evaluate(GRID_ROWS)) == 25
    assert not seen(clear)
    assert browser.evaluate(f"{DOC}.activeElement === {search}")

    # The Filters button: its word, its funnel, and no count or chip while no filter is on.
    assert browser.evaluate(f"{toggle}.textContent") == said["filters"]
    assert browser.evaluate(f"{toggle}.getAttribute('aria-label')") == said["filters"]
    assert seen(f"{toggle}.querySelector('svg')")
    assert not seen(f"{toggle}.querySelector('.badge')")
    chips = f"{GRID}.querySelector('.s-grid-chips')"
    assert browser.evaluate(f"{chips}.getAttribute('aria-label')") == said["chips"]
    assert browser.evaluate(f"{chips}.offsetHeight") == 0
    press(browser, said["filters"])
    assert browser.evaluate(f"{toggle}.getAttribute('aria-expanded')") == "true"
    press(browser, "Rent")
    press(browser, "Food")
    start, end, contains = said["fields"]
    enter(browser, "2", "Amount", start)
    enter(browser, "20", "Amount", end)
    enter(browser, "2026-12-01", "Day", start)
    enter(browser, "shop 3", "Paid to", contains)
    # With the panel closed, each filter on shows as a chip, in the columns' order.
    press(browser, said["filters"])
    assert browser.evaluate(f"{GRID}.querySelector('.s-grid-panel').offsetHeight") == 0
    assert browser.evaluate(f"{toggle}.getAttribute('aria-expanded')") == "false"
    remove = said["remove"]
    assert plain(GRID_CHIPS) == [[text, f"{remove} {text}"] for text in said["shown"]]
    assert browser.evaluate(f"{toggle}.textContent") == said["filters"]
    assert browser.evaluate(f"{toggle}.querySelector('.badge').dataset.count") == "4"
    assert plain(f"{toggle}.getAttribute('aria-label')") == said["on"][0]

    # A chip removes its filter, empties its fields in the panel, and hands the focus on.
    chip = f"{GRID}.querySelectorAll('.s-grid-chip')"
    focused = f"{DOC}.activeElement.getAttribute('aria-label')"
    click(browser, f"{chip}[2]")
    assert browser.evaluate(f"{GRID}.querySelectorAll('input:checked').length") == 0
    assert plain(focused) == f"{remove} {said['shown'][3]}"
    click(browser, f"{chip}[2]")
    amount = (
        f"[...[...{GRID}.querySelectorAll('fieldset')].find((f) => "
        "f.querySelector('legend').textContent === 'Amount').querySelectorAll('input')]"
        ".map((i) => i.value)"
    )
    assert browser.evaluate(amount) == ["", ""]
    assert plain(focused) == f"{remove} {said['shown'][1]}"
    assert plain(f"{toggle}.getAttribute('aria-label')") == said["on"][1]
    click(browser, f"{chip}[1]")
    assert plain(f"{toggle}.getAttribute('aria-label')") == said["on"][2]
    click(browser, f"{chip}[0]")
    assert browser.evaluate(f"{DOC}.activeElement === {toggle}")
    assert browser.evaluate(f"{toggle}.getAttribute('aria-label')") == said["filters"]
    assert browser.evaluate(f"{chips}.offsetHeight") == 0
    assert len(browser.evaluate(GRID_ROWS)) == 25

    # The box and the button stand well apart.
    gap = (
        f"{toggle}.getBoundingClientRect().left - "
        f"{GRID}.querySelector('.s-grid-search').getBoundingClientRect().right"
    )
    assert browser.evaluate(gap) >= 16
    # On a phone, the button shows its funnel and its count, its word kept from sight only.
    show(browser, host, screens, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    press(browser, said["filters"])
    press(browser, "Rent")
    assert not seen(f"{toggle}.querySelector('.s-grid-word')")
    assert seen(f"{toggle}.querySelector('svg')") and seen(f"{toggle}.querySelector('.badge')")
    assert browser.evaluate(f"{toggle}.innerText.trim()") == said["filters"]
    assert browser.evaluate(f"{GRID}.querySelector('.s-grid-bar').scrollWidth <= 390")

    # A long chip keeps its words to one line, as tall as a short one's, and cuts them short.
    long = expenses_grid(42)
    for row in long["rows"]:
        row["category"] += " and everything else bought for the house"
    body = [["div", {"data-grid": json.dumps(long)}]]
    screens = {"board": screen("board", body, language=language, icons=GRID_ICONS)}
    show(browser, host, screens, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    press(browser, said["filters"])
    for category in CATEGORIES:
        press(browser, f"{category} and everything else bought for the house")
    enter(browser, "shop", "Paid to", contains)
    press(browser, said["filters"])
    sizes = f"""[...{GRID}.querySelectorAll('.s-grid-chip')].map((c) => [c.firstChild.offsetHeight,
      c.firstChild.scrollWidth > c.firstChild.clientWidth])"""
    (short_height, short_cut), (long_height, long_cut) = browser.evaluate(sizes)
    assert long_height == short_height and long_cut and not short_cut


def test_a_grid_writes_a_date_in_a_label_s_format_and_sorts_by_it(
    browser: Browser, host: str
) -> None:
    grid = expenses_grid(12)
    grid["columns"][1] = {
        "field": "day",
        "header": "Day",
        "format": "month:short",
        "total": "max",
    }
    body = [["div", {"data-grid": json.dumps(grid)}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # A cell is the date it is, written as its month.
    assert [row[1] for row in browser.evaluate(GRID_ROWS)] == [
        "Jan",
        "Feb",
        "Mar",
        "Apr",
        "May",
        "Jun",
        "Jul",
        "Aug",
        "Sept",
        "Oct",
        "Nov",
        "Dec",
    ]
    # The column is still a date column: it sorts by the date, not by the month's name.
    press(browser, "Day")
    press(browser, "Day")
    assert browser.evaluate(GRID_ROWS)[0][1] == "Dec"
    # And its filter is still a range of dates.
    press(browser, "Filters")
    day = (
        f"[...{GRID}.querySelectorAll('fieldset')].find((f) => "
        "f.querySelector('legend').textContent === 'Day')"
    )
    assert browser.evaluate(f"[...{day}.querySelectorAll('input')].map((i) => i.type)") == [
        "date",
        "date",
    ]
    # Its total is written in the column's format too, so it reads a month and not the date
    # behind it: the views guide tells a builder who needs the day to give the column date:short.
    assert browser.evaluate(GRID_TOTALS)[1] == "Max Dec"


def test_a_date_s_year_is_written_as_it_is(browser: Browser, host: str) -> None:
    # A browser's date field takes the year 26 for a date typed too fast: no other century's
    # year hides the slip.
    days = {"0026-11-09": "9 Nov 26", "0099-02-28": "28 Feb 99", "2024-02-29": "29 Feb 2024"}
    column = {"field": "day", "header": "Day", "format": "date"}
    grid = {"columns": [column], "rows": [{"day": day} for day in days]}
    body = [["div", {"data-grid": json.dumps(grid)}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    assert browser.evaluate(GRID_ROWS) == [[written] for written in days.values()]


def test_a_grid_keeps_its_sort_and_search_when_the_view_is_laid_out_again(
    browser: Browser, host: str
) -> None:
    form = ["form", {"data-view": ""}, ["button", {"class": "outline"}, "Refresh"]]
    body = [form, ["div", {"data-grid": json.dumps(expenses_grid(42))}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, "window.calls.length >= 1")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    press(browser, "Amount")
    press(browser, "Amount")
    enter(browser, "shop 1")
    before = browser.evaluate(GRID_ROWS)
    calls = browser.evaluate("window.calls.length")
    submit(browser, "form")
    wait_for(browser, f"window.calls.length > {calls}")
    assert browser.evaluate(GRID_SORT)[3] == "descending"
    assert browser.evaluate(f"{GRID}.querySelector('input[type=search]').value") == "shop 1"
    assert browser.evaluate(GRID_ROWS) == before
    assert before[0][0] == "Shop 19"


def test_a_layout_leaves_the_focus_in_the_field_the_person_types_in(
    browser: Browser, host: str
) -> None:
    # A form's field and a grid's, in the second tab: they show once it does.
    tabs = [["button", {"role": "tab", "id": name}, name.title()] for name in ("first", "second")]
    form = ["form", {"data-call": "add"}, ["input", {"name": "task", "aria-label": "Task"}]]
    body = [
        AGAIN,
        ["div", {"role": "tablist", "aria-label": "Section"}, *tabs],
        ["div", {"role": "tabpanel"}, "First"],
        ["div", {"role": "tabpanel"}, form, ["div", {"data-grid": json.dumps(expenses_grid(42))}]],
    ]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, "window.calls.length === 1")
    wait_handled(browser)
    focused = f"{DOC}.activeElement"

    def lay_out_again() -> None:
        browser.evaluate(f"{GRID}.dataset.before = ''; {DOC}.getElementById('again').click()")
        wait_for(browser, f"{GRID}.dataset.before === undefined")

    # What the person types next goes where the caret was.
    browser.evaluate(f"{DOC}.getElementById('second').click(); frame.focus()")
    for field in ("[name=task]", "input[type=search]"):
        browser.evaluate(f"{DOC}.querySelector({json.dumps(field)}).focus()")
        browser.type("Shop 1")
        browser.evaluate(f"{focused}.setSelectionRange(2, 4)")
        lay_out_again()
        browser.type("e")
        assert browser.evaluate(f"{focused}.value") == "She 1"

    # A grid's filters too: their texts, dates, choices and amounts.
    press(browser, "Filters")
    fields = f"[...{GRID}.querySelectorAll('.s-grid-panel input')]"
    for at in range(browser.evaluate(f"{fields}.length")):
        browser.evaluate(f"{fields}[{at}].focus()")
        lay_out_again()
        assert browser.evaluate(f"{fields}.indexOf({focused})") == at


# The actions of a grid of expenses: the first two by turns, as each row says it is paid or
# not, and Remove on every row. A role that may not call Archive has no tool for it.
PAYING = [
    {"call": "pay", "label": "Pay", "icon": "check", "args": {"shop": "paid_to"}, "when": "due"},
    {"call": "unpay", "label": "Unpay", "args": {"shop": "paid_to"}, "when": "paid"},
    {
        "call": "remove",
        "label": "Remove",
        "icon": "trash",
        "args": {"shop": "paid_to", "amount": "amount", "note": "note"},
    },
    {"call": "archive", "label": "Archive", "args": {"shop": "paid_to"}},
]
PAYING_ICONS = {name: icons.drawings()[name] for name in ("check", "trash", "ellipsis")}


def paying_screen(
    count: int = 42, *, paid: frozenset[int] = frozenset(), actions: list[Any] = PAYING
) -> dict[str, Any]:
    """A screen of `count` expenses, each with these actions, those numbered in `paid` paid."""
    spec = expenses_grid(count)
    for n, row in enumerate(spec["rows"]):
        row.update(due=n not in paid, paid=n in paid)
    spec["actions"] = actions
    body = [["div", {"data-grid": json.dumps(spec), "aria-label": "Expenses"}]]
    board = screen("board", body, icons={**GRID_ICONS, **PAYING_ICONS})
    takes = {"shop": {"type": "string"}, "amount": {"type": "number"}, "note": {"type": "string"}}
    for name in ("pay", "unpay", "remove"):
        board["tools"][name] = {"kind": "action", "input": {"type": "object", "properties": takes}}
    return board


# The controls of each row's actions: the button's words and name, and those of its menu.
ROW_ACTIONS = f"""[...{GRID}.querySelectorAll('tbody tr')].map((row) => {{
  const cell = row.querySelector('td.s-grid-actions');
  if (!cell) return null;
  const named = (b) => [b.textContent, b.getAttribute('aria-label')];
  return [...cell.querySelectorAll(':scope > div > button')].map(named)
    .concat([...cell.querySelectorAll('[popover] button')].map(named));
}})"""
# The screen's calls of the app's actions, as it sent them to screen_call.
ACTION_CALLS = "window.sent.map((s) => s.arguments).filter((a) => a.kind === 'action')"


def test_a_grid_s_rows_call_the_actions_their_fields_show(browser: Browser, host: str) -> None:
    show(browser, host, {"board": paying_screen(3, paid=frozenset({1}))}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # A column of its own, last, with no header's words, sort or filter: a name for screen
    # readers. The action no tool lists isn't drawn.
    last = f"{GRID}.querySelector('thead th:last-child')"
    assert browser.evaluate(f"[{last}.textContent, {last}.getAttribute('aria-label')]") == [
        "",
        "Actions",
    ]
    assert browser.evaluate(f"{last}.hasAttribute('aria-sort')") is False
    # Each row's first action is a button, the others are in a menu behind ⋯, each named by
    # its words and the row's.
    assert browser.evaluate(ROW_ACTIONS) == [
        [["Pay", "Pay: Shop 0"], ["", "More: Shop 0"], ["Remove", "Remove: Shop 0"]],
        [["Unpay", "Unpay: Shop 1"], ["", "More: Shop 1"], ["Remove", "Remove: Shop 1"]],
        [["Pay", "Pay: Shop 2"], ["", "More: Shop 2"], ["Remove", "Remove: Shop 2"]],
    ]
    # The footer of totals has an empty cell under them.
    assert browser.evaluate(GRID_TOTALS) == ["Total", "", "", euros(7.5), ""]
    # A click calls the action with the row's fields and a fresh request id, then lays the
    # view out again, and the focus goes back to the row's first action.
    click(browser, f"{GRID}.querySelectorAll('.s-grid-act')[2]")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 1 && {ACTION_CALLS}")
    assert {key: sent[0][key] for key in ("kind", "name", "arguments")} == {
        "kind": "action",
        "name": "pay",
        "arguments": {"shop": "Shop 2"},
    }
    assert len(sent[0]["request_id"]) == 36
    wait_for(browser, "window.calls.length === 3")
    focused = f"{DOC}.activeElement.getAttribute('aria-label')"
    assert wait_for(browser, f"{focused} === 'Pay: Shop 2' && {focused}")
    # One in the menu: the menu opens by its ⋯ button, and closes as one is chosen. A field
    # without a value is left out, so that its default applies.
    more = f"{GRID}.querySelectorAll('.s-grid-menu')[1]"
    menu = f"{DOC}.getElementById({more}.getAttribute('popovertarget'))"
    press(browser, "More: Shop 1")
    wait_for(browser, f"{menu}.matches(':popover-open')")
    press(browser, "Remove: Shop 1")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 2 && {ACTION_CALLS}")
    assert sent[1]["arguments"] == {"shop": "Shop 1", "amount": 2.5}
    assert sent[1]["request_id"] != sent[0]["request_id"]
    wait_for(browser, "window.calls.length === 5")
    assert browser.evaluate(f"{menu}.matches(':popover-open')") is False


def test_a_row_s_action_keeps_its_icon_in_a_squeezed_column(browser: Browser, host: str) -> None:
    # A grid of many columns squeezes its pinned column of actions: each button keeps its icon
    # and its words whole, rather than its icon shrinking to nothing.
    columns = [
        {"field": "title", "header": "Film", "detail": "about"},
        {"field": "press", "header": "Press", "format": "number:1.1-1"},
        {"field": "public", "header": "Public", "format": "number:1.1-1"},
        {"field": "length", "header": "Length", "format": "duration"},
        {"field": "who", "header": "For"},
        {"field": "where", "header": "Where to see it"},
    ]
    rows = [
        {
            "title": title,
            "about": "2025 · Eva Libertad",
            "press": 3.9,
            "public": 4.1,
            "length": 5940,
            "who": "Étienne et Marion",
            "where": "Location VOD",
            "to_see": not seen,
            "seen": seen,
        }
        for title, seen in (("Sorda", False), ("Je verrai toujours vos visages", True))
    ]
    actions = [
        {
            "call": "mark_seen",
            "label": "Seen",
            "icon": "check",
            "args": {"title": "title"},
            "when": "to_see",
        },
        {
            "call": "mark_unseen",
            "label": "See again",
            "icon": "rotate-ccw",
            "args": {"title": "title"},
            "when": "seen",
        },
    ]
    spec = {"columns": columns, "rows": rows, "actions": actions}
    drawn = {name: icons.drawings()[name] for name in ("check", "rotate-ccw", "ellipsis")}
    board = screen(
        "board",
        [["div", {"data-grid": json.dumps(spec), "aria-label": "Films"}]],
        icons={**GRID_ICONS, **drawn},
    )
    takes = {"type": "object", "properties": {"title": {"type": "string"}}}
    for name in ("mark_seen", "mark_unseen"):
        board["tools"][name] = {"kind": "action", "input": takes}
    show(browser, host, {"board": board}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    buttons = f"""[...{GRID}.querySelectorAll('.s-grid-act')].map((button) => [
      button.textContent,
      button.querySelector('svg').getBoundingClientRect().width > 8,
      button.scrollWidth <= button.clientWidth,
    ])"""
    assert browser.evaluate(buttons) == [["Seen", True, True], ["See again", True, True]]


def test_a_grid_s_row_opens_a_view_with_its_fields(browser: Browser, host: str) -> None:
    # Open is a view the screen's tools list, Only lays the board itself out again; Remove is
    # listed as a view, not as the action the entry calls, so it isn't drawn.
    receipt = {"view": "receipt", "label": "Open", "args": {"note": "paid_to"}}
    only = {"view": "board", "label": "Only", "args": {"note": "paid_to"}}
    board = paying_screen(2, actions=[receipt, only, PAYING[2]])
    board["tools"]["receipt"] = {"kind": "view", "input": board["tools"]["board"]["input"]}
    board["tools"]["remove"]["kind"] = "view"
    board["arguments"] = {"day": "2026-12-01"}
    link = {"id": "same", "data-view": "board", "data-args": '{"note": "Shop 1"}'}
    board["body"].append(["a", link, "Shop 1 only"])
    there = screen("receipt", [["p", {"id": "there"}, "The receipt"]])
    show(browser, host, {"board": board, "receipt": there}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert browser.evaluate(ROW_ACTIONS) == [
        [["Open", "Open: Shop 0"], ["", "More: Shop 0"], ["Only", "Only: Shop 0"]],
        [["Open", "Open: Shop 1"], ["", "More: Shop 1"], ["Only", "Only: Shop 1"]],
    ]
    # A click lays the view out with the row's fields, as a data-view link that names it
    # does, the view's own arguments left behind: no action is called.
    calls = browser.evaluate("window.calls.length")
    browser.evaluate(f"{GRID}.dataset.drawn = 'before'; {DOC}.getElementById('same').click()")
    wait_for(browser, f"window.calls.length === {calls + 1} && {GRID}.dataset.drawn !== 'before'")
    press(browser, "More: Shop 1")
    press(browser, "Only: Shop 1")
    wait_for(browser, f"window.calls.length === {calls + 2}")
    linked, pressed = browser.evaluate(f"window.calls.slice({calls})")
    assert linked == pressed == {"tool": "board", "arguments": {"note": "Shop 1"}}
    press(browser, "Open: Shop 1")
    wait_for(browser, f"{DOC}.getElementById('there') !== null")
    assert browser.evaluate("window.calls")[-1] == {
        "tool": "receipt",
        "arguments": {"note": "Shop 1"},
    }
    assert browser.evaluate(ACTION_CALLS) == []


def test_a_row_s_refused_action_shows_why_above_the_grid_s_table(
    browser: Browser, host: str
) -> None:
    show(browser, host, {"board": paying_screen(3)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    browser.evaluate(
        "window.holding = true; window.answers.pay = {isError: true, "
        "content: [{type: 'text', text: 'Refused: Shop 0 was paid on 9 November'}]}"
    )
    press(browser, "Pay: Shop 0")
    # While it works, the button pressed is busy.
    pay = f"{GRID}.querySelector('.s-grid-act')"
    wait_for(browser, f"{pay}.getAttribute('aria-busy') === 'true' && {pay}.disabled")
    # The host holds the call once it has it, and only then lets it answer.
    wait_for(browser, "window.calls.length === 2")
    browser.evaluate(f"window.holding = false; {release(1)}")
    alert = f"{GRID}.querySelector('.s-problem[role=alert]')"
    assert wait_for(browser, f"{alert}?.textContent") == "Shop 0 was paid on 9 November"
    # In the grid's box, above its table; the view isn't laid out again.
    assert browser.evaluate(f"{alert}.nextElementSibling.classList.contains('s-grid-scroll')")
    assert browser.evaluate(f"{pay}.disabled || {pay}.hasAttribute('aria-busy')") is False
    assert [call["tool"] for call in browser.evaluate("window.calls")] == ["board", "pay"]
    # The next call clears it.
    browser.evaluate("delete window.answers.pay")
    press(browser, "Pay: Shop 2")
    wait_for(browser, f"window.calls.length === 4 && !{alert}")


def test_a_grid_s_refusal_shows_in_the_grid_laid_out_meanwhile(browser: Browser, host: str) -> None:
    board = settling_screen(3)
    board["body"].append(AGAIN)
    show(browser, host, {"board": board}, "board", setup="window.holding = true")
    browser.evaluate(f"{refusing('pay', 'The month is closed')}; {GRID}.dataset.opened = ''")
    alert = f"{GRID}.querySelector('.s-problem[role=alert]')"
    # A row's action is refused, then the view the frame opened is refreshed.
    press(browser, "Pay: Shop 0")
    wait_for(browser, "window.calls.length === 2")
    answer_in_turn(browser, 1, 0)
    assert browser.evaluate(f"{GRID}.dataset.opened === undefined")
    assert browser.evaluate(f"{alert}?.textContent") == "The month is closed"

    # A link is followed while a bulk action runs: its refusal shows in the grid drawn since.
    browser.evaluate(refusing("settle_all", "Shop 1 is settled"))
    tick(browser, "Select: Shop 1")
    press(browser, "Settle")
    browser.evaluate(f"{DOC}.getElementById('again').click()")
    wait_for(browser, "window.calls.length === 4")
    answer_in_turn(browser, 3, 2)
    assert browser.evaluate(f"{alert}?.textContent") == "Shop 1 is settled"
    assert browser.evaluate(TICKED) == ["Select: Shop 1"]

    # So does its success, even when the view can't be laid out again: no row stays ticked.
    browser.evaluate("delete window.answers.settle_all")
    press(browser, "Settle")
    browser.evaluate(f"{DOC}.getElementById('again').click()")
    wait_for(browser, "window.calls.length === 6")
    answer_in_turn(browser, 5)
    browser.evaluate(f"delete window.screens.board; {refusing('board', 'It is closed')}")
    answer_in_turn(browser, 4)
    wait_for(browser, "window.calls.length === 7")
    answer_in_turn(browser, 6)
    assert browser.evaluate(f"[{TICKED}, {SELECTION}.hidden]") == [[], True]


# The question a row's action asks before it calls, while it shows.
ASKING = f"{GRID}.querySelector('.s-grid-confirm:popover-open')"


def test_a_row_s_action_asks_its_question_before_it_calls(browser: Browser, host: str) -> None:
    pay, unpay, remove = PAYING[:3]
    actions = [{**pay, "confirm": "Pay this expense?"}, unpay, {**remove, "confirm": "Remove?"}]
    show(browser, host, {"board": paying_screen(3, actions=actions)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # A click asks, by the button, with a button that calls and one that doesn't, which has
    # the focus.
    click(browser, f"{GRID}.querySelector('.s-grid-act')")
    asked = f"[{ASKING}.firstChild.textContent, ...[...{ASKING}.querySelectorAll('button')]"
    asked += ".map((b) => b.textContent)]"
    assert wait_for(browser, f"{ASKING} && {asked}") == ["Pay this expense?", "Cancel", "Pay"]
    assert browser.evaluate(f"{DOC}.activeElement.textContent") == "Cancel"
    near = f"""(() => {{
      const ask = {ASKING}.getBoundingClientRect();
      const button = {GRID}.querySelector('.s-grid-act').getBoundingClientRect();
      return Math.abs(ask.top - button.bottom) < 12;
    }})()"""
    assert browser.evaluate(near) is True
    # Cancel calls nothing.
    browser.evaluate(f"{ASKING}.querySelector('button').click()")
    wait_for(browser, f"!{ASKING}")
    assert browser.evaluate(ACTION_CALLS) == []
    # The other button calls.
    press(browser, "Pay: Shop 0")
    wait_for(browser, f"!!{ASKING}")
    browser.evaluate(f"{ASKING}.querySelector('button:last-child').click()")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 1 && {ACTION_CALLS}")
    assert (sent[0]["name"], sent[0]["arguments"]) == ("pay", {"shop": "Shop 0"})
    wait_for(browser, f"window.calls.length === 3 && !{ASKING}")
    # One in a menu asks by the menu's ⋯ button, which shows that its call works.
    press(browser, "More: Shop 1")
    press(browser, "Remove: Shop 1")
    assert wait_for(browser, f"{ASKING} && {ASKING}.firstChild.textContent") == "Remove?"
    browser.evaluate("window.holding = true")
    browser.evaluate(f"{ASKING}.querySelector('button:last-child').click()")
    more = f"{GRID}.querySelectorAll('.s-grid-menu')[1]"
    wait_for(browser, f"{more}.getAttribute('aria-busy') === 'true'")
    wait_for(browser, "window.calls.length === 4")
    browser.evaluate(f"window.holding = false; {release(3)}")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 2 && {ACTION_CALLS}")
    assert (sent[1]["name"], sent[1]["arguments"]) == ("remove", {"shop": "Shop 1", "amount": 2.5})
    wait_for(browser, "window.calls.length === 5")


# A browser without CSS anchor positioning, as the renderer sees one: it says so, and its
# popovers sit where their styles put them, by no anchor.
NO_ANCHORS = """const fetched = window.fetch;
window.fetch = async (...args) => {
  const answer = await fetched(...args);
  const text = await answer.text();
  const none = "position-anchor: none !important; position-area: none !important";
  return new Response(text.replace("<head>", `<head>
    <script>CSS.supports = () => false;</script><style>[popover] { ${none}; }</style>`));
};"""


def test_a_row_s_menu_and_question_open_by_their_button_without_anchor_positioning(
    browser: Browser, host: str
) -> None:
    pay, unpay, remove = PAYING[:3]
    board = paying_screen(25, actions=[pay, unpay, {**remove, "confirm": "Remove?"}])
    setup = f"frame.style.height = '520px'; {NO_ANCHORS}"
    show(browser, host, {"board": board}, "board", 390, setup=setup)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # The lowest row whose ⋯ is in sight, near the frame's end.
    low = browser.evaluate(f"""(() => {{
      const height = {DOC}.defaultView.innerHeight;
      const shown = [...{GRID}.querySelectorAll('.s-grid-menu')]
        .filter((b) => b.getBoundingClientRect().bottom < height);
      return shown.at(-1).getAttribute('aria-label').replace('More: ', '');
    }})()""")
    more = f"{GRID}.querySelector('[aria-label=\"More: {low}\"]')"
    # The popover open, by the button: under it, or above it, inside the frame, where the
    # renderer placed it.
    near = f"""((popover) => {{
      const box = popover.getBoundingClientRect(), by = {more}.getBoundingClientRect();
      const width = {DOC}.defaultView.innerWidth, height = {DOC}.defaultView.innerHeight;
      const under = box.top >= by.bottom - 1 && box.top - by.bottom < 12;
      const over = box.bottom <= by.top + 1 && by.top - box.bottom < 12;
      return popover.style.top !== '' && (under || over) && box.left >= 0 &&
        box.right <= width && box.top >= 0 && box.bottom <= height;
    }})"""
    press(browser, f"More: {low}")
    menu = f"{GRID}.querySelector('ul.menu:popover-open')"
    assert wait_for(browser, f"!!{menu} && {near}({menu})") is True
    press(browser, f"Remove: {low}")
    assert wait_for(browser, f"!!{ASKING} && {near}({ASKING})") is True


def test_a_grid_keeps_its_place_once_a_row_s_action_is_done(browser: Browser, host: str) -> None:
    show(browser, host, {"board": paying_screen(80)}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    press(browser, "Amount")
    press(browser, "Amount")
    enter(browser, "shop")
    press(browser, "Filters")
    press(browser, "Food")
    press(browser, "Rent")
    press(browser, "Next")
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    browser.evaluate(f"{box}.scrollTop = 120")
    wait_for(browser, f"{box}.scrollTop === 120")
    before = [row[0] for row in browser.evaluate(GRID_ROWS)]
    shown_before = browser.evaluate(GRID_SHOWN)
    assert shown_before == shown(26, 50, 54)
    # Paying the page's first expense makes it the least: laid out again, it takes its sorted
    # place, on the last page.
    paid = int(before[0].removeprefix("Shop "))
    changed = paying_screen(80, paid=frozenset({paid}))
    spec = json.loads(changed["body"][0][1]["data-grid"])
    spec["rows"][paid]["amount"] = 0.5
    changed["body"][0][1]["data-grid"] = json.dumps(spec)
    december = ["a", {"id": "december", "data-view": ""}, "December"]
    changed["body"].append(december)
    browser.evaluate(f"window.screens.board = {json.dumps(changed)}")
    press(browser, f"Pay: {before[0]}")
    wait_for(browser, "window.calls.length === 3")
    wait_for(browser, f"{GRID}.querySelector('tbody th').textContent !== {json.dumps(before[0])}")
    # Its sort, search, filters, page and scroll are kept.
    assert browser.evaluate(GRID_SORT)[3] == "descending"
    assert browser.evaluate(f"{GRID}.querySelector('input[type=search]').value") == "shop"
    assert browser.evaluate(f"{GRID}.querySelectorAll('.s-grid-chip').length") == 1
    assert browser.evaluate(GRID_SHOWN) == shown_before
    assert browser.evaluate(f"{box}.scrollTop") == 120
    after = [row[0] for row in browser.evaluate(GRID_ROWS)]
    assert after[:-1] == before[1:] and before[0] not in after
    # Any other layout that shows other rows, such as a picker's or a link's to another
    # month, shows them from their top.
    other = paying_screen(80)
    spec = json.loads(other["body"][0][1]["data-grid"])
    for n, row in enumerate(spec["rows"]):
        row["amount"] = 81.5 - n
    other["body"][0][1]["data-grid"] = json.dumps(spec)
    other["body"].append(december)
    browser.evaluate(f"window.screens.board = {json.dumps(other)}")
    browser.evaluate(f"{DOC}.getElementById('december').click()")
    wait_for(browser, "window.calls.length === 4")
    wait_for(browser, f"{GRID}.querySelector('tbody th').textContent !== {json.dumps(after[0])}")
    assert browser.evaluate(GRID_SHOWN) == shown_before
    assert browser.evaluate(f"{box}.scrollTop") == 0


def test_a_row_s_actions_stay_in_sight_on_a_phone(browser: Browser, host: str) -> None:
    spec = expenses_grid(30, wide=True)
    for row in spec["rows"]:
        row.update(due=True, paid=False)
    spec["actions"] = PAYING
    board = paying_screen(1)
    board["body"] = [["div", {"data-grid": json.dumps(spec)}]]
    show(browser, host, {"board": board}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    places = f"""(() => {{
      const box = {box}.getBoundingClientRect();
      const right = (cell) => Math.round(box.right - cell.getBoundingClientRect().right);
      return [...{box}.querySelectorAll('tr')].slice(0, 3).map((row) => right(row.lastChild));
    }})()"""
    pinned = browser.evaluate(places)
    browser.evaluate(f"{box}.scrollLeft = 150")
    wait_for(browser, f"{box}.scrollLeft === 150")
    # The actions' column stays at the box's right edge as the columns scroll under it.
    assert browser.evaluate(places) == pinned and max(pinned) <= 2
    # The first action shows its icon alone, square; its words stay for screen readers.
    pay = f"{GRID}.querySelector('.s-grid-act')"
    width, height = browser.evaluate(
        f"[{pay}.getBoundingClientRect().width, {pay}.getBoundingClientRect().height]"
    )
    assert width == height < 40
    assert browser.evaluate(f"[{pay}.textContent, {pay}.title]") == ["Pay", "Pay"]
    assert (
        browser.evaluate(f"{pay}.querySelector('.s-grid-label').getBoundingClientRect().width") <= 1
    )
    # A row's closed menu is out of the page, not over the rows under it, taking their clicks.
    menus = f"[...{GRID}.querySelectorAll('ul.menu')].map((m) => getComputedStyle(m).display)"
    assert set(browser.evaluate(menus)) == {"none"}


class Category(Enum):
    """An expense's category, as an app's enum: its schema refers to it in $defs."""

    FOOD = "Food"
    RENT = "Rent"
    LEISURE = "Leisure"


# What an action that files an expense, or settles it, takes, as the server sends its schema.
FILING = create_model(
    "arguments", shop=(str, ...), category=(Category | None, None), paid=(bool, False)
).model_json_schema()
EDIT_ICONS = {name: icons.drawings()[name] for name in ("chevron-down", "check")}


def editing_screen(count: int = 3, *, filed: str | None = "Food") -> dict[str, Any]:
    """A screen of `count` expenses whose category and paid columns call actions as they
    change: the first expense filed under `filed`, and the odd ones paid."""
    spec = expenses_grid(count)
    for n, row in enumerate(spec["rows"]):
        row["paid"] = n % 2 == 1
    spec["rows"][0]["category"] = filed
    spec["columns"][2]["edit"] = {"call": "file", "arg": "category", "args": {"shop": "paid_to"}}
    pay = {"call": "settle", "arg": "paid", "args": {"shop": "paid_to"}}
    spec["columns"].append({"field": "paid", "header": "Paid", "edit": pay})
    body = [["div", {"data-grid": json.dumps(spec), "aria-label": "Expenses"}]]
    board = screen("board", body, icons={**GRID_ICONS, **EDIT_ICONS})
    for name in ("file", "settle"):
        board["tools"][name] = {"kind": "action", "input": FILING}
    return board


# The menu of a cell's choices while it is open, and the words of each with whether it is
# checked.
CHOOSING = f"{GRID}.querySelector('ul.menu:popover-open')"
CHOICES = (
    f"[...{CHOOSING}.querySelectorAll('button')]"
    ".map((b) => [b.textContent, b.getAttribute('aria-checked')])"
)
# The text of each cell of the grid's body, row by row, as a person reads it: without the
# words of the closed menus in its cells.
GRID_READ = (
    f"[...{GRID}.querySelectorAll('tbody tr')].map((r) => [...r.children].map((c) => c.innerText))"
)
# The name of the control that has the focus, for screen readers.
FOCUSED_NAME = f"{DOC}.activeElement.getAttribute('aria-label')"


def control(name: str) -> str:
    """The script that finds the grid's control named `name` for screen readers."""
    return f"{GRID}.querySelector('[aria-label={json.dumps(name)}]')"


def pick(browser: Browser, words: str) -> None:
    """Pick the value that reads `words` in the cell's menu that is open, as a person would."""
    wait_for(browser, f"!!{CHOOSING}")
    click(
        browser,
        f"[...{CHOOSING}.querySelectorAll('button')].find((b) => "
        f"b.textContent === {json.dumps(words)})",
    )


def test_a_cell_s_menu_offers_its_action_s_choices_and_calls_with_one(
    browser: Browser, host: str
) -> None:
    show(browser, host, {"board": editing_screen()}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # A cell that edits a choice is a button with its value and a chevron, named by the
    # column's header and the row's first cell.
    food = control("Category: Shop 0")
    assert browser.evaluate(f"[{food}.tagName, {food}.textContent]") == ["BUTTON", "Food"]
    assert browser.evaluate(f"{food}.querySelectorAll('svg').length") == 1
    # A click opens the menu of the values the action's own type takes, the current one
    # checked and focused; null is no choice.
    click(browser, food)
    assert wait_for(browser, f"!!{CHOOSING} && {CHOICES}") == [
        ["Food", "true"],
        ["Rent", "false"],
        ["Leisure", "false"],
    ]
    checked = f"{DOC}.activeElement.getAttribute('aria-checked')"
    wait_for(browser, f"{checked} === 'true' && {DOC}.activeElement.textContent === 'Food'")
    # The arrows move along it, and change nothing.
    browser.evaluate(
        f"{DOC}.activeElement.dispatchEvent(new KeyboardEvent('keydown', "
        "{key: 'ArrowDown', bubbles: true}))"
    )
    assert browser.evaluate(f"{DOC}.activeElement.textContent") == "Rent"
    # Picking the current one only closes the menu.
    pick(browser, "Food")
    wait_for(browser, f"!{CHOOSING}")
    assert browser.evaluate(ACTION_CALLS) == []
    # Another calls the action with it and the row's fields, then lays the view out again, the
    # focus back on the cell's control.
    click(browser, food)
    pick(browser, "Rent")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 1 && {ACTION_CALLS}")
    assert {key: sent[0][key] for key in ("kind", "name", "arguments")} == {
        "kind": "action",
        "name": "file",
        "arguments": {"shop": "Shop 0", "category": "Rent"},
    }
    assert len(sent[0]["request_id"]) == 36
    wait_for(browser, "window.calls.length === 3")
    assert wait_for(browser, f"{FOCUSED_NAME} === 'Category: Shop 0' && {FOCUSED_NAME}")
    # A yes/no is a checkbox, which calls with its new value as it is clicked.
    paid = [control(f"Paid: Shop {n}") for n in range(3)]
    assert browser.evaluate(f"[{', '.join(paid)}].map((box) => [box.type, box.checked])") == [
        ["checkbox", False],
        ["checkbox", True],
        ["checkbox", False],
    ]
    click(browser, paid[1])
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 2 && {ACTION_CALLS}")
    assert (sent[1]["name"], sent[1]["arguments"]) == ("settle", {"shop": "Shop 1", "paid": False})
    wait_for(browser, "window.calls.length === 5")
    assert wait_for(browser, f"{FOCUSED_NAME} === 'Paid: Shop 1' && {FOCUSED_NAME}")


def test_a_refused_change_puts_the_cell_s_value_back(browser: Browser, host: str) -> None:
    show(browser, host, {"board": editing_screen()}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    browser.evaluate(
        "window.holding = true; window.answers.file = window.answers.settle = {isError: true, "
        "content: [{type: 'text', text: 'Refused: Shop 0 is closed for the year'}]}"
    )
    food = control("Category: Shop 0")
    click(browser, food)
    pick(browser, "Leisure")
    # While it works, the cell's control is busy, and still shows its value.
    wait_for(browser, f"{food}.getAttribute('aria-busy') === 'true' && {food}.disabled")
    assert browser.evaluate(f"{food}.textContent") == "Food"
    wait_for(browser, "window.calls.length === 2")
    browser.evaluate(release(1))
    alert = f"{GRID}.querySelector('.s-problem[role=alert]')"
    assert wait_for(browser, f"{alert}?.textContent") == "Shop 0 is closed for the year"
    assert browser.evaluate(f"{alert}.nextElementSibling.classList.contains('s-grid-scroll')")
    assert browser.evaluate(f"[{food}.textContent, {food}.disabled, {food}.ariaBusy]") == [
        "Food",
        False,
        None,
    ]
    # A box ticks as it is clicked, and unticks once refused.
    box = control("Paid: Shop 0")
    click(browser, box)
    wait_for(browser, f"{box}.checked && {box}.disabled && window.calls.length === 3")
    browser.evaluate(release(2))
    wait_for(browser, f"!{box}.checked && !{box}.disabled && !{box}.hasAttribute('aria-busy')")
    assert browser.evaluate(f"{alert}.textContent") == "Shop 0 is closed for the year"
    assert [call["tool"] for call in browser.evaluate("window.calls")] == [
        "board",
        "file",
        "settle",
    ]


def test_a_grid_keeps_its_place_once_a_cell_s_change_is_kept(browser: Browser, host: str) -> None:
    show(browser, host, {"board": editing_screen(80)}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    press(browser, "Amount")
    press(browser, "Amount")
    enter(browser, "shop")
    press(browser, "Filters")
    press(browser, "Food")
    press(browser, "Rent")
    press(browser, "Next")
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    browser.evaluate(f"{box}.scrollTop = 120")
    wait_for(browser, f"{box}.scrollTop === 120")
    before = browser.evaluate(GRID_READ)
    shown_before = browser.evaluate(GRID_SHOWN)
    # The row in sight, filed under Food, is filed under Rent: laid out again, it shows so.
    row = next(n for n, cells in enumerate(before) if cells[2] == "Food" and n > 3)
    name = before[row][0]
    changed = editing_screen(80)
    spec = json.loads(changed["body"][0][1]["data-grid"])
    spec["rows"][int(name.removeprefix("Shop "))]["category"] = "Rent"
    changed["body"][0][1]["data-grid"] = json.dumps(spec)
    browser.evaluate(f"window.screens.board = {json.dumps(changed)}")
    click(browser, control(f"Category: {name}"))
    pick(browser, "Rent")
    wait_for(browser, "window.calls.length === 3")
    wait_for(browser, f"{control(f'Category: {name}')}.textContent === 'Rent'")
    # Its sort, search, filters, page and scroll are kept, and the focus is back on the cell.
    assert browser.evaluate(GRID_SORT)[3] == "descending"
    assert browser.evaluate(f"{GRID}.querySelector('input[type=search]').value") == "shop"
    assert browser.evaluate(f"{GRID}.querySelectorAll('.s-grid-chip').length") == 1
    assert browser.evaluate(GRID_SHOWN) == shown_before
    assert browser.evaluate(f"{box}.scrollTop") == 120
    after = browser.evaluate(GRID_READ)
    assert [cells[0] for cells in after] == [cells[0] for cells in before]
    assert after[row][2] == "Rent"
    assert wait_for(browser, f"{FOCUSED_NAME} === 'Category: {name}' && {FOCUSED_NAME}")


def test_a_row_moves_once_its_cell_s_change_is_kept_and_the_focus_follows(
    browser: Browser, host: str
) -> None:
    def board(filed: str) -> dict[str, Any]:
        spec = json.loads(editing_screen(filed=filed)["body"][0][1]["data-grid"])
        spec["columns"].insert(0, spec["columns"].pop(2))
        shown = editing_screen()
        shown["body"][0][1]["data-grid"] = json.dumps(spec)
        return shown

    show(browser, host, {"board": board("Food")}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    press(browser, "Category")
    first = f"{GRID}.querySelector('tbody th button')"
    assert browser.evaluate(f"{first}.getAttribute('aria-label')") == "Category: Food"
    # Filed under Rent, the first row takes its sorted place, after Leisure. The pinned first
    # column names its controls by their value, and the focus finds the row again by the shop
    # it gives the action, though its name changed.
    browser.evaluate(f"window.screens.board = {json.dumps(board('Rent'))}")
    click(browser, first)
    pick(browser, "Rent")
    wait_for(browser, "window.calls.length === 3")
    shops = f"[...{GRID}.querySelectorAll('tbody tr')].map((r) => r.children[1].textContent)"
    assert wait_for(browser, f"{shops}[0] === 'Shop 2' && {shops}") == [
        "Shop 2",
        "Shop 0",
        "Shop 1",
    ]
    assert wait_for(browser, f"{FOCUSED_NAME} === 'Category: Rent' && {FOCUSED_NAME}")
    assert browser.evaluate(f"{DOC}.activeElement.closest('tr').children[1].textContent") == (
        "Shop 0"
    )


def test_a_cell_without_a_value_offers_every_choice(browser: Browser, host: str) -> None:
    show(browser, host, {"board": editing_screen(filed=None)}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # An optional choice without a value shows its chevron alone, and its menu checks none:
    # null is no choice.
    empty = control("Category: Shop 0")
    assert browser.evaluate(
        f"[{empty}.textContent, {empty}.getBoundingClientRect().width > 20]"
    ) == [
        "",
        True,
    ]
    click(browser, empty)
    assert wait_for(browser, f"!!{CHOOSING} && {CHOICES}") == [
        ["Food", "false"],
        ["Rent", "false"],
        ["Leisure", "false"],
    ]
    wait_for(browser, f"{DOC}.activeElement.textContent === 'Food'")
    pick(browser, "Food")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 1 && {ACTION_CALLS}")
    assert sent[0]["arguments"] == {"shop": "Shop 0", "category": "Food"}


def test_a_cell_whose_action_the_role_may_not_call_shows_its_value(
    browser: Browser, host: str
) -> None:
    board = editing_screen()
    del board["tools"]["file"], board["tools"]["settle"]
    show(browser, host, {"board": board}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert browser.evaluate(GRID_ROWS)[:2] == [
        ["Shop 0", "1 Jan 2026", "Food", euros(1.5), "No"],
        ["Shop 1", "2 Feb 2026", "Rent", euros(2.5), "Yes"],
    ]
    assert browser.evaluate(f"{GRID}.querySelectorAll('tbody :is(button, input)').length") == 0


# The expenses filed under Food, of twelve.
FOOD_SHOPS = [f"Shop {n}" for n in range(0, 12, 3)]


def test_a_grid_in_a_form_of_pickers_leaves_the_form_to_its_pickers(
    browser: Browser, host: str
) -> None:
    board = editing_screen(12)
    spec = json.loads(board["body"][0][1]["data-grid"])
    spec["tools"] = ["search", "filters"]
    options = [["option", {}, "2026"], ["option", {}, "2025"]]
    year = ["select", {"class": "select", "name": "note", "id": "year", "aria-label": "Year"}]
    grid = ["div", {"data-grid": json.dumps(spec), "aria-label": "Expenses"}]
    board["body"] = [["form", {"data-view": ""}, [*year, *options], grid]]
    show(browser, host, {"board": board}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # The grid's own fields don't count: the form is still sent as its select changes, as the
    # check, which doesn't see them, says.
    assert browser.evaluate(f"{DOC}.querySelector('form').classList.contains('s-picker')")
    # A filter's box, the search and a bound, even one past its range, only change the grid.
    food = (
        f"[...{GRID}.querySelectorAll('label.s-grid-choice')]"
        ".find((label) => label.textContent === 'Food').firstChild"
    )
    browser.evaluate(f"{food}.click()")
    browser.evaluate(
        f"for (const [field, value] of [['input[type=search]', 'shop'], "
        "['.s-grid-bound input[type=date]', '2030-01-01']]) {"
        f" const input = [...{GRID}.querySelectorAll(field)].at(-1); input.value = value;"
        " for (const kind of ['input', 'change'])"
        " input.dispatchEvent(new Event(kind, {bubbles: true})); }"
    )
    invalid = f"{GRID}.querySelector('input:invalid') !== null"
    shops = f"{GRID_READ}.map((row) => row[0])"
    assert browser.evaluate(invalid)
    assert browser.evaluate(shops) == FOOD_SHOPS
    # A yes/no cell calls its action, then lays the view out as any kept change does: the
    # form's layout isn't sent before it.
    browser.evaluate(f"{GRID}.dataset.drawn = 'before'")
    click(browser, control("Paid: Shop 0"))
    wait_for(browser, f"window.calls.length === 3 && !{GRID}.dataset.drawn")
    called = "window.calls.map((call) => [call.tool, call.arguments])"
    assert browser.evaluate(called) == [
        ["board", {}],
        ["settle", {"shop": "Shop 0", "paid": True}],
        ["board", {}],
    ]
    # The select still sends the form, with its own field alone. A refused choice gives the
    # select back the screen's, and leaves the grid as the person made it.
    browser.evaluate(
        "delete window.screens.board; window.answers.board = "
        "{isError: true, content: [{type: 'text', text: 'Refused: no such year.'}]}"
    )
    assert browser.evaluate(invalid)
    browser.evaluate(fill("year", ["2025"]))
    wait_for(browser, f"{DOC}.querySelector('.s-problem') !== null")
    assert browser.evaluate(called)[3:] == [["board", {"note": "2025"}]]
    assert browser.evaluate(f"{DOC}.getElementById('year').value") == "2026"
    assert browser.evaluate(f"{food}.checked")
    assert browser.evaluate(f"{GRID}.querySelector('input[type=search]').value") == "shop"
    assert browser.evaluate(shops) == FOOD_SHOPS


# The bulk actions of a grid of expenses: each takes the shops of the rows selected, as one
# list. Settle only those due, and Drop every one; each row pays itself too.
SETTLE_ALL = {
    "call": "settle_all",
    "label": "Settle",
    "icon": "check",
    "args": {"shops": "paid_to"},
    "when": "due",
}
DROP_ALL = {"call": "drop_all", "label": "Drop", "icon": "trash", "args": {"shops": "paid_to"}}
SHOPS = create_model("arguments", shops=(list[str], ...)).model_json_schema()


def settling_screen(
    count: int = 42, *, paid: frozenset[int] = frozenset(), actions: list[Any] | None = None
) -> dict[str, Any]:
    """A screen of `count` expenses, those numbered in `paid` paid, whose rows the person
    selects for these actions: by default Settle and Drop, and each row's Pay."""
    actions = [SETTLE_ALL, DROP_ALL, PAYING[0]] if actions is None else actions
    board = paying_screen(count, paid=paid, actions=actions)
    for name in ("settle_all", "drop_all"):
        board["tools"][name] = {"kind": "action", "input": SHOPS}
    return board


SELECTION = f"{GRID}.querySelector('.s-grid-selection')"
# What the bar of the rows selected shows: whether it is hidden, its count, and the bulk
# actions it offers.
SELECTION_BAR = f"""[{SELECTION}.hidden, {SELECTION}.querySelector('.s-grid-selected').textContent,
  [...{SELECTION}.querySelectorAll('.s-grid-acts > button:not([hidden])')]
    .map((b) => b.textContent)]"""
# The names of the rows' boxes ticked, of the rows shown.
TICKED = (
    f"[...{GRID}.querySelectorAll('tbody .s-grid-tick')].filter((b) => b.checked)"
    ".map((b) => b.getAttribute('aria-label'))"
)
# The header's box: whether it is ticked, and whether it is neither.
ALL = f"{GRID}.querySelector('thead .s-grid-tick')"
ALL_TICKED = f"[{ALL}.checked, {ALL}.indeterminate]"


def tick(browser: Browser, name: str) -> None:
    """Tick or untick the grid's box named `name` for screen readers."""
    browser.evaluate(f"{control(name)}.click()")


def test_a_grid_s_rows_are_ticked_for_the_bulk_actions_on_its_bar(
    browser: Browser, host: str
) -> None:
    board = settling_screen(3, paid=frozenset({1}))
    plain = settling_screen(3)
    plain["view"] = "plain"
    del plain["tools"]["settle_all"], plain["tools"]["drop_all"]
    french = {**settling_screen(3), "view": "french", "language": "fr"}
    show(browser, host, {"board": board, "plain": plain, "french": french}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # Each row's box sits before its first cell's text, and the header's before its words: no
    # column is added. Each is named by the row's first cell.
    boxes = f"""[...{GRID}.querySelectorAll('tr')].map((row) => {{
      const first = row.firstElementChild.firstChild;
      return first.classList?.contains('s-grid-tick') === true && first.getAttribute('aria-label');
    }})"""
    assert browser.evaluate(boxes) == [
        "Select all",
        "Select: Shop 0",
        "Select: Shop 1",
        "Select: Shop 2",
        False,
    ]
    assert [len(row) for row in browser.evaluate(GRID_ROWS)] == [5, 5, 5]
    assert browser.evaluate(f"{GRID}.querySelector('thead th:first-child').textContent") == (
        "Paid to"
    )
    assert browser.evaluate(SELECTION_BAR) == [True, "0 selected", []]
    # A row ticked shows the bar: how many, and the bulk actions, those its when allows.
    tick(browser, "Select: Shop 0")
    assert browser.evaluate(SELECTION_BAR) == [False, "1 selected", ["Settle", "Drop"]]
    assert browser.evaluate(ALL_TICKED) == [False, True]
    tick(browser, "Select: Shop 1")
    assert browser.evaluate(SELECTION_BAR) == [False, "2 selected", ["Settle", "Drop"]]
    # Shop 1 is paid: no row selected is due, so Settle has none to take.
    tick(browser, "Select: Shop 0")
    assert browser.evaluate(SELECTION_BAR) == [False, "1 selected", ["Drop"]]
    # The header's box selects every row, and then none.
    tick(browser, "Select all")
    assert browser.evaluate(ALL_TICKED) == [True, False]
    assert browser.evaluate(TICKED) == ["Select: Shop 0", "Select: Shop 1", "Select: Shop 2"]
    assert browser.evaluate(SELECTION_BAR)[1] == "3 selected"
    tick(browser, "Select all")
    assert browser.evaluate(f"[{TICKED}, {SELECTION}.hidden, ...{ALL_TICKED}]") == [
        [],
        True,
        False,
        False,
    ]
    # The bar's cross clears the selection.
    tick(browser, "Select: Shop 2")
    click(browser, control("Clear the selection"))
    assert browser.evaluate(f"[{TICKED}, {SELECTION}.hidden]") == [[], True]
    assert browser.evaluate(FOCUSED_NAME) == "Select all"
    # A grid whose bulk actions the role may not call has no boxes and no bar.
    show(browser, host, {"board": board, "plain": plain, "french": french}, "plain")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert browser.evaluate(f"[{GRID}.querySelectorAll('.s-grid-tick').length, !{SELECTION}]") == [
        0,
        True,
    ]
    # The bar speaks the app's language, with its own plural.
    show(browser, host, {"board": board, "plain": plain, "french": french}, "french")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert browser.evaluate(f"{ALL}.getAttribute('aria-label')") == "Tout sélectionner"
    tick(browser, "Sélectionner: Shop 0")
    assert browser.evaluate(SELECTION_BAR)[1] == "1 sélectionné"
    tick(browser, "Sélectionner: Shop 1")
    assert browser.evaluate(SELECTION_BAR)[1] == "2 sélectionnés"


def test_the_header_s_box_selects_every_matching_row_and_the_selection_stays(
    browser: Browser, host: str
) -> None:
    show(browser, host, {"board": settling_screen(42)}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    # The header's box selects every row the search leaves, on every page.
    enter(browser, "Shop 1")
    assert browser.evaluate(GRID_SHOWN) == shown(1, 11, 11)
    tick(browser, "Select all")
    assert browser.evaluate(ALL_TICKED) == [True, False]
    eleven = ["Select: Shop 1", *[f"Select: Shop {n}" for n in range(10, 20)]]
    assert browser.evaluate(TICKED) == eleven
    # The search cleared, the same rows stay selected, and the header's box shows some are.
    enter(browser, "")
    assert browser.evaluate(ALL_TICKED) == [False, True]
    assert browser.evaluate(TICKED) == eleven
    assert browser.evaluate(SELECTION_BAR)[1] == "11 selected"
    # On another page, by sort and by filter, the bar counts every row selected.
    press(browser, "Next")
    assert browser.evaluate(TICKED) == []
    tick(browser, "Select: Shop 30")
    assert browser.evaluate(SELECTION_BAR)[1] == "12 selected"
    press(browser, "Amount")
    press(browser, "Amount")
    assert browser.evaluate(SELECTION_BAR)[1] == "12 selected"
    press(browser, "Filters")
    press(browser, "Food")
    # Food is every third shop: four of its 14 are selected.
    assert browser.evaluate(GRID_SHOWN) == shown(1, 14, 14)
    assert browser.evaluate(ALL_TICKED) == [False, True]
    assert browser.evaluate(TICKED) == [f"Select: Shop {n}" for n in (30, 18, 15, 12)]
    tick(browser, "Select all")
    assert browser.evaluate(SELECTION_BAR)[1] == "22 selected"
    # Unticked, it clears only the rows that match.
    tick(browser, "Select all")
    assert browser.evaluate(SELECTION_BAR)[1] == "8 selected"
    # Once the view is laid out again, the rows it still has stay selected: Shop 10 is gone.
    changed = settling_screen(42)
    spec = json.loads(changed["body"][0][1]["data-grid"])
    del spec["rows"][10]
    changed["body"][0][1]["data-grid"] = json.dumps(spec)
    browser.evaluate(f"window.screens.board = {json.dumps(changed)}")
    press(browser, "Pay: Shop 39")
    wait_for(browser, "window.calls.length === 3")
    wait_for(browser, f"{SELECTION_BAR}[1] === '7 selected'")
    assert browser.evaluate(GRID_SORT)[3] == "descending"
    assert browser.evaluate(f"{GRID}.querySelectorAll('.s-grid-chip').length") == 1


def test_a_bulk_action_calls_once_with_the_values_of_the_rows_selected(
    browser: Browser, host: str
) -> None:
    show(browser, host, {"board": settling_screen(80, paid=frozenset({3}))}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    for n in (7, 3, 5):
        tick(browser, f"Select: Shop {n}")
    press(browser, "Amount")
    press(browser, "Amount")
    press(browser, "Next")
    tick(browser, "Select: Shop 54")
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    browser.evaluate(f"{box}.scrollTop = 120")
    wait_for(browser, f"{box}.scrollTop === 120")
    assert browser.evaluate(GRID_SHOWN) == shown(26, 50, 80)
    # Laid out again, the view has lost Shop 0, so each row is another of its rows.
    changed = settling_screen(80, paid=frozenset({3}))
    spec = json.loads(changed["body"][0][1]["data-grid"])
    del spec["rows"][0]
    changed["body"][0][1]["data-grid"] = json.dumps(spec)
    browser.evaluate(f"window.screens.board = {json.dumps(changed)}")
    # One call, with the list of the shops of the rows selected that are due, in the view's
    # order, and a fresh request id: Shop 3 is paid already.
    click(
        browser,
        f"[...{SELECTION}.querySelectorAll('button')].find((b) => b.textContent === 'Settle')",
    )
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 1 && {ACTION_CALLS}")
    assert {key: sent[0][key] for key in ("kind", "name", "arguments")} == {
        "kind": "action",
        "name": "settle_all",
        "arguments": {"shops": ["Shop 5", "Shop 7", "Shop 54"]},
    }
    assert len(sent[0]["request_id"]) == 36
    # Once it is kept, the view is laid out again: the selection is cleared, and the grid keeps
    # its sort, page and scroll, the focus on the header's box.
    wait_for(browser, "window.calls.length === 3")
    wait_for(browser, f"{SELECTION}.hidden")
    assert browser.evaluate(f"[...{GRID}.querySelectorAll('.s-grid-tick:checked')].length") == 0
    assert browser.evaluate(GRID_SORT)[3] == "descending"
    assert browser.evaluate(GRID_SHOWN) == shown(26, 50, 79)
    assert browser.evaluate(f"{box}.scrollTop") == 120
    assert wait_for(browser, f"{FOCUSED_NAME} === 'Select all' && {FOCUSED_NAME}")
    assert browser.evaluate(ACTION_CALLS)[1:] == []


def test_a_bulk_action_asks_first_and_a_refusal_keeps_the_selection(
    browser: Browser, host: str
) -> None:
    settle = {**SETTLE_ALL, "confirm": "Settle these expenses?"}
    drop = {**DROP_ALL, "confirm": "Drop these expenses?"}
    show(browser, host, {"board": settling_screen(3, actions=[settle, drop])}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    tick(browser, "Select: Shop 0")
    tick(browser, "Select: Shop 2")
    # Each question opens by its own button of the bar, under it at one of its ends, and
    # Cancel calls nothing.
    asked = f"[{ASKING}.firstChild.textContent, ...[...{ASKING}.querySelectorAll('button')]"
    asked += ".map((b) => b.textContent)]"
    bar_button = f"[...{SELECTION}.querySelectorAll('button')].find((b) => b.textContent === "
    near = f"""((words) => {{
      const ask = {ASKING}.getBoundingClientRect();
      const button = {bar_button}words).getBoundingClientRect();
      const end = Math.abs(ask.left - button.left) < 6 || Math.abs(ask.right - button.right) < 6;
      return Math.abs(ask.top - button.bottom) < 12 && end;
    }})"""
    for words, question in [
        ("Drop", "Drop these expenses?"),
        ("Settle", "Settle these expenses?"),
        ("Drop", "Drop these expenses?"),
    ]:
        press(browser, words)
        assert wait_for(browser, f"{ASKING} && {asked}") == [question, "Cancel", words]
        assert browser.evaluate(f"{near}({json.dumps(words)})") is True
        browser.evaluate(f"{ASKING}.querySelector('button').click()")
        wait_for(browser, f"!{ASKING}")
    assert browser.evaluate(ACTION_CALLS) == []
    # Its button calls, busy while the call runs; the refusal shows above the table, and the
    # rows stay selected.
    browser.evaluate(
        "window.holding = true; window.answers.drop_all = {isError: true, "
        "content: [{type: 'text', text: 'Refused: Shop 2 is in a closed month'}]}"
    )
    press(browser, "Drop")
    wait_for(browser, f"!!{ASKING}")
    browser.evaluate(f"{ASKING}.querySelector('button:last-child').click()")
    wait_for(browser, "window.calls.length === 2")
    button = f"{bar_button}'Drop')"
    wait_for(browser, f"{button}.getAttribute('aria-busy') === 'true' && {button}.disabled")
    browser.evaluate(f"window.holding = false; {release(1)}")
    alert = f"{GRID}.querySelector('.s-problem[role=alert]')"
    assert wait_for(browser, f"{alert}?.textContent") == "Shop 2 is in a closed month"
    assert browser.evaluate(f"{alert}.nextElementSibling.classList.contains('s-grid-scroll')")
    assert browser.evaluate(ACTION_CALLS)[0]["arguments"] == {"shops": ["Shop 0", "Shop 2"]}
    assert browser.evaluate(f"{button}.disabled || {button}.hasAttribute('aria-busy')") is False
    assert browser.evaluate(SELECTION_BAR) == [False, "2 selected", ["Settle", "Drop"]]
    assert browser.evaluate(TICKED) == ["Select: Shop 0", "Select: Shop 2"]
    assert [call["tool"] for call in browser.evaluate("window.calls")] == ["board", "drop_all"]


def test_a_row_s_box_stays_in_its_pinned_first_cell_on_a_phone(browser: Browser, host: str) -> None:
    spec = expenses_grid(30, wide=True)
    for row in spec["rows"]:
        row.update(due=True, paid=False)
    spec["actions"] = [SETTLE_ALL]
    board = settling_screen(1)
    board["body"] = [["div", {"data-grid": json.dumps(spec)}]]
    show(browser, host, {"board": board}, "board", 390)
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert browser.evaluate(f"{DOC}.documentElement.scrollWidth") <= 390
    box = f"{GRID}.querySelector('.s-grid-scroll')"
    # Each box's left and its first cell's, from the scrolling box's, of the header and the
    # first rows: inside the cell, with room for the row's name after it.
    places = f"""(() => {{
      const left = {box}.getBoundingClientRect().left;
      return [...{box}.querySelectorAll('tr')].slice(0, 3).map((row) => {{
        const cell = row.firstElementChild.getBoundingClientRect();
        const tick = row.querySelector('.s-grid-tick').getBoundingClientRect();
        return [Math.round(cell.left - left), Math.round(tick.left - left),
          tick.right < cell.right - 20 && tick.width > 0];
      }});
    }})()"""
    pinned = browser.evaluate(places)
    assert all(inside for _, _, inside in pinned)
    browser.evaluate(f"{box}.scrollLeft = 150")
    wait_for(browser, f"{box}.classList.contains('s-grid-scrolled')")
    assert browser.evaluate(places) == pinned
    # The bar's actions keep their words.
    tick(browser, "Select: Shop 1")
    settle = f"{SELECTION}.querySelector('.s-grid-label')"
    assert browser.evaluate(f"{settle}.getBoundingClientRect().width") > 10
    assert browser.evaluate(f"{SELECTION}.scrollWidth") <= 390


def with_rows(board: dict[str, Any], change: Any) -> dict[str, Any]:
    """The screen `board` with its grid's rows each given to `change`, by their place."""
    spec = json.loads(board["body"][0][1]["data-grid"])
    for n, row in enumerate(spec["rows"]):
        change(n, row)
    board["body"][0][1]["data-grid"] = json.dumps(spec)
    return board


# The state of each row's box shown, by its place: ticked or not, or None for a row with none.
BOXES = (
    f"[...{GRID}.querySelectorAll('tbody tr')].map((r) => "
    "r.querySelector('.s-grid-tick')?.checked ?? null)"
)


def test_a_row_is_ticked_alone_whatever_values_it_shares(browser: Browser, host: str) -> None:
    # Filing takes the ids of the expenses due: a paid one has none, so it has no box.
    file_all = {"call": "file_all", "label": "File", "args": {"ids": "id"}, "when": "due"}
    filing = settling_screen(6, paid=frozenset({1, 3, 5}), actions=[file_all])
    filing["tools"]["file_all"] = {
        "kind": "action",
        "input": create_model("arguments", ids=(list[int], ...)).model_json_schema(),
    }
    with_rows(filing, lambda n, row: row.update(id=None if n % 2 else n))
    # Two expenses paid to the same shop, which Drop takes by its name.
    dropping = settling_screen(4, actions=[DROP_ALL, PAYING[0]])
    dropping["view"] = "dropping"
    with_rows(dropping, lambda n, row: row.update(paid_to="Shop 0") if n == 1 else None)
    screens = {"board": filing, "dropping": dropping}
    show(browser, host, screens, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    assert browser.evaluate(BOXES) == [False, None, False, None, False, None]
    tick(browser, "Select: Shop 0")
    assert browser.evaluate(SELECTION_BAR) == [False, "1 selected", ["File"]]
    tick(browser, "Select all")
    assert browser.evaluate(f"[{BOXES}, {SELECTION_BAR}[1], {ALL_TICKED}]") == [
        [True, None, True, None, True, None],
        "3 selected",
        [True, False],
    ]
    press(browser, "File")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 1 && {ACTION_CALLS}")
    assert sent[0]["arguments"] == {"ids": [0, 2, 4]}
    # One box ticks one row, among rows that share their values, through a sort and a new
    # layout.
    show(browser, host, screens, "dropping")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    browser.evaluate(f"{GRID}.querySelectorAll('tbody .s-grid-tick')[1].click()")
    assert browser.evaluate(f"[{BOXES}, {SELECTION_BAR}[1]]") == [
        [False, True, False, False],
        "1 selected",
    ]
    press(browser, "Amount")
    press(browser, "Amount")
    assert browser.evaluate(BOXES) == [False, False, True, False]
    press(browser, "Pay: Shop 3")
    wait_for(browser, "window.calls.length === 3")
    assert browser.evaluate(f"[{BOXES}, {SELECTION_BAR}[1]]") == [
        [False, False, True, False],
        "1 selected",
    ]
    press(browser, "Drop")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 2 && {ACTION_CALLS}")
    assert sent[1]["arguments"] == {"shops": ["Shop 0"]}
    # Both ticked, the action takes each: they are two rows.
    wait_for(browser, f"window.calls.length === 5 && {SELECTION}.hidden")
    for box in (2, 3):
        browser.evaluate(f"{GRID}.querySelectorAll('tbody .s-grid-tick')[{box}].click()")
    assert browser.evaluate(SELECTION_BAR)[1] == "2 selected"
    press(browser, "Drop")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 3 && {ACTION_CALLS}")
    assert sent[2]["arguments"] == {"shops": ["Shop 0", "Shop 0"]}


def test_a_bar_of_many_bulk_actions_keeps_the_rest_in_a_menu(browser: Browser, host: str) -> None:
    named = [{**DROP_ALL, "label": f"Drop {n}"} for n in range(3)]
    board = settling_screen(3, paid=frozenset({1}), actions=[*named, SETTLE_ALL])
    show(browser, host, {"board": board}, "board")
    wait_for(browser, f"!!({GRID} && {GRID}.querySelector('tbody tr'))")
    more = f"{SELECTION}.querySelector('.s-grid-menu')"
    # Past three, the bar's actions wait behind its ⋯ button, which a row ticked that Settle
    # allows shows.
    tick(browser, "Select: Shop 0")
    assert browser.evaluate(SELECTION_BAR)[2] == ["Drop 0", "Drop 1", "Drop 2", ""]
    assert browser.evaluate(f"{more}.getAttribute('aria-label')") == "More"
    press(browser, "More")
    wait_for(browser, f"!!{GRID}.querySelector('ul.menu:popover-open')")
    press(browser, "Settle")
    sent = wait_for(browser, f"{ACTION_CALLS}.length === 1 && {ACTION_CALLS}")
    assert (sent[0]["name"], sent[0]["arguments"]) == ("settle_all", {"shops": ["Shop 0"]})
    wait_for(browser, f"window.calls.length === 3 && {SELECTION}.hidden")
    # With none it allows, the ⋯ button is hidden.
    tick(browser, "Select: Shop 1")
    assert browser.evaluate(SELECTION_BAR)[2] == ["Drop 0", "Drop 1", "Drop 2"]


# What Chart.js drew for the screen's scatter: its type, each axis's title, span and ticks, and
# what the tooltip says of its first point.
SCATTER_LAYOUT = f"""(() => {{{FIND_CHART}
  if (!chart) return null;
  const axes = Object.fromEntries(['x', 'y'].map((id) => {{
    const scale = chart.scales[id];
    const title = scale.options.title;
    return [id, {{type: scale.type, title: title.display ? title.text : null, min: scale.min,
                  max: scale.max, ticks: scale.ticks.map((t) => t.label)}}];
  }}));
  const tips = chart.options.plugins.tooltip.callbacks;
  const first = {{dataset: chart.data.datasets[0], datasetIndex: 0,
                 raw: chart.data.datasets[0].data[0]}};
  return {{type: chart.config.type, axes, tip: [tips.title([first]), tips.label(first)],
           width: chart.width}};
}})()"""
# The screen-reader table of the screen's chart, row by row.
CHART_TABLE = (
    f"[...{DOC}.querySelectorAll('[data-chart] tr')]"
    ".map((row) => [...row.cells].map((cell) => cell.textContent))"
)


def test_a_scatter_draws_each_point_where_its_x_and_y_say(browser: Browser, host: str) -> None:
    chart = {
        "kind": "scatter",
        "x": {"title": "Units sold a month", "format": "integer"},
        "y": {"title": "Margin", "min": 0, "format": "percent"},
        "series": [
            {
                "name": "Green tea",
                "points": [{"x": 140, "y": 0.42, "label": "Sencha"}, {"x": 60, "y": 0.35}],
            },
            {"name": "Black tea", "points": [{"x": 210, "y": 0.28, "label": "Assam"}]},
        ],
    }
    body = [["div", {"data-chart": json.dumps(chart)}]]
    for width in (768, 390):
        show(browser, host, {"board": screen("board", body)}, "board", width)
        drawn = wait_for(browser, SCATTER_LAYOUT)
        assert drawn["type"] == "scatter" and 0 < drawn["width"] <= width
        x, y = drawn["axes"]["x"], drawn["axes"]["y"]
        assert (x["type"], x["title"]) == ("linear", "Units sold a month")
        assert (y["type"], y["title"]) == ("linear", "Margin")
        # The x axis is in whole units, and the y axis starts at the min the view set.
        assert all(tick.replace(",", "").isdigit() for tick in x["ticks"])
        assert x["min"] <= 60 and x["max"] >= 210
        assert y["min"] == 0 and y["max"] >= 0.42
        assert all(tick.endswith("%") for tick in y["ticks"])
        assert drawn["tip"] == [["Sencha"], " Green tea: 140, 42%"]
    assert browser.evaluate(CHART_TABLE) == [
        ["Series", "Label", "Units sold a month", "Margin"],
        ["Green tea", "Sencha", "140", "42%"],
        ["Green tea", "", "60", "35%"],
        ["Black tea", "Assam", "210", "28%"],
    ]


def test_a_chart_writes_its_numbers_in_the_digits_their_format_gives(
    browser: Browser, host: str
) -> None:
    chart = {
        "kind": "bar",
        "labels": ["Jun", "Jul"],
        "series": [
            {"name": "Spent", "values": [1295.5, 80.25]},
            {"name": "Margin", "values": [0.255, 0.1], "kind": "line", "axis": "y2"},
        ],
        "y": {"title": "Spent", "format": "currency:EUR:1.0-0"},
        "y2": {"title": "Margin", "format": "percent:1.1-1"},
    }
    body = [["div", {"data-chart": json.dumps(chart)}]]
    show(browser, host, {"board": screen("board", body)}, "board")
    wait_for(browser, f"{DOC}.querySelectorAll('[data-chart] tr').length === 3")
    assert browser.evaluate(CHART_TABLE) == [
        ["", "Spent", "Margin"],
        ["Jun", "€1,296", "25.5%"],
        ["Jul", "€80", "10.0%"],
    ]
    # The ticks stay short, and step by no less than the format's most decimals: whole euros
    # from 1 to 2 have no tick at 1.2.
    chart = {
        "kind": "line",
        "labels": ["Jun", "Jul"],
        "series": [{"name": "Spent", "values": [1, 2]}],
        "y": {"format": "currency:EUR:1.0-0"},
    }
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-chart": json.dumps(chart)}]])},
        "board",
    )
    ticks = wait_for(
        browser,
        f"(() => {{{FIND_CHART} return chart && chart.scales.y.ticks.map((t) => t.label); }})()",
    )
    assert ticks == ["€1", "€2"]
    # A percent steps by its own decimals, not the fraction's: 95% to 100% keeps its ticks.
    chart = {
        "kind": "line",
        "labels": ["Jun", "Jul", "Aug"],
        "series": [{"name": "Uptime", "values": [0.95, 0.97, 1]}],
        "y": {"format": "percent:1.0-0"},
    }
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-chart": json.dumps(chart)}]])},
        "board",
    )
    ticks = wait_for(
        browser,
        f"(() => {{{FIND_CHART} return chart && chart.scales.y.ticks.map((t) => t.label); }})()",
    )
    assert len(ticks) > 2 and all(tick.endswith("%") and "." not in tick for tick in ticks)
    assert len(set(ticks)) == len(ticks)


# The y axis of the screen's first chart: its ticks' labels and values, and its ends.
FIRST_Y = f"""(() => {{{FIND_CHART}
  const y = chart && chart.scales.y;
  return y && {{labels: y.ticks.map((t) => t.label), values: y.ticks.map((t) => t.value),
               min: y.min, max: y.max}};
}})()"""


@pytest.mark.parametrize(
    ("kind", "values", "labels", "step"),
    [
        ("bar", [1800, 5400, 4500], ["0 s", "30 min", "1 h", "1 h 30 min"], 1800),
        ("line", [60, 600, 300], ["0 s", "2 min", "4 min", "6 min", "8 min", "10 min"], 120),
        ("line", [7200, 200000, 400000], ["0 s", "1 d", "2 d", "3 d", "4 d", "5 d"], 86400),
        # Never finer than the words show: an hour once they write days, a minute once hours.
        ("line", [176400, 180000, 183600], ["2 d 1 h", "2 d 2 h", "2 d 3 h"], 3600),
        ("line", [3630, 3690, 3720], ["1 h", "1 h 1 min", "1 h 2 min"], 60),
    ],
)
def test_a_duration_axis_ticks_whole_lengths_of_time(
    browser: Browser, host: str, kind: str, values: list[int], labels: list[str], step: int
) -> None:
    chart = {
        "kind": kind,
        "labels": ["Jun", "Jul", "Aug"],
        "series": [{"name": "Watched", "values": values}],
        "y": {"format": "duration"},
    }
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-chart": json.dumps(chart)}]])},
        "board",
    )
    y = wait_for(browser, FIRST_Y)
    assert spaced(y["labels"]) == labels
    assert len(set(labels)) == len(labels)
    # Each tick is a whole step, and the axis ends on its last tick.
    assert all(value % step == 0 for value in y["values"])
    assert y["max"] == y["values"][-1] and y["min"] == y["values"][0]
    # The table a screen reader reads writes each value as a duration.
    wait_for(browser, f"{DOC}.querySelectorAll('[data-chart] tr').length === 4")
    first = spaced(browser.evaluate(CHART_TABLE)[1])
    assert first[0] == "Jun" and first[1].endswith((" s", " min", " h", " d"))


@pytest.mark.parametrize(
    ("form", "centre"),
    [
        ("currency:EUR:1.0-0", "€2,204,622"),
        ("currency:EUR", "€2,204,621.53"),
        ("integer", "3"),
        ("number:+1.0-0", "+3"),
        ("duration", "3\u00a0s"),
    ],
)
def test_a_donut_writes_its_total_in_its_format_without_a_float_s_noise(
    browser: Browser, host: str, form: str, centre: str
) -> None:
    # Slices whose sum, added up as floats, has more decimals than any of them.
    values = [1102310.76352, 1102310.76352] if form.startswith("currency") else [0.1 + 0.2] * 10
    spec = {
        "kind": "donut",
        "labels": [f"Slice {n}" for n in range(len(values))],
        "series": [{"name": "Spent", "values": values}],
        "format": form,
    }
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-chart": json.dumps(spec)}]])},
        "board",
    )
    written = f"""(() => {{
{FIND_CHART}
      if (!chart) return null;
      const written = [];
      const fillText = chart.ctx.fillText;
      chart.ctx.fillText = function (text, ...rest) {{
        written.push(text);
        return fillText.call(this, text, ...rest);
      }};
      chart.draw();
      chart.ctx.fillText = fillText;
      return written.length ? written : null;
    }})()"""
    assert wait_for(browser, written)[-2:] == [centre, "Spent"]


def test_a_chart_s_span_is_the_least_its_axis_covers(browser: Browser, host: str) -> None:
    def chart(kind: str, values: list[float], y: dict[str, Any]) -> list[Any]:
        spec = {
            "kind": kind,
            "labels": ["Jul", "Aug", "Sep"],
            "series": [{"name": "Uptime", "values": values}],
            "x": {"title": "Month"},
            "y": {"title": "Uptime", "format": "percent", **y},
        }
        return ["div", {"data-chart": json.dumps(spec)}]

    charts = {
        "within": chart("line", [0.991, 0.995, 0.999], {"min": 0.9, "max": 1}),
        "beyond": chart("line", [0.85, 0.95, 1.2], {"min": 0.9, "max": 1}),
        "bars": chart("bar", [0.3, 0.4, 0.5], {"max": 1}),
        "taller": chart("bar", [0.3, 0.4, 1.5], {"max": 1}),
    }
    show(browser, host, {"board": screen("board", list(charts.values()))}, "board", 390)
    # The value axis of each chart, in order, once all of them are drawn.
    value_axes = f"""(() => {{
      const charts = [...{DOC}.querySelectorAll('[data-chart] canvas')]
        .map((canvas) => frame.contentWindow.Chart.getChart(canvas));
      if (charts.length !== {len(charts)} || !charts.every(Boolean)) return null;
      return charts.map(({{scales: {{y}}}}) => ({{min: y.min, max: y.max}}));
    }})()"""
    spans = dict(zip(charts, wait_for(browser, value_axes), strict=True))
    # A line's axis covers the span the view set, though its values are in a narrow band...
    assert 0.85 <= spans["within"]["min"] <= 0.9 and spans["within"]["max"] >= 1
    # ...and grows to show the values beyond it.
    assert spans["beyond"]["min"] <= 0.85 and spans["beyond"]["max"] >= 1.2
    # A bar's axis still starts at zero, and reaches the max, or the tallest bar.
    assert spans["bars"]["min"] == 0 and spans["bars"]["max"] >= 1
    assert spans["taller"]["min"] == 0 and spans["taller"]["max"] >= 1.5
    # The axes are titled, and the x axis still writes the labels.
    titles = f"""(() => {{{FIND_CHART}
      return chart && [...['x', 'y'].map((id) => chart.scales[id].options.title.text),
                       chart.scales.x.ticks.map((t) => chart.scales.x.getLabelForValue(t.value))];
    }})()"""
    assert wait_for(browser, titles) == ["Month", "Uptime", ["Jul", "Aug", "Sep"]]
    assert browser.evaluate(CHART_TABLE)[0] == ["Month", "Uptime"]


# The labels each chart of the screen was drawn with, in the order the screen holds them.
CHART_LABELS = f"""(() => {{
  const charts = [...{DOC}.querySelectorAll('[data-chart] canvas')]
    .map((canvas) => frame.contentWindow.Chart.getChart(canvas));
  return charts.length === 6 && charts.every(Boolean) ? charts.map((c) => c.data.labels) : null;
}})()"""
# The x ticks of the screen's first chart, and its screen reader table's row headers.
FIRST_CHART_TICKS = f"""(() => {{{FIND_CHART}
  const x = chart && chart.scales.x;
  return x && x.ticks.map((tick) => x.getLabelForValue(tick.value));
}})()"""
FIRST_CHART_ROWS = (
    f"[...{DOC}.querySelector('[data-chart]').querySelectorAll('tbody th')]"
    ".map((th) => th.textContent)"
)


def test_a_chart_writes_its_labels_in_a_format_in_the_app_s_language(
    browser: Browser, host: str
) -> None:
    months = [str(month) for month in range(1, 13)]
    weekdays = [str(day) for day in range(1, 8)]
    days = ["2026-11-03", "2026-12-01"]
    # The labels each format is given, then what each app's language writes them as.
    given = {
        "month:short": months,
        "month:long": months,
        "weekday:short": weekdays,
        "weekday:long": weekdays,
        "date:short": days,
        "date:long": days,
    }
    written = {
        "en": [
            ["Jan", "Feb", "Mar", "Apr", "May", "Jun", "Jul", "Aug", "Sept", "Oct", "Nov", "Dec"],
            [
                "January",
                "February",
                "March",
                "April",
                "May",
                "June",
                "July",
                "August",
                "September",
                "October",
                "November",
                "December",
            ],
            ["Mon", "Tue", "Wed", "Thu", "Fri", "Sat", "Sun"],
            ["Monday", "Tuesday", "Wednesday", "Thursday", "Friday", "Saturday", "Sunday"],
            ["3 Nov 2026", "1 Dec 2026"],
            ["3 November 2026", "1 December 2026"],
        ],
        # A lone month or weekday keeps the language's own casing: nov. and lundi.
        "fr": [
            [
                "janv.",
                "févr.",
                "mars",
                "avr.",
                "mai",
                "juin",
                "juil.",
                "août",
                "sept.",
                "oct.",
                "nov.",
                "déc.",
            ],
            [
                "janvier",
                "février",
                "mars",
                "avril",
                "mai",
                "juin",
                "juillet",
                "août",
                "septembre",
                "octobre",
                "novembre",
                "décembre",
            ],
            ["lun.", "mar.", "mer.", "jeu.", "ven.", "sam.", "dim."],
            ["lundi", "mardi", "mercredi", "jeudi", "vendredi", "samedi", "dimanche"],
            ["3 nov. 2026", "1 déc. 2026"],
            ["3 novembre 2026", "1 décembre 2026"],
        ],
    }

    def chart(labels: list[str], form: str) -> list[Any]:
        spec = {
            "kind": "bar",
            "labels": labels,
            "series": [{"name": "Spent", "values": [1] * len(labels)}],
            "x": {"title": "When", "format": form},
        }
        return ["div", {"data-chart": json.dumps(spec)}]

    body = [chart(labels, form) for form, labels in given.items()]
    for code, expected in written.items():
        show(browser, host, {"board": screen("board", body, language=code)}, "board")
        assert wait_for(browser, CHART_LABELS) == expected, code
        # The x ticks, and the screen reader's row headers, read the same labels.
        assert set(wait_for(browser, FIRST_CHART_TICKS)) <= set(expected[0]), code
        assert browser.evaluate(FIRST_CHART_ROWS) == expected[0], code


def test_charts_have_smooth_lines_rounded_stacks_and_a_donut_total(
    browser: Browser, host: str
) -> None:
    def chart(kind: str, *values: list[float]) -> list[Any]:
        names = ["Food", "Rent", "Leisure"]
        series = [{"name": n, "values": v} for n, v in zip(names, values, strict=False)]
        spec: dict[str, Any] = {"kind": kind, "labels": ["Jun", "Jul"], "series": series}
        # A donut has no axes: its values are in the chart's own format.
        spec |= {"format": "integer"} if kind == "donut" else {"y": {"format": "integer"}}
        return ["div", {"data-chart": json.dumps(spec)}]

    charts = [
        chart("line", [400, 500]),
        chart("area", [400, 500]),
        chart("stacked-bar", [400, 500], [900, 900], [100, 0]),
        chart("donut", [400, 900]),
        # A line with one label has no line to draw, only its point.
        [
            "div",
            {
                "data-chart": json.dumps(
                    {
                        "kind": "line",
                        "labels": ["Jun"],
                        "series": [{"name": "Food", "values": [400]}],
                    }
                )
            },
        ],
    ]
    show(browser, host, {"board": screen("board", charts)}, "board")
    # Each chart's own plugins, how its first series is drawn, and for the stack, the radius
    # of each bar; for the donut, the texts it writes when drawn again.
    drawn = f"""(() => {{
      const charts = [...{DOC}.querySelectorAll('[data-chart] canvas')]
        .map((canvas) => frame.contentWindow.Chart.getChart(canvas));
      if (charts.length !== 5 || !charts.every(Boolean)) return null;
      const [line, area, stack, donut, lone] = charts;
      const meta = (chart, i) => chart.getDatasetMeta(i);
      const written = [];
      const fillText = donut.ctx.fillText;
      donut.ctx.fillText = function (text, ...rest) {{
        written.push(text);
        return fillText.call(this, text, ...rest);
      }};
      donut.draw();
      donut.ctx.fillText = fillText;
      return {{
        plugins: charts.map((c) => c.config.plugins.map((p) => p.id)),
        curve: line.data.datasets[0].cubicInterpolationMode,
        points: meta(line, 0).data.map((p) => p.options.radius),
        lone: meta(lone, 0).data.map((p) => p.options.radius),
        fill: meta(area, 0).dataset.options.backgroundColor.constructor.name,
        tops: [0, 1, 2].map((i) => meta(stack, i).data.map((b) => b.options.borderRadius)),
        written,
      }};
    }})()"""
    result = wait_for(browser, drawn)
    assert result["plugins"] == [
        ["cliquetTooltipShadow", "cliquetCrosshair"],
        ["cliquetTooltipShadow", "cliquetCrosshair"],
        ["cliquetTooltipShadow", "cliquetCrosshair"],
        ["cliquetTooltipShadow", "cliquetDonutTotal"],
        ["cliquetTooltipShadow", "cliquetCrosshair"],
    ]
    # A line is a monotone curve whose points show only under the pointer, and an area fades.
    assert result["curve"] == "monotone"
    assert result["points"] == [0, 0]
    # A lone value still shows its point.
    assert result["lone"] == [3]
    assert result["fill"] == "CanvasGradient"
    # Only the top of each stack is rounded: Leisure in June, Rent in July, where Leisure is 0.
    assert result["tops"] == [[0, 0], [0, 4], [4, 0]]
    # The donut writes its total and its series' name in its middle.
    assert result["written"][-2:] == ["1,300", "Food"]


# What each chart of the screen shows while the pointer is on its second label, which finds
# the line over bars first: its tooltip's title, lines and their colours; its legend's items,
# with their fill and their edge, and whether it shows; and the solid colour each series, or
# each slice of a donut, is drawn in.
POINTED = f"""(() => {{
  const charts = [...{DOC}.querySelectorAll('[data-chart] canvas')]
    .map((canvas) => frame.contentWindow.Chart.getChart(canvas));
  if (charts.length !== 4 || !charts.every(Boolean)) return null;
  return charts.map((chart) => {{
    const active = chart.data.datasets.map((_, datasetIndex) => ({{datasetIndex, index: 1}}));
    chart.tooltip.setActiveElements(active.reverse(), {{x: 50, y: 50}});
    chart.update();
    return {{
      title: chart.tooltip.title,
      lines: chart.tooltip.body.map((item) => item.lines[0]),
      dots: chart.tooltip.labelColors.map((colour) => colour.backgroundColor),
      legend: chart.legend.legendItems.map((i) => [i.text, i.fillStyle, i.strokeStyle]),
      shown: chart.legend.options.display,
      drawn: chart.data.datasets.flatMap((d) =>
        typeof d.backgroundColor === 'function' ? d.borderColor : d.backgroundColor),
    }};
  }});
}})()"""


def test_a_chart_s_tooltip_and_legend_name_what_it_draws_in_its_colour(
    browser: Browser, host: str
) -> None:
    def chart(kind: str, *series: dict[str, Any], **more: Any) -> list[Any]:
        spec = {"kind": kind, "labels": ["Jun", "Jul"], "series": series, **more}
        return ["div", {"data-chart": json.dumps(spec)}]

    margin = {"name": "Margin", "values": [0.31, 0.28], "kind": "line", "axis": "y2"}
    food, rent = {"name": "Food", "values": [400, 500]}, {"name": "Rent", "values": [900, 80]}
    charts = [
        chart("bar", food, margin, y={"format": "currency:EUR"}, y2={"format": "percent"}),
        chart("area", food, rent),
        chart("donut", {"name": "Spent", "values": [1, 2.5]}, format="currency:EUR"),
        chart("bar", food),
    ]
    show(browser, host, {"board": screen("board", charts)}, "board")
    bars, areas, donut, alone = wait_for(browser, POINTED)
    # In the series' order, though the line is drawn last, each number in its axis's format.
    assert (bars["title"], bars["lines"]) == (["Jul"], [" Food: €500.00", " Margin: 28%"])
    assert (areas["title"], areas["lines"]) == (["Jul"], [" Food: 500", " Rent: 80"])
    for drawn in (bars, areas):
        assert drawn["dots"] == drawn["drawn"] and len(set(drawn["dots"])) == 2
    legend = [item[:2] for item in bars["legend"]]
    assert legend == [["Food", bars["drawn"][0]], ["Margin", bars["drawn"][1]]]
    # An area fades, but its item of the legend is solid to its edge.
    first, second = areas["drawn"]
    assert areas["legend"] == [["Food", first, first], ["Rent", second, second]]
    # A donut's line and its legend name the slices, so its tooltip has no title.
    assert (donut["title"], donut["lines"]) == ([], [" Jul: €2.50"])
    assert donut["dots"] == [donut["drawn"][1]]
    legend = [item[:2] for item in donut["legend"]]
    assert legend == [["Jun", donut["drawn"][0]], ["Jul", donut["drawn"][1]]]
    # A series alone needs no legend.
    assert [drawn["shown"] for drawn in (bars, areas, donut, alone)] == [True, True, True, False]


def test_a_click_on_a_donut_s_legend_shows_its_slice_alone(browser: Browser, host: str) -> None:
    labels = ["Food", "Rent", "Tea"]
    series = [{"name": "Spent", "values": [1, 2, 3]}]
    chart = {"kind": "donut", "labels": labels, "series": series}
    show(
        browser,
        host,
        {"board": screen("board", [["div", {"data-chart": json.dumps(chart)}]])},
        "board",
    )
    clicks = f"""(() => {{{FIND_CHART}
      if (!chart) return null;
      return [1, 1].map((at) => {{
        const item = chart.legend.legendItems[at];
        chart.options.plugins.legend.onClick({{native: {{}}}}, item, chart.legend);
        return [0, 1, 2].map((i) => chart.getDataVisibility(i));
      }});
    }})()"""
    assert wait_for(browser, clicks) == [[False, True, False], [True, True, True]]


# ---------------------------------------------------------------- The app's bar

BAR = f"{DOC}.querySelector('.s-appbar')"
BAR_TABS = f"[...{BAR}.querySelectorAll('nav button')]"
MENU = f"{BAR}.querySelector('[role=menu]')"
MORE = f"{BAR}.querySelector('[aria-haspopup=menu]')"
ITEMS = f"[...{MENU}.querySelectorAll('[role^=menuitem]')]"
FOCUSED = f"{DOC}.activeElement.textContent"
# The height the frame last told its host it needs.
TOLD_HEIGHT = (
    "window.notes.filter((n) => n.method === 'ui/notifications/size-changed').at(-1).params.height"
)
# What the frame asked the page around it to open, as Cliquet's own page hears it.
OPENS = "window.notes.filter((n) => n.method === 'cliquet/notifications/open').map((n) => n.params)"
APP = "https://cliquet.example/apps/sam/board"


def app_bar(host: str = "assistant", role: str = "owner") -> dict[str, Any]:
    """The bar the server sends beside a screen of sam's board, who holds two roles."""
    names = ["coffee", "ellipsis", "check", "settings", "external-link", "inbox", "plug"]
    return {
        "host": host,
        "title": "Board of the week",
        "letter": "B",
        "accent": "#0f766e",
        "icon": "coffee",
        "drawings": {name: icons.drawings()[name] for name in names},
        "role": role,
        "roles": [
            {"name": "owner", "first_view": "board"},
            {"name": "reader", "first_view": "week"},
        ],
        "views": [{"name": "board", "label": "Board"}, {"name": "week", "label": "This week"}],
        "links": {
            "page": f"{APP}/{role}",
            "manage": "https://cliquet.example/manage/sam/board",
            "inbox": f"{APP}/{role}/inbox",
            "roles": {"owner": f"{APP}/owner", "reader": f"{APP}/reader"},
        },
        "inbox_adds": True,
    }


def board_and_week(lines: int = 1) -> dict[str, dict[str, Any]]:
    """The board's two views, each of `lines` paragraphs."""
    return {
        view: screen(view, [["p", {}, f"{view} {n}"] for n in range(lines)])
        for view in ("board", "week")
    }


def with_bar(bar: dict[str, Any], **by_role: dict[str, Any]) -> str:
    """What sets the host to send `bar` with each screen, or the bar `by_role` gives for the
    role a call names."""
    sets = [
        f"window.appBars[{json.dumps(role)}] = {json.dumps(one)}" for role, one in by_role.items()
    ]
    return "; ".join([f"window.appBar = {json.dumps(bar)}", *sets])


def menu_item(browser: Browser, words: str) -> None:
    """Open the bar's menu and press its item that reads `words`."""
    browser.evaluate(f"{MORE}.click()")
    wait_for(browser, f"!{MENU}.hidden")
    browser.evaluate(f"{ITEMS}.find((item) => item.textContent === {json.dumps(words)}).click()")


def test_the_bar_draws_the_app_s_name_and_tabs_outside_the_screen(
    browser: Browser, host: str
) -> None:
    # A host that sends no bar, such as the builder's preview, gets none.
    show(browser, host, board_and_week(), "board")
    assert browser.evaluate(f"{BAR}.hidden")

    show(browser, host, board_and_week(), "board", setup=with_bar(app_bar()))
    wait_for(browser, f"!{BAR}.hidden")
    # The bar is the script's own, before the screen's body, which no call rewrites.
    assert browser.evaluate(f"{BAR}.nextElementSibling.id") == "screen"
    assert browser.evaluate(f"{BAR}.querySelector('.s-appbar-name').textContent") == (
        "Board of the week"
    )
    assert browser.evaluate(f"{BAR}.querySelector('.s-appbar-mark svg') !== null")
    # Its tabs are no tabs of the screen's: the current one is the screen's view.
    tabs = f"{BAR_TABS}.map((tab) => [tab.textContent, tab.getAttribute('aria-current'), tab.role])"
    assert browser.evaluate(tabs) == [["Board", "page", None], ["This week", None, None]]
    # From 600 pixels wide, one line.
    line = f"""(() => {{
      const top = (part) => {BAR}.querySelector(part).getBoundingClientRect().top;
      return [top('.s-appbar-brand'), top('nav'), {BAR}.getBoundingClientRect().height];
    }})()"""
    brand, nav, height = browser.evaluate(line)
    assert brand == nav and height < 60

    # A tab lays its view out, as a link to it does, and becomes the current one.
    browser.evaluate(f"{BAR_TABS}[1].click()")
    wait_for(browser, f"{BAR_TABS}[1].getAttribute('aria-current') === 'page'")
    assert browser.evaluate("window.sent.at(-1)") == {
        "tool": "screen_call",
        "arguments": {"kind": "view", "name": "week", "arguments": {}},
    }
    assert browser.evaluate(f"{DOC}.querySelector('#screen').textContent") == "week 0"
    assert browser.evaluate(f"{BAR_TABS}[0].getAttribute('aria-current')") is None


def test_the_bar_s_menu_opens_whole_and_switches_role_in_an_assistant(
    browser: Browser, host: str
) -> None:
    bars = with_bar(app_bar(), reader=app_bar(role="reader"))
    show(browser, host, board_and_week(), "board", 390, setup=bars)
    wait_for(browser, f"!{BAR}.hidden")
    # Narrow: the logo, the name and the menu's button on a line, the tabs on the next.
    lines = f"""(() => {{
      const box = (part) => {BAR}.querySelector(part).getBoundingClientRect();
      return [box('.s-appbar-brand').bottom, box('nav').top, box('.s-appbar-button').bottom];
    }})()"""
    brand, nav, button = browser.evaluate(lines)
    assert nav >= brand and nav >= button

    # The keys open the menu, on its first item: the frame grows to show it whole.
    browser.evaluate(f"{MORE}.focus()")
    browser.press("ArrowDown")
    wait_for(browser, f"!{MENU}.hidden")
    assert browser.evaluate(f"{MORE}.getAttribute('aria-expanded')") == "true"
    assert browser.evaluate(FOCUSED) == "As owner"
    items = f"{ITEMS}.map((item) => [item.textContent, item.getAttribute('aria-checked')])"
    assert browser.evaluate(items) == [
        ["As owner", "true"],
        ["As reader", "false"],
        ["Manage", None],
        ["Open in browser", None],
    ]
    bottom = browser.evaluate(f"Math.ceil({MENU}.getBoundingClientRect().bottom)")
    wait_for(browser, f"{TOLD_HEIGHT} >= {bottom}")
    browser.press("ArrowDown")
    assert browser.evaluate(FOCUSED) == "As reader"
    browser.press("End")
    assert browser.evaluate(FOCUSED) == "Open in browser"
    # Escape closes it, back on its button, and the frame shrinks again.
    browser.press("Escape")
    wait_for(browser, f"{MENU}.hidden && {TOLD_HEIGHT} < {bottom}")
    assert browser.evaluate(f"{DOC}.activeElement === {MORE}")
    assert browser.evaluate(f"{MORE}.getAttribute('aria-expanded')") == "false"

    # Its pages open in the browser, by the host: the app's page on the view shown.
    menu_item(browser, "Open in browser")
    menu_item(browser, "Manage")
    wait_for(browser, "window.links.length === 2")
    assert browser.evaluate("window.links") == [
        f"{APP}/owner?view=board",
        "https://cliquet.example/manage/sam/board",
    ]
    # Another role lays its first view out as that role, in place, with the role's bar.
    menu_item(browser, "As reader")
    wait_for(browser, f"{BAR_TABS}[1].getAttribute('aria-current') === 'page'")
    assert browser.evaluate("window.sent.at(-1).arguments") == {
        "kind": "view",
        "name": "week",
        "role": "reader",
        "arguments": {},
    }
    browser.evaluate(f"{MORE}.click()")
    wait_for(browser, f"!{MENU}.hidden")
    assert browser.evaluate(items)[:2] == [["As owner", "false"], ["As reader", "true"]]


def test_a_bar_with_no_pages_offers_only_the_roles_in_an_assistant(
    browser: Browser, host: str
) -> None:
    # On a server with no web pages, the bar links to none: its menu only switches role.
    given = app_bar()
    links = {"page": None, "manage": None, "inbox": None, "roles": {}}
    show(browser, host, board_and_week(), "board", setup=with_bar({**given, "links": links}))
    wait_for(browser, f"!{BAR}.hidden")
    browser.evaluate(f"{MORE}.click()")
    wait_for(browser, f"!{MENU}.hidden")
    words = f"{ITEMS}.map((item) => item.textContent)"
    assert browser.evaluate(words) == ["As owner", "As reader"]
    browser.evaluate(f"{ITEMS}[1].click()")
    wait_for(browser, f"{BAR_TABS}[1].getAttribute('aria-current') === 'page'")
    assert browser.evaluate("window.sent.at(-1).arguments")["role"] == "reader"
    assert browser.evaluate("window.links") == []

    # With one role, the menu would be empty: the bar draws neither it nor its button.
    alone = {**given, "roles": given["roles"][:1], "links": links}
    show(browser, host, board_and_week(), "board", setup=with_bar(alone))
    wait_for(browser, f"!{BAR}.hidden")
    assert browser.evaluate(f"{MORE} === null && {MENU} === null")
    assert browser.evaluate(f"{BAR_TABS}.map((tab) => tab.textContent)") == ["Board", "This week"]
    # Its tabs still lay their views out.
    browser.evaluate(f"{BAR_TABS}[1].click()")
    wait_for(browser, f"{BAR_TABS}[1].getAttribute('aria-current') === 'page'")


def test_the_bar_stays_at_the_top_of_the_browser_and_tucks_on_a_phone(
    browser: Browser, host: str
) -> None:
    setup = with_bar(app_bar("browser")) + "; frame.style.height = '500px'"
    show(browser, host, board_and_week(60), "board", 390, setup=setup)
    wait_for(browser, f"!{BAR}.hidden")
    places = f"""(() => {{
      const box = (part) => part.getBoundingClientRect();
      const nav = box({BAR}.querySelector('nav'));
      return [box({BAR}).top, nav.top, box({MORE}).top, nav.bottom];
    }})()"""
    settled = f"!{DOC}.getAnimations().length"
    window = f"{DOC}.defaultView"

    # Scrolling down tucks the logo and the name away; the tabs and the menu's button stay.
    browser.evaluate(f"{window}.scrollTo(0, 300)")
    wait_for(browser, f"{BAR}.classList.contains('s-appbar-tucked')")
    wait_for(browser, settled)
    bar, nav, more, nav_bottom = browser.evaluate(places)
    assert bar < 0 and nav == 0 and 0 <= more < nav_bottom
    # Scrolling up brings them back.
    browser.evaluate(f"{window}.scrollTo(0, 200)")
    wait_for(browser, f"!{BAR}.classList.contains('s-appbar-tucked')")
    wait_for(browser, settled)
    assert browser.evaluate(places)[0] == 0

    # The menu asks Cliquet's page around the screen to open its pages, or its dialog.
    menu_item(browser, "As reader")
    menu_item(browser, "Add to the inbox")
    menu_item(browser, "Use from your AI assistant")
    wait_for(browser, f"{OPENS}.length === 3")
    assert browser.evaluate(OPENS) == [
        {"url": f"{APP}/reader"},
        {"url": f"{APP}/owner/inbox"},
        {"dialog": "connect"},
    ]
    # In the browser, a role is a page of its own: the screen makes no call for it.
    assert browser.evaluate("window.calls.length") == 1


def test_a_role_that_only_handles_items_has_an_inbox_to_read(browser: Browser, host: str) -> None:
    given = app_bar("browser", "reader")
    bar = {**given, "links": {**given["links"], "manage": None}, "inbox_adds": False}
    show(browser, host, board_and_week(), "week", setup=with_bar(bar))
    wait_for(browser, f"!{BAR}.hidden")
    browser.evaluate(f"{MORE}.click()")
    wait_for(browser, f"!{MENU}.hidden")
    # Its inbox page has no form to add an item: the menu names the inbox alone.
    assert browser.evaluate(f"{ITEMS}.map((item) => item.textContent)") == [
        "As owner",
        "As reader",
        "Inbox",
        "Use from your AI assistant",
    ]
    browser.evaluate(f"{ITEMS}[2].click()")
    wait_for(browser, f"{OPENS}.length === 1")
    assert browser.evaluate(OPENS) == [{"url": f"{APP}/reader/inbox"}]


def test_the_app_s_page_asks_for_one_of_the_bar_s_views(browser: Browser, host: str) -> None:
    def ask(view: str, arguments: Any = None) -> None:
        params = {"view": view} if arguments is None else {"view": view, "arguments": arguments}
        browser.evaluate(
            'send({jsonrpc: "2.0", method: "cliquet/notifications/show-view", '
            f"params: {json.dumps(params)}}})"
        )

    # In an assistant, the bar's tabs alone lay a view out: the host's messages come in order,
    # so once a later one is taken, the ask was too.
    show(browser, host, board_and_week(), "board", setup=with_bar(app_bar()))
    wait_for(browser, f"!{BAR}.hidden")
    assert browser.evaluate("window.sent.length") == 1
    ask("week")
    set_theme(browser, "dark")
    assert browser.evaluate("window.sent.length") == 1
    # The browser's page asks for one of its views, as Back moved to its step: the screen lays
    # it out with the arguments the step keeps, or none. A view the bar doesn't list, or
    # arguments that aren't an object, lay nothing out.
    show(browser, host, board_and_week(), "board", setup=with_bar(app_bar("browser")))
    wait_for(browser, f"!{BAR}.hidden")
    assert browser.evaluate("window.sent.length") == 1
    ask("stock")
    ask("board", ["2026-11-30"])
    ask("week", {"week": "2026-11-30"})
    wait_for(browser, f"{BAR_TABS}[1].getAttribute('aria-current') === 'page'")
    ask("board")
    wait_for(browser, f"{BAR_TABS}[0].getAttribute('aria-current') === 'page'")
    sent = browser.evaluate("window.sent.map((call) => call.arguments)")
    assert [(call["name"], call["arguments"]) for call in sent] == [
        ("board", {}),
        ("week", {"week": "2026-11-30"}),
        ("board", {}),
    ]
    assert all(call["kind"] == "view" for call in sent[1:])


def test_in_the_browser_the_bar_and_the_screen_keep_a_column(browser: Browser, host: str) -> None:
    columns = f"""(() => {{
      const box = (part) => part.getBoundingClientRect();
      const bar = box({BAR}), screen = box({DOC}.getElementById('screen'));
      const brand = box({BAR}.querySelector('.s-appbar-brand')), more = box({MORE});
      return {{width: {DOC}.documentElement.clientWidth, bar: bar.width,
               screen: [screen.left, screen.right],
               parts: [brand.left - screen.left, screen.right - more.right]}};
    }})()"""
    # In the browser, the bar's line spans the window, and its parts and the screen sit in a
    # column of 48rem in its middle, its menu's button at the column's right edge.
    show(browser, host, board_and_week(), "board", 1280, setup=with_bar(app_bar("browser")))
    wait_for(browser, f"!{BAR}.hidden")
    found = browser.evaluate(columns)
    width = found["width"]
    assert found["bar"] == width
    assert found["screen"] == [(width - 768) / 2, (width + 768) / 2]
    assert found["parts"] == [16, 16]
    # In an assistant, the frame is the column: the screen takes its whole width.
    show(browser, host, board_and_week(), "board", 1280, setup=with_bar(app_bar()))
    wait_for(browser, f"!{BAR}.hidden")
    found = browser.evaluate(columns)
    assert found["screen"] == [0, found["width"]]
