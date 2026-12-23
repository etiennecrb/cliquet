"""The sandbox of a server for one's own apps: a process of this machine, for every owner."""

import contextlib
import os
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

from cliquet.wheels import Wheels, default_cache

from .client import SandboxClient
from .common import new_sandbox_token, owned
from .errors import SandboxAway, SandboxError

# The variables of the server's environment the local sandbox gets, besides its token: what it
# and uv need to find the SDK, a browser, uv's cache and Python, and to reach the package index
# through a proxy. Nothing else, so no secret of the server reaches app code. The sandbox finds the
# browser with CLIQUET_CHROME and PLAYWRIGHT_BROWSERS_PATH and hands its path to the preview, as
# app code gets none of the sandbox's variables.
_SANDBOX_VARIABLES = (
    "PATH",
    "HOME",
    "CLIQUET_SDK_PATH",
    "CLIQUET_CHROME",
    "CLIQUET_CHROME_NO_SANDBOX",
    "PLAYWRIGHT_BROWSERS_PATH",
    "UV_CACHE_DIR",
    "UV_PYTHON",
    "UV_PYTHON_INSTALL_DIR",
    "UV_PYTHON_BIN_DIR",
    "UV_PYTHON_PREFERENCE",
    "UV_PYTHON_DOWNLOADS",
    "UV_OFFLINE",
    "XDG_CACHE_HOME",
    "XDG_DATA_HOME",
    "UV_NATIVE_TLS",
    "UV_SYSTEM_CERTS",
    "SSL_CERT_FILE",
    "SSL_CERT_DIR",
    "HTTP_PROXY",
    "HTTPS_PROXY",
    "ALL_PROXY",
    "NO_PROXY",
    "http_proxy",
    "https_proxy",
    "all_proxy",
    "no_proxy",
)


class LocalExecutor:
    """One sandbox for every owner, run as a child process on this machine."""

    def __init__(
        self, root: Path, wheels: Wheels | None = None, sdk_root: Path | None = None
    ) -> None:
        self.root = Path(root).resolve()
        self.wheels = wheels or Wheels(default_cache(), sdk=sdk_root)
        self.sdk_root = sdk_root
        self._lock = threading.Lock()
        self._closed = False
        self._process: subprocess.Popen[bytes] | None = None
        self._client: SandboxClient | None = None

    def sandbox(self, owner: str) -> SandboxClient:
        """The one client, starting the sandbox if it isn't running. Once the executor is
        closed, it starts none, which nothing would stop."""
        with self._lock:
            if self._closed:
                raise SandboxAway("the server is stopping: try again in a minute")
            if (
                self._client is not None
                and self._process is not None
                and self._process.poll() is None
            ):
                return self._client
            self._stop()
            self.root.mkdir(parents=True, exist_ok=True)
            port = _free_port()
            token = new_sandbox_token()
            log = (self.root / "sandbox.log").open("ab")
            try:
                process = subprocess.Popen(
                    [
                        sys.executable,
                        "-m",
                        "cliquet.cli",
                        "sandbox",
                        "--port",
                        str(port),
                        "--root",
                        str(self.root),
                    ],
                    stdout=log,
                    stderr=subprocess.STDOUT,
                    env=sandbox_environment(token, self.sdk_root),
                )
            finally:
                log.close()
            client = SandboxClient(f"http://127.0.0.1:{port}", token, wheels=self.wheels)
            deadline = time.monotonic() + 20
            last = "it didn't answer"
            while time.monotonic() < deadline:
                if process.poll() is not None:
                    break
                try:
                    client.health()
                    self._process, self._client = process, client
                    return client
                except SandboxError as error:
                    last = str(error)
                time.sleep(0.1)
            _kill(process)
            client.close()
            raise SandboxError(f"the local sandbox didn't start: {self._tail() or last}")

    def sweep(self, owners: set[str]) -> None:
        """Nothing: one sandbox serves every owner."""

    def destroy(self, owner: str) -> None:
        """Remove the owner from the one sandbox, which serves every owner: their workers
        stop, and their builds go. A sandbox that isn't running isn't started, and their
        folder is removed all the same."""
        folder = self.root / "apps" / owned(owner)
        with self._lock:
            client, process = self._client, self._process
            if client is not None and process is not None and process.poll() is None:
                # The sandbox stops their workers, then removes their folder.
                with contextlib.suppress(SandboxError):
                    client.remove_owner(owner)
            shutil.rmtree(folder, ignore_errors=True)

    def close(self) -> None:
        """Stop the sandbox and close its client. Safe to call twice."""
        with self._lock:
            self._closed = True
            self._stop()

    def _stop(self) -> None:
        if self._process is not None:
            _kill(self._process)
            self._process = None
        if self._client is not None:
            self._client.close()
            self._client = None

    def _tail(self) -> str:
        try:
            text = (self.root / "sandbox.log").read_text(errors="replace")
        except FileNotFoundError:
            return ""
        return "\n".join(text.splitlines()[-20:])


def sandbox_environment(token: str, sdk_root: Path | None = None) -> dict[str, str]:
    """The local sandbox's environment: its token, the SDK's folder when given, and only what
    it needs of the server's."""
    kept = {name: os.environ[name] for name in _SANDBOX_VARIABLES if name in os.environ}
    if sdk_root is not None:
        kept["CLIQUET_SDK_PATH"] = str(sdk_root)
    return {**kept, "CLIQUET_SANDBOX_TOKEN": token}


def _free_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        return int(sock.getsockname()[1])


def _kill(process: subprocess.Popen[bytes]) -> None:
    if process.poll() is None:
        process.terminate()
    try:
        process.wait(timeout=5)
    except subprocess.TimeoutExpired:
        process.kill()
        process.wait()
