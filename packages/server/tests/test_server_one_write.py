import contextlib
import gzip
import json
from typing import Any

import httpcore
import httpx
import pytest

from cliquet_server.executor import SandboxClient, SandboxConnection
from cliquet_server.executor.one_write import GATHERED, in_one_write

ANSWER = (
    b"HTTP/1.1 200 OK\r\ncontent-type: application/json\r\ncontent-length: 2\r\n"
    b"connection: close\r\n\r\n{}"
)
REFUSED = b"HTTP/1.1 413 Content Too Large\r\ncontent-length: 0\r\nconnection: close\r\n\r\n"
RETURNED: dict[str, Any] = {"returned": {"value": [1, 2]}}
STEP = {"step": 1, "answer": RETURNED}
STEP_PATH = b"/people/sam/executions/e1"


class Wire(httpcore.MockStream):
    """One connection, faked: it keeps each write, and gives `answer` to the first read."""

    def __init__(self, host: str, answer: bytes, broken: bool) -> None:
        super().__init__([answer])
        self.host = host
        self.writes: list[bytes] = []
        self._broken = broken

    def write(self, buffer: bytes, timeout: float | None = None) -> None:
        """Keep what is written, or fail as a connection the server closed. Nothing to write
        sends nothing, as httpcore's own connection does."""
        if self._broken:
            raise httpcore.WriteError("the server closed the connection")
        if buffer:
            self.writes.append(bytes(buffer))


PROXIES = ["HTTP_PROXY", "http_proxy", "HTTPS_PROXY", "https_proxy", "ALL_PROXY", "all_proxy"]


class Network:
    """Every TCP connection httpcore opens, faked, so that no test reaches the network, and
    none through a proxy this machine names."""

    def __init__(
        self, monkeypatch: pytest.MonkeyPatch, answer: bytes = ANSWER, broken: bool = False
    ) -> None:
        for name in PROXIES:
            monkeypatch.delenv(name, raising=False)
        self.wires: list[Wire] = []

        def connect(_: httpcore.SyncBackend, host: str, port: int, **kwargs: Any) -> Wire:
            wire = Wire(host, answer, broken)
            self.wires.append(wire)
            return wire

        monkeypatch.setattr(httpcore.SyncBackend, "connect_tcp", connect)

    def one(self) -> Wire:
        """The one connection opened."""
        (wire,) = self.wires
        return wire


def sent_step(write: bytes, path: bytes = STEP_PATH) -> None:
    """Check that `write` is a whole request, with its headers, for `path`, and its body."""
    head, body = write.split(b"\r\n\r\n", 1)
    assert head.startswith(b"POST " + path + b" HTTP/1.1\r\n")
    assert json.loads(gzip.decompress(body)) == STEP


def test_a_request_to_a_sandbox_leaves_in_one_write(monkeypatch: pytest.MonkeyPatch) -> None:
    network = Network(monkeypatch)
    with contextlib.closing(SandboxClient("https://sandbox.example", "a-token")) as client:
        assert client.answer_program("sam", "e1", 1, RETURNED, 10) == {}
    (write,) = network.one().writes
    sent_step(write)


def test_a_request_leaves_in_one_write_once_the_sandbox_moved(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    network = Network(monkeypatch)
    with contextlib.closing(SandboxConnection("http://one.example", "a-token")) as connection:
        connection.point_at("http://two.example", "another-token")
        SandboxClient(connection).answer_program("sam", "e1", 1, RETURNED, 10)
    wire = network.one()
    assert wire.host == "two.example"
    (write,) = wire.writes
    sent_step(write)


def test_a_transport_given_is_used_as_it_is(monkeypatch: pytest.MonkeyPatch) -> None:
    network = Network(monkeypatch)
    # httpcore's own way, which `in_one_write` is there for: the headers, then the body.
    transport = httpx.HTTPTransport()
    with contextlib.closing(SandboxClient("http://sandbox.example", transport=transport)) as client:
        client.answer_program("sam", "e1", 1, RETURNED, 10)
    head, body = network.one().writes
    sent_step(head + body)
    assert head.endswith(b"\r\n\r\n")


def test_the_proxy_the_environment_names_is_kept(monkeypatch: pytest.MonkeyPatch) -> None:
    network = Network(monkeypatch)
    for name in ("HTTP_PROXY", "http_proxy"):
        monkeypatch.setenv(name, "http://proxy.example:3128")
    for name in ("NO_PROXY", "no_proxy"):
        monkeypatch.delenv(name, raising=False)
    with contextlib.closing(SandboxClient("http://sandbox.example", "a-token")) as client:
        client.answer_program("sam", "e1", 1, RETURNED, 10)
    wire = network.one()
    assert wire.host == "proxy.example"
    (write,) = wire.writes
    sent_step(write, b"http://sandbox.example" + STEP_PATH)


def test_a_large_body_leaves_with_its_headers(monkeypatch: pytest.MonkeyPatch) -> None:
    network = Network(monkeypatch)
    body = bytes(range(256)) * (GATHERED // 256 + 20)
    with in_one_write(httpx.Client()) as client:
        assert client.post("http://sandbox.example/big", content=body).status_code == 200
    first, rest = network.one().writes
    assert len(first) == GATHERED and first.startswith(b"POST /big HTTP/1.1\r\n")
    assert (first + rest).split(b"\r\n\r\n", 1)[1] == body


@pytest.mark.parametrize("size", [2, GATHERED + 1])
def test_a_write_that_fails_leaves_the_answer_to_be_read(
    monkeypatch: pytest.MonkeyPatch, size: int
) -> None:
    # As httpcore does: a server may refuse a request, answer, and close before it is sent.
    Network(monkeypatch, answer=REFUSED, broken=True)
    with in_one_write(httpx.Client()) as client:
        response = client.post("http://sandbox.example/data", content=b"x" * size)
    assert response.status_code == 413
