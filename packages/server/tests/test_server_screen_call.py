"""A screen in a real browser, calling its app through `screen_call`: on the person's endpoint
and on the app's own address, a form, a button, a link and a refusal, and in a transaction."""

import contextlib
import json
from collections.abc import AsyncGenerator, Iterator
from contextlib import closing
from typing import Any

import pytest
from mcp import Client
from mcp.client.extension import advertise
from starlette.applications import Starlette

from cliquet import screenshot, views
from cliquet.views import renderer_html
from cliquet_server.endpoints import Registry
from cliquet_server.me import RUN, SHOW, make_me
from cliquet_server.me import server as me_server_module

from .server_helpers import (
    app_client,
    app_token,
    call,
    needs_browser,
    panel_host,
    running,
    text,
    wait_for,
)

pytestmark = [pytest.mark.browser, pytest.mark.slow, needs_browser]

DRAWS = advertise(views.EXTENSION, {"mimeTypes": [views.MIME_TYPE]})
SHOP = "etienne/shop"
DOC = "frame.contentDocument"
PAGES = {"/renderer.html": renderer_html().encode()}


@pytest.fixture
def browser() -> Iterator[screenshot.Browser]:
    path = screenshot.find_browser()
    assert path is not None
    with closing(screenshot.Browser(path)) as opened:
        yield opened


@pytest.fixture
def person_s(server: Starlette, monkeypatch: pytest.MonkeyPatch) -> Iterator[str]:
    """The host, with the person's endpoint behind the screen, as etienne, who owns the shop."""
    monkeypatch.setattr(me_server_module, "draws_screens", lambda: True)
    state = server.state
    with panel_host(make_me(state.apps, Registry(state.apps), state.settings), PAGES) as url:
        yield url


@pytest.fixture
def app_s(server: Starlette) -> Iterator[str]:
    """The host, with the shop's own address behind the screen, with an owner's token."""
    token = app_token(server)
    with running(server) as address:

        @contextlib.asynccontextmanager
        async def client() -> AsyncGenerator[Client]:
            path = f"/apps/{SHOP}/mcp"
            async with app_client(address, path, token, extensions=[DRAWS]) as opened:
                yield opened

        with panel_host(client, PAGES) as url:
            yield url


def show(browser: screenshot.Browser, url: str, view: str, **arguments: Any) -> None:
    """Open the host on the shop's view, as the person's endpoint shows it with show_app, or
    as the app's own address does with the view's tool, and wait until it is drawn."""
    browser.visit(url, 768)
    if "app" in arguments:
        asked, asks = {"view": view, **arguments}, SHOW
    else:
        asked, asks = arguments, view
    browser.evaluate(
        f"window.start({json.dumps(asked)}, false, {json.dumps(asks)}, 'renderer.html')"
    )
    wait_for(browser, f"!!{DOC}?.querySelector('#screen h2')")
    # When it opens, the frame lays the view out again, once: the calls start after it.
    wait_for(browser, "window.calls.length >= 1")


def fill(browser: screenshot.Browser, selector: str, value: str) -> None:
    """Set a field of the screen, as a person would."""
    found = f"{DOC}.querySelector({json.dumps(selector)})"
    browser.evaluate(
        f"{found}.value = {json.dumps(value)}; "
        f"{found}.dispatchEvent(new Event('change', {{bubbles: true}}))"
    )


def press(browser: screenshot.Browser, words: str) -> None:
    """Press the button or the link that reads `words`."""
    browser.evaluate(
        f"[...{DOC}.querySelectorAll('button, a')]"
        f".find((one) => one.textContent.trim() === {json.dumps(words)}).click()"
    )


def shows(browser: screenshot.Browser, words: str) -> None:
    """Wait until the screen shows `words`."""
    wait_for(browser, f"{DOC}.body.textContent.includes({json.dumps(words)})")


def sell(browser: screenshot.Browser, sku: str, units: int, receipt: str) -> None:
    """Add a product to the till's receipt, then record the receipt."""
    fill(browser, "select[name=sku]", sku)
    fill(browser, "input[name=quantity]", str(units))
    press(browser, "Add to receipt")
    wait_for(browser, f"!{DOC}.querySelector('form[data-call] button').disabled")
    fill(browser, "input[name=receipt]", receipt)
    press(browser, "Record receipt")


def screen_calls(browser: screenshot.Browser) -> list[dict[str, Any]]:
    """The calls the screen made, each to `screen_call`, as the host passed them on."""
    calls = browser.evaluate("window.calls.map((one) => one.tool)")
    assert set(calls) == {"screen_call"}
    return browser.evaluate("window.calls")


@pytest.mark.parametrize("endpoint", ["person_s", "app_s"])
def test_a_screen_s_form_button_link_and_refusal_go_through_screen_call(
    server: Starlette, browser: screenshot.Browser, endpoint: str, request: pytest.FixtureRequest
) -> None:
    url = request.getfixturevalue(endpoint)
    shop = {"app": SHOP, "role": "owner"} if endpoint == "person_s" else {}

    show(browser, url, "till", **shop)
    # Both send the app's bar, which the screen draws. The app's own address, whose
    # `screen_call` takes no role, offers no role but its token's: no switch.
    assert browser.evaluate(f"!!{DOC}.querySelector('.s-appbar:not([hidden])')")
    roles = browser.evaluate(f"{DOC}.querySelectorAll('.s-appbar [role=menuitemradio]').length")
    assert roles == (2 if endpoint == "person_s" else 0)
    sell(browser, "TEA-SEN", 2, "R-0950")
    shows(browser, "Receipt R-0950")
    # More than the shelves hold: the app's refusal, under the form.
    sell(browser, "POT-GLS", 99, "R-0951")
    problem = wait_for(browser, f"{DOC}.querySelector('.s-problem')?.textContent")
    assert "Stock never goes below zero" in problem
    assert screen_calls(browser)

    show(browser, url, "takings", **shop)
    tab = f"{DOC}.querySelector('[role=tab][aria-selected=false]')"
    month = browser.evaluate(f"{tab}.textContent.trim()")
    press(browser, month)
    wait_for(browser, f"{tab}?.textContent.trim() !== {json.dumps(month)}")
    calls = screen_calls(browser)

    # The sale is kept, and the refused one isn't.
    sold = call(server, "etienne", RUN, {"app": SHOP, "role": "owner", "code": SOLD})
    assert not sold.is_error, text(sold)
    assert sold.structured_content is not None
    assert sold.structured_content["result"] == ["R-0950"]
    link = calls[-1]["arguments"]
    assert (link["kind"], link["name"]) == ("view", "takings")
    assert {key: link[key] for key in shop} == shop


# The receipts of the sales recorded on the screen.
SOLD = "sorted({sale['receipt'] for sale in app.sold_today() if sale['receipt'] >= 'R-09'})"


def test_a_screen_shown_in_a_transaction_keeps_its_calls_there(
    server: Starlette, browser: screenshot.Browser, person_s: str
) -> None:
    shop = {"app": SHOP, "role": "owner"}
    begun = call(server, "etienne", RUN, {**shop, "code": "cliquet.begin_transaction()"})
    assert begun.structured_content is not None, text(begun)
    t = begun.structured_content["result"]["transaction"]

    show(browser, person_s, "till", **shop, arguments={"transaction": t})
    sell(browser, "TEA-SEN", 1, "R-0960")
    shows(browser, "Receipt R-0960")

    for one in screen_calls(browser):
        assert one["arguments"]["transaction"] == t
    listed = f'[one["action"] for one in cliquet.transaction_calls(transaction="{t}")["calls"]]'
    held = call(server, "etienne", RUN, {**shop, "code": listed, "read_only": True})
    assert held.structured_content is not None and held.structured_content["result"] == [
        "record_receipt"
    ]
    # Nothing is kept until the transaction is committed.
    sold = call(server, "etienne", RUN, {**shop, "code": SOLD, "read_only": True})
    assert sold.structured_content is not None and sold.structured_content["result"] == []
