"""The page that plays the MCP Apps host for a screen, and the answers to its calls.

The page, `renderer/host.html`, loads the renderer in a sandboxed frame, answers its
handshake, hands it the view, and passes the view's tool calls to `/rpc`. `cliquet preview`
serves it, and so does the server, for an app's live screens and for a draft's.
"""

import json
from functools import cache, partial
from typing import Any

import anyio
from mcp import types
from pydantic import BaseModel
from starlette.responses import JSONResponse

from cliquet.errors import shortened
from cliquet.mcp_server import AppServer
from cliquet.tools import SCREEN_CALL
from cliquet.vocabulary import LINK_SCHEMES, renderer_file

# The key of a tool result's `_meta` that holds the app's bar, which the renderer draws.
BAR_KEY = "cliquet/bar"

# What a caller who isn't the app's owner reads of a call Cliquet couldn't answer.
_FAILED = "Cliquet couldn't answer this call."
_NOT_AN_OBJECT = "a screen's call is a JSON object: send its method and params as one"


async def answer_rpc(
    server: AppServer, sent: bytes, allowed: set[str] | None = None
) -> JSONResponse:
    """Answer one call from the host page, the JSON object it `sent`: `tools/list`,
    `tools/call` or `resources/read`. A call of the wrong shape is refused, and keeps
    nothing: only a fault in answering one is kept for the app's owner."""
    try:
        body = json.loads(sent)
    except ValueError, RecursionError:  # no JSON, or nested too deep to read
        body = None
    if not isinstance(body, dict):
        return _refused(_NOT_AN_OBJECT)
    method, params = body.get("method"), body.get("params") or {}
    if not isinstance(method, str) or not isinstance(params, dict):
        return _refused("a screen's call names its method, and its params are an object")
    match method:
        case "tools/list":
            answer = partial(_tools, server, allowed)
        case "tools/call":
            name, arguments = params.get("name"), params.get("arguments") or {}
            if not isinstance(name, str) or not isinstance(arguments, dict):
                return _refused("a tools/call names its tool, and its arguments are an object")
            unlisted = server.unlisted(name)
            if unlisted is not None:
                return JSONResponse(_dump(unlisted))
            # The host page draws the screen itself.
            answer = partial(server.call, name, dict(arguments), draws_screens=True)
        case "resources/read":
            uri = params.get("uri")
            if not isinstance(uri, str):
                return _refused("a resources/read names its resource's uri")
            answer = partial(server.read_resource, uri)
        case _:
            return _refused(f"Cliquet doesn't handle {shortened(method, 100)}")
    try:
        return JSONResponse(_dump(await anyio.to_thread.run_sync(answer, limiter=server.limiter)))
    except Exception as e:  # around `AppServer.call`, which answers the app's own faults
        text = f"{type(e).__name__}: {e}"
        # Kept for the app's owner, as its server keeps the errors of a call, by the method.
        # The server may keep it in its database: never on the event loop.
        shown = partial(server.shown, method, e, text, _FAILED)
        told = await anyio.to_thread.run_sync(shown)
        return JSONResponse({"error": told}, status_code=500)


def _tools(server: AppServer, allowed: set[str] | None) -> types.ListToolsResult:
    """The tools a screen may list: all but the views that aren't `allowed`."""
    hidden = {tool.name for tool in server.views} - (allowed or set())
    tools = [tool for tool in server.tools if allowed is None or tool.name not in hidden]
    return types.ListToolsResult(tools=tools)


def _refused(message: str) -> JSONResponse:
    """A screen's call that Cliquet won't answer, in its own words."""
    return JSONResponse({"error": message}, status_code=400)


def host_page(driver: bool = False, bar: dict[str, Any] | None = None) -> str:
    """The page that plays the MCP Apps host, for `cliquet preview` and the server.

    Only with `driver` may `?driver` give the page the screen's document, for
    `cliquet preview --script`. Without it the screen's frame keeps its sandbox.

    With the app's `bar`, for the app's own page, the renderer draws it over the screen, and
    the screen fills the window and scrolls inside its frame, so the bar stays at its top. The
    page tells the page around it what the bar opens, and each view drawn.
    """
    page = _template().replace("/*DRIVER*/", _DRIVER if driver else "")
    page = page.replace("/*SCREEN_CALL*/", SCREEN_CALL).replace("/*BAR_KEY*/", BAR_KEY)
    # As the browser reads an address's scheme: `https:`, without the slashes.
    protocols = [scheme.removesuffix("//") for scheme in LINK_SCHEMES]
    page = page.replace("/*PROTOCOLS*/[]", json.dumps(protocols))
    if bar is None:
        return page
    # Last, so nothing the bar holds is taken for a placeholder, and as JSON with no `<` left,
    # so that no value can close or comment the script.
    given = json.dumps(bar, separators=(",", ":")).replace("<", "\\u003c")
    return page.replace("/*BAR*/null", given)


@cache
def _template() -> str:
    """The page as its file has it: a comment marks each place that `host_page` fills."""
    return renderer_file("host.html")


def _dump(model: BaseModel) -> Any:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


# Only for `cliquet preview --script`: the page may then read the screen's document.
_DRIVER = """\
if (query.has("driver")) {
  document.getElementById("frame").setAttribute(
    "sandbox", "allow-scripts allow-same-origin");
}
"""
