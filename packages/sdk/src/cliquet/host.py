"""The page that plays the MCP Apps host for a screen, and the answers to its calls.

The page loads the renderer in a sandboxed frame, answers its handshake, hands it the view,
and passes the view's tool calls to `/rpc`. `cliquet preview` serves it, and so does the
server, for an app's live screens and for a draft's.
"""

import json
from functools import partial
from typing import Any

import anyio
from mcp import types
from pydantic import BaseModel
from starlette.responses import JSONResponse

from cliquet.errors import shortened
from cliquet.mcp_server import AppServer
from cliquet.tools import SCREEN_CALL
from cliquet.vocabulary import LINK_SCHEMES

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
    page = _PAGE.replace("/*DRIVER*/", _DRIVER if driver else "")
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


def _dump(model: BaseModel) -> Any:
    return model.model_dump(mode="json", by_alias=True, exclude_none=True)


# Only for `cliquet preview --script`: the page may then read the screen's document.
_DRIVER = """\
if (query.has("driver")) {
  document.getElementById("frame").setAttribute(
    "sandbox", "allow-scripts allow-same-origin");
}
"""

_PAGE = """\
<!doctype html>
<html lang="en">
<head>
<meta charset="utf-8">
<meta name="viewport" content="width=device-width, initial-scale=1">
<title>cliquet.dev preview</title>
<style>
  :root { --bg: #f4f4f5; --ink: #18181b; --muted: #71717a; --line: #e4e4e7; --card: #fff; }
  :root.dark { --bg: #09090b; --ink: #fafafa; --muted: #a1a1aa; --line: #27272a; --card: #09090b; }
  body { margin: 0; font: 14px/1.5 system-ui, sans-serif; background: var(--bg);
         color: var(--ink); }
  body.log { display: grid; grid-template-columns: minmax(0, 1fr) 380px; }
  #bar { display: flex; flex-wrap: wrap; gap: 4px 16px; justify-content: space-between;
         max-width: var(--width); margin: 0 auto; padding: 12px 16px 0; box-sizing: border-box; }
  #bar a { color: var(--muted); text-decoration: none; margin-right: 12px; }
  #bar a.on { color: var(--ink); font-weight: 600; }
  /* The screen is as wide as a conversation, or a phone: never the whole window. */
  #stage { position: relative; max-width: var(--width); margin: 12px auto 24px; padding: 0 16px;
           box-sizing: border-box; }
  /* Until the screen is drawn, which waits for the app's sandbox and can take seconds: a
     spinner over the frame's top, shown only once the wait is long enough to notice. */
  body.loading #stage { min-height: 160px; }
  #loading { display: none; position: absolute; inset: 0 0 auto; height: 160px;
             place-items: center; pointer-events: none; }
  body.loading #loading { display: grid; }
  #loading::after { content: ""; width: 22px; height: 22px; box-sizing: border-box;
                    border: 2px solid var(--line); border-top-color: var(--muted);
                    border-radius: 50%;
                    animation: spin .8s linear infinite, appear .2s .3s backwards; }
  @keyframes spin { to { transform: rotate(1turn); } }
  @keyframes appear { from { opacity: 0; } }
  #frame { display: none; width: 100%; height: 60vh; border: 1px solid var(--line);
           border-radius: 12px; background: var(--card); }
  #error { display: none; max-width: var(--width); margin: 12px auto 0; padding: 8px 16px;
           box-sizing: border-box; background: #fde8e8; color: #9b1c1c; border-radius: 8px;
           font: 13px/1.4 ui-monospace, monospace; white-space: pre-wrap; }
  #log { display: none; margin: 0; padding: 8px; height: 100vh; overflow: auto;
         box-sizing: border-box; background: #111; color: #ddd;
         font: 11px/1.4 ui-monospace, monospace; white-space: pre-wrap; word-break: break-all; }
  body.log #log { display: block; position: sticky; top: 0; }
  /* For a screenshot: the screen alone. */
  body.shot #bar { display: none; }
  /* Inside another page: the screen alone, as tall as it is. */
  body.embed #bar { display: none; }
  body.embed #stage { margin: 0; padding: 0; }
  body.embed #frame { border: 0; border-radius: 0; background: transparent; }
  body.embed { background: transparent; }
  /* With the app's bar: the screen fills the window, or what a problem over it leaves, and
     scrolls inside its frame. */
  body.fill { overflow: hidden; }
  body.fill main { display: flex; flex-direction: column; height: 100vh; height: 100dvh; }
  body.fill #bar { display: none; }
  body.fill #error { width: 100%; }
  body.fill #stage { flex: 1; min-height: 0; max-width: none; margin: 0; padding: 0; }
  body.fill #frame { height: 100%; border: 0; border-radius: 0; }
</style>
</head>
<body class="loading">
<main>
  <nav id="bar"><span id="views"></span><span id="options"></span></nav>
  <pre id="error"></pre>
  <div id="stage">
    <div id="loading" role="status" aria-label="Loading the screen"></div>
    <iframe id="frame" sandbox="allow-scripts"></iframe>
  </div>
</main>
<pre id="log"></pre>
<script>
const query = new URLSearchParams(location.search);
const viewName = query.get("view");
const theme = query.get("theme") === "dark" ? "dark" : "light";
// As wide as a conversation in an assistant by default. `width=390` is a phone.
const width = query.get("width") || "768";
document.documentElement.style.setProperty("--width", /^\\d+$/.test(width) ? width + "px" : "none");
document.documentElement.classList.toggle("dark", theme === "dark");
if (query.has("log")) document.body.classList.add("log");
if (query.has("shot")) document.body.classList.add("shot");
if (query.has("embed")) document.body.classList.add("embed");
// The app's bar, which the renderer draws over the screen, on the app's own page.
const bar = /*BAR*/null;
if (bar) document.body.classList.add("fill");
// Inside another page, that page shows that a click on the screen works, at the top of its
// window: the frame is as tall as its screen, so a long one would scroll the screen's own bar
// out of sight.
const inPage = window.parent !== window;
/*DRIVER*/window.cliquetCalls = [];
window.cliquetLinks = [];  // the links a picture or a script followed
window.cliquetBusy = 0;
window.cliquetLast = Date.now();
const frame = document.getElementById("frame");
const errorEl = document.getElementById("error");
const logEl = document.getElementById("log");

function log(text) {
  logEl.append(text + "\\n");
  logEl.scrollTop = logEl.scrollHeight;
}
// Inside another page: tell it something, such as how tall the screen is.
function tellPage(message) {
  if (inPage) window.parent.postMessage(message, location.origin);
}
// Say how tall the screen is, so that the page around can make room: unless it fills the
// window.
function tellParent() {
  if (bar) return;
  const height = Math.ceil(document.getElementById("stage").getBoundingClientRect().bottom) + 1;
  tellPage({cliquet: "height", height});
}
function showError(text) {
  errorEl.textContent = text;
  errorEl.style.display = text ? "block" : "none";
  if (text) document.body.classList.remove("loading");
  window.cliquetError = text;  // read by `cliquet preview --screenshot`
  if (text) log("error: " + text);
  tellParent();
}
// A link to this page with some of its options changed. A null value removes the option.
function link(label, changes, on) {
  const next = new URLSearchParams(location.search);
  for (const [key, value] of Object.entries(changes)) {
    if (value === null) next.delete(key); else next.set(key, value);
  }
  const a = document.createElement("a");
  a.href = "?" + next;
  a.textContent = label;
  if (on) a.className = "on";
  return a;
}
async function rpc(method, params) {
  const response = await fetch("rpc", {
    method: "POST",
    headers: {"content-type": "application/json"},
    body: JSON.stringify({method, params}),
  });
  // An answer that isn't Cliquet's, such as a proxy's page while it restarts, is no JSON.
  const body = await response.json().catch(() => null);
  if (!response.ok || !body) {
    throw new Error(body?.error ??
                    `Cliquet didn't answer (${response.status}). Try again in a moment.`);
  }
  // It answers again: the problem shown is over. A picture or a script still reports it.
  if (errorEl.textContent && !query.has("shot")) showError("");
  return body;
}
function textOf(result) {
  return (result.content || []).map((c) => c.text || "").join("\\n");
}
// Only a web, mail or phone address opens. A `javascript:` one would run in this page.
const OPENS = /*PROTOCOLS*/[];
// Open a link from the screen in a new tab, with no way back to this page.
function openLink(url) {
  let address = null;
  try { address = new URL(url); } catch {}
  if (!address || !OPENS.includes(address.protocol)) {
    throw new Error(`the screen asked to open ${url}, but only a web, mail or phone address ` +
                    "opens. Link to an http, https, mailto or tel address.");
  }
  log("opening " + address.href);
  // A page for a picture or a script opens no tab: nobody would see it.
  if (query.has("shot")) window.cliquetLinks.push(address.href);
  else window.open(address.href, "_blank", "noopener,noreferrer");
  return {};
}
// The policy an MCP Apps host gives a page that names no domain: the renderer loads nothing.
function withCsp(html) {
  const policy = [
    "default-src 'none'",
    "script-src 'self' 'unsafe-inline'",
    "style-src 'self' 'unsafe-inline'",
    "connect-src 'self'",
    "img-src 'self' data:",
    "font-src 'self'",
    "frame-src 'none'",
    "object-src 'none'",
    "base-uri 'self'",
  ].join("; ");
  const meta = `<meta http-equiv="Content-Security-Policy" content="${policy}">`;
  return html.replace("<head>", "<head>" + meta);
}

// Tell the page around to open one of the bar's pages, or its dialog to connect an assistant:
// nothing else.
function opened({url, dialog}) {
  const links = [bar.links.page, bar.links.manage, bar.links.inbox,
                 ...Object.values(bar.links.roles || {})];
  if (typeof url === "string" && links.includes(url)) tellPage({cliquet: "open", url});
  else if (dialog === "connect") tellPage({cliquet: "open", dialog});
}

let tool, toolResult;
function send(message) {
  log("host -> view " + JSON.stringify(message).slice(0, 400));
  frame.contentWindow.postMessage(message, "*");
}
async function answer(message) {
  const {method, params} = message;
  if (method === "ui/initialize") {
    return {
      protocolVersion: params.protocolVersion,
      hostInfo: {name: "cliquet-preview", version: "0"},
      hostCapabilities: {serverTools: {}, serverResources: {}, logging: {}, openLinks: {},
                         cliquetShowsWork: inPage},
      hostContext: {theme, displayMode: "inline", availableDisplayModes: ["inline"],
                    toolInfo: {tool}},
    };
  }
  if (method === "tools/call") {
    window.cliquetBusy += 1;
    try {
      const result = await rpc("tools/call", params);
      // A screen calls the app through screen_call: kept as the call of the app it makes.
      const given = params.arguments || {};
      const screen = params.name === "/*SCREEN_CALL*/";
      const name = screen ? given.name : params.name;
      window.cliquetCalls.push({
        tool: name,
        arguments: (screen ? given.arguments : given) || {},
        error: result.isError ? textOf(result) : null,
        result: result.isError ? null : (result.structuredContent ?? textOf(result)),
      });
      // A refusal is the app's answer, shown by the screen itself: log it, it isn't an error.
      if (result.isError) log(`${name} refused: ${textOf(result)}`);
      return result;
    } finally {
      window.cliquetBusy -= 1;
      window.cliquetLast = Date.now();
    }
  }
  if (method === "resources/read") return await rpc("resources/read", params);
  if (method === "ui/request-display-mode") return {mode: "inline"};
  if (method === "ui/open-link") return openLink(params.url);
  if (method === "ui/update-model-context") {
    window.cliquetContext = params;  // what an assistant would be told the person sees
    // Told once each view is drawn, with the arguments it was laid out with: the page around
    // follows it in its address and its history, whose Back shows it again.
    const view = params?.structuredContent?.view;
    const given = params?.structuredContent?.arguments;
    if (bar && typeof view === "string") {
      tellPage({cliquet: "view", view, arguments: plainArguments(given) ?? {}});
    }
    return {};
  }
  if (method === "ui/message") return {};  // An assistant would act on it. The preview logs it.
  throw new Error("the preview doesn't handle " + method);
}
// The page around asks for one of the bar's views, with the arguments it was laid out with, as
// Back or Forward moved to its step: the renderer lays it out so. Arguments that aren't a plain
// JSON object of at most 10 KB drop the ask.
window.addEventListener("message", (event) => {
  if (!bar || !inPage || event.source !== window.parent) return;
  if (event.origin !== location.origin || event.data?.cliquet !== "show") return;
  const view = event.data.view;
  const args = plainArguments(event.data.arguments ?? {});
  if (args && bar.views.some((one) => one.name === view)) {
    const params = {view, arguments: args};
    send({jsonrpc: "2.0", method: "cliquet/notifications/show-view", params});
  }
});
// A copy of a view's arguments, as the page around sent them or is told them: a plain JSON
// object of at most 10 KB, or null.
function plainArguments(value) {
  if (typeof value !== "object" || value === null || Array.isArray(value)) return null;
  try {
    const text = JSON.stringify(value);
    return text.length <= 10240 ? JSON.parse(text) : null;
  } catch {
    return null;
  }
}
window.addEventListener("message", async (event) => {
  if (event.source !== frame.contentWindow) return;
  const message = event.data;
  if (!message || message.jsonrpc !== "2.0") return;
  log("view -> host " + JSON.stringify(message).slice(0, 400));
  if (message.method === "ui/notifications/initialized") {
    send({jsonrpc: "2.0", method: "ui/notifications/tool-input", params: {arguments: {}}});
    // The bar rides in the result's _meta, as in an assistant.
    const params = bar ? {...toolResult, _meta: {...toolResult._meta, "/*BAR_KEY*/": bar}}
                       : toolResult;
    send({jsonrpc: "2.0", method: "ui/notifications/tool-result", params});
  } else if (message.method === "cliquet/notifications/working") {
    tellPage({cliquet: "working", working: message.params?.working === true});
  } else if (message.method === "cliquet/notifications/open" && bar) {
    opened(message.params || {});
  } else if (message.method === "ui/notifications/size-changed") {
    if (!bar) frame.style.height = Math.max(message.params.height, 120) + "px";
    document.body.classList.remove("loading");  // the screen is drawn
    tellParent();
    window.cliquetDrawn = Date.now();  // a screenshot waits until the size settles
  } else if (message.method && message.id !== undefined) {
    try {
      send({jsonrpc: "2.0", id: message.id, result: await answer(message)});
    } catch (error) {
      showError(String(error));
      send({jsonrpc: "2.0", id: message.id, error: {code: -32603, message: String(error)}});
    }
  }
});

(async () => {
  try {
    const views = (await rpc("tools/list")).tools.filter((t) => t._meta?.ui?.resourceUri);
    const name = viewName || views[0]?.name;
    for (const view of views) {
      const here = view.name === name;
      const label = view.title || view.name;
      document.getElementById("views").append(link(label, {view: view.name}, here));
    }
    document.getElementById("options").append(
      link("Chat", {width: null}, width === "768"),
      link("Phone", {width: "390"}, width === "390"),
      link("Full", {width: "full"}, width === "full"),
      link(theme === "dark" ? "Light" : "Dark", {theme: theme === "dark" ? null : "dark"}),
      link("Log", {log: query.has("log") ? null : ""}, query.has("log")),
    );
    tool = views.find((t) => t.name === name);
    if (!tool) throw new Error(`there is no view ${name} for this role`);
    document.title = name + " - cliquet.dev preview";
    toolResult = await rpc("tools/call", {name, arguments: {}});
    if (toolResult.isError) throw new Error(textOf(toolResult));
    const page = (await rpc("resources/read", {uri: tool._meta.ui.resourceUri})).contents[0];
    log(`${name}: drawn by ${page.uri}, ${page.text.length} characters`);
    frame.style.display = "block";
    frame.srcdoc = withCsp(page.text);
  } catch (error) {
    showError(error.message || String(error));
  }
})();
</script>
</body>
</html>
"""
