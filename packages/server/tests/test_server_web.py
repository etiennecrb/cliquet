import base64
import math
import re
from html import unescape
from pathlib import Path
from typing import Any

import anyio
import pytest
from mcp.server.transport_security import DEFAULT_MAX_REQUEST_BODY_SIZE
from starlette.responses import Response
from starlette.routing import Mount
from starlette.testclient import TestClient
from starlette.types import Message, Receive, Scope, Send

from cliquet import screenshot, views
from cliquet.app import RESERVED_ROLES
from cliquet.limits import MAX_BODY
from cliquet_server.app import create_app
from cliquet_server.db import ERRORS_KEPT_FOR
from cliquet_server.executor import BuildProblems, LocalExecutor
from cliquet_server.middleware import BodyLimit, LocalHosts
from cliquet_server.settings import Settings
from cliquet_server.web import TOO_LARGE, UPLOAD_PATH
from cliquet_server.web.common import content_length

from .server_helpers import (
    APPS,
    ERROR_ID,
    NOW,
    STAFF,
    a_shop_member,
    act_as,
    app_token,
    publish_failing,
    published_with_icon,
    rpc_refusal,
    signed_in,
    template_code,
)


def publish_list(server, folder: Path, docstring: str = "") -> None:
    code = template_code(folder)
    if docstring:
        code["app.py"] = code["app.py"].replace(
            b'"""List: a list of items, kept by an agent."""', f'"""{docstring}"""'.encode()
        )
    server.state.apps.database.create_app("etienne", "list", NOW)
    server.state.apps.publish("etienne", "list", code, note="test", data={})


def test_the_home_page_lists_the_apps(server) -> None:
    with signed_in(server) as client:
        response = client.get("/")
    assert response.status_code == 200
    assert "Shop" in response.text
    assert "Stock for a small tea shop" in response.text
    assert 'href="/manage/etienne/shop"' in response.text


def test_the_home_page_without_apps(settings: Settings, executor: LocalExecutor) -> None:
    with signed_in(create_app(settings, executor=executor)) as client:
        text = client.get("/").text
    # A guide to the first app, in place of empty groups; self-hosting has its own docs.
    assert "Build your first app" in text and "Check the preview, then publish" in text
    assert 'id="own-apps"' not in text and 'id="shared-apps"' not in text
    assert "cliquet-server import" not in text


@pytest.mark.parametrize(("executor_name", "said"), [("local", True), ("sprites", False)])
def test_the_console_says_a_local_executor_is_a_dev_preview(
    tmp_path: Path, executor: LocalExecutor, executor_name: str, said: bool
) -> None:
    settings = Settings.from_env(
        {
            "CLIQUET_DATA_DIR": str(tmp_path / "data"),
            "CLIQUET_DEV_LOGIN": "etienne",
            "CLIQUET_EXECUTOR": executor_name,
            "CLIQUET_SPRITES_TOKEN": "token",
        }
    )
    with signed_in(create_app(settings, executor=executor)) as client:
        pages = [client.get("/").text, client.get("/assistants").text]
    for text in pages:
        assert ("Dev preview" in text) is said
        assert ("App code runs here as you, with your files and network" in text) is said
        assert ('href="https://cliquet.dev/docs/guides/self-hosting/compose/"' in text) is said
    # The first app's guide says where a coding agent on this machine connects.
    home = " ".join(pages[0].split())
    assert "Connect a coding agent on this machine, such as Claude Code or Codex" in home


def test_an_app_s_page_says_how_to_connect(server) -> None:
    with signed_in(server) as client:
        text = client.get("/manage/etienne/shop").text
    # The owner's assistant reaches it at their own endpoint; an agent on its own, at the
    # app's, with a token made for it.
    assert "http://127.0.0.1:8800/me/mcp" in text
    assert "http://127.0.0.1:8800/apps/etienne/shop/mcp" in text
    assert 'href="/tokens?app=etienne/shop"' in text
    assert 'href="/apps/etienne/shop"' in text


def test_an_app_s_page_lists_tools_and_rules(server) -> None:
    with signed_in(server) as client:
        text = client.get("/manage/etienne/shop/tools").text
    assert "record_sale" in text
    assert "set_price" in text
    assert "shelves" in text
    assert "Stock never goes below zero" in text


def test_an_app_s_page_shows_the_latest_changes(server, tmp_path: Path) -> None:
    # A publish that brought no data made no change to it.
    publish_list(server, tmp_path / "list")
    with signed_in(server) as client:
        assert "No change yet." in client.get("/manage/etienne/list/history").text
        live = server.state.apps.live("etienne", "shop")
        live.runtime.call(
            STAFF, "record_sale", {"sku": "TEA-SEN", "quantity": 2, "receipt": "R-0300"}
        )
        text = client.get("/manage/etienne/shop/history").text
        overview = client.get("/manage/etienne/shop").text
    assert "record_sale" in text
    assert "till" in text
    recent = overview.split('id="recent"')[1].split("</ul>")[0]
    assert "<code>record_sale</code>" in recent and "till · " in recent


def test_text_from_an_app_is_escaped(server, tmp_path: Path) -> None:
    publish_list(server, tmp_path / "list", "<b>Bold</b> list.")
    with signed_in(server) as client:
        home = client.get("/").text
        page = client.get("/manage/etienne/list").text
    assert "&lt;b&gt;" in home
    assert "<b>Bold" not in home
    assert "&lt;b&gt;" in page
    assert "<b>Bold" not in page


def test_an_app_without_roles_has_one_address(server, tmp_path: Path) -> None:
    publish_list(server, tmp_path / "list")
    with signed_in(server) as client:
        text = client.get("/manage/etienne/list").text
    assert "/apps/etienne/list/mcp" in text
    assert 'href="/apps/etienne/list"' in text
    assert "Everyone" in text


def test_an_unknown_app_is_a_page_not_an_error(server) -> None:
    with signed_in(server) as client:
        missing = client.get("/apps/etienne/nope")
        nowhere = client.get("/nowhere")
    assert missing.status_code == 404
    assert missing.headers["content-type"].startswith("text/html")
    assert "There is no app etienne/nope here." in missing.text
    assert nowhere.status_code == 404
    assert "There is no page at this address." in nowhere.text


def test_the_style_sheet_is_served(server) -> None:
    with TestClient(server) as client:
        response = client.get("/static/cliquet.css")
        tokens = client.get("/static/tokens.css")
        again = client.get("/static/tokens.css", headers={"if-none-match": tokens.headers["etag"]})
    assert response.status_code == 200
    assert response.headers["content-type"].startswith("text/css")
    # Cliquet's design tokens, from the SDK, as the screens and the website have them.
    assert tokens.status_code == 200
    assert tokens.headers["content-type"].startswith("text/css")
    assert tokens.text == views.tokens_css()
    # A browser that keeps them asks again by their validator.
    assert again.status_code == 304


ROOT = Path(__file__).parents[3]


def _theme(css: str, selector: str) -> list[dict[str, str]]:
    """The custom properties of each block that `selector` opens that sets some, in order."""
    blocks = re.findall(r"^ *" + re.escape(selector) + r" \{([^}]*)\}", css, re.M)
    found = [dict(re.findall(r"(--[\w-]+):\s*([^;]+);", block)) for block in blocks]
    return [properties for properties in found if properties]


def test_the_website_serves_the_sdk_s_tokens() -> None:
    # The website's copy, and the docs', which `zensical serve` serves without the website.
    for copy in ("public/tokens.css", "docs/stylesheets/tokens.css"):
        text = (ROOT / "website" / copy).read_text()
        assert text == views.tokens_css(), f"{copy}: run: uv run python scripts/website-tokens.py"


def test_a_browser_checks_a_static_file_before_it_uses_it(server) -> None:
    with TestClient(server) as client:
        style = client.get("/static/cliquet.css")
        again = client.get("/static/cliquet.css", headers={"if-none-match": style.headers["etag"]})
        mark = client.get("/favicon.svg")
    # Safari otherwise kept a style sheet for hours after a deploy changed it.
    assert style.headers["cache-control"] == "no-cache"
    assert again.status_code == 304
    assert mark.headers["cache-control"] == "no-cache"


def test_the_console_and_the_website_serve_their_own_fonts(server) -> None:
    with signed_in(server) as client:
        console, app = client.get("/").text, client.get("/apps/etienne/shop/staff").text
        rules = client.get("/static/vendor/fonts/fonts.css")
        names = re.findall(r"url\(([\w.-]+)\)", rules.text)
        fonts = [client.get(f"/static/vendor/fonts/{name}") for name in names]
    assert '<link rel="stylesheet" href="/static/vendor/fonts/fonts.css">' in console
    assert rules.headers["content-type"].startswith("text/css")
    assert len(fonts) == 4
    assert all(font.headers["content-type"] == "font/woff2" for font in fonts)
    # An app's own page looks as its screens do, in the reader's own fonts.
    assert "fonts.css" not in app
    # The website has the same files, and links them from each of its pages.
    server_fonts, website_fonts = (
        {one.name: one.read_bytes() for one in (ROOT / folder / "vendor/fonts").iterdir()}
        for folder in ("packages/server/src/cliquet_server/static", "website/public")
    )
    assert server_fonts == website_fonts, "run: uv run python scripts/vendor-fonts.py"
    for page in ("index", "404", "legal", "privacy"):
        text = (ROOT / f"website/public/{page}.html").read_text()
        assert '<link rel="stylesheet" href="/vendor/fonts/fonts.css">' in text, page


def test_the_console_wears_the_website_theme() -> None:
    website = (ROOT / "website/public/styles.css").read_text()
    console = (ROOT / "packages/server/src/cliquet_server/static/cliquet.css").read_text()
    [site] = _theme(website, ":root")
    site = {name: value for name, value in site.items() if name not in {"--glow", "--shell"}}
    # Every page shares the accent and the tones; the console has the website's surface too.
    [shared], [surface] = _theme(console, "body"), _theme(console, "body:not(.app-page)")
    assert len(site) > 30 and {**shared, **surface} == site
    assert all(value.startswith("var(--cq-") for name, value in shared.items() if "color" in name)
    # An app's own page wears the screens' accent and surface, as the screens it frames do.
    [app_page] = _theme(console, ".app-page")
    bases = {f"--color-base-{shade}" for shade in ("100", "200", "300", "content")}
    primary = {"--color-primary", "--color-primary-content"}
    assert set(app_page) == {*bases, *primary, "--surface", "--line", "--muted"}
    assert all(value.startswith("var(--cq-screen-") for value in app_page.values())


def test_every_token_has_a_value_in_each_theme() -> None:
    light, dark = views.token_themes()
    assert set(light) == set(dark) and len(light) > 30
    # Without data-theme, the reader's dark setting takes the dark theme's values.
    assert _theme(views.tokens_css(), ":root:not([data-theme])") == [dark]
    # Each theme's values are written out, as a chart's canvas reads them.
    assert not any(
        "var(" in value or "light-dark(" in value for value in (*light.values(), *dark.values())
    )


# An app's own page, as base.html writes its <html>: its accent, and no data-theme.
ACCENT_PAGE = (
    '<!doctype html><html class="s-accent" style="--s-accent: #0f766e"><head><style>{css}'
    '</style></head><body><p id="accent" style="color: var(--cq-accent); background: '
    'var(--cq-on-accent); border: 1px solid var(--cq-screen-accent)">Link</p></body></html>'
)
ACCENT = """(() => {
  const style = getComputedStyle(document.getElementById('accent'));
  return [style.color, style.backgroundColor, style.borderTopColor];
})()"""


@pytest.mark.browser
@pytest.mark.skipif(screenshot.find_browser() is None, reason="needs a Chrome, Chromium or Edge")
def test_an_app_s_page_keeps_its_accent_in_the_reader_s_dark_setting() -> None:
    path = screenshot.find_browser()
    assert path is not None
    page = ACCENT_PAGE.format(css=views.tokens_css()).encode()
    browser = screenshot.Browser(path)
    try:
        browser.visit(f"data:text/html;base64,{base64.b64encode(page).decode()}", 390)
        assert browser.evaluate(ACCENT)[0] == "rgb(15, 118, 110)"
        # The reader's dark setting takes the app's accent in its dark shade, as data-theme
        # does, never the dark theme's own violet.
        dark = [{"name": "prefers-color-scheme", "value": "dark"}]
        browser._send("Emulation.setEmulatedMedia", {"features": dark})
        assert browser.evaluate("matchMedia('(prefers-color-scheme: dark)').matches")
        by_setting = browser.evaluate(ACCENT)
        browser.evaluate("document.documentElement.dataset.theme = 'dark'")
        assert by_setting == browser.evaluate(ACCENT)
        browser.evaluate("document.documentElement.classList.remove('s-accent')")
        assert by_setting[0] not in ("rgb(15, 118, 110)", browser.evaluate(ACCENT)[0])
    finally:
        browser.close()


def test_the_console_says_what_cliquet_is_as_the_website_does(server) -> None:
    home = (Path(__file__).parents[3] / "website/public/index.html").read_text()
    with signed_in(server) as client:
        console, app = client.get("/").text, client.get("/apps/etienne/shop/staff").text

    meta = re.compile(r'<meta name="(?:description|theme-color)"[^>]*>')
    assert meta.findall(console) == [one.strip() for one in meta.findall(home)]
    assert len(meta.findall(console)) == 3
    # An app's own page is the app's, with its own colour.
    assert 'name="description"' not in app and "#f5f4f0" not in app


def test_the_hosted_privacy_notice_says_how_long_errors_are_kept() -> None:
    """The website hosts the notice the hosted server links to: it must not drift from the code."""
    notice = (Path(__file__).parents[3] / "website/public/privacy.html").read_text()
    assert '<meta name="robots" content="noindex">' in notice
    assert re.search(r"Last updated: \d{1,2} [A-Z][a-z]+ \d{4}", notice)
    items = [item for item in re.findall(r"<li>(.*?)</li>", notice, re.S) if "errors" in item]
    days = [int(found) for item in items for found in re.findall(r"(\d+) days", item)]
    assert len(days) == 2 and set(days) == {ERRORS_KEPT_FOR.days}


def _srgb(value: str) -> tuple[float, float, float]:
    """An `oklch(L% C H)` colour as linear sRGB, clipped to the screen's gamut."""
    found = re.fullmatch(r"oklch\(([\d.]+)% ([\d.]+) ([\d.]+)\)", value.strip())
    assert found, value
    lightness, chroma, hue = float(found[1]) / 100, float(found[2]), float(found[3])
    a, b = chroma * math.cos(math.radians(hue)), chroma * math.sin(math.radians(hue))
    l_ = (lightness + 0.3963377774 * a + 0.2158037573 * b) ** 3
    m_ = (lightness - 0.1055613458 * a - 0.0638541728 * b) ** 3
    s_ = (lightness - 0.0894841775 * a - 1.2914855480 * b) ** 3
    rgb = (
        4.0767416621 * l_ - 3.3077115913 * m_ + 0.2309699292 * s_,
        -1.2684380046 * l_ + 2.6097574011 * m_ - 0.3413193965 * s_,
        -0.0041960863 * l_ - 0.7034186147 * m_ + 1.7076147010 * s_,
    )
    red, green, blue = (min(max(one, 0.0), 1.0) for one in rgb)
    return red, green, blue


def _contrast(one: str, other: str) -> float:
    """WCAG's contrast ratio of two colours."""
    lighter, darker = sorted(
        (0.2126 * r + 0.7152 * g + 0.0722 * b + 0.05 for r, g, b in map(_srgb, (one, other))),
        reverse=True,
    )
    return lighter / darker


def test_the_site_s_text_reads_on_every_surface() -> None:
    css = (ROOT / "packages/server/src/cliquet_server/static/cliquet.css").read_text()
    surfaces = ("--cq-site-bg", "--cq-site-bg-2", "--cq-site-bg-3", "--cq-site-surface")
    for theme in views.token_themes():
        for surface in surfaces:
            assert _contrast(theme["--cq-site-muted"], theme[surface]) >= 4.5, surface
            assert _contrast(theme["--cq-site-ink"], theme[surface]) >= 4.5, surface
        # And a primary button's text on it.
        assert _contrast(theme["--cq-site-on-primary"], theme["--cq-site-primary"]) >= 4.5
    # daisyUI's faded text takes it.
    assert ".tabs > .tab:not([aria-current]), .menu-title, .text-base-content\\/60" in css


def test_the_wordmark_and_icon_are_the_websites(server) -> None:
    with TestClient(server) as client:
        page = client.get("/nowhere").text
    assert "<title>Not found - cliquet.dev</title>" in page
    assert '<span class="tld">.dev</span>' in page
    # The mark's links are the website's, at the root, as a crawler and a client look for them.
    assert '<link rel="icon" href="/favicon.ico" sizes="48x48">' in page
    assert '<link rel="icon" href="/favicon.svg" type="image/svg+xml">' in page
    assert '<link rel="apple-touch-icon" href="/apple-touch-icon.png">' in page


def test_an_app_s_page_wears_the_icon_its_endpoint_gives(server) -> None:
    # The stock example names an accent but no icon: its page keeps the mark's links.
    with signed_in(server) as client:
        page = client.get("/apps/etienne/shop/staff").text
        assert '<link rel="icon" href="/favicon.svg" type="image/svg+xml">' in page
        # An app that names an icon and an accent links the icon its endpoint gives a client,
        # and keeps the mark's own raster for a browser that wants one. A phone's home screen
        # takes the app's own, drawn as a PNG.
        published_with_icon(server)
        page = client.get("/apps/etienne/shop/staff").text
        assert client.get("/apps/etienne/shop/icon.svg").status_code == 200
    assert '<link rel="icon" href="/apps/etienne/shop/icon.svg" type="image/svg+xml">' in page
    assert '<link rel="apple-touch-icon" href="/apps/etienne/shop/apple-touch-icon.png">' in page
    assert '<link rel="icon" href="/favicon.ico" sizes="48x48">' in page
    # The mark's own SVG would compete with the app's: it is the only link left out.
    assert "/favicon.svg" not in page


# Each of the mark's files, and the type the server serves it as.
MARK = {
    "/favicon.ico": "image/x-icon",
    "/favicon.svg": "image/svg+xml",
    "/apple-touch-icon.png": "image/png",
}


def test_the_marks_files_are_the_websites(server) -> None:
    root = Path(__file__).parents[3] / "website" / "public"
    with TestClient(server) as client:
        for path, media_type in MARK.items():
            answer = client.get(path)
            assert answer.status_code == 200, path
            assert answer.headers["content-type"] == media_type, path
            # Written twice, and a test keeps them equal: the site's copy is the truth.
            assert answer.content == (root / path.lstrip("/")).read_bytes(), path
            # A browser asks for the icon with a HEAD first, and reads only its headers.
            head = client.head(path)
            assert head.status_code == 200, path
            assert head.headers["content-type"] == media_type, path
            assert head.content == b"", path
            # The static folder serves the same files, as the pages' other assets are.
            mounted = client.get(f"/static{path}")
            assert mounted.content == answer.content, path


def test_addresses_use_the_base_url(tmp_path: Path, executor: LocalExecutor) -> None:
    settings = Settings.from_env(
        {
            "CLIQUET_DATA_DIR": str(tmp_path / "data"),
            "CLIQUET_BASE_URL": "https://cliquet.example",
            "CLIQUET_ALLOW_REMOTE_LOCAL_EXECUTOR": "1",
            "CLIQUET_DEV_LOGIN": "etienne",
            "CLIQUET_ALLOW_REMOTE_DEV_LOGIN": "1",
        }
    )
    app = create_app(settings, executor=executor, clock=lambda: NOW)
    app.state.apps.import_folder(APPS / "stock", "etienne", "shop")
    with signed_in(app, base_url="https://testserver") as client:
        text = client.get("/manage/etienne/shop", headers={"Host": "cliquet-internal.example"}).text
    assert "https://cliquet.example/apps/etienne/shop/mcp" in text
    assert "https://cliquet.example/me/mcp" in text
    assert "cliquet-internal.example" not in text


def test_every_page_has_the_headers(server) -> None:
    with TestClient(server) as client:
        # Signed out, a search engine meets the redirect to sign-in, and a missing page.
        signed_out = [client.get("/", follow_redirects=False), client.get("/nowhere")]
    for page in signed_out:
        assert page.headers["x-robots-tag"] == "noindex"
    with signed_in(server) as client:
        pages = [
            client.get("/"),
            client.get("/assistants"),
            client.get("/manage/etienne/shop"),
            client.get("/apps/etienne/shop/staff"),
            client.get("/apps/etienne/shop/staff/screen?view=till&embed"),
        ]
    for page in pages:
        assert page.status_code == 200, page.url
        assert page.headers["x-content-type-options"] == "nosniff"
        assert page.headers["content-security-policy"] == "frame-ancestors 'self'"
        assert page.headers["x-frame-options"] == "SAMEORIGIN"
        assert page.headers["referrer-policy"] == "same-origin"
        assert page.headers["x-robots-tag"] == "noindex"


def test_pages_and_files_travel_gzipped(server) -> None:
    gzip_ok = {"accept-encoding": "gzip"}
    with signed_in(server) as client:
        page = client.get("/", headers=gzip_ok)
        style = client.get("/static/cliquet.css", headers=gzip_ok)
        plain = client.get("/", headers={"accept-encoding": "identity"})
    assert page.headers["content-encoding"] == "gzip"
    assert "Shop" in page.text  # httpx undoes the gzip, as a browser does.
    assert style.headers["content-encoding"] == "gzip"
    assert "content-encoding" not in plain.headers
    assert "accept-encoding" in plain.headers["vary"].lower()


def test_a_body_over_the_limit_is_refused_before_it_is_read(server) -> None:
    rpc = "/apps/etienne/shop/staff/rpc"
    json_type = {"content-type": "application/json"}
    with signed_in(server) as client:
        declared = client.post(rpc, content=b" " * (MAX_BODY + 1), headers=json_type)
        # Sent from an iterator, the body goes in chunks, with no length.
        chunked = client.post(rpc, content=iter([b" " * MAX_BODY, b" "]), headers=json_type)
        # The form is read before anything says who sent it.
        form_type = {"content-type": "application/x-www-form-urlencoded"}
        form = client.post("/logout", content=b"csrf=" + b"x" * MAX_BODY, headers=form_type)
        within = client.post(
            rpc, content=iter([b'{"method": ', b'"tools/list"}']), headers=json_type
        )
        # The upload keeps its own, larger limit: the shop is published, so it takes nothing.
        upload = client.post("/build/shop/upload", content=b"x" * (MAX_BODY + 1))
        # An app's address refuses with a JSON-RPC error, which an MCP client shows.
        endpoint = client.post("/apps/etienne/shop/mcp", content=b" " * (MAX_BODY + 1))
    too_large = f"a request's body is at most {MAX_BODY:,} bytes"
    for refused in (declared, chunked, form):
        assert refused.status_code == 413
        assert refused.json() == {"error": too_large}
        assert refused.headers["x-content-type-options"] == "nosniff"
    assert rpc_refusal(endpoint, 413) == too_large
    assert within.status_code == 200 and "tools" in within.json()
    assert upload.status_code == 409


def test_the_body_limit_is_mcp_s_own() -> None:
    # So an MCP endpoint refuses no message that MCP would take.
    assert MAX_BODY == DEFAULT_MAX_REQUEST_BODY_SIZE


def sent_in_chunks(
    chunks: list[bytes],
    path: str = "/logout",
    length: str | None = None,
    limits: dict[str, int] | None = None,
) -> tuple[int, list[bytes]]:
    """POST `chunks` through `BodyLimit`, one message each and with no length unless `length`
    says one, to an app that answers 200: the status, and the chunks the app read."""
    messages: list[Message] = [
        {"type": "http.request", "body": chunk, "more_body": n < len(chunks) - 1}
        for n, chunk in enumerate(chunks)
    ]
    read: list[bytes] = []
    statuses: list[int] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        while True:
            message = await receive()
            read.append(message["body"])
            if not message["more_body"]:
                break
        await Response()(scope, receive, send)

    async def receive() -> Message:
        return messages.pop(0) if messages else {"type": "http.disconnect"}

    async def send(message: Message) -> None:
        if message["type"] == "http.response.start":
            statuses.append(message["status"])

    headers = [] if length is None else [(b"content-length", length.encode())]
    scope: dict[str, Any] = {"type": "http", "method": "POST", "path": path, "headers": headers}
    anyio.run(BodyLimit(app, limits), scope, receive, send)
    return statuses[0], read


def test_a_body_in_chunks_is_handed_on_whole_or_refused() -> None:
    half = MAX_BODY // 2
    assert sent_in_chunks([b"a" * half, b"b" * half, b""]) == (200, [b"a" * half, b"b" * half, b""])
    assert sent_in_chunks([b"a" * half, b"b" * half, b"c"]) == (413, [])


def test_a_route_s_own_limit_is_for_a_body_that_states_its_length() -> None:
    upload = "/build/books/upload"
    limits = {"/build/{app}/upload": 3 * MAX_BODY}
    over = str(MAX_BODY + 1)
    # The route takes a stated length up to its own limit; any other route keeps MAX_BODY.
    assert sent_in_chunks([b"x"], upload, over, limits) == (200, [b"x"])
    assert sent_in_chunks([b"x"], "/logout", over, limits) == (413, [])
    assert sent_in_chunks([b"x"], upload, str(3 * MAX_BODY + 1), limits) == (413, [])
    for bad in ("-1", "1e3", "1" * 21, ""):
        assert sent_in_chunks([b"x"], upload, bad, limits) == (413, []), bad
    # A body with no length is held in memory to be counted: MAX_BODY on every route.
    half = MAX_BODY // 2
    assert sent_in_chunks([b"a" * half, b"b" * half, b"c"], upload, None, limits) == (413, [])


def test_a_route_that_refuses_itself_gets_a_body_over_its_limit_unread() -> None:
    limit = 3 * MAX_BODY
    seen: list[tuple[Any, bytes]] = []

    async def app(scope: Scope, receive: Receive, send: Send) -> None:
        message = await receive()
        seen.append((scope.get(TOO_LARGE), message["body"]))
        # Then the client is gone, as a real receive says once the body is read.
        assert (await receive())["type"] == "http.disconnect"
        await Response(status_code=413)(scope, receive, send)

    async def receive() -> Message:
        raise AssertionError("the body is read")

    async def send(message: Message) -> None:
        pass

    scope: dict[str, Any] = {
        "type": "http",
        "method": "POST",
        "path": "/build/books/upload",
        "headers": [(b"content-length", str(limit + 1).encode())],
    }
    middleware = BodyLimit(app, {UPLOAD_PATH: limit}, own_refusals={UPLOAD_PATH})
    anyio.run(middleware, scope, receive, send)
    assert seen == [(True, b"")]


@pytest.mark.parametrize(
    ("host", "served"),
    [
        ("127.0.0.1:8800", True),
        ("localhost:8800", True),
        ("LOCALHOST", True),
        ("[::1]:8800", True),
        ("cliquet.example.com", True),
        ("rebound.example:8800", False),
        ("127.0.0.1.rebound.example", False),
        ("127.0.0.1@rebound.example", False),
        ("[::1", False),
        ("", False),
    ],
)
def test_a_local_server_answers_only_requests_for_a_local_name(
    server, host: str, served: bool
) -> None:
    # A proxy on this machine may keep the base address's name.
    local = LocalHosts(server, "http://cliquet.example.com")
    with TestClient(local) as client:
        response = client.get("/healthz", headers={"host": host})
    assert (response.status_code == 200) is served, response.text
    if not served:
        assert response.status_code == 421
        assert response.text == (
            "This Cliquet server answers only on this machine, at http://cliquet.example.com."
        )


def route_paths(routes: list[Any], prefix: str = "") -> list[str]:
    """Every route's path, those under a mount included."""
    paths = []
    for route in routes:
        path = prefix + getattr(route, "path", "")
        paths.append(path)
        if isinstance(route, Mount):
            paths += route_paths(route.routes, path)
    return paths


def test_the_reserved_role_names_are_the_words_under_an_app_s_address(server) -> None:
    # A role's page is /apps/<login>/<app>/<role>, so no role may take a word the server uses
    # there. An app's own icon, `icon.svg`, is one of those words, but no role could hold it,
    # since a role's name has no dot: only the words a role could take are compared.
    under_an_app = re.compile(r"/apps/\{login\}/\{app\}/([^/{]+)(?:/|$)")
    a_role = re.compile(r"[a-z][a-z0-9_-]*")
    words = {
        found.group(1)
        for path in route_paths(server.routes)
        if (found := under_an_app.match(path)) is not None
        and a_role.fullmatch(found.group(1)) is not None
    }
    assert words == RESERVED_ROLES


def test_content_length() -> None:
    assert content_length({"content-length": "12"}) == 12
    assert content_length({}) is None
    for bad in ("12 ", "0x1", "-3", "1" * 21):
        with pytest.raises(ValueError):
            content_length({"content-length": bad})


def test_a_screen_error_is_hidden_from_members(server, monkeypatch) -> None:
    person = a_shop_member(server)
    publish_failing(server)
    call = {"method": "tools/call", "params": {"name": "broken", "arguments": {}}}

    with TestClient(server) as client:
        act_as(server, client, person)
        page = client.get("/apps/etienne/shop/owner?view=broken")
        member = client.post("/apps/etienne/shop/owner/rpc", json=call).json()
    with signed_in(server) as client:
        owner = client.post("/apps/etienne/shop/staff/rpc", json=call).json()

    assert page.status_code == 200 and "Sencha" not in page.text
    assert member["isError"]
    (shown,) = member["content"]
    assert "Sencha" not in shown["text"]
    assert re.fullmatch(
        rf"The app failed with a KeyError\. Nothing was changed\. Error {ERROR_ID} has the "
        r"details: the app's owner can read it in the app's console\.",
        shown["text"],
    )
    assert owner["isError"] and "KeyError: 'Sencha costs 4.20'" in owner["content"][0]["text"]

    # When the app's code can't even be loaded, its text is the owner's only too.
    apps = server.state.apps
    apps.forget("etienne", "shop")

    def fail(login: str, name: str, **_: object):
        raise BuildProblems(["app.py: KeyError: 'Sencha costs 4.20'"])

    # Every start fails, as one of a version whose code can't be loaded.
    monkeypatch.setattr(apps, "_start", fail)
    with TestClient(server) as client:
        act_as(server, client, person)
        pages = [
            client.get("/apps/etienne/shop/owner"),
            client.get("/apps/etienne/shop", follow_redirects=False),
            client.post("/apps/etienne/shop/owner/rpc", json=call),
        ]
    # The app's MCP endpoint, for the member's token.
    token = app_token(server, "owner", person=person)
    with TestClient(server) as client:
        pages.append(
            client.post(
                "/apps/etienne/shop/mcp",
                json={"jsonrpc": "2.0", "id": 1, "method": "ping"},
                headers={
                    "Accept": "application/json, text/event-stream",
                    "Authorization": f"Bearer {token}",
                },
            )
        )
    with signed_in(server) as client:
        own = client.get("/apps/etienne/shop/staff")
    # The same failure is kept once for the owner, under one id.
    ids = {"".join(re.findall(ERROR_ID, unescape(response.text))) for response in pages}
    assert len(ids) == 1
    for response in pages:
        assert response.status_code == 503
        assert "Sencha" not in response.text
        assert re.search(
            rf"Error {ERROR_ID} has the details: the app.s owner can read it in the app.s "
            "console",
            unescape(response.text),
        )
    # After the failed calls above.
    latest = apps.database.errors("etienne", "shop", NOW)[0]
    assert latest.start and {latest.id} == ids
    assert own.status_code == 503 and "Sencha costs 4.20" in own.text
