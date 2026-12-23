"""Each request to a sandbox in one write, so that it takes one round trip.

httpcore writes a request's headers, then its body, in two writes. On the way to a Sprite,
something then often holds the body back for a round trip: a program's call, which makes two
requests, took twice as long as it should. `in_one_write` keeps httpx's own transports, those of
the proxies the environment names included, and gathers what each of their connections writes
until it reads the answer.

So a request is sent when httpcore starts to wait for its answer: in httpcore's traces, the time
to send it, and a write's timeout, fall under `receive_response_headers`, not `send_request_*`.
"""

import contextlib
import ssl
from typing import Any, cast

import httpcore
import httpx

GATHERED = 64 * 1024
"""The most bytes a connection holds back. A larger request leaves with its headers and the
first part of its body in one write, then the rest as it is: never its headers alone."""

MOVED = (
    "in_one_write found no network backend where httpx 0.28 keeps it: either the client has a "
    "transport httpx did not build, or this httpx keeps it elsewhere, and "
    "cliquet_server.executor.one_write needs updating for it"
)


def in_one_write(client: httpx.Client) -> httpx.Client:
    """Make each request of `client` leave in one write, up to `GATHERED` bytes, over TCP,
    through the transports httpx built for it, its proxies' included. Raises `RuntimeError`
    when it finds no network backend where httpx 0.28 keeps one, rather than send two writes
    again."""
    try:
        transports = [client._transport, *client._mounts.values()]
    except AttributeError:
        raise RuntimeError(MOVED) from None
    for transport in transports:
        if transport is None:
            continue  # a host the environment names to reach without its proxy
        # A pool, a proxy's too, is a `ConnectionPool`, which keeps its backend there.
        pool = getattr(transport, "_pool", None)
        backend = getattr(pool, "_network_backend", None)
        if not isinstance(pool, httpcore.ConnectionPool) or not isinstance(
            backend, httpcore.NetworkBackend
        ):
            raise RuntimeError(MOVED)
        pool._network_backend = _Gathering(backend)
    return client


class _Gathering(httpcore.NetworkBackend):
    """Opens TCP connections as `backend` does, each of which gathers its writes."""

    def __init__(self, backend: httpcore.NetworkBackend) -> None:
        self._backend = backend

    def connect_tcp(
        self,
        host: str,
        port: int,
        timeout: float | None = None,
        local_address: str | None = None,
        socket_options: Any = None,
    ) -> httpcore.NetworkStream:
        """A TCP connection that gathers its writes."""
        stream = self._backend.connect_tcp(
            host,
            port,
            timeout=timeout,
            local_address=local_address,
            socket_options=socket_options,
        )
        return _Gathered(stream)


class _Gathered(httpcore.NetworkStream):
    """A connection that holds what it is given to write until it reads, or holds `GATHERED`
    bytes, then writes it at once."""

    def __init__(self, stream: httpcore.NetworkStream) -> None:
        self._stream = stream
        self._held = bytearray()
        self._timeout: float | None = None

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        """Hold `buffer` back, or send it with what is held when that would make too much."""
        room = GATHERED - len(self._held)
        if len(buffer) <= room:
            self._held += buffer
            self._timeout = timeout
            return
        first = bytes(self._held) + buffer[:room]
        self._held.clear()
        self._stream.write(first, timeout)
        # httpcore's own stream sends a slice at a time: a view spares a copy of a large body.
        self._stream.write(cast(bytes, memoryview(buffer)[room:]), timeout)

    def read(self, max_bytes: int, timeout: float | None = None) -> bytes:
        """Send what is held, then read."""
        self._send()
        return self._stream.read(max_bytes, timeout)

    def close(self) -> None:
        """Close the connection: what is held is dropped."""
        self._stream.close()

    def start_tls(
        self,
        ssl_context: ssl.SSLContext,
        server_hostname: str | None = None,
        timeout: float | None = None,
    ) -> httpcore.NetworkStream:
        """Start TLS on the connection, whose writes are gathered still."""
        self._send()
        return _Gathered(self._stream.start_tls(ssl_context, server_hostname, timeout))

    def get_extra_info(self, info: str) -> Any:
        """What the connection says of itself, such as whether the server closed it."""
        return self._stream.get_extra_info(info)

    def _send(self) -> None:
        """Send what is held. A write that fails is left to the read after it to tell, as
        httpcore leaves it while it sends a request: the server may have answered already,
        as when it refuses a body too large, and closed the connection."""
        if not self._held:
            return
        held = bytes(self._held)
        self._held.clear()
        with contextlib.suppress(httpcore.WriteError):
            self._stream.write(held, self._timeout)
