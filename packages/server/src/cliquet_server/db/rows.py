"""What each part of the database shares: its sessions, and the small look-ups and checks of
rows."""

import json
from datetime import datetime
from typing import Any

from sqlalchemy import Select, func, select, update
from sqlalchemy.engine import Result
from sqlalchemy.orm import Session, sessionmaker

from cliquet_server.identity import is_email

from .infos import AppInfo, PersonInfo, Right
from .tables import App, Base, Group, GroupMember, Person, Sandbox, Token, Webhook

# PostgreSQL's lock for whoever takes a name: any number, as nothing else here takes such a lock.
NAMES_LOCK = 1


class Records:
    """A part of `Database`: the sessions it reads and writes with, which every part shares."""

    _sessions: sessionmaker[Session]


def hold(
    session: Session,
    table: type[App | Group | Person | Sandbox | Token | Webhook],
    row_id: int,
) -> bool:
    """Write the row `row_id` of `table` first in the session's transaction: it holds back any
    other transaction that does the same, in any process, until this one ends, so that what
    it counts next is all there is. False when the row is gone, deleted since it was read."""
    return changed(session.execute(update(table).where(table.id == row_id).values(id=table.id)))


def hold_names(session: Session) -> None:
    """Hold back any other transaction that takes a login or a group's name, in any process,
    until this one ends, so that a name `name_taken` finds free stays free: no key of the
    database spans the two. It comes before any row is held, so that two transactions never
    wait for each other."""
    if session.get_bind().dialect.name == "postgresql":
        session.execute(select(func.pg_advisory_xact_lock(NAMES_LOCK)))
    else:
        # SQLite lets one transaction write at a time, whatever it writes: here, nothing.
        hold(session, Person, 0)


def changed(result: Result[Any]) -> bool:
    """Whether an update or a delete found a row."""
    return bool(getattr(result, "rowcount", 0))


def exists(session: Session, query: Select[Any]) -> bool:
    """Whether the query finds a row."""
    return session.scalar(query.limit(1)) is not None


def count(session: Session, table: type[Base], *where: Any) -> int:
    """How many rows of `table` match `where`."""
    return session.scalar(select(func.count()).select_from(table).where(*where)) or 0


def aware(value: datetime) -> None:
    """Refuse a time without its offset, which no row may keep."""
    if value.tzinfo is None:
        raise ValueError("a time needs its offset")


def checked_email(value: str) -> str:
    """An email as it is kept, in lower case. Raises `ValueError` for one that isn't one."""
    email = value.strip().lower()
    if not is_email(email):
        raise ValueError(f"{value!r} is not an email address")
    return email


def checked_role(value: str) -> str:
    """A role as it is kept, trimmed. Raises `ValueError` for an empty one."""
    role = value.strip()
    if not role:
        raise ValueError("a membership needs a role")
    return role


def app_row(session: Session, login: str, name: str) -> App | None:
    """The app of this owner and name, or None."""
    return session.scalar(select(App).join(Person).where(Person.login == login, App.name == name))


def found_app(session: Session, login: str, name: str) -> App:
    """The app of this owner and name. Raises `ValueError` when there is none."""
    app = app_row(session, login, name)
    if app is None:
        raise ValueError(f"there is no app {login}/{name}")
    return app


def owned_app(session: Session, owner_login: str, app_name: str) -> App:
    """The app its owner acts on. Raises `ValueError` for one that is only someone else's, and
    when there is none."""
    app = app_row(session, owner_login, app_name)
    if app is not None:
        return app
    if exists(session, select(App.id).where(App.name == app_name)):
        raise ValueError(f"{owner_login} is not the owner of {app_name}")
    raise ValueError(f"there is no app {owner_login}/{app_name}")


def held_app(session: Session, owner_login: str, app_name: str) -> App:
    """The app `owned_app` finds, held as `hold` says and read again, so that one deleted before
    it was held is refused as missing: what is written for it would be the next app's, as SQLite
    gives a deleted row's number to the next one."""
    hold(session, App, owned_app(session, owner_login, app_name).id)
    return owned_app(session, owner_login, app_name)


def membership_of(session: Session, person_id: int, name: str) -> GroupMember | None:
    """The person's place in the group with this name, accepted or waiting, if they have one."""
    return session.scalar(
        select(GroupMember)
        .join(Group, Group.id == GroupMember.group_id)
        .where(GroupMember.person_id == person_id, Group.name == name)
    )


def name_taken(session: Session, name: str) -> bool:
    """Whether a person has or had `name` as their login, as a deleted account's is kept, or
    a group has it as its name: logins and groups' names are one namespace."""
    person = select(Person.id).where(Person.login == name)
    group = select(Group.id).where(Group.name == name)
    return exists(session, person) or exists(session, group)


def app_info(row: App, login: str) -> AppInfo:
    """What is told of an app, whose owner has this login."""
    return AppInfo(
        login=login,
        name=row.name,
        description=row.description,
        created_at=row.created_at,
        published_at=row.published_at,
        accent=row.look.accent if row.look is not None else None,
        icon=row.look.icon if row.look is not None else None,
        title=row.titled.title if row.titled is not None else None,
    )


def person_info(row: Person) -> PersonInfo:
    """What is told of a person."""
    return PersonInfo(
        id=row.id,
        issuer=row.issuer,
        subject=row.subject,
        email=row.email,
        login=row.login,
        created_at=row.created_at,
        rights=frozenset(Right(name) for name in json.loads(row.rights)),
        email_verified=row.email_verified,
        deleted_at=row.deleted_at,
    )
