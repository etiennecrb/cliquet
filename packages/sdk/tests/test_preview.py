"""The preview's own server: the port it takes, and a start that fails."""

import contextlib
import socket
from contextlib import closing
from pathlib import Path

import httpx
import pytest
import uvicorn
from test_runtime import LOG_APP, OWNER, make_app

from cliquet.host import host_page
from cliquet.mcp_server import AppServer
from cliquet.preview import preview_server
from cliquet.store import StoreError


def test_no_other_program_takes_the_port_the_preview_chose(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    serve = uvicorn.Server.run
    other = socket.socket()

    def run(web: uvicorn.Server, sockets: list[socket.socket] | None = None) -> None:
        # Another program asks for the same port just before the preview's server listens.
        port = sockets[0].getsockname()[1] if sockets else web.config.port
        with contextlib.suppress(OSError):
            other.bind(("127.0.0.1", port))
        serve(web, sockets)

    monkeypatch.setattr(uvicorn.Server, "run", run)
    with (
        closing(other),
        closing(make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"})) as runtime,
        preview_server(AppServer(runtime, OWNER)) as url,
    ):
        assert httpx.get(url).text == host_page()


def test_a_preview_whose_server_doesn_t_start_gives_no_address(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setattr(uvicorn.Server, "run", lambda web, sockets=None: None)
    with (
        closing(make_app(tmp_path / "log", LOG_APP, {"log.txt": "start\n"})) as runtime,
        pytest.raises(StoreError, match="the preview's server didn't start"),
        preview_server(AppServer(runtime, OWNER)) as url,
    ):
        raise AssertionError(f"nothing answers at {url}")
