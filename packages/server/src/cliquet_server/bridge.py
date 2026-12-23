"""`cliquet-server mcp`: a local stdio MCP server that passes every request on to the
person's own endpoint of a Cliquet server on this machine, signed in under the development
login."""

import logging
import time
from collections.abc import Callable
from datetime import datetime
from typing import Any

import anyio
import httpx
import mcp_types as mt
from fastmcp.client.transports import StreamableHttpTransport
from fastmcp.exceptions import ToolError
from fastmcp.server import create_proxy
from fastmcp.server.middleware import CallNext, Middleware, MiddlewareContext
from fastmcp.server.providers.proxy import FastMCPProxy

from cliquet_server.addresses import DEV_TOKEN, me_address
from cliquet_server.build import Build, this_build
from cliquet_server.builder.server import INSTRUCTIONS as BUILDER_INSTRUCTIONS
from cliquet_server.me import INSTRUCTIONS as ME_INSTRUCTIONS
from cliquet_server.me import LIST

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
    it stopped, if it did, and waits up to `wait` seconds for it.

    Each time a server answers with another build than the last one that did, or after none
    did, it compares that build with this command's. It replaces an older server with its own
    once `stop`, given the server's build, returns None, as it does once that server is gone;
    otherwise it says why it uses it all the same. `stop` raises TimeoutError when the server
    it asked to stop doesn't, which the request then fails with."""

    def __init__(
        self,
        address: str,
        wait: float,
        start: Callable[[], Callable[[], str | None]] | None = None,
        stop: Callable[[str], str | None] | None = None,
    ) -> None:
        self.address = address
        self.wait = wait
        self._start = start
        self._stop = stop
        # While the bridge waits for a server it started: why it stopped, and until when.
        self._failed: Callable[[], str | None] | None = None
        self._deadline: float | None = None
        # The build of the server that answered last, once compared: None while none answers.
        self._compared: str | None = None
        self._lock = anyio.Lock()

    def start(self) -> None:
        """Start the server in the background, and wait for it from now on."""
        self._failed = self._start() if self._start is not None else None
        self._deadline = time.monotonic() + self.wait

    async def ready(self) -> None:
        """Return once the server answers, after starting it if it doesn't, or in place of an
        older one, or raise ToolError saying why it doesn't."""
        async with self._lock:
            found = await self._answering()
            if answered_build(found) != self._compared and await self._compare(found, replace=True):
                # At most once a request: whatever answers now is only compared.
                await self._compare(await self._answering(), replace=False)

    async def _answering(self) -> dict[str, Any]:
        """What the server answers at /healthz, once it answers, after starting it if it
        doesn't, or raise ToolError saying why it doesn't."""
        try:
            while (found := await anyio.to_thread.run_sync(health, self.address)) is None:
                self._compared = None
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
            # Once it answers, or failed to: the next request that finds it gone starts it
            # again.
            self._failed = self._deadline = None
        return found

    async def _compare(self, found: dict[str, Any], *, replace: bool) -> bool:
        """Compare the server's build with this command's, and say on stderr when they differ.
        With `replace`, stop an older server that `stop` may stop: whether it is gone. Without,
        an older server is compared again at the next request."""
        theirs, own = answered_build(found), this_build()
        self._compared = theirs
        if theirs == own.id:
            return False
        said = f"the server at {self.address} runs build {theirs or 'with no id'}"
        if not _older(found, own):
            _log.warning("%s, newer than this command's %s: it uses that server.", said, own.id)
            return False
        if not replace:
            # Another agent's older bridge started it as this one replaced the one before.
            self._compared = None
            return False
        if self._stop is None:
            why = "this command doesn't stop servers"
        else:
            try:
                why = await anyio.to_thread.run_sync(self._stop, theirs)
            except TimeoutError as error:
                # Asked to stop, it isn't used: the next request compares again.
                self._compared = None
                raise ToolError(
                    f"The Cliquet server at {self.address}, build {theirs}, is older than this "
                    f"command's {own.id}, and {error}. Reconnect to Cliquet, such as with /mcp "
                    "in Claude Code, to try again."
                ) from error
        if why is not None:
            _log.warning(
                "%s, older than this command's %s, and %s: it uses that server all the same. "
                "To use %s, stop that server, then reconnect your agent.",
                said,
                own.id,
                why,
                own.id,
            )
            return False
        _log.info("%s, older than this command's %s: it replaces it.", said, own.id)
        return True


def answered_build(found: dict[str, Any]) -> str:
    """The build a server's /healthz names: empty for a server from before builds had ids."""
    return str(found.get("build") or "")


def _older(found: dict[str, Any], than: Build) -> bool:
    """Whether a server's /healthz says its code was written before `than`'s, or says nothing
    of it, as a server from before builds had ids."""
    try:
        return datetime.fromisoformat(found["built_at"]) < than.built_at
    except KeyError, TypeError, ValueError:
        return True


# How the agent finds the console, after the server's instructions, in words true of every
# server: the bridge answers before the server does, and only the server knows whether it has
# a console.
CONSOLE = (
    f"When the person asks where their apps are, call {LIST}: on a server with web pages, it "
    "gives the address of Cliquet's console, where they see and manage them."
)


class Bridged(Middleware):
    """Hold each request but the bridge's own until the server answers, answer a ping at once,
    and tell the agent how to find the console, after the server's instructions."""

    def __init__(self, server: Server) -> None:
        self.server = server

    def _instructed(self, given: str | None) -> str:
        """The server's instructions, or this install's when it doesn't answer yet, then how
        to find the console."""
        given = given or f"{ME_INSTRUCTIONS}\n\n{BUILDER_INSTRUCTIONS}"
        return f"{given}\n\n{CONSOLE}"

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


def bridge(server: Server) -> FastMCPProxy:
    """The stdio server that passes each request on to the person's own endpoint, with the
    development token."""
    transport = StreamableHttpTransport(
        me_address(server.address), headers={"Authorization": f"Bearer {DEV_TOKEN}"}
    )
    return create_proxy(transport, name="cliquet", middleware=[Bridged(server)])
