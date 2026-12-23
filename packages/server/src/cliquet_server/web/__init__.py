"""The server's web pages: the console, where people build and manage apps, and each app's own
pages, where people use it.

Each area is in its own module, with what they share in `common`. This module puts their routes
together.
"""

import hashlib
from collections.abc import Awaitable, Callable
from functools import partial

from starlette.requests import Request
from starlette.responses import FileResponse, Response
from starlette.routing import BaseRoute, Mount, Route
from starlette.staticfiles import StaticFiles
from starlette.types import Scope

from cliquet import views
from cliquet_server.accounts import Accounts
from cliquet_server.app_auth import has_web_sign_in
from cliquet_server.app_icon import HOME_ICONS, ICON
from cliquet_server.apps import Apps
from cliquet_server.builder import Builder
from cliquet_server.endpoints import Registry
from cliquet_server.mark import FILES, STATIC, MarkFile
from cliquet_server.pages import how_used_page
from cliquet_server.settings import Settings
from cliquet_server.web_sign_in import CHOOSE_LOGIN_PATH, WebAuth

from .account import AccountPage
from .app_pages import INBOX_PATH, MAX_INBOX_UPLOAD, WEB_MANIFEST, AppPages
from .build import UPLOAD_PATH, DraftPages, Upload
from .common import TOO_LARGE, Site
from .console import Console
from .data_files import DataFiles
from .download import Download
from .groups import GroupPages
from .history import HistoryPages
from .icon import AppIcon, send_validated
from .sharing import SharingPages
from .tokens import TokenPages
from .uploads import FILE_UPLOAD_PATH, MAX_FILE_UPLOAD, FileUploads
from .webhooks import WebhookPages

__all__ = [
    "FILE_UPLOAD_PATH",
    "INBOX_PATH",
    "MAX_FILE_UPLOAD",
    "MAX_INBOX_UPLOAD",
    "TOO_LARGE",
    "UPLOAD_PATH",
    "web_routes",
]

type _Endpoint = Callable[[Request], Awaitable[Response]]
# What makes a page's route: `_page`, over the server's apps.
type _PageRoute = Callable[..., Route]

# Where an app's own pages are, where its owner manages it, and where they see its draft.
_APP = "/apps/{login}/{app}"
_MANAGE = "/manage/{login}/{app}"
_DRAFT = "/build/{app}/preview"


# A browser asks again, by its validator, before it uses a file it keeps: without this, Safari
# kept a style sheet for hours after a deploy changed it.
_REVALIDATE = {"cache-control": "no-cache"}


def _mark(file: MarkFile) -> Route:
    """One of the mark's files at the root, where a browser, a crawler and an MCP client look
    for it, served from the static folder as the pages' other assets are."""
    path = STATIC / file.name

    async def answer(request: Request) -> Response:
        return FileResponse(path, media_type=file.media_type, headers=_REVALIDATE)

    return Route(f"/{file.name}", answer, methods=["GET"])


class _Static(StaticFiles):
    """The pages' style sheets, scripts and fonts, which a browser checks before each use."""

    async def get_response(self, path: str, scope: Scope) -> Response:
        """The file, or a 304 when the browser holds it already, which it must check first."""
        response = await super().get_response(path, scope)
        response.headers.update(_REVALIDATE)
        return response


async def _tokens(request: Request) -> Response:
    """Cliquet's design tokens, as the SDK has them: the server's pages share them with the
    screens and the website. A browser keeps them, and asks again by their validator."""
    css = views.tokens_css()
    etag = f'"{hashlib.sha256(css.encode()).hexdigest()[:16]}"'
    return send_validated(request, css, "text/css", etag)


def _page(apps: Apps, path: str, endpoint: _Endpoint, *, json: bool = False) -> Route:
    """A page's route, for a GET only: a HEAD gets a 405. It waits for an app to start as
    `Apps.page` says, then shows that the app is starting; one that answers `json` waits as a
    call does, since what fetches it doesn't ask again.

    Starlette answers a HEAD by running the GET and dropping the body. Many pages start an
    app, build a draft or read git, so that would be slow work for nothing. Every page here
    refuses a HEAD; the download, the mark's files and an app's icon answer one with their own
    headers.
    """

    async def answer(request: Request) -> Response:
        if request.method == "HEAD":
            return Response(status_code=405, headers={"allow": "GET"})
        if json:
            return await endpoint(request)
        with apps.page():
            return await endpoint(request)

    return Route(path, answer)


def _form(path: str, endpoint: _Endpoint) -> Route:
    """The route a page's form is sent to."""
    return Route(path, endpoint, methods=["POST"])


def web_routes(
    apps: Apps,
    registry: Registry,
    settings: Settings,
    auth: WebAuth,
    builder_core: Builder | None,
    accounts: Accounts,
    first_try: bool,
) -> list[BaseRoute]:
    """The web app's routes: sign-in, the console, the account page, each app's own pages
    and their inbox pages, the upload pages of the files people upload for an action, and
    the static files.

    With the builder, the owner of a draft also sees its preview under /build. With
    `first_try`, the server is one that `cliquet-server start` serves. A server with no web
    sign-in has none of these pages: each address answers how it is used, but the icons, the
    static files and the screens' calls.
    """
    previews = builder_core.previews if builder_core is not None else None
    page = partial(_page, apps)
    site = Site(apps, settings, auth, registry.limits, previews, first_try=first_try)
    # The pages of more than one area below: each area makes the others it needs.
    console = Console(site, builder_core)
    drafts = DraftPages(site, builder_core)
    pages = AppPages(site, registry)
    # The pages and their forms, which a server has only with web sign-in.
    shown = [
        *_sign_in_routes(page, auth),
        *_console_routes(page, site, console),
        *_group_routes(page, site),
        *_account_routes(page, site, accounts),
        *_draft_routes(page, site, drafts, builder_core),
        *_manage_routes(page, site, console, builder_core, registry),
        *_app_routes(page, site, console, pages, registry),
    ]
    if not has_web_sign_in(settings):
        shown = [_how_used(route, settings) for route in shown]
    return [*_public_routes(page, AppIcon(apps), pages, drafts), *shown]


def _public_routes(
    page: _PageRoute, icon: AppIcon, pages: AppPages, drafts: DraftPages
) -> list[BaseRoute]:
    """What every server serves: the icons and static files, and what the screens' calls get,
    JSON. They come first, so that an app's icon is never taken for a role's page."""
    return [
        Route(f"{_APP}/{ICON}", icon.answer, methods=["GET"]),
        *(
            Route(f"{_APP}/{file}", icon.home(home), methods=["GET"])
            for file, home in HOME_ICONS.items()
        ),
        page(f"{_APP}/{{role}}/{WEB_MANIFEST}", pages.web_manifest, json=True),
        Route(f"{_APP}/{{role}}/rpc", pages.rpc, methods=["POST"]),
        Route(f"{_DRAFT}/{{role}}/rpc", drafts.draft_rpc, methods=["POST"]),
        *(_mark(file) for file in FILES),
        Route("/static/tokens.css", _tokens, methods=["GET"]),
        Mount("/static", _Static(directory=STATIC), name="static"),
    ]


def _sign_in_routes(page: _PageRoute, auth: WebAuth) -> list[Route]:
    """Signing in and out, and choosing a login."""
    return [
        page("/login", auth.login),
        page("/signup", auth.sign_up),
        page("/auth/callback", auth.callback),
        page(CHOOSE_LOGIN_PATH, auth.choose_login),
        _form(CHOOSE_LOGIN_PATH, auth.take_login),
        _form("/logout", auth.logout),
    ]


def _console_routes(page: _PageRoute, site: Site, console: Console) -> list[Route]:
    """The console's pages about a person's apps as a whole."""
    tokens = TokenPages(site)
    return [
        page("/", console.home),
        page("/build", console.build),
        page("/assistants", console.assistants),
        page("/tokens", tokens.tokens),
        _form("/tokens", tokens.make_token),
        _form("/tokens/{token_id:int}/revoke", tokens.revoke_token),
    ]


def _group_routes(page: _PageRoute, site: Site) -> list[Route]:
    """The groups page, the page of each group, and its forms."""
    groups = GroupPages(site)
    return [
        page("/groups", groups.page),
        _form("/groups", groups.make),
        page("/groups/{name}", groups.show),
        *(
            _form(f"/groups/{{name}}/{action}", getattr(groups, action))
            for action in ("accept", "decline", "leave", "invite", "remove", "manager", "delete")
        ),
    ]


def _account_routes(page: _PageRoute, site: Site, accounts: Accounts) -> list[Route]:
    """The account page and its forms."""
    account = AccountPage(site, accounts)
    return [
        page("/account", account.show),
        _form("/account/delete", account.delete),
        _form("/account/verification-email", account.send_email),
    ]


def _draft_routes(
    page: _PageRoute, site: Site, drafts: DraftPages, builder_core: Builder | None
) -> list[Route]:
    """A draft's preview, and with the builder, where its owner uploads a data file."""
    preview = [
        page(_DRAFT, drafts.draft_preview),
        page(f"{_DRAFT}/{{role}}", drafts.draft_role_page),
        page(f"{_DRAFT}/{{role}}/screen", drafts.draft_screen),
    ]
    if builder_core is None:
        return preview
    uploads = Upload(site, builder_core)
    return [*preview, page(UPLOAD_PATH, uploads.show), _form(UPLOAD_PATH, uploads.receive)]


def _manage_routes(
    page: _PageRoute,
    site: Site,
    console: Console,
    builder_core: Builder | None,
    registry: Registry,
) -> list[Route]:
    """The pages where an app's owner manages it, and their forms."""
    history = HistoryPages(site, builder_core, registry)
    sharing, webhooks = SharingPages(site), WebhookPages(site)
    download, data_files = Download(site), DataFiles(site)
    return [
        page(_MANAGE, console.overview),
        page(f"{_MANAGE}/views", console.views_tab),
        page(f"{_MANAGE}/preview", console.old_views_tab),
        page(f"{_MANAGE}/sharing", sharing.sharing),
        page(f"{_MANAGE}/webhooks", webhooks.webhooks_tab),
        _form(f"{_MANAGE}/webhooks", webhooks.add_webhook),
        _form(f"{_MANAGE}/webhooks/{{webhook}}/delete", webhooks.delete_webhook),
        page(f"{_MANAGE}/tools", console.tools),
        page(f"{_MANAGE}/history", history.history),
        page(f"{_MANAGE}/history/{{commit}}", history.change),
        _form(f"{_MANAGE}/history/{{commit}}/undo", history.undo),
        _form(f"{_MANAGE}/versions/{{commit}}/restore", history.restore),
        page(f"{_MANAGE}/errors", console.errors),
        page(f"{_MANAGE}/errors/{{error}}", console.error),
        Route(f"{_MANAGE}/download", download.download),
        page(f"{_MANAGE}/delete", console.delete_page),
        _form(f"{_MANAGE}/delete", console.delete_app),
        page(f"{_MANAGE}/data/{{file:path}}", data_files.show),
        _form(f"{_MANAGE}/share", sharing.share),
        _form(f"{_MANAGE}/share-group", sharing.share_with_group),
        _form(f"{_MANAGE}/groups/{{group}}/{{role}}/remove", sharing.remove_group_share),
        _form(f"{_MANAGE}/members/{{person_id:int}}/{{role}}/remove", sharing.remove_member),
        # An email may hold a slash, which the address carries decoded.
        _form(f"{_MANAGE}/shares/{{email:path}}/{{role}}/remove", sharing.remove_share),
    ]


def _app_routes(
    page: _PageRoute, site: Site, console: Console, pages: AppPages, registry: Registry
) -> list[Route]:
    """Each app's own pages, where people use it: after the forms that accept or decline a
    share of one, and the page where they upload a file for one of its actions."""
    files = FileUploads(site, registry.inputs)
    return [
        _form("/shares/{login}/{app}/accept", console.accept_share),
        _form("/shares/{login}/{app}/decline", console.decline_share),
        page(FILE_UPLOAD_PATH, files.show),
        _form(FILE_UPLOAD_PATH, files.receive),
        page(_APP, pages.open_app),
        page(f"{_APP}/{{role}}", pages.role_page),
        page(f"{_APP}/{{role}}/screen", pages.screen),
        page(INBOX_PATH, pages.inbox_page),
        _form(INBOX_PATH, pages.inbox_add),
    ]


def _how_used(route: Route, settings: Settings) -> Route:
    """`route`'s address and methods on a server with no web sign-in: the one page it has,
    which says how the server is used. Nobody is sent to sign in."""

    async def answer(request: Request) -> Response:
        return how_used_page(request, settings)

    return Route(route.path, answer, methods=route.methods)
