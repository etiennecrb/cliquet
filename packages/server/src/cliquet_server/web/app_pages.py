"""An app's own pages, where its owner and members use it: a page for each role, the screen that
draws a view, the screen's calls, the web app a phone installs for each role, and the inbox page
of a role that may add items or handle them."""

from collections.abc import Mapping
from dataclasses import dataclass, replace
from functools import partial
from typing import Any
from urllib.parse import urlencode

import anyio
from starlette.datastructures import UploadFile
from starlette.exceptions import HTTPException
from starlette.requests import Request
from starlette.responses import HTMLResponse, JSONResponse, RedirectResponse, Response

from cliquet.host import answer_rpc, host_page
from cliquet.inbox import WAITING
from cliquet.limits import MAX_INBOX_CONTENT, MAX_INBOX_FILE, MAX_INBOX_FILES, MB
from cliquet.mcp_server import AppServer
from cliquet.tools import INBOX_PAGE, listed
from cliquet_server.app_bar import app_bar
from cliquet_server.app_icon import APPLE_ICON, HOME_ICONS, PNG, icon_path
from cliquet_server.apps import Live
from cliquet_server.db import PersonInfo, Right, may
from cliquet_server.endpoints import (
    NoRole,
    NotStarted,
    Opened,
    Registry,
    ShareWaiting,
    UnknownRole,
    Unopened,
    app_key,
    role_label,
)
from cliquet_server.manifest import accent, language
from cliquet_server.pages import problem, render
from cliquet_server.sandbox_time import HANDLER_HELD

from .build import TOO_LARGE
from .common import (
    Site,
    addresses,
    app_identity,
    content_length,
    foreign_call,
    form_expired,
    form_value,
    no_such_app,
    other_site,
    pick_view,
    readable_size,
    readable_time,
    refusal_text,
    to_login,
)

# The web app's manifest of each role's page, under the page's address: the name has a dot,
# so no role takes it.
WEB_MANIFEST = "manifest.webmanifest"
# Where the installed app opens before its page draws: the page's own background, daisyUI's
# light base.
_WHITE = "#ffffff"
# The one answer for anyone who can't open the role, so it says nothing of the app.
_NO_MANIFEST = {"error": "there is no web app at this address"}
# A manifest is the person's own, as the page it describes: no shared cache keeps it.
_PRIVATE = {"cache-control": "private"}
# A role's inbox page, where a person sees the items and adds one: the add's body may pass
# `MAX_BODY`, up to `MAX_INBOX_UPLOAD`, which the server's `BodyLimit` checks.
INBOX_PATH = "/apps/{login}/{app}/{role}/inbox"
MAX_INBOX_UPLOAD = MAX_INBOX_FILES * MAX_INBOX_FILE + MAX_INBOX_CONTENT + MB
"""The inbox form's request body: an item's files and content, and room for the form's other
fields and the multipart framing."""
# The most items the inbox page lists, newest first: it says how many more there are.
_LISTED = 100
# Files past the most an item keeps that the form may hold, so that the page says how many it
# takes rather than the form going unread.
_SPARE_FILES = 5
# A field of the form: the note, past the most an item keeps, so that the page says so.
_MAX_FIELD = MAX_INBOX_CONTENT + MB
_TOO_MUCH = (
    f"An item takes a note and at most {MAX_INBOX_FILES} files of "
    f"{readable_size(MAX_INBOX_FILE)} each: this was more. Add less at once."
)


def home_name(title: str, role: str, held: list[str]) -> str:
    """The name of a role's page on a home screen: the app's title for a person with one
    role, else the title and the role, so the apps they add for each role tell apart."""
    return title if len(held) <= 1 else f"{title} - {role_label(role)}"


def _json_refusal(
    error: Unopened, login: str, name: str, role: str, headers: Mapping[str, str] | None = None
) -> JSONResponse:
    """Why the person can't open the app as `role`, as JSON, for a call no person reads."""
    if isinstance(error, NoRole):
        status, message = 403, f"you don't have the role {role} for this app"
    elif isinstance(error, UnknownRole):
        status, message = 404, str(error)
    elif isinstance(error, NotStarted) and error.retry_after is not None:
        # The month's sandbox time is used: the sentence says until when.
        status, message = 429, error.why
        headers = {**(headers or {}), "Retry-After": str(error.retry_after)}
    elif isinstance(error, NotStarted):
        status, message = 503, f"the app can't be started: {error.why}"
    else:
        status, message = 404, f"there is no app {login}/{name}"
    return JSONResponse({"error": message}, status_code=status, headers=headers)


@dataclass(frozen=True)
class InboxForm:
    """What the inbox form shows: what came of the person's add, `said`, a refusal when
    `failed`, and what their form held, to send again."""

    said: str | None = None
    failed: bool = False
    kind: str = ""
    subject: str = ""
    text: str = ""


def _inbox_context(
    kinds: Mapping[str, Mapping[str, Any]], action: str, form: InboxForm
) -> dict[str, Any] | None:
    """The inbox form's context: the kinds the role may add, where the form goes, what it
    holds and its limits, or None for a role that may add none."""
    if not kinds:
        return None
    return {
        "id": "inbox",
        "action": action,
        "kinds": [
            {"name": name, "description": kind["description"]} for name, kind in kinds.items()
        ],
        "panel": form,
        "files": MAX_INBOX_FILES,
        "file_size": readable_size(MAX_INBOX_FILE),
    }


def _listed_item(item: Mapping[str, Any]) -> dict[str, Any]:
    """An item as the inbox page lists it: when it was added, as a person reads it, and why
    the app didn't apply it, in their words when the month's sandbox time held its handler."""
    held = item["refusal"] == HANDLER_HELD
    refusal = "the month's sandbox time is used." if held else item["refusal"]
    return {**item, "added_text": readable_time(item["added"]), "refusal": refusal}


def _inbox_problem(
    kinds: Mapping[str, Any], given: InboxForm, files: list[UploadFile]
) -> tuple[str, int] | None:
    """Why the inbox form can't add an item, in a person's words, with its status, or None:
    a kind the role may not add, nothing to add, or past the inbox's limits."""
    if given.kind not in kinds:
        return "Choose one of the kinds of item offered here.", 403
    if not (given.subject.strip() or given.text.strip() or files):
        return "Write a note or choose a file to add.", 400
    if len(given.subject.encode()) + len(given.text.encode()) > MAX_INBOX_CONTENT:
        return (
            f"The subject and note are at most {readable_size(MAX_INBOX_CONTENT)} together: "
            "shorten the note, or send the rest as a file.",
            413,
        )
    if len(files) > MAX_INBOX_FILES:
        return (
            f"An item takes at most {MAX_INBOX_FILES} files, and you chose {len(files)}: add "
            "the rest as another item.",
            413,
        )
    names = [file.filename for file in files]
    for file in files:
        if file.size is None or file.size > MAX_INBOX_FILE:
            return (
                f"{file.filename} is bigger than {readable_size(MAX_INBOX_FILE)}, the most an "
                "item keeps of a file: share a link to it in the note instead.",
                413,
            )
        if names.count(file.filename) > 1:
            return f"Two files are named {file.filename}: rename one.", 400
    return None


def _added_text(server: AppServer, key: str) -> str | None:
    """What came of the item of `key` that the person just added from this page, in their
    words: None for any other item, so no one reads another's by its key."""
    item = server.runtime.inbox.load(key)
    if (
        item is None
        or item.source != INBOX_PAGE
        or item.by is None
        or item.by.id != server.caller.id
        or item.kind not in server.adds
    ):
        return None
    added = f"Added to the inbox as {item.key}."
    if not server.adds[item.kind].get("handler"):
        return f"{added} It waits for an agent." if item.status == WAITING else added
    if item.status != WAITING:
        return f"{added} The app applied it."
    if item.refusal is not None:
        if item.refusal["message"] == HANDLER_HELD:
            return (
                f"{added} It waits for an agent: the month's sandbox time is used, so the app "
                "didn't apply it."
            )
        return (
            f"{added} The app didn't apply it, so it waits for an agent: {item.refusal['message']}"
        )
    return f"{added} It waits for an agent."


class AppPages:
    """The pages of an app, for each person who may open it."""

    def __init__(self, site: Site, registry: Registry) -> None:
        self.apps = site.apps
        self.settings = site.settings
        self.auth = site.auth
        self.site = site
        self.registry = registry

    async def open_app(self, request: Request) -> Response:
        """Open the app on the first role the person holds."""
        login, name = request.path_params["login"], request.path_params["app"]
        person = await self.auth.person(request)
        if person is None:
            return to_login(request)
        try:
            opened = await self.registry.open_for(person, login, name, None)
        except NoRole:
            return problem(request, 403, "You don't have a role", "You don't have a role here.")
        except Unopened as error:
            return self._refusal(request, error, prompt=True)
        return RedirectResponse(f"/apps/{login}/{name}/{opened.address}", status_code=303)

    async def role_page(self, request: Request) -> Response:
        """The app's page for one role: its screens, which draw the app's bar, and how to use
        it from an assistant."""
        login, name = request.path_params["login"], request.path_params["app"]
        role = request.path_params["role"]
        found = await self._opened(request, login, name, role, prompt=True)
        if isinstance(found, Response):
            return found
        return await self._page(request, *found)

    async def inbox_page(self, request: Request) -> Response:
        """The app's inbox for one role: the items waiting or claimed that it sees, and the
        form to add one for a role that may, with what came of the item `?added` names."""
        login, name = request.path_params["login"], request.path_params["app"]
        role = request.path_params["role"]
        found = await self._opened(request, login, name, role, prompt=True)
        if isinstance(found, Response):
            return found
        _, opened = found
        server = opened.server
        if not (server.adds or server.handles):
            why = "Your role can't add items to this app's inbox, nor read them."
            return problem(request, 403, "You can't use the inbox here", why)
        added = request.query_params.get("added")
        said = None
        if added is not None:
            said = await anyio.to_thread.run_sync(_added_text, server, added)
        return await self._inbox(request, opened, InboxForm(said))

    async def inbox_add(self, request: Request) -> Response:
        """Add an item to the app's inbox, as the signed-in person and role, from the inbox
        page's form: a kind the role may add, a subject, a note and files, within the inbox's
        limits. Then back to the inbox page, which says what came of it.

        Everything that needs no body is checked before the body is read: the site the form
        came from, the person, their role, and the body's size. The form's token is checked
        right after, then each file's size before it is read.
        """
        login, name = request.path_params["login"], request.path_params["app"]
        role = request.path_params["role"]
        if other_site(request, self.settings):
            return form_expired(request)
        found = await self._opened(request, login, name, role)
        if isinstance(found, Response):
            return found
        person, opened = found
        server = opened.server
        if not server.adds:
            why = "Your role can't add items to this app's inbox."
            return problem(request, 403, "You can't add items here", why)

        async def refused(said: str, status: int, form: InboxForm | None = None) -> Response:
            given = replace(form or InboxForm(), said=said, failed=True)
            response = await self._inbox(request, opened, given)
            response.status_code = status
            return response

        if request.scope.get(TOO_LARGE):
            return await refused(_TOO_MUCH, 413)
        try:
            length = content_length(request.headers)
        except ValueError:
            length = None
        if length is None:
            return problem(request, 411, "The form has no size", "Send it from the inbox page.")
        try:
            async with request.form(
                max_files=MAX_INBOX_FILES + _SPARE_FILES, max_fields=8, max_part_size=_MAX_FIELD
            ) as form:
                if not self.auth.csrf_ok(request, form_value(form.get("csrf"))):
                    return form_expired(request)
                given = InboxForm(
                    kind=form_value(form.get("kind")),
                    subject=form_value(form.get("subject")),
                    text=form_value(form.get("text")),
                )
                # A form sent with no file chosen holds an empty part with no name.
                chosen = [
                    file
                    for file in form.getlist("files")
                    if isinstance(file, UploadFile) and file.filename
                ]
                problem_with = _inbox_problem(server.adds, given, chosen)
                if problem_with is not None:
                    return await refused(*problem_with, form=given)
                files = {str(file.filename): await file.read() for file in chosen}
        except HTTPException:
            return await refused(_TOO_MUCH, 400)
        # Past the month's sandbox time the item is still added: the app's server holds its
        # kind's handler, the app's code, and keeps why on the item.
        with self.site.counted(app_key(login, name), f"{login}/{name}", person.login) as over:
            if over is not None:
                return await refused(refusal_text(over), 429, given)
            add = partial(server.inbox_add_from_page, given.kind, given.subject, given.text, files)
            answer = await anyio.to_thread.run_sync(add, limiter=server.limiter)
        if isinstance(answer, str):
            return await refused(answer, 400, given)
        # Post, redirect, get: reloading the page doesn't add the item again.
        here = f"/apps/{login}/{name}/{role}/inbox?{urlencode({'added': answer['key']})}"
        return RedirectResponse(here, status_code=303)

    async def _inbox(self, request: Request, opened: Opened, form: InboxForm) -> Response:
        """The inbox page of the role the app was opened as: the items it sees, newest first,
        then the form to add one, holding `form`, for a role that may."""
        login, name = request.path_params["login"], request.path_params["app"]
        role = request.path_params["role"]
        server = opened.server
        read = partial(server.runtime.inbox_current, server.caller, _LISTED)
        items, more = await anyio.to_thread.run_sync(read)
        manifest = server.runtime.manifest
        page = f"/apps/{login}/{name}/{role}"
        context = {
            **app_identity(opened.live.info, manifest),
            "icon_href": icon_path(opened.live.info),
            "accent": accent(manifest),
            "page": page,
            "items": [_listed_item(item) for item in items],
            "more": more,
            # Whether the role handles a kind, whose items it sees all of, and whether it only
            # adds another, whose items it sees only those it added.
            "handles": bool(server.handles),
            "mine_only": bool(server.adds.keys() - server.handles.keys()),
            "inbox": _inbox_context(server.adds, f"{page}/inbox", form),
            "csrf": self.auth.csrf_token(request) or "",
        }
        return render(request, "inbox.html", context)

    async def _page(self, request: Request, person: PersonInfo, opened: Opened) -> Response:
        """The app's page for the role it was opened as."""
        login, name = request.path_params["login"], request.path_params["app"]
        role = request.path_params["role"]
        server = opened.server
        picked = pick_view(request, server)
        if isinstance(picked, Response):
            return picked
        live, held = await self._made_from(person, opened)
        manifest = server.runtime.manifest
        identity = app_identity(live.info, manifest)
        here = f"/apps/{login}/{name}"
        context = {
            **identity,
            # The icon its own page links in a browser's tab: the one its endpoint gives a
            # client, or none for Cliquet's mark.
            "icon_href": icon_path(live.info),
            # What a phone adds to its home screen: the page as a web app of its own.
            "manifest_href": f"{here}/{role}/{WEB_MANIFEST}",
            "home_icon": f"{here}/{APPLE_ICON}",
            "home_name": home_name(identity["title"], role, held),
            "accent": accent(manifest),
            "role": role,
            # A role without screens has no bar: its page links the person's other roles, and
            # Manage for the owner, while they may build.
            "roles": held,
            "owner": person.login == login and may(person, Right.BUILD),
            "inbox": bool(server.adds or server.handles),
            **picked,
            **addresses(self.site, live),
        }
        return render(request, "app.html", context)

    async def _made_from(self, person: PersonInfo, opened: Opened) -> tuple[Live, list[str]]:
        """The app the opened server was made from, and the roles the person holds there: the
        app now live, if a publish just replaced the one the server was opened on."""
        live, server = opened.live, opened.server
        if live.runtime is server.runtime:
            return live, opened.held
        login, name = live.info.login, live.info.name
        current = self.apps.current(login, name)
        live = current if current is not None else await self.apps.started(login, name)
        held = await anyio.to_thread.run_sync(self.apps.held_roles, person, live)
        return live, held

    async def web_manifest(self, request: Request) -> Response:
        """The role's page as a web app a phone installs: its name, address, colours and
        icons. Only for a person who may open the page, as its session says: anyone else is
        told there is none, with nothing of the app, never sent to sign in."""
        login, name = request.path_params["login"], request.path_params["app"]
        role = request.path_params["role"]
        person = await self.auth.person(request)
        if person is None:
            return JSONResponse(_NO_MANIFEST, status_code=404, headers=_PRIVATE)
        try:
            opened = await self.registry.open_for(person, login, name, role)
        except NotStarted as error:
            return _json_refusal(error, login, name, role, _PRIVATE)
        except Unopened:
            return JSONResponse(_NO_MANIFEST, status_code=404, headers=_PRIVATE)
        manifest = opened.server.runtime.manifest
        title = app_identity(opened.live.info, manifest)["title"]
        tint = accent(manifest)
        here = f"/apps/{login}/{name}"
        # The page itself, with no trailing slash: where the app opens, what it is known by,
        # and every address it keeps in its own window, its screens' frames included.
        page = f"{here}/{role}"
        named = home_name(title, role, opened.held)
        icons = [
            {
                "src": f"{here}/{file}",
                "sizes": f"{icon.size}x{icon.size}",
                "type": PNG,
                "purpose": purpose,
            }
            for purpose in ("any", "maskable")
            for file, icon in HOME_ICONS.items()
            if icon.listed
        ]
        content: dict[str, Any] = {
            "id": page,
            "name": named,
            "short_name": named,
            "start_url": page,
            "scope": page,
            "display": "standalone",
            "background_color": _WHITE,
            "icons": icons,
        }
        # An app's bar takes its accent, as the page's own meta does, else the browser's.
        if tint is not None:
            content["theme_color"] = tint
        # The app's screens are in English when it declares no language.
        content["lang"] = language(manifest) or "en"
        return JSONResponse(content, media_type="application/manifest+json", headers=_PRIVATE)

    async def screen(self, request: Request) -> Response:
        """The frame that draws the app's screens for one role. With `?bar`, as the role's
        page asks, the screen wears the app's bar and fills the window; without it, as in the
        console's Screens tab, it is the screen alone."""
        login, name = request.path_params["login"], request.path_params["app"]
        role = request.path_params["role"]
        found = await self._opened(request, login, name, role)
        if isinstance(found, Response):
            return found
        if "bar" not in request.query_params:
            return HTMLResponse(host_page())
        person, opened = found
        live, held = await self._made_from(person, opened)
        # Its links are the site's own paths: the page opens them where it is served.
        bar = app_bar("browser", "", person, live.info, opened.server, role, held)
        return HTMLResponse(host_page(bar=bar))

    async def rpc(self, request: Request) -> Response:
        """Answer a call from a screen, as the signed-in person and role."""
        login, name = request.path_params["login"], request.path_params["app"]
        role = request.path_params["role"]
        refused = foreign_call(request, self.settings)
        if refused is not None:
            return JSONResponse({"error": refused}, status_code=403)
        person = await self.auth.person(request)
        if person is None:
            return JSONResponse({"error": "sign in to use this app"}, status_code=401)
        try:
            opened = await self.registry.open_for(person, login, name, role)
        except Unopened as error:
            return _json_refusal(error, login, name, role)
        key, who = app_key(login, name), person.login
        with self.site.screen_call(key, f"{login}/{name}", who, login) as over:
            if over is not None:
                return over
            return await answer_rpc(opened.server, await request.body())

    async def _opened(
        self, request: Request, login: str, name: str, role: str, *, prompt: bool = False
    ) -> tuple[PersonInfo, Opened] | Response:
        """The person and the app opened for them as this role, or the page that refuses it.
        With `prompt`, a share that waits for the person is shown, for them to accept."""
        person = await self.auth.person(request)
        if person is None:
            return to_login(request)
        try:
            return person, await self.registry.open_for(person, login, name, role)
        except Unopened as error:
            return self._refusal(request, error, prompt=prompt)

    def _refusal(self, request: Request, error: Unopened, *, prompt: bool) -> Response:
        """The page that says why the person can't open the app. With `prompt`, a share that
        waits for them, with only what Cliquet knows itself; else the page of a missing app."""
        login, name = request.path_params["login"], request.path_params["app"]
        if isinstance(error, ShareWaiting) and prompt:
            context = {
                "login": login,
                "name": name,
                "roles": listed([role_label(role) for role in error.roles]),
                "csrf": self.auth.csrf_token(request) or "",
            }
            return render(request, "accept_share.html", context)
        if isinstance(error, NoRole):
            why = f"You don't have the role {error.role} for this app."
            return problem(request, 403, "That role isn't yours", why)
        if isinstance(error, UnknownRole):
            why = error.listed or f"There is no role {error.role} here."
            return problem(request, 404, "No such role", why)
        if isinstance(error, NotStarted):
            return problem(request, 503, "The app can't be started", error.why)
        return no_such_app(request, login, name)
