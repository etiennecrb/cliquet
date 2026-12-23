"""The list of the person's apps, with the state of each, and what waits for them."""

from functools import partial
from typing import Any

import anyio
import mcp_types as types

from cliquet.errors import report_unexpected
from cliquet.results import compact
from cliquet_server.apps import Apps, AppStarting, UnknownApp
from cliquet_server.builder import Builder
from cliquet_server.builder.errors import not_shared_yet
from cliquet_server.db import AppInfo, Database, PersonInfo
from cliquet_server.endpoints import why_not_started
from cliquet_server.executor import SandboxError
from cliquet_server.roles import groups_through, held_roles
from cliquet_server.settings import has_web_sign_in
from cliquet_server.tokens import ApiToken
from cliquet_server.tooling import OPEN_PAGE, answer

from .names import ACCEPT, DECLINE, DESCRIBE, RUN, SHOW


class Listing:
    """Lists the apps a person may use, for `list_apps`."""

    def __init__(self, apps: Apps, base_url: str, builder: Builder | None = None) -> None:
        self.apps = apps
        self.base_url = base_url
        # What says whether an app's draft changed: none where nobody builds.
        self.builder = builder
        # Whether the console and the apps' pages are there to give, with web sign-in.
        self.pages = has_web_sign_in(apps.settings)

    async def list_apps(
        self, person: PersonInfo, draws_screens: bool = False, agent: ApiToken | None = None
    ) -> types.CallToolResult:
        """The apps the person may use, with the draft and publish state of their own and the
        groups each comes through, the shares and groups waiting for them, and how to show the
        person one, as the host can. For `agent`, a token limited to a group, only the group's
        apps, with the roles it gives, and the apps it started for the group, the only ones
        whose draft it is told of, with nothing waiting and no console."""
        database = self.apps.database
        group = None if agent is None else agent.group
        visible = await anyio.to_thread.run_sync(
            partial(database.visible_apps, person.login, only_group=group)
        )
        roles = await anyio.to_thread.run_sync(partial(database.roles, person.id, only_group=group))
        builds: set[tuple[str, str]] = set()
        if group is not None:
            built = await anyio.to_thread.run_sync(database.built_for_group, person.login, group)
            builds = {(info.login, info.name) for info in built}
            shown = {(info.login, info.name) for info in visible}
            visible += [info for info in built if (info.login, info.name) not in shown]
            visible.sort(key=lambda info: (info.login, info.name))
        # A member's roles are read from the database: listing wakes no other owner's sandbox.
        held, through = held_roles(roles), groups_through(roles)
        rows = []
        for info in visible:
            if info.published_at is None and info.login != person.login:
                continue
            key = (info.login, info.name)
            # An app a group's token only uses was made elsewhere: nothing of its draft is said.
            draft = group is None or key in builds
            row = await self._row(person, info, held.get(key, []), owns=group is None, draft=draft)
            if through.get(key):
                row["groups"] = through[key]
            if group is not None and info.published_at is not None and key not in held:
                # Started for the group, and published, but the group doesn't have it yet:
                # said unless the row has a problem already, such as a start that failed.
                row.setdefault("problem", not_shared_yet(info.name, group, published=True))
            rows.append(row)
        waiting: list[dict[str, Any]] = []
        if group is None:
            waiting = await anyio.to_thread.run_sync(_waiting_for, database, person)
        data: dict[str, Any] = {"apps": rows, "waiting": waiting}
        if self.pages and group is None:
            data["console"] = f"{self.base_url}/"
        shows = self._shows(draws_screens, group)
        lead = f"Call {DESCRIBE} on an app before you use it. {shows}"
        if waiting:
            lead += (
                f" Some apps or groups wait for the person to accept them: say so, and call "
                f"{ACCEPT} or {DECLINE} only if they ask you to."
            )
        return answer(f"{lead}\n\n{compact(data)}", data)

    def _shows(self, draws_screens: bool, group: str | None) -> str:
        """How to show the person one of the apps `list_apps` gives, as the host and the server
        can: its view, its page, or the console, for every app of theirs. With `group`, the one
        a token is limited to, no console: it shows all their apps, and none but the group's
        reach this token."""
        if draws_screens and (group is not None or not self.pages):
            return f"Show the person the app they mean with {SHOW}."
        if not self.pages:
            # No console, and no app's page: a view is all there is to show.
            return (
                f"This server has no web pages: {SHOW} says what an app's view shows, and "
                f"you answer the person with {RUN}."
            )
        if group is not None:
            return (
                "Each app's page is a web page the person uses: open the page of the app "
                f"they mean. {OPEN_PAGE}"
            )
        if draws_screens:
            return (
                f"Show the person the app they mean with {SHOW}. The console, which shows all "
                f"their apps, is a web page: open it when they ask what they have. {OPEN_PAGE}"
            )
        return (
            "Each app's page, and the console, which shows them all, are web pages the "
            "person uses: open the page of the app they mean, or the console when they "
            f"asked what they have. {OPEN_PAGE}"
        )

    async def _row(
        self, person: PersonInfo, info: AppInfo, member: list[str], *, owns: bool, draft: bool
    ) -> dict[str, Any]:
        """One of the person's apps, with the roles they hold: `member`, as `Database.roles`
        reads them, for an app they don't own, or don't hold as its owner, unless `owns`. With
        `draft`, one of their own says whether it is published and its draft changed."""
        row: dict[str, Any] = {
            "app": f"{info.login}/{info.name}",
            "owner": info.login,
            "description": info.description,
            "roles": None,
        }
        # A draft never published has no page yet, and a server with no web sign-in none.
        if self.pages and info.published_at is not None:
            row["page"] = f"{self.base_url}/apps/{info.login}/{info.name}"
        if info.login == person.login:
            if draft:
                row["published"] = info.published_at is not None
            if draft and self.builder is not None:
                changed = self.builder.workshop.changed
                row["changed"] = await anyio.to_thread.run_sync(changed, info.login, info)
            if info.published_at is None:
                # A draft never published: it has no roles to hold.
                return row
        # A start that failed a moment ago is said at once: the list starts nothing to know it.
        failed = self.apps.failed(info.login, info.name)
        if failed is not None:
            why = why_not_started(failed, person.login, info.login, info.name, self.apps.settings)
            row["problem"] = f"It can't be started: {why}"
        if info.login != person.login or not owns:
            row["roles"] = member
            await self._count_needs_you(row, info, owner=False, roles=member)
            return row
        await self._count_needs_you(row, info, owner=True, roles=[])
        # The owner holds every role, kept at publish: a list starts only an app published
        # before they were, and never waits for it, as it names the apps the person may open.
        try:
            row["roles"] = await self.apps.declared_roles(info.login, info.name, wait=0)
        except AppStarting:
            row["problem"] = "It isn't ready yet: list your apps again in a minute, or open it."
        except SandboxError as error:
            why = why_not_started(error, person.login, info.login, info.name, self.apps.settings)
            row["problem"] = f"It can't be started: {why}"
        except UnknownApp:
            row["problem"] = "It isn't published."
        return row

    async def _count_needs_you(
        self, row: dict[str, Any], info: AppInfo, *, owner: bool, roles: list[str]
    ) -> None:
        """Give `row`, of an app whose actions complete something or that has an effect,
        `needs_you`: how many items of what needs you it has for its owner, or for a member
        holding `roles`. It reads the app's files and its kept manifest, so it starts nothing:
        an app whose manifest isn't kept yet goes without, as one that completes nothing, and
        so does one whose files can't be read, which leaves the rest of the list as it is."""
        try:
            count = await anyio.to_thread.run_sync(
                partial(self.apps.needs_you_count, info.login, info.name, owner=owner, roles=roles)
            )
        except Exception as error:
            report_unexpected(error, f"what needs you in {info.login}/{info.name}")
            return
        if count is not None:
            row["needs_you"] = count


def _waiting_for(database: Database, person: PersonInfo) -> list[dict[str, Any]]:
    """What waits for the person to accept, as `LIST` gives it: each app's share, then each
    group's invitation, with who invited them, None for the embedding app."""
    shares: list[dict[str, Any]] = [
        {"app": f"{share.login}/{share.name}", "owner": share.login, "role": share.role}
        for share in database.pending_shares(person.id)
    ]
    groups = [
        {"group": one.name, "invited_by": database.group_inviter(person.id, one.name)}
        for one in database.groups(person.id)
        if not one.accepted
    ]
    return shares + groups
