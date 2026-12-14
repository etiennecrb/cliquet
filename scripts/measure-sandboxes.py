"""Measure what a few people cost on one machine with the Docker executor: memory, disk and
waits, for the self-hosting docs.

It starts a Cliquet server from this checkout, as a process of its own, with
CLIQUET_EXECUTOR=docker and CLIQUET_AUTH=embed on 127.0.0.1, and its data in a temporary folder.
Before the server starts, `cliquet-server import` publishes the meeting-rooms example for sam,
which sets up sam's container. Then the embed API makes four people, whose calls go to /me/mcp:
sam, who builds, and alex, robin and noor, members of the app who only send programs.

1. Each member's first program sets up their own container, one at a time.
2. All four send a program of 300 calls at once: each runs in its sender's container, and each
   call in sam's, where the app's code runs.
3. sam shows a view, then takes a screenshot of it with the builder.
4. Two containers are stopped, and a program wakes each: robin's own, and sam's, through alex's.

Docker's Engine API gives the image's size, each container's memory, as `docker stats` counts
it, and its volumes' sizes, and /proc the server's memory. The script prints markdown tables,
and appends them to $GITHUB_STEP_SUMMARY when it is set. The `Integration: Docker` workflow runs
it. On Linux, with Docker and the sandbox image:

    docker build -f docker/sandbox.Dockerfile -t cliquet-sandbox:latest .
    uv run python scripts/measure-sandboxes.py

`--executor local` checks the script on a machine without Docker. It measures no container,
wakes none, and runs step 2's programs one after another, since its one sandbox runs only a
few at once. What the run makes in Docker is named with a prefix of its own,
`cliquet-measure-<random>-`, and removed at the end, even when it fails.
"""

import argparse
import contextlib
import io
import json
import os
import re
import secrets
import shutil
import signal
import socket
import subprocess
import sys
import tempfile
import threading
import time
import traceback
from collections.abc import AsyncGenerator, Generator, Sequence
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from types import FrameType
from typing import Any

import anyio
import httpx
import httpx2
import mcp_types as types
from mcp import Client
from mcp.client._transport import TransportStreams
from mcp.client.streamable_http import streamable_http_client

from cliquet_server.access_tools import SHARE_APP
from cliquet_server.apps import SETTING_UP_TOLD
from cliquet_server.builder.server import APP_STARTING, SANDBOX_STARTING
from cliquet_server.me import ACCEPT, RUN, SHOW
from cliquet_server.settings import DEFAULT_SANDBOX_IMAGE, DEFAULT_SANDBOX_MEMORY_MB

ROOT = Path(__file__).resolve().parents[1]
EXAMPLE = ROOT / "packages/server/src/cliquet_server/builder/examples/meeting-rooms"
APP = EXAMPLE.name
OWNER, OWNER_ROLE = "sam", "admin"
MEMBERS, MEMBER_ROLE = ("alex", "robin", "noor"), "member"
VIEW = "week"
BUILD_APP = "build_app"
# A program's first call: one query.
FIRST = "len(app.rooms())"
# A program busy for a few seconds: 300 calls, under a program's 1,000.
BUSY = (
    "seen = 0\n"
    "for _ in range(100):\n"
    "    seen += len(app.rooms()) + len(app.bookings()) + len(app.closing_days())\n"
    "seen"
)
SCREENSHOT = f"builder.screenshot(view={VIEW!r}, role={OWNER_ROLE!r})"
# What Cliquet answers when a sandbox or an app is still starting: make the same call again.
AGAIN = "again in a minute"
# The server, run from this checkout as `cliquet-server`, in this process's Python.
CLI = "import sys; from cliquet_server.cli import main; sys.exit(main())"
# How long the server has to answer /healthz, one tool call to answer, one step to be answered
# while Cliquet says to call again, and the server or a container to stop.
START_WAIT = 120.0
CALL_WAIT = 300.0
STEP_WAIT = 300.0
STOP_WAIT = 30.0
# How often the sampler reads memory while a step runs, in seconds.
SAMPLE_EVERY = 0.2
MIB = 2**20


class Failed(Exception):
    """A step of the measure failed: the message says which, and why."""


class Clock:
    """The run's budget: every wait ends by its deadline, and none starts past it."""

    def __init__(self, seconds: float) -> None:
        self.seconds = seconds
        self.deadline = time.monotonic() + seconds

    def left(self, cap: float | None = None, what: str = "") -> float:
        """The seconds left, at most `cap`: `Failed`, naming `what` waited, once there are
        none."""
        left = self.deadline - time.monotonic()
        if left <= 0:
            during = f", during {what}" if what else ""
            raise Failed(f"the run took its whole budget of {self.seconds:.0f} s{during}")
        return left if cap is None else min(cap, left)


@dataclass
class Person:
    """One person of the run, and what was measured of their container."""

    login: str
    role: str
    does: str
    builds: bool = False
    token: str = ""
    container: str = ""
    first_call: str = "—"
    after_setup: int | None = None
    busy: int | None = None
    screenshot: int | None = None
    at_end: int | None = None
    peak: int | None = None
    kinds: dict[str, int] = field(default_factory=dict)
    volumes: dict[str, int | None] = field(default_factory=dict)

    @property
    def email(self) -> str:
        """Their made-up email."""
        return f"{self.login}@example.com"


@dataclass
class Report:
    """What the run measured, written as markdown tables even when the run stopped early."""

    executor: str
    prefix: str
    machine: str = ""
    people: list[Person] = field(default_factory=list)
    disk: list[tuple[str, str]] = field(default_factory=list)
    server: list[tuple[str, str]] = field(default_factory=list)
    steps: list[tuple[str, str]] = field(default_factory=list)
    wakes: list[tuple[str, str, str, str, str]] = field(default_factory=list)
    problems: list[str] = field(default_factory=list)
    failed: bool = False

    def problem(self, text: str, *, fails: bool = True) -> None:
        """Say what went wrong, above the tables: the run fails unless not `fails`."""
        self.problems.append(text)
        self.failed = self.failed or fails

    def markdown(self) -> str:
        """The report's tables."""
        docker = self.executor == "docker"
        none = "—" if docker else "n/a"
        lines = [f"## What a few people cost, with the {self.executor} executor", ""]
        if self.machine:
            lines += [self.machine, ""]
        if self.problems:
            lines += ["**Problems:**", ""]
            lines += [f"- {problem}" for problem in self.problems]
            lines += [""]
        lines += _table(["What", "Size"], self.disk)
        rows = [
            (
                person.login,
                person.does,
                person.first_call,
                _mib(person.after_setup, none),
                _mib(person.busy, none),
                _mib(person.screenshot, none),
                _mib(person.at_end, none),
                _mib(person.peak, none),
            )
            for person in self.people
        ]
        headers = [
            "Person",
            "Does",
            "First call → answer",
            "Memory after setup",
            "Four programs at once (max)",
            "Screenshot (max)",
            "After every step",
            "Peak since its start (cgroup, with cache)",
        ]
        lines += _table(headers, rows)
        kinds = [
            (
                person.login,
                *(_mib(person.kinds.get(kind), none) for kind in ("anon", "file", "shmem")),
            )
            for person in self.people
        ]
        if docker:
            lines += _table(["Container", "anon", "file", "shmem (/tmp)"], kinds)
        lines += _table(["The server's process", "RSS"], self.server)
        lines += _table(["Step", "Time"], self.steps)
        headers = ["Container stopped", "Stop took", "Next call", "Next call → answer", "Log"]
        lines += _table(headers, self.wakes)
        return "\n".join(lines)


def _table(headers: list[str], rows: Sequence[tuple[str, ...]]) -> list[str]:
    """A markdown table, with a blank line after it: nothing when it has no row."""
    if not rows:
        return []
    lines = ["| " + " | ".join(headers) + " |", "|" + " --- |" * len(headers)]
    lines += ["| " + " | ".join(row) + " |" for row in rows]
    return [*lines, ""]


def _mib(size: int | None, none: str = "—") -> str:
    """A size in MiB, or `none` when it wasn't measured."""
    return none if size is None else f"{size / MIB:,.1f} MiB"


def _size(size: int | None) -> str:
    """A size in MiB, or GiB from 1 GiB on."""
    if size is None or size < 0:
        return "—"
    return f"{size / 2**30:,.2f} GiB" if size >= 2**30 else _mib(size)


def _seconds(seconds: float) -> str:
    """A duration, to a tenth of a second."""
    return f"{seconds:,.1f} s"


class Engine:
    """The few calls of Docker's Engine API the measure makes, over the daemon's unix socket."""

    def __init__(self, socket_path: str) -> None:
        # Not through a proxy the environment names: the daemon is on this machine.
        self._client = httpx.Client(
            base_url="http://docker",
            transport=httpx.HTTPTransport(uds=socket_path),
            timeout=httpx.Timeout(60.0, connect=5.0),
            trust_env=False,
        )
        self._lock = threading.Lock()

    def get(self, path: str, **params: str) -> Any:
        """Docker's answer, as JSON, or None for something that isn't there."""
        with self._lock:
            response = self._client.get(path, params=params)
        if response.status_code == 404:
            return None
        response.raise_for_status()
        return response.json()

    def stop(self, name: str) -> None:
        """Stop the container, as the server does after its idle time."""
        with self._lock:
            response = self._client.post(f"/containers/{name}/stop", params={"t": "10"})
        if response.status_code not in (204, 304):
            response.raise_for_status()

    def remove(self, kind: str, name: str) -> None:
        """Remove a container, with force, or a volume: one that isn't there is fine."""
        path = f"/containers/{name}" if kind == "container" else f"/volumes/{name}"
        params = {"force": "1"} if kind == "container" else {}
        with self._lock:
            response = self._client.delete(path, params=params)
        if response.status_code not in (204, 404):
            response.raise_for_status()

    def named(self, prefix: str) -> tuple[list[str], list[str]]:
        """The containers, running or not, and the volumes whose names start with `prefix`."""
        filters = json.dumps({"name": [prefix]})
        listed = self.get("/containers/json", all="1", filters=filters) or []
        containers = [
            name.lstrip("/")
            for one in listed
            for name in one.get("Names") or []
            if name.lstrip("/").startswith(prefix)
        ]
        found = (self.get("/volumes", filters=filters) or {}).get("Volumes") or []
        volumes = [one["Name"] for one in found if str(one.get("Name", "")).startswith(prefix)]
        return containers, volumes

    def close(self) -> None:
        """Close the connection."""
        self._client.close()


def used_memory(stats: dict[str, Any] | None) -> int | None:
    """A container's memory as `docker stats` counts it: its usage, less the inactive file
    cache. None for a container that doesn't run."""
    memory = (stats or {}).get("memory_stats") or {}
    usage = memory.get("usage")
    if not isinstance(usage, int):
        return None
    detail = memory.get("stats") or {}
    # cgroup v1 names it total_inactive_file, v2 inactive_file.
    cache = detail.get("total_inactive_file", detail.get("inactive_file", 0))
    return usage - cache if isinstance(cache, int) and cache < usage else usage


# A read of a container's stats that doesn't wait for a second sample: Docker 20.10 and later.
ONE_SHOT = {"one-shot": "true"}


class Probe:
    """Reads the memory of the server's process, and of each container through Docker."""

    def __init__(self, engine: Engine | None, pid: int | None = None) -> None:
        self.engine = engine
        self.pid = pid
        self.shown = False

    def stats(self, container: str) -> dict[str, Any] | None:
        """The container's stats, read once, or None without Docker or a container."""
        if self.engine is None or not container:
            return None
        path = f"/containers/{container}/stats"
        try:
            stats = self.engine.get(path, stream="false", **ONE_SHOT)
        except httpx.HTTPError as error:
            print(f"{container}'s stats weren't read: {error}")
            return None
        if stats is not None and not self.shown:
            # Once, as Docker gave it, to check what the tables read from it.
            self.shown = True
            print(f"Docker's memory_stats of {container}:")
            print(json.dumps(stats.get("memory_stats"), indent=2))
        return stats

    def container(self, name: str) -> int | None:
        """The container's memory now."""
        return used_memory(self.stats(name))

    def kinds(self, name: str) -> dict[str, int]:
        """The container's memory by kind: anon, file and shmem, which holds its /tmp."""
        detail = ((self.stats(name) or {}).get("memory_stats") or {}).get("stats") or {}
        return {kind: detail[kind] for kind in ("anon", "file", "shmem") if kind in detail}

    def peak(self, name: str) -> int | None:
        """The most memory the container's cgroup held since it started, page cache included:
        cgroup v2's memory.peak, when this machine lets it be read."""
        if self.engine is None or not name:
            return None
        try:
            found = self.engine.get(f"/containers/{name}/json") or {}
            pid = (found.get("State") or {}).get("Pid")
            lines = Path(f"/proc/{pid}/cgroup").read_text().splitlines()
            (path,) = [line[3:] for line in lines if line.startswith("0::")]
            return int(Path(f"/sys/fs/cgroup{path}/memory.peak").read_text())
        except (httpx.HTTPError, OSError, ValueError) as error:
            print(f"{name}'s cgroup peak wasn't read: {error}")
            return None

    def server(self, field_name: str = "VmRSS") -> int | None:
        """The server process's resident memory, or its peak with VmHWM."""
        if self.pid is None:
            return None
        try:
            status = Path(f"/proc/{self.pid}/status").read_text()
        except OSError:
            return None
        found = re.search(rf"^{field_name}:\s+(\d+) kB", status, re.M)
        return int(found.group(1)) * 1024 if found else None


class Sampler:
    """The most memory each container and the server used while a block ran, read in a thread
    every `SAMPLE_EVERY` seconds."""

    def __init__(self, probe: Probe, containers: list[str]) -> None:
        self.probe = probe
        self.containers = [name for name in containers if name]
        self.peaks: dict[str, int] = {}
        self._done = threading.Event()
        self._thread = threading.Thread(target=self._sample, name="sampler", daemon=True)

    def __enter__(self) -> Sampler:
        self._thread.start()
        return self

    def __exit__(self, *_: object) -> None:
        self._done.set()
        self._thread.join(timeout=30)

    def get(self, key: str) -> int | None:
        """The most a container, or `server`, used: None when it was never read."""
        return self.peaks.get(key)

    def _sample(self) -> None:
        while True:
            read = {name: self._read(name) for name in self.containers}
            read["server"] = self.probe.server()
            for key, value in read.items():
                if value is not None:
                    self.peaks[key] = max(value, self.peaks.get(key, 0))
            # Until the block ends: once more after it, so a short block is read at least once.
            if self._done.wait(SAMPLE_EVERY):
                return

    def _read(self, name: str) -> int | None:
        return self.probe.container(name)


class _Entered:
    """A transport whose context the caller has already entered, as the server's tests do."""

    def __init__(self, streams: TransportStreams) -> None:
        self._streams = streams

    async def __aenter__(self) -> TransportStreams:
        return self._streams

    async def __aexit__(self, *args: object) -> None:
        return None


@dataclass(frozen=True)
class Answer:
    """A tool's answer: whether it succeeded, its text, its structured content, its pictures,
    and how long it took from the first try, with how many tries."""

    ok: bool
    text: str
    data: Any
    pictures: int
    seconds: float = 0.0
    tries: int = 1


class Run:
    """One run of the measure: the server's address, its people, and the clocks."""

    def __init__(self, address: str, embed_token: str, clock: Clock, log: Path) -> None:
        self.address = address
        self.embed_token = embed_token
        self.clock = clock
        self.log = log

    async def embed(self, method: str, path: str, body: dict[str, Any]) -> dict[str, Any]:
        """A call of the embed API, which must answer 200 or 201."""
        headers = {"Authorization": f"Bearer {self.embed_token}"}
        async with httpx.AsyncClient(trust_env=False, timeout=30.0) as http:
            response = await http.request(
                method, f"{self.address}/embed{path}", json=body, headers=headers
            )
        if response.status_code not in (200, 201):
            raise Failed(f"{method} /embed{path} answered {response.status_code}: {response.text}")
        return response.json()

    @contextlib.asynccontextmanager
    async def client(self, token: str, wait: float) -> AsyncGenerator[Client]:
        """An MCP client of /me/mcp with the person's token, as the embedding app has."""
        headers = {"Authorization": f"Bearer {token}"}
        timeout = httpx2.Timeout(30.0, read=wait)
        async with (
            httpx2.AsyncClient(headers=headers, timeout=timeout, trust_env=False) as http,
            streamable_http_client(f"{self.address}/me/mcp", http_client=http) as streams,
            Client(_Entered(streams), read_timeout_seconds=wait) as client,
        ):
            yield client

    async def call(self, person: Person, tool: str, arguments: dict[str, Any], what: str) -> Answer:
        """One call of a tool on /me/mcp as `person`, for `what`."""
        wait = self.clock.left(CALL_WAIT, what)
        try:
            with anyio.fail_after(wait + 30):
                async with self.client(person.token, wait) as client:
                    result = await client.call_tool(tool, arguments, read_timeout_seconds=wait)
        except TimeoutError:
            raise Failed(f"{what}: {tool} didn't answer in {wait:.0f} s") from None
        texts = [part.text for part in result.content if isinstance(part, types.TextContent)]
        pictures = sum(isinstance(part, types.ImageContent) for part in result.content)
        return Answer(not result.is_error, "\n".join(texts), result.structured_content, pictures)

    async def until(
        self, person: Person, tool: str, arguments: dict[str, Any], what: str, *, fatal: bool = True
    ) -> Answer:
        """Call the tool until it answers, while Cliquet says to call again, as an embedding
        app does: the answer, with the time from the first try. A refusal of another kind is
        `Failed`, or, unless `fatal`, the answer. So is still being told to call again after
        `STEP_WAIT` seconds."""
        began = time.monotonic()
        deadline = began + self.clock.left(STEP_WAIT, what)
        tries = 0
        while True:
            tries += 1
            tried = time.monotonic()
            answer = await self.call(person, tool, arguments, what)
            seconds = time.monotonic() - began
            if answer.ok or AGAIN not in answer.text.lower():
                if not answer.ok and fatal:
                    raise Failed(f"{what} was refused: {answer.text}")
                return Answer(answer.ok, answer.text, answer.data, answer.pictures, seconds, tries)
            print(f"{what}: told to call again after {seconds:.1f} s")
            if time.monotonic() > deadline:
                raise Failed(
                    f"{what}: still told to call again after {seconds:.0f} s: {answer.text}"
                )
            # The server waits for the start before it answers: only an early answer waits here.
            pause = 1.0 - (time.monotonic() - tried)
            await anyio.sleep(max(0.0, min(pause, deadline - time.monotonic())))


def program(code: str, role: str) -> dict[str, Any]:
    """The arguments of `execute` for a program that only reads sam's app."""
    return {"app": f"{OWNER}/{APP}", "code": code, "role": role, "read_only": True}


def first_call(answer: Answer, what: str = "") -> str:
    """How long a first call took, and with how many tries."""
    tries = "" if answer.tries == 1 else f", {answer.tries} tries"
    return f"{_seconds(answer.seconds)}{tries}{f' ({what})' if what else ''}"


async def drive(run: Run, report: Report, probe: Probe, engine: Engine | None) -> None:
    """Take every step with the server running, measuring as it goes."""
    owner, *members = report.people
    everyone = report.people
    for person in everyone:
        rights = ["build"] if person.builds else []
        await run.embed("PUT", f"/people/{person.login}", {"email": person.email, "rights": rights})
        minted = await run.embed("POST", f"/people/{person.login}/tokens", {"name": "Measure"})
        person.token = minted["token"]

    # sam's container is set up by the import: the first program may start the app.
    answer = await run.until(owner, RUN, program(FIRST, OWNER_ROLE), "sam's first program")
    report.steps.append(("sam's first program, which starts the app", first_call(answer)))

    for member in members:
        shared = {"app": APP, "email": member.email, "role": MEMBER_ROLE}
        await run.until(owner, SHARE_APP, shared, f"sharing with {member.login}")
        await run.until(member, ACCEPT, {"app": f"{OWNER}/{APP}"}, f"{member.login}'s accept")

    # One at a time, so each time is one container's setup.
    for member in members:
        what = f"{member.login}'s first program"
        answer = await run.until(member, RUN, program(FIRST, MEMBER_ROLE), what)
        member.first_call = first_call(answer, "a program; sets up the container")
        member.after_setup = probe.container(member.container)
    report.server.append(("With the four containers set up", _mib(probe.server())))

    refused: list[Failed] = []

    async def busy(person: Person) -> None:
        what = f"{person.login}'s program of 300 calls"
        try:
            await run.until(person, RUN, program(BUSY, person.role), what)
        except Failed as error:
            refused.append(error)

    began = time.monotonic()
    with Sampler(probe, [person.container for person in everyone]) as sampled:
        if engine is None:
            # The local executor runs every program in its one sandbox, which refuses those
            # past the few it runs at once: there the four run one after another.
            for person in everyone:
                await busy(person)
        else:
            async with anyio.create_task_group() as group:
                for person in everyone:
                    group.start_soon(busy, person)
    if refused:
        raise refused[0]
    took = _seconds(time.monotonic() - began)
    together = "at once" if engine is not None else "one after another, in the local sandbox"
    report.steps.append((f"Four programs of 300 calls each, {together}", took))
    for person in everyone:
        person.busy = sampled.get(person.container)
    report.server.append(("During the four programs (max)", _mib(sampled.get("server"))))

    shown = {"app": f"{OWNER}/{APP}", "view": VIEW, "role": OWNER_ROLE}
    answer = await run.until(owner, SHOW, shown, "sam's view")
    report.steps.append((f"sam shows the view {VIEW}, with show_app", first_call(answer)))

    with Sampler(probe, [owner.container]) as sampled:
        shot = await run.until(
            owner, BUILD_APP, {"app": APP, "code": SCREENSHOT}, "sam's screenshot", fatal=False
        )
    if shot.ok and shot.pictures:
        took = f"{first_call(shot)}, {shot.pictures} pictures"
        owner.screenshot = sampled.get(owner.container)
        report.server.append(("During the screenshot (max)", _mib(sampled.get("server"))))
    else:
        took = f"not taken: {_one_line(shot.text)}"
        # Expected with the local executor on a machine without Chromium.
        report.problem(f"The screenshot wasn't taken: {_one_line(shot.text)}", fails=bool(engine))
    report.steps.append((f"sam's screenshot of {VIEW}, with builder.screenshot", took))

    report.server.append(("After every step", _mib(probe.server())))
    for person in everyone:
        person.at_end = probe.container(person.container)
        person.kinds = probe.kinds(person.container)
        person.peak = probe.peak(person.container)
    if engine is not None:
        volumes(engine, report)

    if engine is not None:
        robin = next(member for member in members if member.login == "robin")
        alex = next(member for member in members if member.login == "alex")
        await wake(run, report, engine, robin, robin, "robin's program")
        await wake(run, report, engine, owner, alex, "alex's program, which calls sam's app")


async def wake(
    run: Run, report: Report, engine: Engine, stopped: Person, caller: Person, what: str
) -> None:
    """Stop a container as the server does after its idle time, then time the next call that
    needs it: a wake that fails is a row and a problem, and the run goes on."""
    try:
        await _wake(run, report, engine, stopped, caller, what)
    except (Failed, httpx.HTTPError) as error:
        report.problem(f"{what} after {stopped.login}'s stop: {_one_line(str(error))}")
        report.wakes.append((stopped.login, "—", what, f"failed: {_one_line(str(error))}", "—"))


async def _wake(
    run: Run, report: Report, engine: Engine, stopped: Person, caller: Person, what: str
) -> None:
    """What `wake` does."""
    name = stopped.container
    began = time.monotonic()
    await anyio.to_thread.run_sync(engine.stop, name)
    took = time.monotonic() - began
    deadline = time.monotonic() + run.clock.left(STOP_WAIT, f"{name}'s stop")
    while _status(engine, name) != "exited":
        if time.monotonic() > deadline:
            raise Failed(f"{name} isn't stopped {STOP_WAIT:.0f} s after its stop answered")
        # Until Docker says it exited, read again every fifth of a second.
        await anyio.sleep(0.2)
    logged = len(_awake(run, name))
    answer = await run.until(caller, RUN, program(FIRST, caller.role), what, fatal=False)
    said = _awake(run, name)[logged:]
    log = f"awake in {said[-1]} s" if said else "—"
    if answer.ok:
        answered = first_call(answer)
    else:
        answered = f"refused: {_one_line(answer.text)}"
        report.problem(f"{what} after {stopped.login}'s stop: {_one_line(answer.text)}")
    report.wakes.append((stopped.login, _seconds(took), what, answered, log))


def _status(engine: Engine, name: str) -> str | None:
    """The container's status, such as running or exited, or None when it isn't there."""
    found = engine.get(f"/containers/{name}/json") or {}
    return (found.get("State") or {}).get("Status")


def _awake(run: Run, name: str) -> list[str]:
    """The seconds of each line of the server's log that says the container woke."""
    text = run.log.read_text(errors="replace")
    return re.findall(rf"sandbox {re.escape(name)}: awake in ([\d.]+) s", text)


def volumes(engine: Engine, report: Report) -> None:
    """Each person's two volumes' sizes, as `docker system df -v` gives them."""
    try:
        df = engine.get("/system/df", type="volume") or {}
    except httpx.HTTPError as error:
        report.problem(f"The volumes' sizes weren't read: {error}")
        return
    sizes = {
        one.get("Name"): (one.get("UsageData") or {}).get("Size") for one in df.get("Volumes") or []
    }
    shown = {name: size for name, size in sizes.items() if str(name).startswith(report.prefix)}
    print("Docker's system df, the run's volumes:", json.dumps(shown, indent=2))
    for person in report.people:
        for kind in ("root", "venv"):
            person.volumes[kind] = sizes.get(f"{person.container}-{kind}")
        root, venv = person.volumes["root"], person.volumes["venv"]
        report.disk.append(
            (
                f"{person.login}'s volumes: app versions (-root) + Python environment (-venv)",
                f"{_size(root)} + {_size(venv)}",
            )
        )


def _one_line(text: str, most: int = 300) -> str:
    """A text on one line, cut to `most` characters, fit for a table's cell."""
    line = " ".join(text.split()).replace("|", "\\|")
    return line if len(line) <= most else line[: most - 1] + "…"


def free_port() -> int:
    """A TCP port nothing listens on now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


def tail(log: Path, lines: int = 60) -> str:
    """The last lines of a log."""
    try:
        return "\n".join(log.read_text(errors="replace").splitlines()[-lines:])
    except OSError:
        return "(no log)"


def preflight(engine: Engine, image: str, report: Report) -> None:
    """Check that Docker answers and has the sandbox image, and describe the machine."""
    if sys.platform != "linux":
        raise Failed(
            "the Docker executor reaches a container's socket only on Linux: run this on a "
            "Linux machine with Docker, or with --executor local to check the script"
        )
    try:
        info = engine.get("/info") or {}
        found = engine.get(f"/images/{image}/json")
    except httpx.TransportError as error:
        raise Failed(
            f"no Docker daemon answers on its socket ({error}): start Docker, or set "
            "--docker-socket, or run with --executor local to check the script"
        ) from error
    if found is None:
        raise Failed(
            f"Docker has no image {image}: build it first, from the repository's root, with "
            f"docker build -f docker/sandbox.Dockerfile -t {image} ."
        )
    report.disk.append((f"Image {image}", _size(found.get("Size"))))
    report.machine = (
        f"Measured on {datetime.now(UTC):%Y-%m-%d}: {info.get('NCPU')} CPUs, "
        f"{_size(info.get('MemTotal'))} of memory, Docker {info.get('ServerVersion')}, "
        f"kernel {info.get('KernelVersion')}, cgroup v{info.get('CgroupVersion')}, storage "
        f"{info.get('Driver')}. The server runs from the checkout, as a process. Each "
        f"container may use {DEFAULT_SANDBOX_MEMORY_MB} MiB, CLIQUET_SANDBOX_MEMORY_MB's "
        "default. A container's memory is as `docker stats` counts it: its usage, less the "
        "inactive file cache. The peak is the cgroup's, page cache included."
    )


def server_env(args: argparse.Namespace, data: Path, sockets: Path, port: int) -> dict[str, str]:
    """The server's environment: this one's, less any Cliquet setting, then the run's."""
    env = {name: value for name, value in os.environ.items() if not name.startswith("CLIQUET_")}
    env.update(
        {
            "CLIQUET_DATA_DIR": str(data),
            "CLIQUET_BASE_URL": f"http://127.0.0.1:{port}",
            "CLIQUET_AUTH": "embed",
            "CLIQUET_EMBED_TOKEN": args.embed_token,
            "CLIQUET_SECRET_KEY": secrets.token_urlsafe(48),
            "CLIQUET_EXECUTOR": args.executor,
            "CLIQUET_SANDBOX_IMAGE": args.image,
            "CLIQUET_SANDBOX_PREFIX": args.prefix,
            "CLIQUET_SANDBOX_SOCKETS": str(sockets),
            "CLIQUET_DOCKER_SOCKET": args.docker_socket,
            # The run stops containers itself: the server's sweep would, at a time of its own.
            "CLIQUET_SANDBOX_IDLE_SECONDS": "0",
            # The run's calls come quickly, from one address: no limit should refuse them.
            "CLIQUET_CALLS_PER_MINUTE": "100000",
            "CLIQUET_SANDBOX_RUNS_PER_HOUR": "100000",
            # For the local executor's Chromium, as root in a container: Docker's image sets it.
            "CLIQUET_CHROME_NO_SANDBOX": "1",
        }
    )
    return env


def import_app(env: dict[str, str], log: Path, clock: Clock) -> float:
    """Publish the example for sam with `cliquet-server import`, before the server runs, and
    say how long it took."""
    email = f"{OWNER}@example.com"
    command = [sys.executable, "-c", CLI, "import", str(EXAMPLE), "--owner", OWNER]
    began = time.monotonic()
    with log.open("ab") as output:
        try:
            done = subprocess.run(
                [*command, "--email", email],
                env=env,
                stdin=subprocess.DEVNULL,
                stdout=output,
                stderr=output,
                timeout=clock.left(600),
                check=False,
            )
        except subprocess.TimeoutExpired:
            raise Failed(
                f"the import didn't end in time. Its log ends with:\n{tail(log)}"
            ) from None
    if done.returncode != 0:
        raise Failed(f"the import failed. Its log ends with:\n{tail(log)}")
    return time.monotonic() - began


@contextlib.contextmanager
def running_server(env: dict[str, str], port: int, log: Path, clock: Clock) -> Generator[int]:
    """Run `cliquet-server run` until the block ends, and give its process id once /healthz
    answers."""
    command = [sys.executable, "-c", CLI, "run", "--host", "127.0.0.1", "--port", str(port)]
    with log.open("ab") as output:
        process = subprocess.Popen(
            command,
            env=env,
            stdin=subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
    try:
        deadline = time.monotonic() + clock.left(START_WAIT)
        with httpx.Client(trust_env=False, timeout=2.0) as http:
            while True:
                if process.poll() is not None:
                    raise Failed(f"the server stopped as it started. Its log:\n{tail(log)}")
                with contextlib.suppress(httpx.HTTPError):
                    if http.get(f"http://127.0.0.1:{port}/healthz").is_success:
                        break
                if time.monotonic() > deadline:
                    raise Failed(f"the server didn't answer in {START_WAIT:.0f} s:\n{tail(log)}")
                # Until it ends, or a quarter of a second, before /healthz is asked again.
                with contextlib.suppress(subprocess.TimeoutExpired):
                    process.wait(0.25)
        yield process.pid
    finally:
        stop(process)


def stop(process: subprocess.Popen[bytes]) -> None:
    """Stop the server, as SIGTERM does, and kill it if it takes too long."""
    if process.poll() is not None:
        return
    process.send_signal(signal.SIGTERM)
    try:
        process.wait(STOP_WAIT)
    except subprocess.TimeoutExpired:
        with contextlib.suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        process.wait(STOP_WAIT)


def clean_up(
    engine: Engine | None, prefix: str, folders: list[Path]
) -> tuple[list[str], list[str]]:
    """Remove the run's containers, then their volumes, then its folders: what was left in
    Docker, and the folders left, such as a socket's that a container's user owns."""
    left: list[str] = []
    if engine is not None:
        try:
            for name in engine.named(prefix)[0]:
                engine.remove("container", name)
            # Listed once the containers are gone, as a volume a container holds can't go.
            for name in engine.named(prefix)[1]:
                engine.remove("volume", name)
            containers, volumes = engine.named(prefix)
            left += [f"container {name}" for name in containers]
            left += [f"volume {name}" for name in volumes]
        except httpx.HTTPError as error:
            left.append(f"what Docker holds with the prefix {prefix}: {error}")
    folders_left = []
    for folder in folders:
        shutil.rmtree(folder, ignore_errors=True)
        if folder.exists():
            folders_left.append(str(folder))
    return left, folders_left


def _terminated(signum: int, frame: FrameType | None) -> None:
    """End the run as Ctrl+C does, so that it cleans up: Actions sends SIGTERM on a cancel."""
    raise KeyboardInterrupt


def parse(argv: list[str] | None = None) -> argparse.Namespace:
    """The command's arguments."""
    parser = argparse.ArgumentParser(
        prog="measure-sandboxes.py",
        description="Measure what a few people's sandboxes cost with the Docker executor.",
    )
    parser.add_argument(
        "--executor",
        choices=("docker", "local"),
        default="docker",
        help="docker measures; local takes the same steps without Docker, to check the script",
    )
    parser.add_argument("--image", default=DEFAULT_SANDBOX_IMAGE, help="the sandbox image")
    parser.add_argument(
        "--docker-socket", default="/var/run/docker.sock", help="the Docker daemon's socket"
    )
    parser.add_argument(
        "--budget", type=float, default=720.0, help="the most seconds the steps may take"
    )
    args = parser.parse_args(argv)
    args.prefix = f"cliquet-measure-{secrets.token_hex(4)}-"
    args.embed_token = secrets.token_urlsafe(48)
    return args


def main(argv: list[str] | None = None) -> int:
    """Measure, print the tables, and say whether every step worked."""
    args = parse(argv)
    # Each line as it is printed, into the step's log too, where the output is a pipe.
    if isinstance(sys.stdout, io.TextIOWrapper):
        sys.stdout.reconfigure(line_buffering=True)
    if not all(AGAIN in told.lower() for told in (SETTING_UP_TOLD, SANDBOX_STARTING, APP_STARTING)):
        raise SystemExit(f"Cliquet's answers to call again no longer say {AGAIN!r}: update AGAIN")
    signal.signal(signal.SIGTERM, _terminated)
    clock = Clock(args.budget)
    report = Report(args.executor, args.prefix)
    report.people = [
        Person(OWNER, OWNER_ROLE, f"builds {APP}, its owner", builds=True),
        *(Person(login, MEMBER_ROLE, "sends programs, a member") for login in MEMBERS),
    ]
    engine = Engine(args.docker_socket) if args.executor == "docker" else None
    if engine is None:
        report.machine = (
            f"Measured on {datetime.now(UTC):%Y-%m-%d}, with the local executor: a check of "
            "the script, which measures no container."
        )
    else:
        try:
            preflight(engine, args.image, report)
        except Failed as error:
            # Nothing was made yet: say why, loudly, and stop.
            engine.close()
            print(f"measure-sandboxes: {error}", file=sys.stderr)
            return 1
        for person in report.people:
            person.container = f"{args.prefix}{person.login}"
    data = Path(tempfile.mkdtemp(prefix="cliquet-measure-"))
    # A unix socket's path is short: a folder of its own in /tmp, as the real-Docker test has.
    sockets = Path(tempfile.mkdtemp(prefix="cliquet-sockets-", dir="/tmp"))
    log = data.parent / f"{data.name}.log"
    print(f"Prefix {args.prefix}, data in {data}, the server's log in {log}", flush=True)
    try:
        port = free_port()
        env = server_env(args, data / "data", sockets, port)
        probe = Probe(engine)
        took = import_app(env, log, clock)
        owner = report.people[0]
        owner.first_call = f"{_seconds(took)} (cliquet-server import: setup and first build)"
        owner.after_setup = probe.container(owner.container)
        with running_server(env, port, log, clock) as pid:
            probe.pid = pid
            report.server.append(("After it started", _mib(probe.server())))
            run = Run(f"http://127.0.0.1:{port}", args.embed_token, clock, log)
            anyio.run(drive, run, report, probe, engine)
            report.server.append(("Peak, VmHWM", _mib(probe.server("VmHWM"))))
        report.disk.append(("The server's data folder", _size(_folder_size(data / "data"))))
    except Failed as error:
        report.problem(f"The run stopped: {_one_line(str(error), 500)}")
        print(f"measure-sandboxes: {error}\nThe server's log ends with:\n{tail(log)}")
    except KeyboardInterrupt:
        report.problem("The run was interrupted.")
    except Exception as error:
        # Any other failure, such as a connection the server dropped: the tables still say
        # what was measured until then.
        report.problem(f"The run stopped: {type(error).__name__}: {_one_line(str(error), 500)}")
        traceback.print_exc()
        print(f"The server's log ends with:\n{tail(log)}")
    finally:
        left, folders = clean_up(engine, args.prefix, [data, sockets])
        if engine is not None:
            engine.close()
        if left:
            report.problem(f"Not removed from Docker: {', '.join(left)}")
        if folders:
            report.problem(f"Folders not removed: {', '.join(folders)}", fails=False)
        if os.environ.get("GITHUB_ACTIONS"):
            # Folded in the step's log: every line the server wrote, to read a surprise.
            print(f"::group::The server's log\n{tail(log, 100_000)}\n::endgroup::")
        with contextlib.suppress(OSError):
            log.unlink()
    tables = report.markdown()
    print(tables)
    summary = os.environ.get("GITHUB_STEP_SUMMARY")
    if summary:
        with open(summary, "a", encoding="utf-8") as out:
            out.write(tables + "\n")
    return 1 if report.failed else 0


def _folder_size(folder: Path) -> int:
    """The bytes of the files under `folder`."""
    return sum(path.stat().st_size for path in folder.rglob("*") if path.is_file())


if __name__ == "__main__":
    sys.exit(main())
