"""The sandbox's HTTP service: its routes, what a request must hold, and how it is answered."""

import compileall
import hmac
import json
import re
import secrets
import shutil
import threading
import zlib
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import asynccontextmanager
from functools import partial
from pathlib import Path
from typing import Any

import anyio
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.middleware import Middleware
from starlette.middleware.gzip import GZipMiddleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import Route
from starlette.types import ASGIApp, Receive, Scope, Send

import cliquet
from cliquet import scaffold
from cliquet.bodies import read_body
from cliquet.interpreter import answer_of, program_of
from cliquet.limits import MAX_ANSWER, MAX_BODY, MAX_FILE_ARGUMENT, size_text
from cliquet.wheels import MAX_WHEEL, sandbox_platform, sha256_problem, wheel_name_problem

from .owners import OWNER_ID_HEADER, Owner, Owners
from .pool import WorkerPool
from .processes import DIRECT, Refusal, Starter
from .runs import run_call, run_script, run_tests, take_pictures
from .versions import Building, WheelStore, forget_builds, put_version, sdk_id

_NAME = re.compile(r"^[a-z0-9][a-z0-9_-]*$")
_VERSION = re.compile(r"^[0-9a-f]{16}$")

SHARD_HEADER = "x-sandbox-shard"
"""The header that names the shard a request is meant for. A sandbox told its shard refuses a
request for another."""

# The work a route about one version does, in a thread: with what starts its owner's app code, the
# version's folder and the request's body, it gives the answer and its status.
type _VersionWork = Callable[[Starter, Path, dict[str, Any]], tuple[dict[str, Any], int]]


def create_sandbox(
    root: Path,
    token: str | None = None,
    sdk_path: Path | None = None,
    pool: WorkerPool | None = None,
    *,
    launcher: list[str] | None = None,
    shard: str | None = None,
) -> Starlette:
    """The sandbox as an ASGI app, keeping everything under `root`.

    With `launcher`, the command that runs the launcher of `cliquet.launcher`, each owner's
    app code runs as the owner's own Unix user, and their versions are kept in the folder the
    launcher makes for their ID, and a person's programs run as their own user too. Without
    it, app code runs as this process's user, and the versions are kept under `root`, by
    login. With `shard`, a request must name that shard.
    """
    root = Path(root).resolve()
    if sdk_path is None:
        sdk_path = scaffold.sdk_folder()
    if pool is None:
        pool = WorkerPool()
    built_for = sdk_id(sdk_path)
    owners = None if launcher is None else Owners(launcher, built_for)
    if owners is None:
        forget_builds((root / "apps").glob("*/*/*/.ready.json"), built_for)
    elif sdk_path is not None:
        # An owner's worker can't write the SDK's bytecode beside its code: it is written now.
        code = sdk_path / "src"
        compileall.compile_dir(code if code.is_dir() else sdk_path, quiet=2)
    building = Building(sdk_path, built_for, pool, WheelStore(root / "wheels"))
    service = _Service(root, pool, owners, building, shard)

    @asynccontextmanager
    async def lifespan(app: Starlette) -> AsyncGenerator[None]:
        try:
            yield
        finally:
            await anyio.to_thread.run_sync(pool.close)

    app = Starlette(
        routes=service.routes(),
        middleware=[
            *([Middleware(_Token, token=token)] if token else []),
            *([Middleware(_Shard, shard=shard)] if shard is not None else []),
            gzipped_answers(),
        ],
        exception_handlers={Refusal: _refused},
        lifespan=lifespan,
    )
    app.state.pool = pool
    return app


class _Service:
    """What the sandbox's routes share, and one method per route."""

    def __init__(
        self,
        root: Path,
        pool: WorkerPool,
        owners: Owners | None,
        building: Building,
        shard: str | None,
    ) -> None:
        self.root = root
        self.pool = pool
        self.owners = owners
        self.building = building
        self.shard = shard
        self.python, self.platform = sandbox_platform()
        # Two previews run at once, each with its browser: the others wait for their turn.
        self._turns = threading.Semaphore(2)
        # Threads of their own, apart from the 40 that serve every other route: a preview keeps
        # its thread for long, its wait for a turn included, and health answers whatever else is
        # asked.
        self._previewing, self._checking = anyio.CapacityLimiter(40), anyio.CapacityLimiter(1)
        self._locks: dict[Path, threading.Lock] = {}
        self._locks_lock = threading.Lock()

    def routes(self) -> list[Route]:
        """Every route of the sandbox."""
        version = "/apps/{login}/{app}/versions/{version}"
        put = self._on_version(partial(put_version, self.building, self._lock_for))
        run = self._on_version(partial(run_call, self.pool))
        pictures = self._on_version(partial(take_pictures, self._turns), self._previewing)
        script = self._on_version(partial(run_script, self._turns), self._previewing)
        execution = "/people/{login}/executions/{execution}"
        return [
            Route("/health", self.health),
            Route("/wheels/{name}", self.put_wheel, methods=["PUT"]),
            Route(version, put, methods=["PUT"]),
            Route(f"{version}/run", run, methods=["POST"]),
            Route(f"{version}/test", self._on_version(run_tests), methods=["POST"]),
            Route(f"{version}/pictures", pictures, methods=["POST"]),
            Route(f"{version}/script", script, methods=["POST"]),
            Route("/apps/{login}/{app}", self.delete_app, methods=["DELETE"]),
            Route("/owners/{login}", self.delete_owner, methods=["DELETE"]),
            Route("/people/{login}/executions", self.start_program, methods=["POST"]),
            Route(execution, self.answer_program, methods=["POST"]),
            Route(execution, self.stop_program, methods=["DELETE"]),
        ]

    async def health(self, request: Request) -> _Answer:
        """Say that the sandbox is there, with which SDK and platform, and if a worker is."""
        answer = {
            "ok": True,
            "sdk": cliquet.__version__,
            "python": self.python,
            "platform": self.platform,
            "worker": await anyio.to_thread.run_sync(self.pool.running, limiter=self._checking),
        }
        if self.shard is not None:
            answer["shard"] = self.shard
        if self.owners is not None:
            answer["launcher"] = True
        return _Answer(answer)

    async def put_wheel(self, request: Request) -> _Answer:
        """Keep a wheel that versions need, once it is checked against its hash."""
        name = request.path_params["name"]
        digest = request.query_params.get("sha256", "")
        problem = wheel_name_problem(name) or sha256_problem(digest)
        if problem is not None:
            return _Answer({"error": problem}, status_code=422)
        size = request.headers.get("content-length", "")
        if not size.isdigit() or int(size) > MAX_WHEEL:
            return _Answer(
                {"error": f"a wheel is at most {MAX_WHEEL >> 20} MB, with its length"},
                status_code=422,
            )
        content = await read_body(request, MAX_WHEEL)
        error = await anyio.to_thread.run_sync(
            partial(self.building.wheels.put, name, digest, content)
        )
        if error is not None:
            return _Answer({"error": error}, status_code=422)
        return _Answer({})

    async def delete_app(self, request: Request) -> _Answer:
        """Remove an app: its workers and all its versions."""
        login, app_name, _ = _route(request)
        if not _known(login, app_name):
            raise Refusal(404, "not found")
        owner = await self._owner_of(request)
        await anyio.to_thread.run_sync(_delete, self.pool, owner.folder / app_name)
        return _Answer({})

    async def delete_owner(self, request: Request) -> _Answer:
        """Remove an owner, with all that the sandbox keeps of them."""
        login = request.path_params["login"]
        if not _NAME.fullmatch(login):
            raise Refusal(404, "not found")
        if self.owners is None:
            await anyio.to_thread.run_sync(_delete, self.pool, self.root / "apps" / login)
        else:
            owner_id = request.headers.get(OWNER_ID_HEADER)
            await anyio.to_thread.run_sync(self.owners.remove, owner_id, login, self.pool)
        return _Answer({})

    async def start_program(self, request: Request) -> _Answer:
        """Start a person's program, and answer its first call, or how it ended."""
        owner = await self._person_of(request)
        body = await _body(request) or {}
        sent = body.get("program")
        try:
            seconds = program_of(sent).limits.seconds
        except ValueError as error:
            raise Refusal(422, f"not a program: {error}") from None
        # Under an id that the server made, a start is safe to send again.
        execution = body.get("id", secrets.token_hex(16))
        if not isinstance(execution, str) or not _PROGRAM_ID.fullmatch(execution):
            raise Refusal(422, "a program's id is 32 hexadecimal digits, in lower case")
        key = _program_key(owner, execution)
        said = await anyio.to_thread.run_sync(
            self.pool.start_program, key, owner.starter, sent, seconds
        )
        return _program_said(execution, said)

    async def answer_program(self, request: Request) -> _Answer:
        """Hand a program the answer to its call, and answer what it says next."""
        owner = await self._person_of(request)
        key = _program_key(owner, request.path_params["execution"])
        body = await _body(request) or {}
        step = body.get("step")
        try:
            answer_of(body.get("answer"))
        except ValueError as error:
            raise Refusal(422, f"not an answer: {error}") from None
        if not isinstance(step, int) or isinstance(step, bool):
            raise Refusal(422, "an answer names the step it answers, a number")
        said = await anyio.to_thread.run_sync(self.pool.answer_program, key, step, body["answer"])
        if said is None:
            raise Refusal(404, _UNKNOWN_PROGRAM)
        return _program_said(key.name, said)

    async def stop_program(self, request: Request) -> _Answer:
        """Stop a program."""
        owner = await self._person_of(request)
        key = _program_key(owner, request.path_params["execution"])
        if not await anyio.to_thread.run_sync(self.pool.stop_program, key):
            raise Refusal(404, _UNKNOWN_PROGRAM)
        return _Answer({})

    # What the routes share

    async def _owner_of(self, request: Request) -> Owner:
        """Whose app the request is about: in a thread only when the launcher must open them."""
        login = request.path_params["login"]
        if self.owners is None:
            return Owner(self.root / "apps" / login, DIRECT)
        owner_id = request.headers.get(OWNER_ID_HEADER)
        known = self.owners.known(owner_id, login)
        return known or await anyio.to_thread.run_sync(self.owners.of, owner_id, login)

    async def _person_of(self, request: Request) -> Owner:
        """The person a request about programs names: an owner, as the sandbox keeps them."""
        if not _NAME.fullmatch(request.path_params["login"]):
            raise Refusal(404, "not found")
        return await self._owner_of(request)

    def _on_version(
        self, work: _VersionWork, threads: anyio.CapacityLimiter | None = None
    ) -> Callable[[Request], Awaitable[_Answer]]:
        """The handler of a route about one version of an app: `work` does it, in a thread, of
        `threads` if given."""

        async def handle(request: Request) -> _Answer:
            login, app_name, version = _route(request)
            if not _known(login, app_name) or not _VERSION.fullmatch(version):
                raise Refusal(404, "not found")
            owner = await self._owner_of(request)
            body = await _body(request)
            if body is None:
                raise Refusal(422, "not JSON")
            folder = owner.folder / app_name / version
            answer, status = await anyio.to_thread.run_sync(
                work, owner.starter, folder, body, limiter=threads
            )
            return _Answer(answer, status_code=status)

        return handle

    def _lock_for(self, folder: Path) -> threading.Lock:
        with self._locks_lock:
            return self._locks.setdefault(folder, threading.Lock())


async def _refused(request: Request, refusal: Exception) -> _Answer:
    assert isinstance(refusal, Refusal)
    return _Answer({"error": refusal.error}, status_code=refusal.status)


class _Shard:
    """Refuse a request meant for another shard: the server then has this sandbox's address
    for owners it placed elsewhere. `/health` answers all the same, and names the shard."""

    def __init__(self, app: ASGIApp, shard: str) -> None:
        self.app = app
        self.shard = shard

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or scope["path"] == "/health":
            await self.app(scope, receive, send)
            return
        named = dict(scope["headers"]).get(SHARD_HEADER.encode(), b"").decode(errors="replace")
        if hmac.compare_digest(named.encode(), self.shard.encode()):
            await self.app(scope, receive, send)
            return
        said = f"names shard {named}" if named else f"names no shard in the {SHARD_HEADER} header"
        error = (
            f"this sandbox is shard {self.shard}, and the request {said}: nothing was done. "
            "Send each owner's requests to the sandbox of the shard the owner was given."
        )
        await _Answer({"error": error}, status_code=421)(scope, receive, send)


class _Token:
    """Refuse a request that doesn't carry the sandbox's token, on every route."""

    def __init__(self, app: ASGIApp, token: str) -> None:
        self.app = app
        self.token = token.encode()

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        if scope["type"] != "http" or hmac.compare_digest(
            dict(scope["headers"]).get(b"x-sandbox-token", b""), self.token
        ):
            await self.app(scope, receive, send)
            return
        response = _Answer({"error": "wrong or missing token"}, status_code=401)
        await response(scope, receive, send)


class _Answer(JSONResponse):
    """An answer in JSON. It may hold an app's own words, and in them a character that UTF-8
    can't write, such as one of a file name in another encoding: it becomes `?`."""

    def render(self, content: Any) -> bytes:
        """The answer's bytes."""
        text = json.dumps(content, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        return text.encode("utf-8", "replace")


def _route(request: Request) -> tuple[str, str, str]:
    return (
        request.path_params["login"],
        request.path_params["app"],
        request.path_params.get("version", ""),
    )


def _known(login: str, app_name: str) -> bool:
    return bool(_NAME.fullmatch(login) and _NAME.fullmatch(app_name))


# The answers already compressed, or streamed as events, that gzip would only slow down.
NOT_GZIPPED = (
    "text/event-stream",
    "application/zip",
    "application/gzip",
    "image/png",
    "image/jpeg",
    "image/webp",
    "font/woff2",
)


def gzipped_answers() -> Middleware:
    """Compress each answer with gzip for a client that accepts it, but those `NOT_GZIPPED`."""
    return Middleware(GZipMiddleware, minimum_size=500, exclude_content_types=NOT_GZIPPED)


# A request's body: a version's files or an app's data in base64, plus a call's arguments and the
# file an action takes, in base64 too. Gzipped, it unpacks to no more.
_MAX_REQUEST = MAX_ANSWER + MAX_BODY + -(-MAX_FILE_ARGUMENT // 3) * 4


async def _body(request: Request) -> dict[str, Any] | None:
    """The request's JSON object, or None. One over `_MAX_REQUEST`, sent or unpacked, is
    refused with a 413."""
    raw = await read_body(request, _MAX_REQUEST)
    try:
        if request.headers.get("content-encoding") == "gzip":
            unpacking = zlib.decompressobj(wbits=31)
            raw = unpacking.decompress(raw, _MAX_REQUEST + 1)
            if len(raw) > _MAX_REQUEST:
                raise HTTPException(413, f"a request unpacks to at most {size_text(_MAX_REQUEST)}")
        body = json.loads(raw)
    except json.JSONDecodeError, UnicodeDecodeError, zlib.error:
        return None
    return body if isinstance(body, dict) else None


def _delete(pool: WorkerPool, folder: Path) -> None:
    """Stop the workers of the versions under `folder`, an app's or an owner's, and remove
    it."""
    pool.stop_under(folder)
    shutil.rmtree(folder, ignore_errors=True)


# Programs: each is kept in the pool under its person's folder, by an id of its own, and the
# folder is never made.
_PROGRAMS = ".programs"
_PROGRAM_ID = re.compile(r"^[0-9a-f]{32}$")
_UNKNOWN_PROGRAM = "unknown program"


def _program_key(owner: Owner, execution: str) -> Path:
    """Where a person's program is kept in the pool, refused as unknown when its id isn't one."""
    if not _PROGRAM_ID.fullmatch(execution):
        raise Refusal(404, _UNKNOWN_PROGRAM)
    return owner.folder / _PROGRAMS / execution


def _program_said(execution: str, said: dict[str, Any]) -> _Answer:
    """What a route about a program answers, from what its process said: its next call, how
    it ended, or, with a 500, why its process failed."""
    if "call" in said:
        return _Answer({"id": execution, "call": said["call"], "step": said["step"]})
    if "ended" in said:
        return _Answer({"id": execution, "ended": said["ended"]})
    error = said.get("error")
    message = error.get("message") if isinstance(error, dict) else None
    return _Answer(
        {"error": f"the program's process failed: {message or 'it said nothing'}"}, status_code=500
    )
