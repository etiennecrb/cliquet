"""One MCP endpoint per app, for an agent that runs on its own: the role comes from its token,
and the server behind it from the registry. With the answers at the addresses that are gone."""

from mcp.server.streamable_http import MCP_SESSION_ID_HEADER
from mcp_types import INVALID_REQUEST
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.types import Message, Receive, Scope, Send

from cliquet_server import tokens
from cliquet_server.addresses import app_address, me_address, tokens_link
from cliquet_server.app_auth import AppAuth, PersonAccess
from cliquet_server.callers import bearer, challenge
from cliquet_server.opened import NoRole, NotStarted, NotYours, ShareWaiting, UnknownRole
from cliquet_server.registry import Registry
from cliquet_server.token_words import (
    expired_token,
    group_elsewhere,
    invalid_token,
    limited_elsewhere,
    needs_limited_token,
    token_giver,
)


class AppEndpoint:
    """The ASGI app behind `/apps/{login}/{app}/mcp`. It takes only Cliquet's tokens limited to
    its app, among others, and acts as the token's person in the token's role for it."""

    def __init__(self, registry: Registry, auth: AppAuth) -> None:
        self._registry = registry
        self._auth = auth

    async def __call__(self, scope: Scope, receive: Receive, send: Send) -> None:
        params = scope["path_params"]
        login, name = params["login"], params["app"]
        found = await self._limited(login, name, scope, receive, send)
        if found is None:
            return
        access, role = found
        person = access.person
        assert person is not None
        try:
            opened = await self._registry.open_for(
                person, login, name, role, agent=access.api_token
            )
            served = await self._registry.opened_manager(opened, person.login)
        except ShareWaiting:
            why = (
                f"{login}/{name} waits for you to accept its share: accept it on the Apps page "
                "in the console, or ask your assistant to."
            )
            await _error(scope, receive, send, 404, why)
            return
        except NotYours:
            why = f"There is no app {login}/{name} for you. Check the address."
            await _error(scope, receive, send, 404, why)
            return
        except NoRole:
            await _error(
                scope,
                receive,
                send,
                403,
                f"This token is limited to the role {role}, which you no longer hold in "
                f"{login}/{name}: ask its owner to share it again, or revoke the token.",
            )
            return
        except UnknownRole as error:
            await _error(scope, receive, send, 404, str(error))
            return
        except NotStarted as error:
            if error.retry_after is not None:
                headers = {"Retry-After": str(error.retry_after)}
                await rpc_error(429, error.why, headers)(scope, receive, send)
                return
            await _error(scope, receive, send, 503, f"The app can't be started: {error.why}")
            return
        # The entry is kept while the request runs, an open stream included.
        try:
            session_id = Request(scope).headers.get(MCP_SESSION_ID_HEADER)
            if session_id is not None:
                if self._registry.ended_by_publish(opened, person.login, session_id):
                    why = (
                        f"{login}/{name} was published again, so this session ended before "
                        "your request ran. Connect again to get the new version's tools."
                    )
                else:
                    why = "This session ended before your request ran. Connect again."
                send = _session_gone(scope, receive, send, why)
            await served.manager.handle_request(scope, receive, send)
        finally:
            self._registry.left(served)

    async def _limited(
        self, login: str, name: str, scope: Scope, receive: Receive, send: Send
    ) -> tuple[PersonAccess, str] | None:
        """The access of a token limited to this app, among others, and its role here, or None
        once the request has been refused: with no token, one that isn't Cliquet's or isn't
        valid, one that expired, one for everywhere, one limited to a group, or one limited to
        other apps. No answer names an authorization server. A person who must verify their
        email first is told so."""
        settings = self._auth.settings
        needs = needs_limited_token(settings, login, name)
        token = bearer(scope)
        if token is None or not tokens.is_token(token):
            await _unauthorized(scope, receive, send, needs, token is not None)
            return None
        access = await self._auth.access(token)
        if access is not None and access.expired is not None:
            await self._registry.tell_expired(login, name, access.expired)
            message = expired_token(settings, access.expired.at)
            await _unauthorized(scope, receive, send, message, True)
            return None
        if access is None or access.person is None:
            await _unauthorized(scope, receive, send, invalid_token(needs), True)
            return None
        if access.locked_out is not None:
            await _error(scope, receive, send, 403, access.locked_out)
            return None
        limits = access.limits
        if limits is None:
            await _error(scope, receive, send, 403, needs)
            return None
        if access.group is not None:
            await _error(scope, receive, send, 403, group_elsewhere(settings, access.group))
            return None
        role = next((one.role for one in limits if (one.login, one.name) == (login, name)), None)
        if role is None:
            await _error(scope, receive, send, 403, limited_elsewhere(settings, limits))
            return None
        return access, role


def _session_gone(scope: Scope, receive: Receive, send: Send, why: str) -> Send:
    """`send`, with the 404 the session manager gives a session it doesn't know replaced by
    one that says `why`."""
    gone = False

    async def sending(message: Message) -> None:
        nonlocal gone
        if message["type"] == "http.response.start" and message["status"] == 404:
            gone = True
            return
        if not gone:
            await send(message)
            return
        if message["type"] == "http.response.body" and not message.get("more_body", False):
            await rpc_error(404, why)(scope, receive, send)

    return sending


async def _unauthorized(
    scope: Scope, receive: Receive, send: Send, message: str, sent: bool
) -> None:
    """`callers.unauthorized` at an app's address: the same 401 and challenge, with the
    message in a JSON-RPC error."""
    await rpc_error(401, message, challenge(message, sent))(scope, receive, send)


def rpc_error(status: int, message: str, headers: dict[str, str] | None = None) -> JSONResponse:
    """A refusal at an app's address, as `status`: a JSON-RPC error with no id, as the MCP
    library sends its own, so that a client shows `message` rather than its own text."""
    error = {"code": INVALID_REQUEST, "message": message}
    return JSONResponse({"jsonrpc": "2.0", "id": None, "error": error}, status, headers)


async def _error(scope: Scope, receive: Receive, send: Send, status: int, message: str) -> None:
    """Answer a refusal at an app's address."""
    await rpc_error(status, message)(scope, receive, send)


async def moved(request: Request) -> JSONResponse:
    """The answer at an old address with a role, `/apps/{login}/{app}/{role}/mcp`: gone, and
    where an agent connects now. No redirect: the new address takes another kind of token."""
    login, name = request.path_params["login"], request.path_params["app"]
    settings = request.app.state.settings
    base = settings.base_url
    giver = token_giver(settings)
    made = f"from {giver}" if giver else f"made at {base}{tokens_link(login, name)}"
    message = (
        f"This address is gone: connect an assistant at {me_address(base)}, or give an agent "
        f"that runs on its own {app_address(base, login, name)} with a token limited to the "
        f"app, {made}."
    )
    return rpc_error(410, message)


async def builder_gone(scope: Scope, receive: Receive, send: Send) -> None:
    """The answer at the builder's old address, `/builder/mcp`, and its metadata, whatever the
    method or path: gone, and where an assistant connects now. It names no authorization
    server, so no client tries to sign in there."""
    base = scope["app"].state.settings.base_url
    message = (
        f"This address is gone: connect your assistant at {me_address(base)}, which serves "
        "the builder's tools to the people who may build."
    )
    await JSONResponse({"error": message}, status_code=410)(scope, receive, send)
