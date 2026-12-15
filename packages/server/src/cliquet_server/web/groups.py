"""The Groups pages: the groups the signed-in person is in, the invitations waiting for them and
the form that makes a group, and each group's own page, with the forms its managers change it
with. A group's page is its members' alone, those waiting included: to anyone else, it is
missing."""

from collections.abc import Callable
from typing import Any

import anyio
from starlette.datastructures import FormData
from starlette.requests import Request
from starlette.responses import RedirectResponse, Response

from cliquet_server.db import Database, PersonGroup, PersonInfo, Right, may
from cliquet_server.endpoints import role_label
from cliquet_server.pages import problem

from .common import Site, form_expired, form_value, to_login

# What an invitation says, the same whether or not the email has an account: see
# `Database.invite_to_group`.
INVITE_WAITS = (
    "They join once they sign in with this email and accept the group. Cliquet sends no email: "
    "tell them."
)
# What the Groups pages say after a change: a fixed sentence for each code, so an address can't
# put words of its own on a page of Cliquet's.
NOTICES = {
    "made": "Group made. You manage it: invite people by email.",
    "joined": "You joined the group. Each app shared with it is under Shared with you now.",
    "declined": "You declined the group. It gives you nothing.",
    "left": (
        "You left the group. Its apps no longer reach you through it, and yours are no longer "
        "shared with it."
    ),
    "deleted": "The group is deleted, with its members and its shares.",
    "invited": f"Invited. {INVITE_WAITS}",
    "removed": "Removed from the group.",
    "manager": "They manage the group now.",
    "not-manager": "They no longer manage the group.",
}
# A change to a group, run in a thread: given the person, the group's name and the form, it
# makes the change and gives the address to go to, or raises `ValueError` with why not.
type _Change = Callable[[PersonInfo, str, FormData], str]


def waiting_groups(database: Database, person: PersonInfo) -> list[dict[str, Any]]:
    """The groups the person is invited to and hasn't accepted yet, with who invited them."""
    return [
        {"name": one.name, "inviter": database.group_inviter(person.id, one.name)}
        for one in database.groups(person.id)
        if not one.accepted
    ]


class GroupPages:
    """The Groups page, each group's page, and their forms, for the signed-in person."""

    def __init__(self, site: Site) -> None:
        self.site = site
        self.apps = site.apps
        self.database = site.apps.database
        self.auth = site.auth

    async def page(self, request: Request) -> Response:
        """The groups the person is in, those waiting for them, and the form that makes one."""
        person = await self.auth.person(request)
        if person is None:
            return to_login(request)
        notice = NOTICES.get(request.query_params.get("notice") or "", "")
        return await self._list_page(request, person, notice=notice)

    async def make(self, request: Request) -> Response:
        """Make a group, which the person manages, then open its page. A refused name comes
        back as typed, with why."""
        posted = await self._posted(request)
        if isinstance(posted, Response):
            return posted
        person, form = posted
        name = form_value(form.get("name"))
        try:
            made = await anyio.to_thread.run_sync(
                lambda: self.database.make_group(name, self.apps.now(), by=person.id)
            )
        except ValueError as error:
            return await self._list_page(request, person, refusal=str(error), name=name)
        return RedirectResponse(f"/groups/{made.name}?notice=made", status_code=303)

    async def show(self, request: Request) -> Response:
        """A group's page, for its members: what a member sees, or for one invited, who
        invited them and the forms that answer."""
        person = await self.auth.person(request)
        if person is None:
            return to_login(request)
        name = request.path_params["name"]
        place = await self._place(person, name)
        if place is None:
            return _no_such_group(request, name)
        notice = NOTICES.get(request.query_params.get("notice") or "", "")
        return await self._group_page(request, person, place, notice=notice)

    async def accept(self, request: Request) -> Response:
        """Accept a group the person is invited to: every app shared with it reaches them, now
        and later. Then open the group, or from the home page, go home."""
        posted = await self._posted(request)
        if isinstance(posted, Response):
            return posted
        person, form = posted
        name = request.path_params["name"]
        accepted = await anyio.to_thread.run_sync(
            self.database.accept_group, person.id, name, self.apps.now()
        )
        if not accepted:
            return _nothing_waits(request, name)
        if form_value(form.get("home")):
            return RedirectResponse("/?notice=group-accepted", status_code=303)
        return RedirectResponse(f"/groups/{name}?notice=joined", status_code=303)

    async def decline(self, request: Request) -> Response:
        """Decline a group the person is invited to."""
        posted = await self._posted(request)
        if isinstance(posted, Response):
            return posted
        person, form = posted
        name = request.path_params["name"]
        declined = await anyio.to_thread.run_sync(self.database.decline_group, person.id, name)
        if not declined:
            return _nothing_waits(request, name)
        if form_value(form.get("home")):
            return RedirectResponse("/?notice=group-declined", status_code=303)
        return RedirectResponse("/groups?notice=declined", status_code=303)

    async def leave(self, request: Request) -> Response:
        """Leave a group the person accepted, as `Database.leave_group` does."""

        def leave(person: PersonInfo, name: str, form: FormData) -> str:
            self.database.leave_group(person.id, name)
            return "/groups?notice=left"

        return await self._change(request, leave)

    async def invite(self, request: Request) -> Response:
        """Invite an email to the group, for a manager: the same answer whether or not the
        email has an account."""

        def invite(person: PersonInfo, name: str, form: FormData) -> str:
            email = form_value(form.get("email"))
            self.database.invite_to_group(name, email, self.apps.now(), by=person.id)
            return f"/groups/{name}?notice=invited"

        return await self._change(request, invite)

    async def remove(self, request: Request) -> Response:
        """Remove a member, by login, or someone invited, by email, for a manager."""

        def remove(person: PersonInfo, name: str, form: FormData) -> str:
            who = form_value(form.get("who"))
            if not self.database.remove_from_group(name, who, by=person.id):
                raise ValueError(f"Nobody named {who} is in {name}: nothing was removed.")
            return f"/groups/{name}?notice=removed"

        return await self._change(request, remove)

    async def manager(self, request: Request) -> Response:
        """Make a member one of the group's managers, or no longer one, for a manager."""

        def manager(person: PersonInfo, name: str, form: FormData) -> str:
            makes = form_value(form.get("manager")) == "yes"
            login = form_value(form.get("login"))
            self.database.set_manager(name, login, makes, by=person.id)
            return f"/groups/{name}?notice={'manager' if makes else 'not-manager'}"

        return await self._change(request, manager)

    async def delete(self, request: Request) -> Response:
        """Delete the group, for a manager, once they typed its name exactly: its members and
        shares go, and the tokens limited to it are revoked."""

        def delete(person: PersonInfo, name: str, form: FormData) -> str:
            if form_value(form.get("confirm")) != name:
                raise ValueError(f"Nothing was deleted: type the group's name, {name}, exactly.")
            self.database.delete_group(name, by=person.id)
            return "/groups?notice=deleted"

        return await self._change(request, delete)

    async def _change(self, request: Request, change: _Change) -> Response:
        """Run one change to a group the person accepted, then go where it says. A refused one
        shows the group's page again with why. To anyone else, the group is missing."""
        posted = await self._posted(request)
        if isinstance(posted, Response):
            return posted
        person, form = posted
        name = request.path_params["name"]
        place = await self._place(person, name)
        if place is None or not place.accepted:
            return _no_such_group(request, name)
        try:
            target = await anyio.to_thread.run_sync(change, person, name, form)
        except ValueError as error:
            email = form_value(form.get("email"))
            return await self._group_page(
                request, person, place, refusal=str(error), status=400, email=email
            )
        return RedirectResponse(target, status_code=303)

    async def _posted(self, request: Request) -> tuple[PersonInfo, FormData] | Response:
        """The signed-in person and the form they sent with its token, or the answer that
        refuses them."""
        person = await self.auth.person(request)
        if person is None:
            return to_login(request)
        form = await request.form()
        if not self.auth.csrf_ok(request, form_value(form.get("csrf"))):
            return form_expired(request)
        return person, form

    async def _place(self, person: PersonInfo, name: str) -> PersonGroup | None:
        """The person's place in the group with this name, accepted or waiting, if any."""
        groups = await anyio.to_thread.run_sync(self.database.groups, person.id)
        return next((one for one in groups if one.name == name), None)

    async def _list_page(
        self,
        request: Request,
        person: PersonInfo,
        *,
        notice: str = "",
        refusal: str = "",
        name: str = "",
    ) -> Response:
        """The Groups page: 400 for a refused form, which comes back as it was sent."""
        groups = await anyio.to_thread.run_sync(self.database.groups, person.id)
        waiting = await anyio.to_thread.run_sync(waiting_groups, self.database, person)
        context = {
            "here": "/groups",
            "notice": notice,
            "refusal": refusal[:300],
            "name": name[:100],
            "waiting": waiting,
            "groups": [
                {"name": one.name, "manager": one.manager} for one in groups if one.accepted
            ],
            "makes_groups": may(person, Right.BUILD),
        }
        response = await self.site.console(request, person, "groups.html", context)
        if refusal:
            response.status_code = 400
        return response

    async def _group_page(
        self,
        request: Request,
        person: PersonInfo,
        place: PersonGroup,
        *,
        notice: str = "",
        refusal: str = "",
        status: int = 200,
        email: str = "",
    ) -> Response:
        """A group's page, as the person may see it."""
        group = await anyio.to_thread.run_sync(_group_context, self.database, person, place)
        if group is None:
            return _no_such_group(request, place.name)
        context = {
            "here": "/groups",
            "group": group,
            "notice": notice,
            "refusal": refusal[:300],
            "email": email[:320],
        }
        response = await self.site.console(request, person, "group.html", context)
        response.status_code = status
        return response


def _group_context(
    database: Database, person: PersonInfo, place: PersonGroup
) -> dict[str, Any] | None:
    """What a group's page shows the person, or None once the group is gone. One invited sees
    only the group's name and who invited them. A member sees its members, by login, and the
    apps shared with it. A manager also sees who is invited, by the email they were invited
    with, sorted, so that nothing tells whether an email has an account."""
    name = place.name
    if not place.accepted:
        return {"name": name, "accepted": False, "inviter": database.group_inviter(person.id, name)}
    info = database.group(name)
    if info is None:
        return None
    reached = {
        (one.login, one.name)
        for one in database.visible_apps(person.login)
        if one.published_at is not None
    }
    members = sorted(info.members, key=lambda one: (not one.manager, one.login))
    return {
        "name": name,
        "accepted": True,
        "manager": place.manager,
        "members": [
            {"login": one.login, "manager": one.manager, "you": one.login == person.login}
            for one in members
        ],
        "shares": [
            {
                "app": f"{one.login}/{one.name}",
                "role": role_label(one.role),
                "href": f"/apps/{one.login}/{one.name}"
                if (one.login, one.name) in reached
                else None,
            }
            for one in sorted(info.shares, key=lambda one: (one.login, one.name, one.role))
        ],
        "waiting": sorted(one.email for one in info.waiting) if place.manager else [],
    }


def _no_such_group(request: Request, name: str) -> Response:
    """The page for a group that is missing, or that the person isn't in."""
    return problem(request, 404, "No such group", f"There is no group {name} here.")


def _nothing_waits(request: Request, name: str) -> Response:
    """The page for a group whose invitation doesn't wait for the person."""
    return problem(request, 404, "Nothing to accept", f"No invitation to {name} waits for you.")
