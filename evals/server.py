"""Start and stop a fresh local Cliquet server for one build."""

import asyncio
import os
import re
import signal
import socket
from collections.abc import AsyncGenerator
from contextlib import asynccontextmanager, suppress
from dataclasses import dataclass
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
LOGIN = "evalbot"
# How long a server may take to answer /healthz, and to stop.
START_WAIT = 120.0
STOP_WAIT = 30.0


@dataclass(frozen=True)
class Server:
    """A running server: its port and data folder."""

    port: int
    data_dir: Path

    @property
    def address(self) -> str:
        """The server's base address."""
        return f"http://127.0.0.1:{self.port}"

    @property
    def mcp_url(self) -> str:
        """The person's MCP endpoint."""
        return f"{self.address}/me/mcp"


def free_port() -> int:
    """A TCP port nothing listens on now."""
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        return int(probe.getsockname()[1])


# What a server inherits of the evals' environment: what it and uv need to find Python, a
# browser and the package index, through a proxy. The server runs model-written code, so no
# other variable, such as a token or a model key, reaches it.
INHERITED = re.compile(
    r"PATH|HOME|LANG|LC_\w+|TMPDIR|TEMP|TMP|UV_\w+|XDG_\w+|CLIQUET_\w+|PLAYWRIGHT_BROWSERS_PATH"
    r"|SSL_CERT_FILE|SSL_CERT_DIR|REQUESTS_CA_BUNDLE|CURL_CA_BUNDLE"
    r"|(HTTP|HTTPS|ALL|NO)_PROXY|(http|https|all|no)_proxy"
)


def server_env(data_dir: Path) -> dict[str, str]:
    """The environment of a server with its data in `data_dir`."""
    return {
        **{name: value for name, value in os.environ.items() if INHERITED.fullmatch(name)},
        "CLIQUET_DATA_DIR": str(data_dir),
        "CLIQUET_EXECUTOR": "local",
        "CLIQUET_DEV_LOGIN": LOGIN,
        # The evals may run as root in a container, where Chrome's own sandbox can't start.
        "CLIQUET_CHROME_NO_SANDBOX": "1",
        "CLIQUET_SANDBOX_RUNS_PER_HOUR": "100000",
        "CLIQUET_CALLS_PER_MINUTE": "100000",
    }


async def _wait_healthy(server: Server, child: asyncio.subprocess.Process, log: Path) -> None:
    try:
        async with httpx.AsyncClient(trust_env=False, timeout=2) as client:
            async with asyncio.timeout(START_WAIT):
                while child.returncode is None:
                    with suppress(httpx.HTTPError):
                        if (await client.get(f"{server.address}/healthz")).is_success:
                            return
                    # Polls /healthz until it answers, or the server ends, within the deadline.
                    with suppress(TimeoutError):
                        await asyncio.wait_for(child.wait(), 0.2)
    except TimeoutError:
        raise RuntimeError(f"The server didn't answer in {START_WAIT:.0f} s: see {log}.") from None
    raise RuntimeError(f"The server stopped as it started: see {log}.")


async def _end(process: asyncio.subprocess.Process) -> None:
    """Wait for a process to end, and kill its whole group if it takes too long."""
    try:
        await asyncio.wait_for(process.wait(), STOP_WAIT)
    except TimeoutError:
        with suppress(ProcessLookupError):
            os.killpg(process.pid, signal.SIGKILL)
        await process.wait()


@asynccontextmanager
async def running_server(data_dir: Path, log: Path) -> AsyncGenerator[Server]:
    """Run `cliquet-server start` on a free port with its data in `data_dir`, until the end."""
    data_dir.mkdir(parents=True, exist_ok=True)
    server = Server(free_port(), data_dir)
    env = server_env(data_dir)
    port = str(server.port)
    with log.open("ab") as output:
        child = await asyncio.create_subprocess_exec(
            *("uv", "run", "cliquet-server", "start", "--port", port, "--no-browser"),
            cwd=ROOT,
            env=env,
            stdin=asyncio.subprocess.DEVNULL,
            stdout=output,
            stderr=output,
            start_new_session=True,
        )
    try:
        await _wait_healthy(server, child, log)
        yield server
    finally:
        with suppress(OSError):
            stop = await asyncio.create_subprocess_exec(
                *("uv", "run", "cliquet-server", "stop", "--port", port),
                cwd=ROOT,
                env=env,
                stdout=asyncio.subprocess.DEVNULL,
                stderr=asyncio.subprocess.DEVNULL,
                start_new_session=True,
            )
            await _end(stop)
        await _end(child)
