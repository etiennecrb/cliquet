"""What others offer the person, an app or a group: they accept it, decline it or leave it."""

import anyio
import mcp_types as types

from cliquet.words import listed
from cliquet_server.apps import Apps
from cliquet_server.arguments import Refusal, either_group, group_name, pick_app
from cliquet_server.db import PersonInfo
from cliquet_server.roles import role_label
from cliquet_server.tooling import answer

from .names import DESCRIBE, LIST


class Shares:
    """Answers the person's tools on shares and groups. A call it refuses raises `Refusal`."""

    def __init__(self, apps: Apps) -> None:
        self.apps = apps

    async def accept_share(
        self, person: PersonInfo, app: str | None = None, group: str | None = None
    ) -> types.CallToolResult:
        """Accept every role of an app shared with the person, or a group they were invited to,
        whose apps then reach them, now and later."""
        group = either_group("app", app, group)
        if group is not None:
            return await self._accept_group(person, group)
        assert app is not None
        login, name = await self._waiting(person, app)
        roles = await anyio.to_thread.run_sync(
            self.apps.database.accept_share, person.id, login, name, self.apps.now()
        )
        if not roles:
            raise Refusal(_nothing_waits(f"{login}/{name}"))
        held = listed([role_label(role) for role in roles])
        text = f"You accepted {login}/{name}, as {held}. Call {DESCRIBE} to see how to use it."
        return answer(text, {"app": f"{login}/{name}", "roles": roles})

    async def decline_share(
        self, person: PersonInfo, app: str | None = None, group: str | None = None
    ) -> types.CallToolResult:
        """Decline every role of an app shared with the person, or a group they were invited
        to, as the console's forms do."""
        group = either_group("app", app, group)
        if group is not None:
            database = self.apps.database
            declined = await anyio.to_thread.run_sync(database.decline_group, person.id, group)
            if not declined:
                raise Refusal(_no_invitation(group))
            text = f"You declined the group {group}. It gives the person nothing."
            return answer(text, {"group": group})
        assert app is not None
        login, name = await self._waiting(person, app)
        declined = await anyio.to_thread.run_sync(
            self.apps.database.decline_share, person.id, login, name
        )
        if not declined:
            raise Refusal(_nothing_waits(f"{login}/{name}"))
        text = f"You declined {login}/{name}. It gives the person nothing."
        return answer(text, {"app": f"{login}/{name}"})

    async def leave_group(self, person: PersonInfo, group: str) -> types.CallToolResult:
        """Take the person out of a group, accepted or waiting, as its page's Leave does."""
        named = group_name(group)
        if named is None:
            raise Refusal(f"Give the group's name, as {LIST} names it.")
        group = named
        left = await anyio.to_thread.run_sync(self.apps.database.leave_group, person.id, group)
        if not left:
            raise Refusal(f"You aren't in a group named {group}: check its name.")
        text = (
            f"You left the group {group}. Its apps no longer reach the person through it, their "
            "own apps are no longer shared with it, and their tokens limited to it are revoked."
        )
        return answer(text, {"group": group})

    async def _accept_group(self, person: PersonInfo, group: str) -> types.CallToolResult:
        """Accept a group the person was invited to, and say which apps it gives them."""
        database = self.apps.database
        now = self.apps.now()
        if not await anyio.to_thread.run_sync(database.accept_group, person.id, group, now):
            raise Refusal(_no_invitation(group))
        roles = await anyio.to_thread.run_sync(database.roles, person.id)
        apps = sorted({f"{one.app.login}/{one.app.name}" for one in roles if group in one.groups})
        if apps:
            gives = (
                f"It gives the person {listed(apps)}, and each app shared with it later. Call "
                f"{DESCRIBE} to see how to use one."
            )
        else:
            gives = "No app is shared with it yet: each one shared with it later reaches them."
        return answer(f"You accepted the group {group}. {gives}", {"group": group, "apps": apps})

    async def _waiting(self, person: PersonInfo, app: str) -> tuple[str, str]:
        """The owner and name of an app shared with the person: owner/name as given, or a name
        alone, among the shares waiting for them."""
        if "/" in app:
            return pick_app(app, None)
        waiting = await anyio.to_thread.run_sync(self.apps.database.pending_shares, person.id)
        names = sorted({(share.login, share.name) for share in waiting})
        return pick_app(app, names, _nothing_waits(app.strip()))


def _nothing_waits(app: str) -> str:
    return f"Nothing of {app} waits for you. Call {LIST} to see what does."


def _no_invitation(group: str) -> str:
    return f"No invitation to the group {group} waits for you. Call {LIST} to see what does."
