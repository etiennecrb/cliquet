"""What `cliquet-server mcp`'s bridge does with a server of another build than its own: it
replaces an older one that an agent's `mcp` started, and uses any other as it is."""

import logging
import re
from collections.abc import Callable
from datetime import UTC, datetime
from typing import Any

import anyio
import pytest
from fastmcp.exceptions import ToolError

from cliquet_server import bridge
from cliquet_server.bridge import Server
from cliquet_server.build import Build

ADDRESS = "http://127.0.0.1:8800"
OWN = Build("0a0a0a0a0a0a", datetime(2026, 12, 2, 9, 0, tzinfo=UTC))
OLDER = Build("0b0b0b0b0b0b", datetime(2026, 11, 20, 9, 0, tzinfo=UTC))
NEWER = Build("0c0c0c0c0c0c", datetime(2026, 12, 4, 9, 0, tzinfo=UTC))


def answer(build: Build) -> dict[str, Any]:
    """What a server of `build` answers at /healthz."""
    return {
        "ok": True,
        "version": "0.0.1",
        "build": build.id,
        "built_at": build.built_at.isoformat(),
    }


class Machine:
    """The server on the bridge's port, as the bridge sees it: what it answers at /healthz,
    and what the bridge asked to start and stop."""

    def __init__(self, monkeypatch: pytest.MonkeyPatch, answers: dict[str, Any] | None) -> None:
        self.answers = answers
        self.started = 0
        self.stopped: list[str] = []
        # What `stop` says, as `serving._replacer` does: None once it stopped the server. With
        # `late`, the server doesn't stop in time.
        self.refusal: str | None = None
        self.late = False
        # The build of the server that answers once the bridge started one.
        self.starts = OWN
        monkeypatch.setattr(bridge, "this_build", lambda: OWN)
        monkeypatch.setattr(bridge, "health", lambda address: self.answers)

    def start(self) -> Callable[[], str | None]:
        """Start a server, of this command's build unless `starts` says another, which
        answers at once."""
        self.started += 1
        self.answers = answer(self.starts)
        return lambda: None

    def stop(self, build: str) -> str | None:
        """Stop the server, unless `refusal` says why not."""
        self.stopped.append(build)
        if self.late:
            raise TimeoutError("it didn't stop within 30 seconds")
        if self.refusal is None:
            self.answers = None
        return self.refusal

    def server(self) -> Server:
        """The bridge's server, which starts and stops servers here."""
        return Server(ADDRESS, 5, self.start, self.stop)


def said(caplog: pytest.LogCaptureFixture) -> list[tuple[int, str]]:
    """What the bridge said on stderr, at which level."""
    return [(record.levelno, record.getMessage()) for record in caplog.records]


@pytest.fixture(autouse=True)
def bridge_log(caplog: pytest.LogCaptureFixture) -> None:
    """Catch what the bridge says, from INFO up."""
    caplog.set_level(logging.INFO, logger="cliquet_server.bridge")


def test_a_server_of_the_same_build_is_used_as_it_is(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    machine = Machine(monkeypatch, answer(OWN))
    server = machine.server()
    anyio.run(server.ready)
    anyio.run(server.ready)
    assert (machine.started, machine.stopped, said(caplog)) == (0, [], [])


def test_an_older_server_that_an_agent_s_mcp_started_is_replaced(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    machine = Machine(monkeypatch, answer(OLDER))
    server = machine.server()
    anyio.run(server.ready)
    # Stopped, of the build that answered, then this command's started in its place.
    assert machine.stopped == [OLDER.id] and machine.started == 1
    assert machine.answers == answer(OWN)
    assert said(caplog) == [
        (
            logging.INFO,
            f"the server at {ADDRESS} runs build {OLDER.id}, older than this command's "
            f"{OWN.id}: it replaces it.",
        )
    ]
    # The next requests use it, and compare nothing again.
    anyio.run(server.ready)
    assert machine.stopped == [OLDER.id] and machine.started == 1


def test_a_newer_server_is_used_as_it_is(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    machine = Machine(monkeypatch, answer(NEWER))
    server = machine.server()
    anyio.run(server.ready)
    anyio.run(server.ready)
    assert (machine.started, machine.stopped) == (0, [])
    # Said once.
    assert said(caplog) == [
        (
            logging.WARNING,
            f"the server at {ADDRESS} runs build {NEWER.id}, newer than this command's "
            f"{OWN.id}: it uses that server.",
        )
    ]


@pytest.mark.parametrize(
    "refusal",
    [
        # One that `start` serves in a terminal, or `run`, or of another data folder.
        "/home/sam/.local/share/cliquet/server.pid doesn't say that cliquet-server mcp started it",
        "it can't be stopped: [Errno 1] Operation not permitted",
    ],
)
def test_an_older_server_that_doesn_t_stop_is_used_as_it_is(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture, refusal: str
) -> None:
    machine = Machine(monkeypatch, answer(OLDER))
    machine.refusal = refusal
    server = machine.server()
    anyio.run(server.ready)
    anyio.run(server.ready)
    # Asked once, and used.
    assert (machine.started, machine.stopped) == (0, [OLDER.id])
    assert said(caplog) == [
        (
            logging.WARNING,
            f"the server at {ADDRESS} runs build {OLDER.id}, older than this command's "
            f"{OWN.id}, and {refusal}: it uses that server all the same. To use {OWN.id}, "
            "stop that server, then reconnect your agent.",
        )
    ]


def test_a_server_from_before_builds_counts_as_older(monkeypatch: pytest.MonkeyPatch) -> None:
    machine = Machine(monkeypatch, {"ok": True, "version": "0.0.1"})
    anyio.run(machine.server().ready)
    # Its pid file, from before too, never says an agent's `mcp` started it.
    assert machine.stopped == [""]


def test_the_bridge_compares_again_each_time_a_server_answers_after_none_did(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    machine = Machine(monkeypatch, answer(OWN))
    server = machine.server()
    anyio.run(server.ready)
    # Another agent's older bridge, which found none, started its own.
    machine.answers = None
    anyio.run(server.ready)
    assert machine.started == 1
    machine.answers = answer(OLDER)
    anyio.run(server.ready)
    assert machine.stopped == [OLDER.id] and machine.started == 2
    # Or swapped one between two requests: another build answers.
    machine.answers = answer(OLDER)
    anyio.run(server.ready)
    assert machine.stopped == [OLDER.id, OLDER.id] and machine.started == 3


def test_a_server_asked_to_stop_is_never_used(monkeypatch: pytest.MonkeyPatch) -> None:
    machine = Machine(monkeypatch, answer(OLDER))
    machine.late = True
    server = machine.server()
    with pytest.raises(
        ToolError,
        match=rf"^The Cliquet server at {re.escape(ADDRESS)}, build {OLDER.id}, is older than "
        rf"this command's {OWN.id}, and it didn't stop within 30 seconds\. Reconnect",
    ):
        anyio.run(server.ready)
    # The next request asks again, and starts this command's once it stopped.
    machine.late = False
    anyio.run(server.ready)
    assert machine.stopped == [OLDER.id, OLDER.id] and machine.started == 1
    assert machine.answers == answer(OWN)


def test_the_bridge_replaces_a_server_at_most_once_a_request(
    monkeypatch: pytest.MonkeyPatch, caplog: pytest.LogCaptureFixture
) -> None:
    machine = Machine(monkeypatch, answer(OLDER))
    # Another agent's older bridge, which found none, started its own first.
    machine.starts = OLDER
    server = machine.server()
    anyio.run(server.ready)
    assert machine.stopped == [OLDER.id] and machine.started == 1
    # The next request replaces it again, as an agent's `mcp` started it too.
    machine.starts = OWN
    anyio.run(server.ready)
    assert machine.stopped == [OLDER.id, OLDER.id] and machine.started == 2
    assert machine.answers == answer(OWN)
    assert all(level == logging.INFO for level, _ in said(caplog))
