"""The Sharing tab: who an app is shared with, and the forms that share it with an email or a
group and take it back. What a share does, and most of its words, are `cliquet_server.sharing`'s."""

from collections.abc import Awaitable, Callable
from typing import Any
from urllib.parse import quote

import anyio
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from cliquet_server import sharing
from cliquet_server.apps import Live
from cliquet_server.arguments import Refusal
from cliquet_server.db import Database, PersonInfo
from cliquet_server.pages import render
from cliquet_server.roles import NO_ROLE, role_label
from cliquet_server.web_sign_in import WebAuth

from .common import Site, form_value, manage_context, role_uses

# What a change to the app's sharing said: a notice code and the sentence htmx shows, or no
# code and why it was refused.
type _Said = tuple[str | None, str]
# A change to the app's sharing: given the app and the form, it makes the change, or not.
type _Change = Callable[[Live, FormData], Awaitable[_Said]]
# What the Sharing tab says after a change made without htmx: a fixed sentence for each code.
_SHARING_NOTICES = {
    # The same words whether or not the email has an account: see `sharing`.
    "shared": f"Shared. {sharing.WAITS}",
    "owner": "That is the owner's email: the owner holds every role.",
    "member-removed": "Member removed.",
    "share-removed": "Share removed.",
    "group-shared": (
        "Shared with the group: each member who accepted it holds it, and each who joins later."
    ),
    "group-share-removed": "Share with the group removed.",
}


class SharingPages:
    """The Sharing tab and its forms, for the app's owner."""

    def __init__(self, site: Site) -> None:
        self.site = site
        self.apps = site.apps
        self.auth = site.auth

    async def sharing(self, request: Request) -> Response:
        """Who the app is shared with, and the forms that change it."""
        found = await self.site.owned(request)
        if isinstance(found, Response):
            return found
        person, live = found
        context = manage_context(live, "sharing")
        context["sharing"] = await anyio.to_thread.run_sync(
            _sharing_context, self.apps.database, live, person, request, self.auth
        )
        return await self.site.console(request, person, "manage_sharing.html", context)

    async def share(self, request: Request) -> Response:
        """Share the app with an email address, as one role."""

        async def invite(live: Live, form: FormData) -> _Said:
            role = form_value(form.get("role"))
            email = form_value(form.get("email")).strip()
            try:
                return await sharing.share(self.apps, live.info, email, role)
            except (ValueError, Refusal) as error:
                return None, str(error)

        return await self._change_sharing(request, invite)

    async def remove_member(self, request: Request) -> Response:
        """Take one role of the app back from a member: their row's, the others stay."""

        async def remove(live: Live, form: FormData) -> _Said:
            person_id, role = request.path_params["person_id"], request.path_params["role"]
            try:
                await anyio.to_thread.run_sync(
                    self.apps.database.remove_member,
                    live.info.login,
                    live.info.name,
                    person_id,
                    role,
                )
            except ValueError as error:
                return None, str(error)
            return _said("member-removed")

        return await self._change_sharing(request, remove)

    async def remove_share(self, request: Request) -> Response:
        """Cancel a share not yet accepted, named by its email, as `sharing.waiting` lists it:
        whether it waits for a person or for the email's first sign-in."""

        async def remove(live: Live, form: FormData) -> _Said:
            email, role = request.path_params["email"], request.path_params["role"]
            try:
                await anyio.to_thread.run_sync(
                    sharing.revoke, self.apps.database, live.info, email, role
                )
            except ValueError as error:
                return None, str(error)
            return _said("share-removed")

        return await self._change_sharing(request, remove)

    async def share_with_group(self, request: Request) -> Response:
        """Share the app with a group the owner accepted, as one role."""

        async def share(live: Live, form: FormData) -> _Said:
            role = form_value(form.get("role"))
            group = form_value(form.get("group"))
            try:
                said = await sharing.share_with_group(self.apps, live.info, group, role)
            except (ValueError, Refusal) as error:
                return None, str(error)
            return "group-shared", said

        return await self._change_sharing(request, share)

    async def remove_group_share(self, request: Request) -> Response:
        """Take one role of the app back from a group: each member loses it, unless they hold
        it otherwise."""

        async def remove(live: Live, form: FormData) -> _Said:
            group, role = request.path_params["group"], request.path_params["role"]
            unshare = self.apps.database.unshare_from_group
            taken = await anyio.to_thread.run_sync(
                unshare, live.info.login, live.info.name, group, role
            )
            if not taken:
                why = f"{live.info.name} isn't shared with the group {group} as {role_label(role)}."
                return None, why
            return _said("group-share-removed")

        return await self._change_sharing(request, remove)

    async def _change_sharing(self, request: Request, change: _Change) -> Response:
        """Run one change to the app's members, then show the sharing part again.

        htmx gets the sharing part with what the change said. Without htmx, a change that was
        made sends the page back with a notice code, as the address carries nothing else, and
        one that was refused shows the page again with the reason.
        """
        found = await self.site.owned(request)
        if isinstance(found, Response):
            return found
        person, live = found
        form = await request.form()
        htmx = request.headers.get("HX-Request") == "true"
        expired = self.site.expired(request, form)
        if expired is not None:
            if not htmx:
                return expired
            code, message = None, "The form expired. Reload the page and try again."
        else:
            code, message = await change(live, form)
        if not htmx and code is not None:
            done = f"/manage/{live.info.login}/{live.info.name}/sharing?notice={code}"
            return RedirectResponse(done, status_code=303)
        context = manage_context(live, "sharing")
        context["sharing"] = await anyio.to_thread.run_sync(
            _sharing_context, self.apps.database, live, person, request, self.auth, message
        )
        context["sharing"]["refused"] = code is None
        if htmx:
            return render(request, "sharing.html", context)
        page = "manage_sharing.html"
        return await self.site.console(request, person, page, context, status=400)


def _sharing_context(
    database: Database,
    live: Live,
    owner: PersonInfo,
    request: Request,
    auth: WebAuth,
    notice: str | None = None,
) -> dict[str, Any]:
    """The Sharing tab's part: the forms that share the app with an email or with one of the
    owner's groups, and who holds it, each group once."""
    roles = list(live.runtime.manifest["roles"]) or [NO_ROLE]
    login, name = live.info.login, live.info.name
    base = f"/manage/{login}/{name}"
    if notice is None:
        notice = _SHARING_NOTICES.get(request.query_params.get("notice") or "", "")
    group_shares = sharing.group_shares(database, login, name)
    given = {role for _, role in group_shares}
    return {
        "csrf": auth.csrf_token(request) or "",
        "roles": [
            {"value": role, "label": role_label(role), "uses": role_uses(live, role)}
            for role in roles
        ],
        "people": [_person(one, base, given) for one in sharing.people(database, login, name)],
        # The owner shares only with a group they accepted.
        "groups": [one.name for one in database.groups(owner.id) if one.accepted],
        "group_shares": [
            {
                "group": group,
                "role": role_label(role),
                "remove": f"{base}/groups/{group}/{role}/remove",
            }
            for group, role in group_shares
        ],
        "notice": notice[:300],
    }


def _person(held: sharing.Held, base: str, given: set[str]) -> dict[str, Any]:
    """One row of the Sharing tab's people: who holds the app, or whom it waits for, and the
    form that removes them: its address, under `base`, the app's page, and what it does, when
    groups give the roles in `given`. A share not yet accepted shows only its email, whether or
    not that email has an account."""
    if held.accepted:
        status, kept = "member", f"members/{held.person_id}"
        otherwise = ", unless a group gives it to them too" if held.role in given else ""
        outcome = f"They lose this role at once{otherwise}."
    else:
        status, kept = "waiting", f"shares/{quote(held.who, safe='')}"
        outcome = "Their share is cancelled."
    return {
        "who": held.who,
        "email": held.email or "",
        "role": role_label(held.role),
        "status": status,
        "remove": f"{base}/{kept}/{held.role}/remove",
        "outcome": outcome,
    }


def _said(code: str) -> _Said:
    """A change that was made: its notice code and fixed sentence."""
    return code, _SHARING_NOTICES[code]
