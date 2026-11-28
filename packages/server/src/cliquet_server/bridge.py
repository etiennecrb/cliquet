"""`cliquet-server mcp`: a local stdio MCP server that passes every request on to the
person's own endpoint of a Cliquet server on this machine, signed in under the development
login."""

import logging
import time
from collections.abc import Callable
from typing import Any

import anyio
import httpx
import mcp_types as mt
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers.proxy import FastMCPProxy

from cliquet_server import __version__
from cliquet_server.app_auth import DEV_TOKEN, me_address
from cliquet_server.builder.server import INSTRUCTIONS as BUILDER_INSTRUCTIONS
from cliquet_server.me import INSTRUCTIONS as ME_INSTRUCTIONS

_log = logging.getLogger(__name__)

# The requests the bridge answers at once: the server's instructions are its own until the
# server answers.
_OWN = frozenset(("initialize", "server/discover"))


def health(address: str) -> dict[str, Any] | None:
    """What the server at `address` answers at /healthz, or None when nothing answers there
    as a Cliquet server does."""
    try:
        answer = httpx.get(f"{address}/healthz", timeout=2, trust_env=False)
        body = answer.json()
    except httpx.HTTPError, ValueError:
        return None
    return body if isinstance(body, dict) and "version" in body else None


class Server:
    """The server the bridge passes requests on to. Before each request, it checks that the
    server answers: when it doesn't, it starts it with `start`, which returns what says why
    it stopped, if it did, and waits up to `wait` seconds for it. It says once when the
    server's version isn't this install's."""

    def __init__(
        self,
        address: str,
        wait: float,
        start: Callable[[], Callable[[], str | None]] | None = None,
    ) -> None:
        self.address = address
        self.wait = wait
        self._start = start
        # While the bridge waits for a server it started: why it stopped, and until when.
        self._failed: Callable[[], str | None] | None = None
        self._deadline: float | None = None
        self._warned = False
        self._lock = anyio.Lock()

    def start(self) -> None:
        """Start the server in the background, and wait for it from now on."""
        self._failed = self._start() if self._start is not None else None
        self._deadline = time.monotonic() + self.wait

    async def ready(self) -> None:
        """Return once the server answers, after starting it if it doesn't, or raise ToolError
        saying why it doesn't."""
        async with self._lock:
            try:
                while (found := await anyio.to_thread.run_sync(health, self.address)) is None:
                    if self._deadline is None:
                        self.start()
                    elif self._failed is not None and (why := self._failed()) is not None:
                        raise ToolError(why)
                    elif time.monotonic() > self._deadline:
                        raise ToolError(
                            f"The Cliquet server at {self.address} didn't answer in time. "
                            "Reconnect to Cliquet, such as with /mcp in Claude Code, to try again."
                        )
                    else:
                        await anyio.sleep(0.2)
            finally:
                # Once it answers, or failed to: the next request that finds it gone starts
                # it again.
                self._failed = self._deadline = None
            if not self._warned:
                self._warned = True
                _warn_about_version(self.address, found)


def _warn_about_version(address: str, found: dict[str, Any]) -> None:
    """Say on stderr when the server is of another version than this command."""
    version = found.get("version")
    if version != __version__:
        _log.warning(
            "the server at %s is version %s, and this command %s: it uses that server all the "
            "same. To use %s, run cliquet-server stop, then reconnect your agent.",
            address,
            version,
            __version__,
            __version__,
        )


class Bridged(Middleware):
    """Hold each request but the bridge's own until the server answers, answer a ping at once,
    and tell the agent where the console is, after the server's instructions."""

    def __init__(self, server: Server, console: str) -> None:
        self.server = server
        self.console = (
            f"The person sees and manages their apps in Cliquet's console, at {console}: give "
            "them that address when they ask where their apps are."
        )

    def _instructed(self, given: str | None) -> str:
        """The server's instructions, or this install's when it doesn't answer yet, then where
        the console is."""
        given = given or f"{ME_INSTRUCTIONS}\n\n{BUILDER_INSTRUCTIONS}"
        return f"{given}\n\n{self.console}"

    async def on_request(
        self,
        context: MiddlewareContext[mt.Request[Any, Any]],
        call_next: CallNext[mt.Request[Any, Any], Any],
    ) -> Any:
        """Pass the request on once the server answers. A ping is the bridge's own: the
        proxy would pass it on to the server."""
        if context.method == "ping":
            return mt.EmptyResult()
        if context.method not in _OWN:
            await self.server.ready()
        return await call_next(context)

    async def on_initialize(
        self,
        context: MiddlewareContext[mt.InitializeRequest],
        call_next: CallNext[mt.InitializeRequest, mt.InitializeResult | None],
    ) -> mt.InitializeResult | None:
        """The answer to a client that opens a session, as before 2026-07-28."""
        result = await call_next(context)
        if result is None:
            return None
        return result.model_copy(update={"instructions": self._instructed(result.instructions)})

    async def on_discover(
        self,
        context: MiddlewareContext[mt.DiscoverRequest],
        call_next: CallNext[mt.DiscoverRequest, mt.DiscoverResult | dict[str, Any]],
    ) -> mt.DiscoverResult | dict[str, Any]:
        """The answer to a client that asks what the server is, from 2026-07-28."""
        result = await call_next(context)
        if not isinstance(result, mt.DiscoverResult):
            return result
        return result.model_copy(update={"instructions": self._instructed(result.instructions)})


def bridge(server: Server, console: str) -> FastMCPProxy:
    """The stdio server that passes each request on to the person's own endpoint, with the
    development token."""
    transport = StreamableHttpTransport(
        me_address(server.address), headers={"Authorization": f"Bearer {DEV_TOKEN}"}
    )
    return create_proxy(transport, name="cliquet", middleware=[Bridged(server, console)])
