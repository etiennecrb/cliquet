"""A client of the Sprites API, which makes Sprites, writes files and runs commands in them, and
sets their policies.

What Sprites refuses raises `SandboxError`, a `SandboxAway` when it can't be reached.
"""

from collections.abc import Mapping
from itertools import count
from typing import Any

import httpx

from cliquet.errors import report

from .common import ExecResult, call_of, wait_to_resend
from .errors import SandboxAway, SandboxError

POLICY_KINDS = ("network", "resources")


def parse_exec(stream: bytes) -> ExecResult:
    """Read the answer of an `exec` call: framed standard output, standard error and exit code."""
    stdout, stderr = bytearray(), bytearray()
    current: bytearray | None = None
    code = -1
    position = 0
    while position < len(stream):
        byte = stream[position]
        if byte == 0x01:
            current = stdout
        elif byte == 0x02:
            current = stderr
        elif byte == 0x03:
            if position + 1 < len(stream):
                code = stream[position + 1]
            break
        elif current is not None:
            current.append(byte)
        position += 1
    return ExecResult(code, stdout.decode(errors="replace"), stderr.decode(errors="replace"))


# How long a call to the Sprites API waits, unless it says otherwise. A new Sprite can take
# more than httpx's default of 5 s to answer its first calls, while its container starts.
API_TIMEOUT = httpx.Timeout(60.0, connect=10.0)


class SpritesApi:
    """The few calls of the Sprites API that the server needs."""

    def __init__(self, token: str, *, transport: httpx.BaseTransport | None = None) -> None:
        self._client = httpx.Client(
            base_url="https://api.sprites.dev",
            headers={"Authorization": f"Bearer {token}"},
            transport=transport,
            timeout=API_TIMEOUT,
        )

    def get(self, name: str, timeout: httpx.Timeout | float = API_TIMEOUT) -> dict[str, Any] | None:
        """The Sprite, or None when it doesn't exist."""
        response = self._request("GET", f"/v1/sprites/{name}", timeout=timeout)
        return None if response.status_code == 404 else self._json(response)

    def create(self, name: str) -> dict[str, Any]:
        """Make a Sprite, and return it."""
        return self._json(self._request("POST", "/v1/sprites", json={"name": name}))

    def destroy(self, name: str) -> None:
        """Destroy the Sprite. A missing one is fine."""
        response = self._request("DELETE", f"/v1/sprites/{name}")
        if response.status_code != 404:
            self._check(response)

    def exec(
        self,
        name: str,
        command: list[str],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float = 900,
    ) -> ExecResult:
        """Run a command in the Sprite, and return its output and code."""
        params: list[tuple[str, str]] = [("cmd", part) for part in command]
        for key, value in (env or {}).items():
            params.append(("env", f"{key}={value}"))
        path = f"/v1/sprites/{name}/exec"
        response = self._check(self._request("POST", path, params=params, timeout=timeout))
        return parse_exec(response.content)

    def write(self, name: str, path: str, content: bytes) -> None:
        """Write a file in the Sprite, sent again if Sprites loses it on the way."""
        target = f"/v1/sprites/{name}/fs/write"
        for tried in count():
            response = self._request("PUT", target, params={"path": path}, content=content)
            if not wait_to_resend(response.status_code, tried, call_of(response)):
                self._check(response)
                return

    def set_policy(self, name: str, kind: str, body: dict[str, Any]) -> None:
        """Set one of the Sprite's policies: `network` or `resources`."""
        if kind not in POLICY_KINDS:
            raise ValueError(f"no such policy: {kind}. The policies are network and resources")
        self._check(self._request("POST", f"/v1/sprites/{name}/policy/{kind}", json=body))

    def policy(self, name: str, kind: str) -> dict[str, Any]:
        """One of the Sprite's policies, as it reads back."""
        if kind not in POLICY_KINDS:
            raise ValueError(f"no such policy: {kind}. The policies are network and resources")
        return self._json(self._request("GET", f"/v1/sprites/{name}/policy/{kind}"))

    def close(self) -> None:
        """Close the HTTP connection."""
        self._client.close()

    def _request(self, method: str, path: str, **kwargs: Any) -> httpx.Response:
        try:
            return self._client.request(method, path, **kwargs)
        except httpx.TransportError as error:
            error_id = report(error, f"can't reach Sprites: {error}")
            raise SandboxAway(f"can't reach Sprites. Error {error_id} has the details.") from error

    def _check(self, response: httpx.Response) -> httpx.Response:
        """The same response, when Sprites did what was asked of it."""
        if response.is_success:
            return response
        raise SandboxError(
            f"Sprites answered {response.status_code} to {call_of(response)}: {response.text[:300]}"
        )

    def _json(self, response: httpx.Response) -> Any:
        try:
            return self._check(response).json()
        except ValueError as error:
            raise SandboxError(
                f"Sprites answered {call_of(response)} with no JSON: {error}"
            ) from error
