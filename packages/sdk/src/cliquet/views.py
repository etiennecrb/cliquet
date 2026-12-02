"""Views: the page that draws every screen, and what a screen carries besides its body.

A view returns a `Screen`: an HTML template and its values. The worker lays it out, and
`cliquet.screens` turns it into a checked tree. This module serves the one renderer page that
draws every screen of every app, and adds to a screen what the server knows: the tools it may
call, the app's accent, the drawings of its icons, the transaction its calls stay in, and how
its calls reach the app.
See the builder's views guide and the Screens principles in ARCHITECTURE.md.
"""

import hashlib
import json
import re
from functools import cache
from html import escape
from typing import Any

from cliquet import icons, vocabulary
from cliquet.screens import FORMAT
from cliquet.tools import SCREEN_CALL

EXTENSION = "io.modelcontextprotocol/ui"
MIME_TYPE = "text/html;profile=mcp-app"


# Each theme's block of the tokens, the light one first, and each token set in one.
_THEMES = re.compile(r'^(?::root, )?\[data-theme="(?:light|dark)"\] \{\n(.*?)^\}\n', re.M | re.S)
_TOKEN = re.compile(r"(--cq-[\w-]+):\s*([^;]+);")
# The blocks that give an element with the class `s-accent` an app's accent, then its dark shade.
_ACCENT = re.compile(r'^\.s-accent(?:\[data-theme="dark"\])? \{\n(.*?)^\}\n', re.M | re.S)


@cache
def token_themes() -> tuple[dict[str, str], dict[str, str]]:
    """The values of Cliquet's design tokens in the light theme, then in the dark one, as
    `tokens.css` sets them."""
    blocks = _THEMES.findall(vocabulary.renderer_file("tokens.css"))
    if len(blocks) != 2:
        raise ValueError("tokens.css has no light and dark blocks")
    light, dark = (dict(_TOKEN.findall(block)) for block in blocks)
    return light, dark


@cache
def tokens_css() -> str:
    """Cliquet's design tokens, which every page of Cliquet's maps onto its own variables:
    `tokens.css`, with the dark theme's values again for the reader's dark setting, on a page
    whose `<html>` has no `data-theme`, and an app's accent in its dark shade over them."""
    dark = "".join(f"    {name}: {value};\n" for name, value in token_themes()[1].items())
    tokens = vocabulary.renderer_file("tokens.css")
    blocks = _ACCENT.findall(tokens)
    if len(blocks) != 2:
        raise ValueError("tokens.css has no .s-accent blocks, light and dark")
    accent = {name: value for block in blocks for name, value in _TOKEN.findall(block)}
    shade = "".join(f"    {name}: {value};\n" for name, value in accent.items())
    return (
        f"{tokens}\n/* Without data-theme, the reader's setting picks the theme. */\n"
        "@media (prefers-color-scheme: dark) {\n  :root:not([data-theme]) {\n"
        f"    color-scheme: dark;\n{dark}  }}\n"
        "  /* An app's accent outweighs the theme's, in its dark shade. */\n"
        f"  :root.s-accent:not([data-theme]) {{\n{shade}  }}\n}}\n"
    )


@cache
def cliquet_css() -> str:
    """Cliquet's styles for a screen, after its fork of Oat's: `.s-screen`, Cliquet's patterns
    and the parts the renderer draws."""
    return vocabulary.renderer_file("cliquet.css")


@cache
def screen_css() -> str:
    """The stylesheet that draws a screen, and the builder's panels as a screen: Cliquet's fork
    of Oat, its tokens, its layout classes and its styles."""
    return "\n".join([vocabulary.oat_css(), tokens_css(), vocabulary.layout_css(), cliquet_css()])


def bridge_js() -> str:
    """The script that speaks MCP Apps to the host, inlined by each of Cliquet's trusted pages."""
    return vocabulary.renderer_file("bridge.js")


# What would close an inlined script or style, in any case.
_CLOSES = re.compile(r"</(?=script|style)", re.IGNORECASE)


def _inlined(code: str) -> str:
    """`code` with nothing that ends its tag early: `<\\/` stands for `</` in CSS and JS."""
    return _CLOSES.sub("<\\\\/", code)


def trusted_page(
    title: str, styles: list[str], body: str, settings: dict[str, Any], scripts: list[str]
) -> str:
    """A page of Cliquet's own, all inlined: `settings` set on `window`, then `scripts`."""
    # Each setting is JSON with no `<` left, so that no value can close or comment its tag.
    values = "".join(
        f"window.{name} = {json.dumps(value, separators=(',', ':')).replace('<', '\\u003c')};\n"
        for name, value in settings.items()
    )
    code = [values, *scripts] if values else scripts
    inlined = "".join(f"<script>\n{_inlined(one)}\n</script>\n" for one in code)
    return (
        "<!doctype html>\n"
        '<html lang="en">\n<head>\n<meta charset="utf-8">\n'
        '<meta name="viewport" content="width=device-width, initial-scale=1">\n'
        f"<title>{escape(title)}</title>\n"
        f"<style>\n{_inlined(chr(10).join(styles))}\n</style>\n</head>\n"
        f"<body>\n{body}{inlined}</body>\n</html>\n"
    )


def page_uri(kind: str, page: str) -> str:
    """The `ui://` name of a trusted page of this `kind`, from its content: no stale copy."""
    digest = hashlib.sha256(page.encode()).hexdigest()[:12]
    return f"ui://cliquet/{kind}-{digest}.html"


@cache
def renderer_html() -> str:
    """The page that draws every screen: Cliquet's fork of Oat, its tokens and its styles,
    Chart.js and Cliquet's script, inlined, so it loads nothing from the network. It holds no
    icon: a screen brings the drawings of its own."""
    allowed = {
        **vocabulary.for_renderer(),
        "icon_parts": icons.for_renderer(),
        "format": FORMAT,
        "app_screen_call": SCREEN_CALL,
    }
    chart = vocabulary.renderer_file(f"chart-{vocabulary.CHART_JS}.umd.min.js")
    return trusted_page(
        "Cliquet screen",
        [screen_css()],
        '<div id="screen" class="s-screen"></div>\n',
        {"CLIQUET_VOCABULARY": allowed},
        [chart, bridge_js(), vocabulary.renderer_file("screen.js")],
    )


@cache
def renderer_uri() -> str:
    """The `ui://` resource every view of every app is drawn by, named by its content."""
    return page_uri("screen", renderer_html())


def relay_calls(
    screen: dict[str, Any], routes: dict[str, tuple[str, str]], fixed: dict[str, Any]
) -> dict[str, Any]:
    """A copy of a screen whose calls go to another server's tools, which relay them to the
    app, as a screen shown by another server than the app's needs. Its body isn't touched.

    Every call goes to that server's `app_screen_call` with `fixed` too, such as the app and the
    role, but a kind of call (`action` or `view`) that `routes` sends to a tool of its own,
    with the argument that names the app's action or view there. That tool takes `fixed` too,
    and the call's own arguments under `arguments`.
    """
    kinds = {kind: {"tool": tool, "key": key} for kind, (tool, key) in routes.items()}
    return {**screen, "relay": {"routes": kinds, "fixed": fixed}}


def in_transaction(screen: dict[str, Any], transaction: str) -> dict[str, Any]:
    """A copy of a screen whose every call carries `"app_transaction": transaction`, so the
    clicks on a screen shown in a transaction stay in it."""
    return {**screen, "transaction": transaction}
