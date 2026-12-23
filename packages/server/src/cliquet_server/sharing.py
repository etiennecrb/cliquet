"""Sharing an app: its owner shares it, once published, with an email, as one of the roles
it declares, the same on the console's Sharing tab and on the person's endpoint, where
`people` lists who holds it, and `revoke` takes it back.

`Database.share` checks the owner and the email, and leaves the role to its caller: only the
app knows its roles, as `Apps.declared_roles` reads them.

Until a share is accepted, its owner knows only the email they typed: what sharing says, and
how a share waiting for its person is found again, never tell whether that email has an
account.
"""

from dataclasses import dataclass

import anyio

from cliquet_server.apps import Apps
from cliquet_server.arguments import Refusal, chosen_role
from cliquet_server.db import AppInfo, Database, HeldRole, Shared
from cliquet_server.endpoints import cant_start
from cliquet_server.executor import SandboxError
from cliquet_server.roles import role_label, roles_called
from cliquet_server.sign_in import verify_first

# What a share waits for, whether or not its email has an account, a share already waits for
# it, or its person holds the role already.
WAITS = (
    "They get it once they sign in with this email and accept it, unless they hold it already. "
    "Cliquet sends no email: tell them."
)
SHARED = "Shared with {email} as {role}. " + WAITS
OWNERS = "{email} is the owner's email: the owner holds every role."


@dataclass(frozen=True)
class Held:
    """One role of an app someone holds, or that waits for them: a member, by login, or a
    share not yet accepted, by its email, whether it waits for a person or for the email's
    first sign-in. `person_id` is the member's, or the person's a share waits for. `email` is a
    member's alone: a share that waits tells nothing of the person it waits for."""

    who: str
    role: str
    accepted: bool
    person_id: int | None = None
    email: str | None = None


async def share(apps: Apps, info: AppInfo, email: str, role: str | None) -> tuple[Shared, str]:
    """Share the owner's published app with an email as `role`, `-` for an app without roles,
    and say what happened: in the same words whatever the email. With no role, the app's one
    role. Raises `ValueError` or `Refusal` with the sentence that says why not, such as an
    owner whose email isn't verified."""
    login, name = info.login, info.name
    role = await _shared_role(apps, info, role)
    done = await anyio.to_thread.run_sync(apps.database.share, login, name, email, role, apps.now())
    if done == "owner":
        return "owner", OWNERS.format(email=email)
    return "shared", SHARED.format(email=email, role=role_label(role))


async def share_with_group(apps: Apps, info: AppInfo, group: str, role: str | None) -> str:
    """Share the owner's published app with a group they accepted, as `role`, `-` for an app
    without roles, or with none, the app's one role, and say what happened: each member who
    accepted the group holds it, now and later. Raises `ValueError` with the sentence that
    says why not, as `share` does, and `GroupRefused` for a group the owner isn't in."""
    role = await _shared_role(apps, info, role)
    share = apps.database.share_with_group
    await anyio.to_thread.run_sync(share, info.login, info.name, group, role, apps.now())
    return (
        f"Shared with the group {group} as {role_label(role)}: each member who accepted the "
        "group holds it, and each who joins later."
    )


async def _shared_role(apps: Apps, info: AppInfo, role: str | None) -> str:
    """The role of the owner's app to share, as `chosen_role` reads it, once the app may be
    shared at all. Raises `ValueError` or `Refusal` with the sentence that says why not."""
    login, name = info.login, info.name
    owner = await anyio.to_thread.run_sync(apps.database.person_by_login, login)
    # An account nobody can trace puts no app in front of anyone.
    if owner is not None and not owner.email_verified:
        raise ValueError(verify_first(apps.settings, "share an app"))
    if info.published_at is None:
        raise ValueError(f"{login}/{name} isn't published yet: publish it before you share it.")
    try:
        # The owner holds every role the app declares.
        declared = await apps.declared_roles(login, name)
    except SandboxError as error:
        # Its roles aren't kept yet, and it can't start to read them.
        raise Refusal(cant_start(error, login, login, name, apps.settings)) from None
    return chosen_role(f"{login}/{name}", role, declared)


def people(database: Database, login: str, name: str) -> list[Held]:
    """Who holds the owner's app, its members by login, then the shares not yet accepted, as
    `waiting` lists them."""
    held = [
        Held(one.person.login, one.role, True, one.person.id, one.person.email)
        for one in database.members(login, name)
    ]
    return held + waiting(database, login, name)


def waiting(database: Database, login: str, name: str) -> list[Held]:
    """The shares of the owner's app not yet accepted, by email and sorted, whether they wait
    for a person or for the email's first sign-in: until then, its owner knows only the email."""
    shares = [
        Held(one.email, one.role, False, one.person.id)
        for one in database.waiting_shares(login, name)
    ]
    shares += [
        Held(one.email, one.role, False) for one in database.pending_invitations(login, name)
    ]
    return sorted(shares, key=lambda one: (one.who, one.role))


def group_shares(database: Database, login: str, name: str) -> list[tuple[str, str]]:
    """The groups the owner's app is shared with, each with its role, sorted. Only a member who
    accepted a group shares with it, so the owner's own groups hold every share."""
    owner = database.person_by_login(login)
    if owner is None:
        return []
    shares = []
    for group in database.groups(owner.id):
        found = database.group(group.name) if group.accepted else None
        shares += [
            (group.name, one.role)
            for one in (() if found is None else found.shares)
            if (one.login, one.name) == (login, name)
        ]
    return sorted(shares)


def revoke(database: Database, info: AppInfo, who: str, role: str | None) -> list[str]:
    """Take back the owner's app from `who`, as `role` alone, as people name it, or as every
    role: from a member, named by login, with the shares still waiting for them when it is
    every role, or from a share not yet accepted, named by its email, as `people` lists them.
    Give the roles taken back: none when nothing was there."""
    login, name = info.login, info.name
    # Logins and emails are kept in lower case.
    given = who.strip().lower()
    named = None if role is None else roles_called(role)
    gone = [
        one
        for one in people(database, login, name)
        if one.who == given and (named is None or one.role in named)
    ]
    for one in gone:
        if one.accepted and one.person_id is not None:
            # With no role, nothing is left that they could accept to come back.
            kept_as = None if named is None else one.role
            database.remove_member(login, name, one.person_id, kept_as)
        elif one.person_id is not None:
            database.remove_share(login, name, one.person_id, one.role)
            # Accepted since it was listed, it made them a member.
            database.remove_member(login, name, one.person_id, one.role)
        else:
            database.remove_invitation(login, name, one.who, one.role)
    return sorted({one.role for one in gone})


def through_groups(database: Database, info: AppInfo, who: str, role: str | None) -> list[HeldRole]:
    """What groups give the person with the login `who` in the owner's app, as `role` alone, as
    people name it, or as any: once `revoke` took back a share of their own, they still hold
    it. Nothing for the owner, nor for an email, which is never looked up: that would say
    whether it has an account."""
    given = who.strip().lower()
    person = None if "@" in given else database.person_by_login(given)
    if person is None:
        return []
    named = None if role is None else roles_called(role)
    held = database.roles(person.id, (info.login, info.name))
    return [one for one in held if one.groups and (named is None or one.role in named)]
