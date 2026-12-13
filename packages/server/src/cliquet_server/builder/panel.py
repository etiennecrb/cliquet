"""The builder's panels: Cliquet's own pages in the conversation, where the person uploads a
data file, or creates an API token, and the file panel, where anyone uploads a file for an
action.

`ask_for_data_file` names the upload panel, and a host that draws MCP Apps shows it in a frame. Its
script reads the file the person chose and sends it to `upload_file` in parts. The file panel
is the same page and script in a second mode, for the person's endpoint's `ask_for_app_file`:
it sends the file to `upload_app_file`, for a reference, and is no builder's. `create_token`
names the token panel, whose Create button calls `issue_token`, and which alone sees the new
token's secret. Like the renderer, each is a trusted page, built by the same shell and speaking
to the host through the same bridge, with the script the panels share, `assets/panel.js`:
everything is inlined, so it loads nothing from the network, and the page itself holds no
secret.
"""

from functools import cache
from importlib.resources import files
from typing import Any

from cliquet import views, vocabulary
from cliquet_server.inputs import TOO_BIG as FILE_TOO_BIG
from cliquet_server.parts import PART

from .files import TOO_BIG

# What asking for a file says to a host that draws no panel, on a server with no web sign-in,
# which has no upload page either.
NOWHERE_TO_UPLOAD = (
    "This assistant shows no upload panel, and this server has no upload page, so the person "
    "can't upload the file here."
)

# What the panel changes of a screen's look, drawn as a screen is, with Cliquet's fork of Oat:
# closer parts, smaller titles, and a part a screen never has, a secret.
STYLE = """\
body{margin:0}
.panel{gap:.75rem;overflow-wrap:anywhere}
.panel h1{font-size:1.125rem}
.panel h2{font-size:1rem}
.panel .secret code{min-width:0;padding:var(--space-2) var(--space-3);
background-color:var(--faint);border:1px solid var(--input);border-inline-end:0}
"""

# The upload panel and the file panel: the same page, but for where the file goes, and the
# data files already in the draft, which only the upload panel shows.
UPLOAD_BODY = """\
<main class="s-screen panel">
  <h1 id="title">{title}</h1>
  <p class="muted" id="lead">Waiting for the assistant…</p>
  <div class="layout-stack layout-gap-3" id="choose" hidden>
    <p>It goes to <code id="path"></code>{where}</p>
    <label class="upload" id="zone">
      <input class="s-sr-only" id="file" type="file">
      <strong id="chosen">Drop a file here, or choose one</strong>
      <span id="size" hidden></span>
      <small id="limit"></small>
    </label>
    <progress id="progress" value="0" max="100" hidden></progress>
    <div id="said" role="status" hidden><span></span></div>
    <p id="tell" hidden>Tell your assistant the file is in.</p>
    <div class="layout-row layout-gap-2">
      <button id="send" type="button">Upload</button>
    </div>
  </div>
  <p class="muted" id="elsewhere" hidden>If the file chooser doesn't open here,
    <a id="link" href="#">open the upload page</a> in your browser.</p>
{draft}</main>
"""

DRAFT = """\
  <section class="layout-stack layout-gap-2" id="draft" hidden>
    <h2>Data in the draft</h2>
    <ul class="list" id="files"></ul>
    <p class="muted" id="none">No data file yet.</p>
  </section>
"""

BODY = UPLOAD_BODY.format(title="Upload a data file", where=" in the draft.", draft=DRAFT)
FILE_BODY = UPLOAD_BODY.format(
    title="Upload a file", where=", for one call: Cliquet doesn't keep it after.", draft=""
)


TOKEN_BODY = """\
<main class="s-screen panel">
  <h1 id="title">Create an API token</h1>
  <p class="muted" id="lead">Waiting for the assistant…</p>
  <div class="layout-stack layout-gap-3" id="ask" hidden>
    <p>Name: <strong id="name"></strong></p>
    <ul class="list" id="apps"></ul>
    <div id="said" role="alert" data-variant="error" hidden><span></span></div>
    <div class="layout-row layout-gap-2">
      <button id="create" type="button">Create</button>
    </div>
  </div>
  <section class="layout-stack layout-gap-3" id="made" hidden>
    <div class="group secret">
      <code id="secret" aria-label="The new token"></code>
      <button class="outline" id="copy" type="button">Copy</button>
    </div>
    <p class="muted">It is shown only this once. Anyone who has it acts as you, so keep it out
      of chats and shared files.</p>
    <p id="where"></p>
    <ul class="list" id="addresses"></ul>
    <p id="tell">Tell your assistant the token is made.</p>
  </section>
  <p class="muted" id="elsewhere" hidden>If you can't create it here,
    <a id="link" href="#">open the API tokens page</a> in your browser.</p>
</main>
"""


def _panel(
    title: str, body: str, script: str, settings: dict[str, Any], styles: tuple[str, ...] = ()
) -> str:
    """One of the builder's panels, drawn as a screen is: Cliquet's fork of Oat, its tokens and
    its styles, then the panel's own `styles`, its bridge to the host, the panels' shared script
    and the panel's own, `script`, inlined, so it loads nothing from the network."""
    assets = files("cliquet_server.builder") / "assets"
    scripts = [views.bridge_js(), (assets / "panel.js").read_text(), (assets / script).read_text()]
    css = [views.screen_css(), STYLE, *styles]
    return views.trusted_page(title, css, body, settings, scripts)


def _upload_css() -> tuple[str]:
    """The file panels' drop zone, the fork's `.upload`, which no screen loads: it takes no
    file."""
    return (vocabulary.renderer_file("oat/upload.css"),)


@cache
def panel_html() -> str:
    """The upload panel, which sends the file the person chooses to `upload_file`."""
    settings = {"CLIQUET_UPLOAD": {"part": PART, "tooBig": TOO_BIG}}
    return _panel("Upload a data file", BODY, "upload_panel.js", settings, _upload_css())


@cache
def panel_uri() -> str:
    """The `ui://` resource of the upload panel, named by its content, so that a host never
    shows a panel it kept from another version."""
    return views.page_uri("upload", panel_html())


@cache
def file_panel_html() -> str:
    """The file panel: the upload panel's page and script, which send the file the person
    chooses for an action to `upload_app_file`."""
    settings = {"CLIQUET_UPLOAD": {"part": PART, "tooBig": FILE_TOO_BIG, "forAction": True}}
    return _panel("Upload a file", FILE_BODY, "upload_panel.js", settings, _upload_css())


@cache
def file_panel_uri() -> str:
    """The `ui://` resource of the file panel, named by its content."""
    return views.page_uri("file", file_panel_html())


@cache
def token_panel_html() -> str:
    """The token panel, which never holds a token but the one it shows once."""
    return _panel("Create an API token", TOKEN_BODY, "token_panel.js", {})


@cache
def token_panel_uri() -> str:
    """The `ui://` resource of the token panel, named by its content."""
    return views.page_uri("token", token_panel_html())


def panel_uris() -> frozenset[str]:
    """The `ui://` resources of the builder's panels, which only a builder may read."""
    return frozenset({panel_uri(), token_panel_uri()})
