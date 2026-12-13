"""The embed API: how the app Cliquet is embedded in, the embedding app, makes its people's
accounts and their tokens, on a server started with `CLIQUET_AUTH=embed`.

The embedding app signs its people in itself, and nobody signs in on Cliquet's web pages. It
holds `CLIQUET_EMBED_TOKEN`, which it sends as `Authorization: Bearer <secret>` with every
request under `/embed/`, and which acts as anyone on the server: it makes a person's account
by email, mints tokens that act as that person, revokes them, and deletes the account. Each
token it mints is named `embed: <name>`, which no person's own token may be, so the history
of an app says which changes it made. Everything is JSON, and every error is
`{"error": "<what was wrong and what to do>"}`.

The secret is compared in constant time, first. Then each request counts against the
server's limits of calls: one with the right secret under `embed`, and one without it under
its caller's address, apart. So a wrong attempt is refused with 429 once its address is over
the limit, and guesses never use up the embedding app's calls, even behind a proxy that
gives every request the same address. A secret of at least 32 characters is beyond guessing
anyway: this limit is defence in depth.
"""

import functools
import hmac
import logging
from collections.abc import Awaitable, Callable, Mapping
from datetime import datetime
from typing import Any, Literal

import anyio
from pydantic import BaseModel, ConfigDict, ValidationError
from starlette.applications import Starlette
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route
from starlette.types import Receive, Scope, Send

from cliquet_server import person_tokens
from cliquet_server import tokens as api_tokens
from cliquet_server.accounts import Accounts
from cliquet_server.apps import Apps, AppStarting
from cliquet_server.arguments import Refusal
from cliquet_server.callers import bearer, unauthorized
from cliquet_server.db import (
    EmailTaken,
    LoginRefused,
    LoginTaken,
    PersonInfo,
    Right,
    TokenInfo,
    TokenLimit,
)
from cliquet_server.identity import login_problem
from cliquet_server.limiter import Limited, Limits, admitted, logged, why

_log = logging.getLogger(__name__)

# Where the embed API is served.
PATH = "/embed"
# What the limits count the requests with the right secret under, and those without it.
CALLS = "embed"
WRONG = "embed wrong secret from"
# Why a request without the secret, or with another, is refused.
NO_SECRET = (
    "Send the embedding app's secret, the server's CLIQUET_EMBED_TOKEN, as "
    "Authorization: Bearer <secret>."
)
WRONG_SECRET = (
    "That isn't the server's CLIQUET_EMBED_TOKEN: send the secret the server was started with."
)


class _Person(BaseModel):
    """What `PUT /embed/people/{login}` takes."""

    model_config = ConfigDict(extra="forbid")

    email: str
    rights: list[Literal["build"]]


class _App(BaseModel):
    """One app a token is limited to, as owner/name, and the person's role in it: left out
    when they hold one there, or the app has none."""

    model_config = ConfigDict(extra="forbid")

    app: str
    role: str | None = None


class _Token(BaseModel):
    """What `POST /embed/people/{login}/tokens` takes: no `apps` for a token for everywhere,
    and no `days` for one that never expires."""

    model_config = ConfigDict(extra="forbid")

    name: str
    apps: list[_App] | None = None
    days: int | None = None


class _Refused(Exception):
    """A request the API answers with an error: its status and the sentence that says why."""

    def __init__(self, status: int, message: str) -> None:
        super().__init__(message)
        self.status, self.message = status, message


class EmbedApi:
    """The embed API, an ASGI app mounted at `PATH`: the secret and the limits are checked
    first, for every path under it, then its routes answer."""

    def __init__(self, apps: Apps, accounts: Accounts, limits: Limits) -> None:
        secret = apps.settings.embed_token
        if secret is None:
            raise ValueError("the embed API needs CLIQUET_EMBED_TOKEN")
        self._secret = secret.get_secret_value().encode()
        self.apps, self.database = apps, apps.database
        self.accounts, self.limits = accounts, limits
        people, tokens = "/people/{login}", "/people/{login}/tokens"
        self._routes = Starlette(
            routes=[
                Route(people, self._answer(self.person), methods=["GET"]),
                Route(people, self._answer(self.make_person), methods=["PUT"]),
                Route(people, self._answer(self.delete_person), methods=["DELETE"]),
                Route(tokens, self._answer(self.tokens), methods=["GET"]),
                Route(tokens, self._answer(self.make_token), methods=["POST"]),
                Route(
                    f"{tokens}/{{token_id}}", self._answer(self.revoke_token), methods=["DELETE"]
                ),
            ],
            exception_handlers={HTTPException: _no_route},
        )

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        """Answer a request that sends the secret, within the limits, and refuse one that
        doesn't, within its address's."""
        given = bearer(scope)
        if given is not None and hmac.compare_digest(given.encode(), self._secret):
            with admitted(self.limits.calls, CALLS) as refusal:
                if refusal is None:
                    await self._routes(scope, receive, send)
                    return
        else:
            client = scope.get("client")
            try:
                self.limits.calls.take(f"{WRONG} {client[0] if client else 'unknown'}")
            except Limited as over:
                refusal = over
            else:
                message = NO_SECRET if given is None else WRONG_SECRET
                await unauthorized(scope, receive, send, message, given is not None)
                return
        logged(refusal, self.limits.logged)
        await _too_many(refusal)(scope, receive, send)

    def _answer(
        self, handler: Callable[[Request, str], Awaitable[Response]]
    ) -> Callable[[Request], Awaitable[Response]]:
        """A route's endpoint: `handler` with the login the path names, and its refusal as
        JSON. What it fails on unexpectedly is logged, with its traceback, and answered as a
        JSON 500 too: here, not by a handler of the app's, which would raise it again."""

        @functools.wraps(handler)
        async def endpoint(request: Request) -> Response:
            try:
                return await handler(request, request.path_params["login"])
            except _Refused as refused:
                return _error(refused.status, refused.message)
            except Exception:
                path = request.url.path
                _log.exception("unexpected: %s %s failed", request.method, path)
                return _error(500, f"{request.method} {path} failed unexpectedly: try again later.")

        return endpoint

    async def _run[T](self, call: Callable[..., T], *args: Any, **kwargs: Any) -> T:
        """Call the database, or anything that waits, in a thread, off the event loop."""
        return await anyio.to_thread.run_sync(functools.partial(call, *args, **kwargs))

    async def _live(self, login: str) -> PersonInfo:
        """The live account with this login. Raises `_Refused` with 404 when there is none."""
        person = (
            None if login_problem(login) else await self._run(self.database.person_by_login, login)
        )
        if person is None:
            raise _Refused(404, f"Nobody has the login {login!r} here: make the account first.")
        return person

    async def person(self, request: Request, login: str) -> Response:
        """`GET /embed/people/{login}`: the account, by its login."""
        return JSONResponse(_person(await self._live(login)))

    async def make_person(self, request: Request, login: str) -> Response:
        """`PUT /embed/people/{login}`: make the person's account, or find it again, with the
        rights given, and hand them the shares waiting for their email. 201 when it is made,
        200 when it was there."""
        if (problem := login_problem(login)) is not None:
            raise _Refused(400, problem)
        wanted = await _body(request, _Person)
        now = self.apps.now()
        try:
            person, made = await self._run(
                self.database.embedded_person,
                login,
                wanted.email,
                now,
                builds=Right.BUILD in wanted.rights,
            )
        except (LoginTaken, EmailTaken) as taken:
            raise _Refused(409, str(taken)) from None
        except LoginRefused as refused:
            raise _Refused(400, str(refused)) from None
        except ValueError as wrong:
            raise _Refused(400, f"{wrong}: send the person's email address.") from None
        await self._run(self.database.claim_invitations, person, now)
        return JSONResponse(_person(person), status_code=201 if made else 200)

    async def delete_person(self, request: Request, login: str) -> Response:
        """`DELETE /embed/people/{login}`: delete the account and everything it owns, as
        `cliquet-server delete-account` does."""
        await self._live(login)
        try:
            await self._run(self.accounts.delete, login)
        except Exception:
            _log.exception("unexpected: the account %s wasn't deleted", login)
            account = await self._run(self.database.account, login)
            if account is None or account.deleted_at is None:
                raise _Refused(
                    500, f"The account {login} couldn't be deleted, and nothing was: try again."
                ) from None
            # Closed from its first step: the server finishes the rest as it next starts.
        return Response(status_code=204)

    async def tokens(self, request: Request, login: str) -> Response:
        """`GET /embed/people/{login}/tokens`: the person's tokens, never their secrets."""
        person = await self._live(login)
        found = await self._run(self.database.tokens, person.id)
        return JSONResponse({"tokens": [_token(one) for one in found]})

    async def make_token(self, request: Request, login: str) -> Response:
        """`POST /embed/people/{login}/tokens`: mint a token that acts as the person, for
        everywhere or limited to some of their apps, one role in each, and answer its secret,
        this once. It replaces their token of the same name, in one transaction: that one is
        revoked with the tokens it made, as any revoke does, and `revoked` lists them, that
        one first, each as `{id, name}`. A refusal revokes nothing."""
        person = await self._live(login)
        wanted = await _body(request, _Token)
        try:
            name = api_tokens.embedded_name(wanted.name)
        except ValueError as wrong:
            raise _Refused(400, str(wrong)) from None
        if wanted.days is not None and wanted.days not in api_tokens.LIFETIMES:
            raise _Refused(
                400,
                f"A token works for {api_tokens.lifetimes()}, or for good with days null: "
                "choose one.",
            )
        limits = None if wanted.apps is None else await self._limits(person, wanted.apps)
        try:
            info, secret, replaced = await person_tokens.replace_embedded_token(
                self.apps, person, name, limits, wanted.days
            )
        except ValueError as wrong:
            raise _Refused(400, str(wrong)) from None
        revoked = [{"id": one, "name": named} for one, named in replaced]
        made = {"token": secret, **_token(info), "revoked": revoked}
        return JSONResponse(made, status_code=201)

    async def _limits(self, person: PersonInfo, wanted: list[_App]) -> list[TokenLimit]:
        """The limits of a token for the apps and roles `wanted`, each one the person may
        hold. Raises `_Refused` with why not."""
        try:
            found = await person_tokens.named_places(self.apps, person, [one.app for one in wanted])
            return [
                person_tokens.limit_for(place, one.role)
                for place, one in zip(found, wanted, strict=True)
            ]
        except Refusal as refusal:
            raise _Refused(400, f"For {person.login}: {refusal}") from None
        except AppStarting:
            raise _Refused(
                503, "An app of the token is starting: try again in a few seconds."
            ) from None

    async def revoke_token(self, request: Request, login: str) -> Response:
        """`DELETE /embed/people/{login}/tokens/{token_id}`: revoke one of the person's tokens,
        by its `tok_` id, and the tokens it made."""
        person = await self._live(login)
        given = request.path_params["token_id"]
        found = await self._run(self.database.find_token, person.id, given)
        if found is None:
            raise _Refused(404, f"{login} has no token {given!r}: list their tokens for the ids.")
        await self._run(self.database.revoke_token, person.id, found[0])
        return Response(status_code=204)


async def _body[M: BaseModel](request: Request, model: type[M]) -> M:
    """The request's JSON body, as `model` reads it. Raises `_Refused` with 400 and the first
    thing wrong with it."""
    try:
        return model.model_validate_json(await request.body())
    except ValidationError as error:
        first = error.errors()[0]
        where = ".".join(str(part) for part in first.get("loc", ()))
        said = f"{where}: {first['msg']}" if where else first["msg"]
        raise _Refused(400, f"The body is wrong: {said}.") from None


def _person(person: PersonInfo) -> dict[str, Any]:
    """An account as the API answers it."""
    return {"login": person.login, "email": person.email, "rights": sorted(person.rights)}


def _token(info: TokenInfo) -> dict[str, Any]:
    """A token as the API answers it, never its secret: `apps` is null for everywhere, and a
    role null in an app without roles."""
    apps = None
    if info.limits is not None:
        apps = [
            {"app": f"{one.login}/{one.name}", "role": None if one.role == "-" else one.role}
            for one in info.limits
        ]
    return {
        "id": info.public_id,
        "name": info.name,
        "apps": apps,
        "created_at": info.created_at.isoformat(),
        "last_used_at": _iso(info.last_used_at),
        "expires_at": _iso(info.expires_at),
    }


def _iso(at: datetime | None) -> str | None:
    """A time as ISO text, or None."""
    return None if at is None else at.isoformat()


def _error(status: int, message: str, headers: Mapping[str, str] | None = None) -> JSONResponse:
    """An error as the API answers it."""
    return JSONResponse({"error": message}, status_code=status, headers=headers)


async def _no_route(request: Request, exc: Exception) -> Response:
    """No such path under the API, or not with this method."""
    assert isinstance(exc, HTTPException)
    if exc.status_code == 405:
        return _error(405, f"{request.method} isn't taken at {request.url.path}.", exc.headers)
    return _error(
        exc.status_code,
        f"There is nothing at {request.url.path}: the API is under {PATH}/people/<login>.",
    )


def _too_many(refusal: Limited) -> Response:
    """The answer to a request over its caller's limits."""
    headers = {"Retry-After": str(refusal.retry_after)}
    return _error(429, why(refusal, "the embed API"), headers)
