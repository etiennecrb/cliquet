"""The Cliquet server as an ASGI app."""

import contextlib
import functools
import logging
import threading
from collections.abc import AsyncGenerator, Callable
from dataclasses import dataclass
from datetime import datetime

import anyio
import httpx
from fastmcp.server.http import StarletteWithLifespan
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse
from starlette.routing import BaseRoute, Mount, Route

from cliquet.limits import MAX_UPLOAD
from cliquet.sandbox import gzipped_answers
from cliquet_server import __version__
from cliquet_server.accounts import Accounts
from cliquet_server.app_auth import AppAuth
from cliquet_server.apps import Apps, AppStarting
from cliquet_server.build import this_build
from cliquet_server.builder import Builder, builder_enabled
from cliquet_server.callers import EndpointAuth, RefuseTokens
from cliquet_server.clock import utc_now
from cliquet_server.db import Database, open_database
from cliquet_server.embed import PATH as EMBED_PATH
from cliquet_server.embed import EmbedApi
from cliquet_server.endpoints import AppEndpoint, builder_gone, moved
from cliquet_server.executor import Executor, make_executor, no_screenshots
from cliquet_server.health import Health
from cliquet_server.limiter import Limits
from cliquet_server.me import make_me
from cliquet_server.middleware import APP_ADDRESS, BodyLimit, LoggedPageCrashes, SecurityHeaders
from cliquet_server.oidc import Provider
from cliquet_server.pages import not_found, starting, verify_email
from cliquet_server.registry import Registry
from cliquet_server.sandbox_time import SandboxTime
from cliquet_server.settings import Settings, is_local
from cliquet_server.sign_in import LockedOut
from cliquet_server.web import (
    FILE_UPLOAD_PATH,
    INBOX_PATH,
    MAX_FILE_UPLOAD,
    MAX_INBOX_UPLOAD,
    UPLOAD_PATH,
    web_routes,
)
from cliquet_server.web_sign_in import WebAuth
from cliquet_server.webhook_calls import WebhookCalls
from cliquet_server.webhooks import Resolver, system_resolve

_log = logging.getLogger(__name__)

# The routes whose body may pass `MAX_BODY`: the upload pages, a draft's and a reference's, and
# a role's inbox page, whose files Starlette spools to disk.
BODY_LIMITS = {
    UPLOAD_PATH: MAX_UPLOAD,
    FILE_UPLOAD_PATH: MAX_FILE_UPLOAD,
    INBOX_PATH: MAX_INBOX_UPLOAD,
}
# The routes that say themselves, on a page, that a body is over their limit.
OWN_REFUSALS = frozenset({UPLOAD_PATH, FILE_UPLOAD_PATH, INBOX_PATH})


def _finish_deletions(accounts: Accounts) -> None:
    """Finish the account deletions a stop cut off, and log what fails unexpectedly."""
    try:
        accounts.finish()
    except Exception:
        _log.exception("unexpected: the deletions cut off weren't finished at boot")


def _finish_retired(accounts: Accounts, login: str) -> None:
    """Finish deleting the account a sign-in closed, as its person became the account waiting
    for their email, and log what fails unexpectedly: the server's next start finishes it."""
    try:
        accounts.delete(login)
    except Exception:
        _log.exception("unexpected: the closed account %s wasn't finished", login)


@dataclass(frozen=True)
class _Running:
    """What starts with the server and stops with it."""

    database: Database
    made_executor: Executor | None
    """The executor made for this server: None when it was given one, which its maker closes."""
    meter: SandboxTime | None
    apps: Apps
    builder: Builder | None
    registry: Registry
    me_app: StarletteWithLifespan
    webhook_calls: WebhookCalls
    provider: Provider | None
    accounts: Accounts

    @contextlib.asynccontextmanager
    async def lifespan(self, app: Starlette) -> AsyncGenerator[None]:
        """Start each part, in order, and stop them all once the server stops."""
        async with contextlib.AsyncExitStack() as stack:
            # Each is closed whatever the others raise, the last one here first, once all that
            # is started below has stopped.
            if self.made_executor is not None:
                stack.callback(self.made_executor.close)
            stack.callback(self.database.close)
            if self.meter is not None:
                # What the last minute counted, before the database closes.
                stack.callback(self.meter.close)
            stack.callback(self.apps.close)
            if self.builder is not None:
                stack.callback(self.builder.previews.close)
            await stack.enter_async_context(self.registry.running())
            if self.meter is not None:
                self.meter.start()
            await stack.enter_async_context(self.me_app.lifespan(self.me_app))
            # Stopped before the database closes, its calls in flight with it.
            await stack.enter_async_context(self.webhook_calls.running())
            if self.provider is not None:
                # Never in the way of the start: the provider may be slow or down.
                group = await stack.enter_async_context(anyio.create_task_group())
                stack.callback(group.cancel_scope.cancel)
                group.start_soon(self.provider.check)
            # In the background: the server answers meanwhile, and says what is starting.
            await anyio.to_thread.run_sync(self.apps.warm_up)
            # Deletions a stop cut off are finished meanwhile too, in a thread of their own.
            threading.Thread(
                target=_finish_deletions, args=(self.accounts,), name="deletions", daemon=True
            ).start()
            yield


def create_app(
    settings: Settings,
    *,
    executor: Executor | None = None,
    clock: Callable[[], datetime] | None = None,
    limits: Limits | None = None,
    oidc_transport: httpx.AsyncBaseTransport | None = None,
    webhook_transport: httpx.AsyncBaseTransport | None = None,
    webhook_resolve: Resolver = system_resolve,
    first_try: bool = False,
) -> Starlette:
    """The server as an ASGI app. `limits`, made from the settings by default, says what one
    caller can make it do, `oidc_transport`, the network by default, reaches the sign-in
    provider, `webhook_transport` and `webhook_resolve`, the network and the system's
    resolver by default, reach the runners webhooks call, and `first_try` says that
    `cliquet-server start` serves it, which `cliquet-server mcp` reaches and starts."""
    database = open_database(settings.data_dir, settings.database_url)
    used = make_executor(settings, database) if executor is None else executor
    # Each owner's sandbox time this month, read back from the database, while a budget holds it.
    meter = SandboxTime.of(settings, database, clock or utc_now)
    apps = Apps(settings, database, used, clock=clock, meter=meter)
    # An error kept for an owner goes after 30 days, in an app that fails no more too.
    database.drop_old_errors(apps.now())
    limits = Limits.of(settings) if limits is None else limits
    # Each app's webhooks, called when a role has work: nudged after each call of an app.
    webhook_calls = WebhookCalls(apps, transport=webhook_transport, resolve=webhook_resolve)
    registry = Registry(apps, limits, nudge=webhook_calls.nudge)
    provider = Provider(settings, oidc_transport) if settings.auth == "oidc" else None
    builder = Builder(apps, settings) if builder_enabled(settings) else None
    accounts = Accounts(apps, builder, registry.inputs)
    accounts.settle_moves()
    # An account a sign-in closed, as its person became the one waiting for their email.
    retire = functools.partial(_finish_retired, accounts)
    app_auth = AppAuth(
        settings, database, clock=clock, provider=provider, notices=apps.notices, retire=retire
    )
    web_auth = WebAuth(
        settings, database, clock=clock, provider=provider, notices=apps.notices, retire=retire
    )
    # The person's own endpoint, for every app they may use, and for building when they may.
    me_auth = EndpointAuth(app_auth, "/me")
    me_app = make_me(
        apps,
        registry,
        settings,
        auth=me_auth,
        limits=limits,
        builder=builder,
        webhook_calls=webhook_calls,
    ).http_app(path="/mcp")

    remote = settings.allow_remote_dev_login and not is_local(settings.base_url)
    if builder is not None and remote:
        _log.warning(
            "the builder uses the development login %r on a public address: "
            "anyone can build as that login",
            settings.dev_login,
        )

    # The local executor takes screenshots on this machine: say once when it can't.
    said = no_screenshots(used) if builder is not None else None
    if said is not None:
        _log.warning("%s", said)

    running = _Running(
        database=database,
        made_executor=used if executor is None else None,
        meter=meter,
        apps=apps,
        builder=builder,
        registry=registry,
        me_app=me_app,
        webhook_calls=webhook_calls,
        provider=provider,
        accounts=accounts,
    )
    routes: list[BaseRoute] = [
        Route("/healthz", _healthz),
        *me_auth.get_well_known_routes(mcp_path="/mcp"),
        Mount("/me", app=RefuseTokens(me_app, app_auth)),
        Route(
            APP_ADDRESS,
            endpoint=AppEndpoint(registry, app_auth),
            methods=["GET", "POST", "DELETE"],
        ),
        Route("/apps/{login}/{app}/{role}/mcp", endpoint=moved, methods=["GET", "POST", "DELETE"]),
        # The builder's old address and its metadata: /me/mcp serves its tools now.
        Mount("/builder", app=builder_gone),
        Mount("/.well-known/oauth-protected-resource/builder", app=builder_gone),
    ]
    if settings.auth == "embed":
        # How the app Cliquet is embedded in makes its people's accounts and tokens.
        routes.append(Mount(EMBED_PATH, app=EmbedApi(apps, accounts, limits)))
    routes += web_routes(apps, registry, settings, web_auth, builder, accounts, first_try)

    app = Starlette(
        routes=routes,
        middleware=[
            gzipped_answers(),
            Middleware(SecurityHeaders),
            Middleware(LoggedPageCrashes),
            Middleware(BodyLimit, limits=BODY_LIMITS, own_refusals=OWN_REFUSALS),
        ],
        # Wherever a request waited for an app, or its owner's sandbox, that is still starting.
        # Wherever a person whose time to verify their email is over asked for a page.
        exception_handlers={404: not_found, AppStarting: starting, LockedOut: verify_email},
        lifespan=running.lifespan,
    )
    app.state.settings = settings
    app.state.database = database
    app.state.health = Health(database, settings.data_dir)
    # Read as the server starts: the code it runs, not a checkout's edits made since.
    build = this_build()
    app.state.build = {"build": build.id, "built_at": build.built_at.isoformat()}
    app.state.apps = apps
    app.state.registry = registry
    app.state.webhook_calls = webhook_calls
    app.state.limits = limits
    app.state.builder = builder
    app.state.accounts = accounts
    app.state.app_auth = app_auth
    app.state.web_auth = web_auth
    app.state.provider = provider
    return app


async def _healthz(request: Request) -> JSONResponse:
    """Answer whether the server can work, with its version and build, and 503 with the failing
    parts."""
    health: Health = request.app.state.health
    named = {"version": __version__, **request.app.state.build}
    if failing := await health.failing():
        return JSONResponse({"ok": False, **named, "failing": failing}, status_code=503)
    return JSONResponse({"ok": True, **named})
