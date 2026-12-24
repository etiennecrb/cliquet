"""The client of one sandbox: its HTTP API, over a URL or a unix socket."""

import contextlib
import gzip
import json as json_module
import threading
import time
from collections.abc import Callable, Mapping
from contextlib import AbstractContextManager
from typing import Any
from uuid import uuid4

import httpx

import cliquet
from cliquet.errors import report
from cliquet.files import LOCK
from cliquet.limits import MAX_ANSWER, MAX_VALUES, TEST_OUTPUT, too_many_values
from cliquet.sandbox import OWNER_ID_HEADER, SHARD_HEADER
from cliquet.screenshot import Theme
from cliquet.wheels import Locked, WheelError, Wheels, WheelUnavailable

from .answers import (
    MAX_PICTURE,
    MAX_PICTURES,
    Built,
    Picture,
    Scripted,
    SuiteRun,
    answered,
    checked_build,
    cut,
    decoded,
    encoded,
    field,
    screen_height,
    script_calls,
)
from .common import wait_to_resend
from .errors import (
    BuildProblems,
    CaptureFailed,
    MissingWheels,
    SandboxAway,
    SandboxError,
    SandboxFault,
    TooManyPrograms,
    UnknownProgram,
    UnknownVersion,
)
from .one_write import in_one_write

_BUILD_TIMEOUT = 600
# How many versions the server locks at once, with uv: the part of a build that runs on the
# server's own machine, for every caller. A build waiting for a sandbox takes no turn.
_LOCKS_AT_ONCE = threading.Semaphore(4)
_RUN_TIMEOUT = 40
_TEST_TIMEOUT = 330
_PICTURE_TIMEOUT = 200
_SCRIPT_TIMEOUT = 140
_TIMEOUT = 30
# Removing an owner stops their workers and looks over the sandbox's disk for their files.
_REMOVE_TIMEOUT = 330


class SandboxConnection:
    """The way to one sandbox, over a URL or a unix socket: its address, its token, and with
    `shard`, the shard every request names, which a sandbox told its shard checks.

    The clients of the owners a sandbox serves may share one: one pool of connections, and
    one reading of the platform the sandbox runs on. `point_at` sends their later calls to
    another sandbox.
    """

    def __init__(
        self,
        url: str,
        token: str | None = None,
        *,
        shard: str | None = None,
        headers: Mapping[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        socket: str | None = None,
    ) -> None:
        sent = dict(headers or {})
        if token:
            sent["X-Sandbox-Token"] = token
        if shard is not None:
            sent[SHARD_HEADER] = shard
        if socket is not None:
            # A container over a unix socket: the sandbox is at no address at all.
            url = "http://sandbox"
            transport = transport or httpx.HTTPTransport(uds=socket)
        self._transport = transport
        self._socket = socket
        self.http = self._client(url, sent)
        # The sandbox's Python and platform, as it says, once a version is locked for it.
        self.platform: tuple[str, str] | None = None

    def point_at(self, url: str, token: str, shard: str | None = None) -> None:
        """Send every later call to the sandbox at `url`, with `token` and for `shard`, as
        when a Sprite was set up again: every client that shares this connection follows it.
        Only over a URL."""
        if self._socket is not None:
            raise ValueError("a client over a socket can't be pointed at another sandbox")
        headers = httpx.Headers(self.http.headers)
        headers["X-Sandbox-Token"] = token  # in place of the old one, whatever its case
        if shard is not None:
            headers[SHARD_HEADER] = shard
        # The old client isn't closed: a call may still be under way on it, and it goes with
        # its last user.
        self.http = self._client(url, headers)
        self.platform = None

    def _client(self, url: str, headers: httpx.Headers | dict[str, str]) -> httpx.Client:
        """A client for the sandbox at `url`. Over the network, each request leaves in one
        write (`in_one_write`): a transport given is used as it is."""
        client = httpx.Client(base_url=url, headers=headers, transport=self._transport)
        return client if self._transport is not None else in_one_write(client)

    def close(self) -> None:
        """Close the HTTP connections."""
        self.http.close()


class SandboxClient:
    """Speaks a sandbox's HTTP API, over a URL or a unix socket, or over a connection that
    the clients of the sandbox's other owners share: `token`, `shard`, `headers`, `transport`
    and `socket` are then the connection's, and closing the client leaves it open.

    With `owner_id`, every request names that owner by their ID, as a sandbox that runs each
    owner's apps as a user of their own needs. With `shard`, every request names the shard it
    is meant for, which a sandbox told its shard checks.
    """

    def __init__(
        self,
        url: str | SandboxConnection,
        token: str | None = None,
        *,
        owner_id: int | None = None,
        shard: str | None = None,
        headers: Mapping[str, str] | None = None,
        transport: httpx.BaseTransport | None = None,
        wheels: Wheels | None = None,
        socket: str | None = None,
        calls: Callable[[], AbstractContextManager[object]] | None = None,
        wake: Callable[[], None] | None = None,
        lost: Callable[[], None] | None = None,
    ) -> None:
        self._shared = isinstance(url, SandboxConnection)
        self._connection = (
            url
            if isinstance(url, SandboxConnection)
            else SandboxConnection(
                url, token, shard=shard, headers=headers, transport=transport, socket=socket
            )
        )
        # What only this client's requests carry: the owner they are for.
        self._headers = {} if owner_id is None else {OWNER_ID_HEADER: str(owner_id)}
        self._closed = False
        self._wheels = wheels
        # A sandbox someone else may stop between calls: each call runs in what `calls` gives,
        # which knows when it begins and ends, and asks for a wake when the sandbox stops
        # answering.
        self._calls = calls or contextlib.nullcontext
        self._wake = wake
        # Told when a call can't reach the sandbox, or gets an answer that isn't the sandbox's,
        # so that whoever made it can look for it: it may be gone. It must return at once.
        self._lost = lost or (lambda: None)

    def health(self, timeout: float = _TIMEOUT) -> dict[str, Any]:
        """The sandbox's health answer, waiting `timeout` seconds for it."""
        return self._call("GET", "/health", timeout=timeout)

    def put_version(self, login: str, app: str, version: str, files: dict[str, bytes]) -> Built:
        """Build a version, or answer from its last build.

        With wheels, the server locks the version and sends the sandbox the wheels it lacks, and
        the lock is the server's. Without, the sandbox builds it as it can.
        """
        path = f"/apps/{login}/{app}/versions/{version}"
        if self._wheels is None:
            answer = self._call("PUT", path, json={"files": encoded(files)}, timeout=_BUILD_TIMEOUT)
            return checked_build(answer, None)
        locked = self._locked(files)
        body = {
            "files": encoded({**files, LOCK: locked.lock}),
            "wheels": [{"name": wheel.name, "sha256": wheel.sha256} for wheel in locked.wheels],
        }
        try:
            answer = self._call("PUT", path, json=body, timeout=_BUILD_TIMEOUT)
        except MissingWheels as missing:
            self._send_wheels(locked, missing.names)
            answer = self._call("PUT", path, json=body, timeout=_BUILD_TIMEOUT)
        return checked_build(answer, locked.lock)

    def _locked(self, files: dict[str, bytes]) -> Locked:
        """The version's lock and wheels, for the sandbox's own platform."""
        assert self._wheels is not None
        connection = self._connection
        # Read once: another owner's client may point the connection elsewhere meanwhile.
        platform = connection.platform
        if platform is None:
            health = self.health()
            python, name = health.get("python"), health.get("platform")
            if not isinstance(python, str) or not isinstance(name, str):
                raise SandboxFault(
                    "the sandbox doesn't say its platform: it is too old for this server"
                )
            platform = connection.platform = (python, name)
        try:
            with _LOCKS_AT_ONCE:
                return self._wheels.lock(files, *platform)
        except WheelError as error:
            raise BuildProblems([str(error)]) from error

    def _send_wheels(self, locked: Locked, names: list[str]) -> None:
        assert self._wheels is not None
        by_name = {wheel.name: wheel for wheel in locked.wheels}
        for name in names:
            wheel = by_name.get(name)
            if wheel is None:
                raise SandboxError(
                    f"the sandbox asked for {name!r}, which the version doesn't need"
                )
            try:
                content = self._wheels.path(wheel).read_bytes()
            except WheelUnavailable as error:
                # PyPI didn't answer: not something the app's author can fix.
                raise SandboxError(f"{error}. Try again in a moment.") from error
            except WheelError as error:
                raise BuildProblems([str(error)]) from error
            self._call(
                "PUT",
                f"/wheels/{name}",
                params={"sha256": wheel.sha256},
                content=content,
                timeout=_BUILD_TIMEOUT,
            )

    def run(self, login: str, app: str, version: str, request: dict[str, Any]) -> dict[str, Any]:
        """Send one worker request to a built version, and return the worker's answer."""
        return self._call(
            "POST",
            f"/apps/{login}/{app}/versions/{version}/run",
            json=request,
            timeout=_RUN_TIMEOUT,
        )

    def test(self, login: str, app: str, version: str, only: str | None = None) -> SuiteRun:
        """Run a built version's tests in the sandbox."""
        answer = self._call(
            "POST",
            f"/apps/{login}/{app}/versions/{version}/test",
            json={"only": only},
            timeout=_TEST_TIMEOUT,
        )
        passed, output = field(answer, "passed", bool), field(answer, "output", str)
        return SuiteRun(passed, output[-TEST_OUTPUT:])

    def pictures(
        self,
        login: str,
        app: str,
        version: str,
        role: str | None,
        files: dict[str, bytes],
        views: list[str] | None = None,
        theme: Theme = "light",
    ) -> list[Picture]:
        """Ask the sandbox for pictures of a built version's views, drawn in `theme`."""
        answer = self._call(
            "POST",
            f"/apps/{login}/{app}/versions/{version}/pictures",
            json={"role": role, "files": encoded(files), "views": views, "theme": theme},
            timeout=_PICTURE_TIMEOUT,
        )
        pictures = field(answer, "pictures", list)
        if len(pictures) > MAX_PICTURES:
            raise SandboxFault(f"the sandbox answered more than {MAX_PICTURES} pictures")
        return [
            Picture(
                view=field(picture, "view", str),
                width=field(picture, "width", int),
                png=decoded(field(picture, "png", str), MAX_PICTURE, "a picture"),
                height=screen_height(picture.get("height")),
            )
            for picture in pictures
        ]

    def script(
        self,
        login: str,
        app: str,
        version: str,
        role: str | None,
        files: dict[str, bytes],
        view: str,
        steps: list[dict[str, Any]],
        width: int = 768,
        theme: Theme = "light",
    ) -> Scripted:
        """Run a script on a built version's view in the sandbox, drawn in `theme`."""
        answer = self._call(
            "POST",
            f"/apps/{login}/{app}/versions/{version}/script",
            json={
                "role": role,
                "files": encoded(files),
                "view": view,
                "width": width,
                "theme": theme,
                "steps": steps,
            },
            timeout=_SCRIPT_TIMEOUT,
        )
        error = answer.get("error")
        return Scripted(
            png=decoded(field(answer, "png", str), MAX_PICTURE, "a picture"),
            calls=script_calls(answer.get("calls")),
            error=None if error is None else cut(str(error)),
            height=screen_height(answer.get("height")),
        )

    def start_program(self, login: str, program: dict[str, Any], timeout: float) -> dict[str, Any]:
        """Start a program, as `cliquet.interpreter.program_json` writes one, as the person
        `login`, and return what it said first: its id, then its first call and its step, or
        how it ended. `timeout` covers the program's own time to that point.

        The server names it, so that a start sent again is the same program to the sandbox,
        and so that one it gives up is stopped there: it may have started all the same, and
        would hold one of the person's places."""
        execution = uuid4().hex
        body = {"id": execution, "program": program}
        try:
            return self._call("POST", f"/people/{login}/executions", json=body, timeout=timeout)
        except SandboxError:
            with contextlib.suppress(SandboxError):
                self.stop_program(login, execution)
            raise

    def answer_program(
        self, login: str, execution: str, step: int, answer: dict[str, Any], timeout: float
    ) -> dict[str, Any]:
        """Hand a program the answer to its call number `step`, and return what it said next,
        as `start_program` does. Raises `UnknownProgram` when the sandbox has no such program."""
        return self._call(
            "POST",
            f"/people/{login}/executions/{execution}",
            json={"step": step, "answer": answer},
            timeout=timeout,
        )

    def stop_program(self, login: str, execution: str) -> None:
        """Stop a program. Raises `UnknownProgram` when the sandbox has no such program."""
        self._call("DELETE", f"/people/{login}/executions/{execution}", timeout=_TIMEOUT)

    def delete_app(self, login: str, app: str) -> None:
        """Remove the app and its workers from the sandbox."""
        self._call("DELETE", f"/apps/{login}/{app}", timeout=_TIMEOUT)

    def remove_owner(self, login: str) -> None:
        """Remove the owner from the sandbox, with all it keeps of them: their workers, their
        versions and, where each owner has one, their user. One it doesn't know is fine."""
        self._call("DELETE", f"/owners/{login}", timeout=_REMOVE_TIMEOUT)

    def close(self) -> None:
        """Make no more calls, and close the HTTP connection unless others share it."""
        self._closed = True
        if not self._shared:
            self._connection.close()

    def _call(
        self,
        method: str,
        path: str,
        *,
        timeout: float,
        json: Any = None,
        params: Mapping[str, str] | None = None,
        content: bytes | None = None,
    ) -> dict[str, Any]:
        """Make one call to the sandbox, and return its answer, an object: who reads it checks
        its fields, with `field`. A call that can't reach the sandbox is made again, twice, and
        so is a `PUT`, which sends files, when a proxy on the way answers that it couldn't."""
        with self._calls():
            delay = 0.2
            for attempt in range(3):
                try:
                    status, body = self._send(method, path, json, timeout, params, content)
                except httpx.TimeoutException:
                    raise SandboxAway(f"the sandbox took more than {timeout:g} seconds") from None
                except httpx.DecodingError as error:
                    self._lost()
                    raise SandboxError(f"the sandbox's answer can't be read: {error}") from error
                except httpx.TransportError as error:
                    if attempt < 2 and self._wake is not None:
                        # The sandbox may have been stopped: the retry says whether it is back.
                        with contextlib.suppress(SandboxError):
                            self._wake()
                    if attempt == 2:
                        self._lost()
                        # What httpx says is outside text: the log has it, under the id.
                        error_id = report(error, f"the sandbox can't be reached: {error}")
                        raise SandboxAway(
                            f"the sandbox can't be reached. Error {error_id} has the details."
                        ) from error
                    time.sleep(delay)
                    delay = 1.0
                    continue
                if method == "PUT" and wait_to_resend(status, attempt, f"{method} {path}"):
                    continue
                try:
                    return answered(status, body)
                except (
                    UnknownVersion,
                    UnknownProgram,
                    TooManyPrograms,
                    MissingWheels,
                    BuildProblems,
                    CaptureFailed,
                ):
                    raise  # the sandbox's own answers: it is there
                except SandboxError:
                    self._lost()
                    raise
            raise AssertionError("unreachable")

    def _send(
        self,
        method: str,
        path: str,
        json: Any,
        timeout: float,
        params: Mapping[str, str] | None = None,
        content: bytes | None = None,
    ) -> tuple[int, bytes]:
        """Send one request, and read its answer up to `MAX_ANSWER` bytes and `MAX_VALUES`
        values, for `timeout` seconds at most once it began."""
        if self._closed:
            raise RuntimeError("Cannot send a request, as the client has been closed.")
        headers = dict(self._headers)
        if json is not None:
            # The JSON goes gzipped, as the sandbox's answers come: a version's files are its bulk.
            raw = json_module.dumps(json, separators=(",", ":"), allow_nan=False).encode()
            content = gzip.compress(raw, compresslevel=6, mtime=0)
            headers |= {"content-type": "application/json", "content-encoding": "gzip"}
        # One client for the whole call, though `point_at` may change it meanwhile.
        client = self._connection.http
        request = client.build_request(
            method, path, params=params, content=content, headers=headers, timeout=timeout
        )
        response = client.send(request, stream=True)
        # httpx bounds each read, and an answer may come in any number of them.
        deadline = time.monotonic() + timeout
        try:
            body = bytearray()
            for chunk in response.iter_bytes():
                body += chunk
                if len(body) > MAX_ANSWER:
                    raise SandboxFault(f"the sandbox answered more than {MAX_ANSWER // 2**20} MB")
                if time.monotonic() > deadline:
                    raise httpx.ReadTimeout("the answer didn't end in time", request=request)
            if too_many_values(body):
                raise SandboxFault(f"the sandbox answered more than {MAX_VALUES:,} values")
            return response.status_code, bytes(body)
        finally:
            response.close()


def wait_until_healthy(client: SandboxClient, seconds: float = 120) -> None:
    """Wait until the sandbox answers as this SDK's, for at most `seconds`."""
    deadline = time.monotonic() + seconds
    last = "it didn't answer"
    while time.monotonic() < deadline:
        try:
            health = client.health()
            if health.get("sdk") == cliquet.__version__:
                return
            last = f"the sandbox has SDK {health.get('sdk')}, not {cliquet.__version__}"
        except SandboxError as error:
            last = str(error)
        time.sleep(0.5)
    raise SandboxError(f"the sandbox didn't start: {last}")
