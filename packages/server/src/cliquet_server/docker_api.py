"""A client of Docker's Engine API, which makes containers and volumes, and runs commands in them.

What Docker refuses raises `SandboxError`, a `SandboxAway` when its daemon can't be reached.
"""

import json
from collections.abc import Mapping
from typing import Any

import httpx

from cliquet.errors import report
from cliquet_server.executor import (
    ExecResult,
    SandboxAway,
    SandboxError,
    SandboxFault,
    call_of,
)

# How long a call to Docker waits, unless it says otherwise: the setup runs longer.
API_TIMEOUT = httpx.Timeout(60.0, connect=10.0)
SETUP_TIMEOUT = 300.0
# How long a container may take to stop before Docker kills it, in seconds.
STOP_WAIT = 10
# The API of Docker Engine 26, the first to mount one subfolder of a volume. An older daemon
# ignores the subfolder and mounts the whole volume, with every owner's socket, so a container
# that needs one is made through this version, which an older daemon refuses.
SUBPATH_API = "1.45"


def parse_stdcopy(stream: bytes) -> tuple[bytes, bytes]:
    """What Docker's framed stream carries: its standard output and its standard error."""
    frames = _frames(stream)
    stdout = b"".join(body for kind, body in frames if kind != 2)
    stderr = b"".join(body for kind, body in frames if kind == 2)
    return stdout, stderr


def stdcopy_text(stream: bytes) -> str:
    """Docker's framed stream as text, in the order it was printed."""
    return b"".join(body for _, body in _frames(stream)).decode(errors="replace")


def _frames(stream: bytes) -> list[tuple[int, bytes]]:
    """Docker's frames: each one's kind (1 standard output, 2 standard error) and its bytes.

    A stream that isn't framed, as a terminal's isn't, is all standard output.
    """
    if len(stream) < 8 or stream[0] not in (0, 1, 2) or stream[1:4] != b"\0\0\0":
        return [(1, stream)] if stream else []
    frames = []
    position = 0
    while position + 8 <= len(stream):
        kind = stream[position]
        size = int.from_bytes(stream[position + 4 : position + 8], "big")
        frames.append((kind, stream[position + 8 : position + 8 + size]))
        position += 8 + size
    return frames


class DockerApi:
    """The few calls of Docker's Engine API that the server needs.

    It speaks to the daemon over its unix socket, as an HTTP client: the server never runs the
    `docker` command, and needs no library for it.
    """

    def __init__(
        self,
        socket: str = "/var/run/docker.sock",
        *,
        transport: httpx.BaseTransport | None = None,
    ) -> None:
        self._client = httpx.Client(
            base_url="http://docker",
            transport=transport or httpx.HTTPTransport(uds=socket),
            timeout=API_TIMEOUT,
        )

    def inspect(self, name: str) -> dict[str, Any] | None:
        """The container, or None when it doesn't exist."""
        response = self._request("GET", f"/containers/{name}/json")
        return None if response.status_code == 404 else self._json(response)

    def create(
        self,
        name: str,
        *,
        image: str,
        env: Mapping[str, str],
        labels: Mapping[str, str],
        host_config: Mapping[str, Any],
        subpath: bool = False,
    ) -> str:
        """Make the container, and return its id."""
        # Through Engine 26's API when it mounts a volume's subfolder: an older daemon then
        # refuses it, rather than mount the whole volume.
        body = {
            "Image": image,
            "Env": [f"{key}={value}" for key, value in env.items()],
            "Labels": dict(labels),
            "HostConfig": dict(host_config),
        }
        path = f"/v{SUBPATH_API}/containers/create" if subpath else "/containers/create"
        response = self._request("POST", path, params={"name": name}, json=body)
        if subpath and response.status_code == 400 and "too new" in _said(response):
            raise SandboxFault(
                "keeping the sockets in a volume needs Docker Engine 26 or later, and this "
                f"daemon is older: upgrade Docker. It said: {_said(response)}"
            )
        return str(self._json(response)["Id"])

    def create_volume(self, name: str, *, labels: Mapping[str, str]) -> None:
        """Make the volume with these labels, or find it there, as it is."""
        body = {"Name": name, "Labels": dict(labels)}
        self._check(self._request("POST", "/volumes/create", json=body))

    def start(self, container: str) -> None:
        """Start the container, or find it already running."""
        response = self._request("POST", f"/containers/{container}/start")
        if response.status_code != 304:
            self._check(response)

    def stop(self, container: str) -> None:
        """Stop the container, or find it already stopped."""
        path = f"/containers/{container}/stop"
        params = {"t": str(STOP_WAIT)}
        response = self._request("POST", path, params=params, timeout=STOP_WAIT + 30)
        if response.status_code != 304:
            self._check(response)

    def remove(self, container: str) -> None:
        """Remove the container, running or not. A missing one is fine, and its volumes are
        never removed."""
        params = {"force": "1", "v": "0"}
        response = self._request("DELETE", f"/containers/{container}", params=params)
        if response.status_code != 404:
            self._check(response)

    def remove_volume(self, name: str) -> None:
        """Remove the volume. A missing one is fine."""
        response = self._request("DELETE", f"/volumes/{name}")
        if response.status_code != 404:
            self._check(response)

    def containers(self, *, label: str) -> list[str]:
        """The names of the containers with this label, running or not."""
        filters = json.dumps({"label": [label]})
        params = {"all": "1", "filters": filters}
        found = self._json(self._request("GET", "/containers/json", params=params))
        return [one["Names"][0].lstrip("/") for one in found if one.get("Names")]

    def exec(
        self, container: str, command: list[str], *, timeout: float = SETUP_TIMEOUT
    ) -> ExecResult:
        """Run a command in the container, and return what it printed and its exit code."""
        body = {"Cmd": command, "AttachStdout": True, "AttachStderr": True}
        made = self._json(self._request("POST", f"/containers/{container}/exec", json=body))
        run = f"/exec/{made['Id']}"
        body = {"Detach": False, "Tty": False}
        response = self._request("POST", f"{run}/start", json=body, timeout=timeout)
        stdout, stderr = parse_stdcopy(self._check(response).content)
        code = self._json(self._request("GET", f"{run}/json")).get("ExitCode")
        return ExecResult(
            code if isinstance(code, int) else -1,
            stdout.decode(errors="replace"),
            stderr.decode(errors="replace"),
        )

    def logs(self, container: str, tail: int = 20) -> str:
        """The last lines the container printed."""
        params = {"stdout": "1", "stderr": "1", "tail": str(tail)}
        response = self._request("GET", f"/containers/{container}/logs", params=params)
        return stdcopy_text(self._check(response).content)

    def close(self) -> None:
        """Close the HTTP connection."""
        self._client.close()

    def _request(
        self, method: str, path: str, *, timeout: httpx.Timeout | float = API_TIMEOUT, **kwargs: Any
    ) -> httpx.Response:
        try:
            return self._client.request(method, path, timeout=timeout, **kwargs)
        except httpx.TimeoutException:
            seconds = timeout.read if isinstance(timeout, httpx.Timeout) else timeout
            raise SandboxAway(f"Docker took more than {seconds:g} seconds") from None
        except httpx.TransportError as error:
            if _denied(error):
                raise SandboxAway(
                    "the server may not use Docker's socket: give its user the socket's group, "
                    "with DOCKER_GID in docker/.env when it runs with Docker Compose"
                ) from error
            error_id = report(error, f"can't reach Docker: {error}")
            raise SandboxAway(
                f"can't reach Docker's daemon. Error {error_id} has the details."
            ) from error

    def _check(self, response: httpx.Response) -> httpx.Response:
        """The same response, when Docker did what was asked of it."""
        if response.is_success:
            return response
        raise SandboxError(
            f"Docker answered {response.status_code} to {call_of(response)}: {_said(response)}"
        )

    def _json(self, response: httpx.Response) -> Any:
        try:
            return self._check(response).json()
        except ValueError as error:
            raise SandboxError(
                f"Docker answered {call_of(response)} with no JSON: {error}"
            ) from error


def _denied(error: BaseException) -> bool:
    """Whether a failed connection was refused for the socket's permissions."""
    cause: BaseException | None = error
    while cause is not None:
        if isinstance(cause, PermissionError):
            return True
        cause = cause.__cause__ or cause.__context__
    return False


def _said(response: httpx.Response) -> str:
    """What Docker said of a failed call: its message, cut to the first 300 characters."""
    try:
        body = response.json()
    except ValueError:
        return response.text[:300]
    message = body.get("message") if isinstance(body, dict) else None
    return (message if isinstance(message, str) else response.text)[:300]
