"""An app's own page in a browser: the screen fills the window and draws the app's bar, whose
tabs follow the page's address, and whose menu opens the page's dialog and Cliquet's pages in
place."""

import contextlib
import json
import time
from collections.abc import Generator, Iterator
from urllib.parse import quote

import pytest
from starlette.applications import Starlette

from cliquet import screenshot

from .server_helpers import needs_browser, wait_for

# The desk of the bar's tests, whose roles each have a view, and add or handle items.
from .test_server_app_bar import desk  # noqa: F401

# The meeting rooms' example, published as etienne/rooms.
from .test_server_programs import office  # noqa: F401

pytestmark = [pytest.mark.browser, needs_browser]

BAR = "document.querySelector('.s-appbar')"
MENU = f"{BAR}.querySelector('[role=menu]')"
TABS = f"[...{BAR}.querySelectorAll('nav button')]"
CONNECT = "document.getElementById('connect')"


@pytest.fixture
def browser() -> Iterator[screenshot.Browser]:
    """A headless Chrome, closed after the test."""
    path = screenshot.find_browser()
    assert path is not None
    browser = screenshot.Browser(path)
    yield browser
    browser.close()


@contextlib.contextmanager
def in_screen(browser: screenshot.Browser) -> Generator[None]:
    """Run the block's evaluations in the screen's own document, once its bar is drawn. The
    renderer's frame is sandboxed, so the page can't reach into it, and Chrome runs it as a
    target of its own: the block attaches to that."""
    page = browser._session
    browser._session = None
    deadline = time.monotonic() + 30
    try:
        while True:
            targets = browser._send("Target.getTargets")["targetInfos"]
            frames = [one for one in targets if one["type"] == "iframe"]
            if len(frames) == 1:
                break
            assert time.monotonic() < deadline, "the screen's frame didn't load in time"
            time.sleep(0.05)
        (frame,) = frames
        attached = {"targetId": frame["targetId"], "flatten": True}
        browser._session = browser._send("Target.attachToTarget", attached)["sessionId"]
        wait_for(browser, f"{BAR} && !{BAR}.hidden")
        yield
    finally:
        session, browser._session = browser._session, None
        if session != page:
            with contextlib.suppress(screenshot.StoreError):
                browser._send("Target.detachFromTarget", {"sessionId": session})
        browser._session = page


def press(browser: screenshot.Browser, words: str) -> None:
    """In the screen, open the bar's menu and press its item that reads `words`."""
    with in_screen(browser):
        browser.evaluate(f"{BAR}.querySelector('[aria-haspopup=menu]').click()")
        wait_for(browser, f"!{MENU}.hidden")
        item = f"[...{MENU}.querySelectorAll('[role^=menuitem]')]"
        browser.evaluate(f"{item}.find((one) => one.textContent === {json.dumps(words)}).click()")


def opened(browser: screenshot.Browser, address: str, path: str, width: int) -> None:
    """Sign in as etienne and open `path`, a page of the app, at `width`."""
    browser.visit(f"{address}/login?next={quote(path)}", width, 800)
    assert browser.evaluate("location.pathname + location.search") == path


def test_the_page_is_the_screen_with_the_app_s_bar(
    server: Starlette, address: str, browser: screenshot.Browser
) -> None:
    opened(browser, address, "/apps/etienne/shop/owner", 1280)
    # The screen fills the window, which doesn't scroll: the bar stays at its top.
    fills = "document.getElementById('screen').getBoundingClientRect()"
    assert browser.evaluate(f"[{fills}.top, {fills}.height]") == [0, 800]
    assert browser.evaluate("document.documentElement.scrollHeight") == 800
    with in_screen(browser):
        assert browser.evaluate(f"{BAR}.querySelector('.s-appbar-name').textContent") == "Shop"
        # Wide, one line.
        assert browser.evaluate(f"{BAR}.getBoundingClientRect().height") < 60
        assert browser.evaluate(f"{TABS}.map((tab) => tab.textContent)")[:2] == ["Till", "Shelves"]
        browser.evaluate(f"{TABS}[1].click()")
    # A tab lays its view out, and the page's address and title follow it.
    wait_for(browser, "location.search === '?view=shelves'")
    assert browser.evaluate("document.title") == "Shop - Shelves"
    with in_screen(browser):
        browser.evaluate(f"{TABS}[0].click()")
    wait_for(browser, "location.search === '?view=till'")
    # Each tab is a step in the history: Back and Forward show the view the address names.
    current = f"{TABS}.findIndex((tab) => tab.getAttribute('aria-current') === 'page')"
    for step, search, tab, title in [
        ("back", "?view=shelves", 1, "Shelves"),
        ("back", "", 0, "Till"),
        ("forward", "?view=shelves", 1, "Shelves"),
    ]:
        browser.evaluate(f"history.{step}()")
        wait_for(browser, f"location.search === '{search}'")
        with in_screen(browser):
            wait_for(browser, f"{current} === {tab}")
        wait_for(browser, f"document.title === 'Shop - {title}'")

    # The menu opens the dialog to use the app from an assistant, in the page.
    assert not browser.evaluate(f"{CONNECT}.open")
    press(browser, "Use from your AI assistant")
    wait_for(browser, f"{CONNECT}.open")
    assert browser.evaluate(f"{CONNECT}.querySelector('h2').textContent") == (
        "Use Shop from your AI assistant"
    )
    browser.evaluate(f"{CONNECT}.close()")

    # Another role's page, then Manage, for the owner, in the same tab.
    press(browser, "As staff")
    wait_for(browser, "location.pathname === '/apps/etienne/shop/staff'")
    press(browser, "Manage")
    wait_for(browser, "location.pathname === '/manage/etienne/shop'")


def test_the_address_follows_the_views_after_a_back_that_came_to_nothing(
    server: Starlette, address: str, browser: screenshot.Browser
) -> None:
    opened(browser, address, "/apps/etienne/shop/owner", 1280)
    host = "document.getElementById('screen').contentWindow"

    def tab(index: int) -> None:
        with in_screen(browser):
            browser.evaluate(f"{TABS}[{index}].click()")

    with in_screen(browser):
        assert browser.evaluate(f"{TABS}[2].textContent") == "Delivery"
    tab(1)
    wait_for(browser, "location.search === '?view=shelves'")

    # Back asks for the till, and a tab for the delivery before the till is drawn.
    browser.evaluate(
        f"{host}.answers = {host}.rpc; {host}.held = []; {host}.rpc = (...call) => "
        f"new Promise((go) => {host}.held.push(() => go({host}.answers(...call))))"
    )
    browser.evaluate("history.back()")
    wait_for(browser, f"{host}.held.length === 1")
    tab(2)
    wait_for(browser, f"{host}.held.length === 2")
    browser.evaluate(
        f"{host}.rpc = {host}.answers; for (const answer of {host}.held) answer(); null"
    )
    wait_for(browser, "location.search === '?view=delivery'")
    tab(1)
    wait_for(browser, "location.search === '?view=shelves'")
    assert browser.evaluate("document.title") == "Shop - Shelves"

    # Back asks for the delivery, which Cliquet can't lay out: the shelves stay on the screen.
    browser.evaluate(f"{host}.rpc = async () => {{ throw new Error('away'); }}")
    browser.evaluate("history.back()")
    wait_for(browser, f"{host}.cliquetError")
    browser.evaluate(f"{host}.rpc = {host}.answers; null")
    assert browser.evaluate("location.search") == "?view=delivery"
    tab(1)
    wait_for(browser, "location.search === '?view=shelves'")


@pytest.mark.usefixtures("office")
def test_back_shows_a_view_laid_out_with_its_arguments_again(
    address: str, browser: screenshot.Browser
) -> None:
    opened(browser, address, "/apps/etienne/rooms/member", 1280)
    span = "document.querySelector('#screen header p')?.textContent"
    with in_screen(browser):
        this_week = wait_for(browser, span)
        browser.evaluate("document.querySelector('[aria-label=\"Next week\"]').click()")
        wait_for(browser, f"{span} !== {json.dumps(this_week)}")
        next_week = browser.evaluate(span)
    # The week's own link lays it out with arguments: its step in the history keeps them,
    # while the address names only the view.
    wait_for(browser, "typeof history.state?.arguments?.week === 'string'")
    assert browser.evaluate("[location.search, history.state.view]") == ["", "week"]
    with in_screen(browser):
        browser.evaluate(f"{TABS}[1].click()")
    wait_for(browser, "location.search === '?view=day'")
    assert browser.evaluate("history.state.view") == "day"
    # Back shows the next week again, not this one.
    browser.evaluate("history.back()")
    wait_for(browser, "location.search === ''")
    with in_screen(browser):
        wait_for(browser, f"{span} === {json.dumps(next_week)}")
    browser.evaluate("history.forward()")
    wait_for(browser, "location.search === '?view=day'")
    with in_screen(browser):
        wait_for(browser, f"{TABS}[1].getAttribute('aria-current') === 'page'")


@pytest.mark.usefixtures("desk")
def test_the_menu_opens_the_role_s_inbox(address: str, browser: screenshot.Browser) -> None:
    opened(browser, address, "/apps/etienne/desk/clerk", 1280)
    press(browser, "Add to the inbox")
    wait_for(browser, "location.pathname === '/apps/etienne/desk/clerk/inbox'")
    wait_for(browser, "document.querySelector('h1')?.textContent === 'Inbox'")


def test_on_a_phone_the_bar_takes_two_lines_and_tucks_the_first_away(
    server: Starlette, address: str, browser: screenshot.Browser
) -> None:
    opened(browser, address, "/apps/etienne/shop/owner?view=shelves", 390)
    browser.resize(400)
    lines = f"""(() => {{
      const box = (part) => part.getBoundingClientRect();
      const nav = box({BAR}.querySelector('nav'));
      return [box({BAR}.querySelector('.s-appbar-brand')).bottom, box({BAR}).top, nav.top];
    }})()"""
    with in_screen(browser):
        # The logo and the name on a line, the tabs on the next.
        brand, top, nav = browser.evaluate(lines)
        assert top == 0 and nav >= brand
        # Scrolling the screen down tucks the first line away, keeping the tabs at the top.
        assert browser.evaluate("document.documentElement.scrollHeight > innerHeight + 300")
        browser.evaluate("scrollTo(0, 300)")
        wait_for(browser, f"{BAR}.classList.contains('s-appbar-tucked')")
        wait_for(browser, "!document.getAnimations().length")
        brand, top, nav = browser.evaluate(lines)
        assert top < 0 and nav == 0
    # The page around never scrolls.
    assert browser.evaluate("scrollY") == 0


def test_the_screen_alone_still_takes_its_height(
    server: Starlette, address: str, browser: screenshot.Browser
) -> None:
    # The console's Screens tab frames a screen without the bar, as tall as it asks.
    opened(browser, address, "/manage/etienne/shop/views?role=staff&view=till", 1280)
    frame = "document.getElementById('screen')"
    wait_for(browser, f"{frame}.style.height !== ''")
    inner = f"{frame}.contentDocument"
    assert browser.evaluate(f"{inner}.body.classList.contains('fill')") is False
