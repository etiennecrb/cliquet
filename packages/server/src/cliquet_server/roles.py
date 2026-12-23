"""A person's roles in the apps they may open: the role an address names, a role as a person
reads it, and the roles they hold in each app."""

from collections.abc import Iterable
from typing import TYPE_CHECKING, Any

from cliquet.tools import app_role

if TYPE_CHECKING:
    from cliquet_server.db import HeldRole


def role_of(role: str) -> str | None:
    """The role an address names: `-` is an app without roles."""
    return None if role == "-" else role


def role_label(role: str) -> str:
    """A role as a person reads it: `-`, the one role of an app without roles, is member."""
    return "member" if role == "-" else role


def caller_role(manifest: dict[str, Any], role: str) -> str | None:
    """The role a caller gets from the role in an address. Raises `NoSuchRole`."""
    return app_role(manifest, role_of(role))


def held_roles(roles: Iterable[HeldRole]) -> dict[tuple[str, str], list[str]]:
    """The roles a person holds in each app, by its owner and name, from `Database.roles`:
    read from the database, so it wakes no owner's sandbox. An app without roles has none to
    name, for a member as for its owner."""
    held: dict[tuple[str, str], list[str]] = {}
    for one in roles:
        named = held.setdefault((one.app.login, one.app.name), [])
        if one.role != "-":
            named.append(one.role)
    return held


def roles_by_app(roles: Iterable[tuple[str, str, str]]) -> dict[tuple[str, str], list[str]]:
    """Group (owner, app, role) into one entry per app, with its roles in the order given."""
    apps: dict[tuple[str, str], list[str]] = {}
    for login, name, role in roles:
        apps.setdefault((login, name), []).append(role)
    return apps
