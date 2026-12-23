"""The ASGI middleware around the server's routes: the headers every answer has, the log of a page
that crashes, the names a local server answers to, and how large a request's body may be.
"""

import logging
from collections.abc import Collection, Mapping
from urllib.parse import urlsplit

from starlette.datastructures import Headers, MutableHeaders
from starlette.requests import ClientDisconnect
from starlette.responses import JSONResponse, PlainTextResponse
from starlette.routing import compile_path
from starlette.types import ASGIApp, Message, Receive, Scope, Send

from cliquet.limits import MAX_BODY
from cliquet_server.endpoints import rpc_error
from cliquet_server.settings import LOCAL_NAMES
from cliquet_server.web import TOO_LARGE
from cliquet_server.web.common import content_length

logger = logging.getLogger(__name__)

# Sent on every response that doesn't set its own: no sniffing, no framing by another site,
# no address sent to another site, and no page in a search engine's results, since the
# console and the apps are private, and the website says what Cliquet is.
SECURITY_HEADERS = {
    "X-Content-Type-Options": "nosniff",
    "Content-Security-Policy": "frame-ancestors 'self'",
    "X-Frame-Options": "SAMEORIGIN",
    "Referrer-Policy": "same-origin",
    "X-Robots-Tag": "noindex",
}


class SecurityHeaders:
    """ASGI middleware that adds `SECURITY_HEADERS` to each response missing them."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, and add the headers as the response starts."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return

        async def send_with_headers(message: Message) -> None:
            if message["type"] == "http.response.start":
                headers = MutableHeaders(scope=message)
                for name, value in SECURITY_HEADERS.items():
                    if name not in headers:
                        headers[name] = value
            await send(message)

        await self.app(scope, receive, send_with_headers)


class LoggedPageCrashes:
    """ASGI middleware that logs a request the server failed on as unexpected, with its
    traceback, and answers 500, as a page that crashes says nothing more."""

    def __init__(self, app: ASGIApp) -> None:
        self.app = app

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass the request on, and log what it raised, if anything."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        started = False

        async def sending(message: Message) -> None:
            nonlocal started
            started = started or message["type"] == "http.response.start"
            await send(message)

        try:
            await self.app(scope, receive, sending)
        except ClientDisconnect:
            raise  # the person went away: not a failure of the server's
        except Exception:
            logger.exception("unexpected: %s %s failed", scope["method"], scope["path"])
            if started:
                # Too late for a 500: the connection is cut, as before.
                raise
            await PlainTextResponse("Internal Server Error", status_code=500)(scope, receive, send)


class LocalHosts:
    """ASGI middleware, for a server that listens only on this machine, that refuses a request
    whose Host header names another one: else a page elsewhere could reach the server through
    a name of its own pointed at 127.0.0.1, as DNS rebinding does. The base address's name is
    taken too, for a proxy on this machine that keeps it."""

    def __init__(self, app: ASGIApp, base_url: str) -> None:
        self.app = app
        self.base_url = base_url
        self.names = LOCAL_NAMES | {urlsplit(base_url).hostname or "localhost"}

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass on a request for a local name, and answer 421 to the others."""
        if scope["type"] == "http" and _host_name(scope) not in self.names:
            refusal = f"This Cliquet server answers only on this machine, at {self.base_url}."
            await PlainTextResponse(refusal, status_code=421)(scope, receive, send)
            return
        await self.app(scope, receive, send)


def _host_name(scope: Scope) -> str | None:
    """The name the request's Host header gives, in lower case, without its port."""
    try:
        return urlsplit(f"//{Headers(scope=scope).get('host', '')}").hostname
    except ValueError:
        return None


# An app's address, for an agent that runs on its own: it refuses with JSON-RPC errors.
APP_ADDRESS = "/apps/{login}/{app}/mcp"
_AT_APP_ADDRESS = compile_path(APP_ADDRESS)[0]


class BodyLimit:
    """ASGI middleware that refuses a request body over its route's limit, before a route
    reads it: `MAX_BODY`, or the one `limits` gives its path.

    A route in `own_refusals` gets a request whose stated length is over its limit, so that
    it answers with its own page: with no body, and `scope[TOO_LARGE]` set.

    A body that states no length is read here, to count it, so it is held in memory: it is
    at most `MAX_BODY` on every route.
    """

    def __init__(
        self,
        app: ASGIApp,
        limits: Mapping[str, int] | None = None,
        own_refusals: Collection[str] = (),
    ) -> None:
        self.app = app
        self.limits = [
            (compile_path(path)[0], limit, path in own_refusals)
            for path, limit in (limits or {}).items()
        ]

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Pass on a request whose body is within the limit, and answer 413 to the others."""
        if scope["type"] != "http":
            await self.app(scope, receive, send)
            return
        path = scope["path"]
        limit, own = next(
            ((most, own) for route, most, own in self.limits if route.match(path)),
            (MAX_BODY, False),
        )
        try:
            length = content_length(Headers(scope=scope))
        except ValueError:
            await _too_large(scope, receive, send, limit)
            return
        if length is not None:
            # The HTTP server hands on no more than the length says.
            if length <= limit:
                await self.app(scope, receive, send)
            elif own:
                await self.app({**scope, TOO_LARGE: True}, _no_body(), send)
            else:
                await _too_large(scope, receive, send, limit)
            return
        # A body sent in chunks has no length: read it here, up to the limit, then hand it on.
        messages: list[Message] = []
        size = 0
        while True:
            message = await receive()
            messages.append(message)
            if message["type"] != "http.request":
                break
            size += len(message.get("body", b""))
            if size > MAX_BODY:
                await _too_large(scope, receive, send, MAX_BODY)
                return
            if not message.get("more_body", False):
                break

        async def replay() -> Message:
            return messages.pop(0) if messages else await receive()

        await self.app(scope, replay, send)


def _no_body() -> Receive:
    """What a route reads of a body it was not handed: an empty one, then the client gone."""
    messages: list[Message] = [{"type": "http.request", "body": b"", "more_body": False}]

    async def receive() -> Message:
        return messages.pop() if messages else {"type": "http.disconnect"}

    return receive


async def _too_large(scope: Scope, receive: Receive, send: Send, limit: int) -> None:
    error = f"a request's body is at most {limit:,} bytes"
    if _AT_APP_ADDRESS.match(scope["path"]):
        answer = rpc_error(413, error)
    else:
        answer = JSONResponse({"error": error}, status_code=413)
    await answer(scope, receive, send)
