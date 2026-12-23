"""The apps: whose each is, how it looks, and the manifest of its live version."""

import json
import re
from collections.abc import Callable
from datetime import datetime
from typing import Any

from sqlalchemy import delete, select
from sqlalchemy.exc import IntegrityError
from sqlalchemy.orm import InstrumentedAttribute, Session

from cliquet.manifest import title_problem
from cliquet.tools import MAX_APP_NAME
from cliquet_server.manifest import ACCENT

from .access import drop_access, move_access
from .infos import AppInfo
from .people import LOGIN, person_for_login
from .refusals import AppExists, MoveRefused
from .rows import Records, app_info, app_row, aware, checked_email, hold
from .tables import (
    LIVE,
    App,
    AppError,
    AppLook,
    AppManifest,
    AppRoles,
    AppTitle,
    Group,
    GroupShare,
    Person,
)

# As long as the SDK lets an app be named: its tools' full names must fit an MCP client.
APP_NAME = re.compile(rf"^[a-z][a-z0-9_-]{{0,{MAX_APP_NAME - 1}}}$")


class AppRecords(Records):
    """The apps, by their owner's login and their name."""

    def create_app(
        self,
        login: str,
        name: str,
        now: datetime,
        *,
        email: str | None = None,
        made_for_group: str | None = None,
    ) -> AppInfo:
        """Make an app for `login`, with no description and no publish yet.

        With `email`, a new owner, or one who has not signed in yet, waits for that email.
        With `made_for_group`, a token limited to that group started it, and may build it.
        """
        aware(now)
        if not LOGIN.fullmatch(login):
            raise ValueError(
                f"a login is lower case letters, digits and hyphens: {login!r} is not one"
            )
        if not APP_NAME.fullmatch(name):
            raise ValueError(
                f"an app's name is at most {MAX_APP_NAME} lower case letters, digits, - or _, "
                f"starting with a letter: {name!r} is not one"
            )
        wanted = checked_email(email) if email is not None else None
        with self._sessions.begin() as session:
            owner = person_for_login(session, login, now, wanted)
            # So that two requests that make the same app see each other.
            hold(session, Person, owner.id)
            found = session.scalar(select(App).where(App.owner_id == owner.id, App.name == name))
            if found is not None:
                raise AppExists(f"{login} already has an app called {name}")
            group = None
            if made_for_group is not None:
                group = session.scalar(select(Group.id).where(Group.name == made_for_group))
            session.add(
                App(
                    owner_id=owner.id,
                    name=name,
                    description="",
                    created_at=now,
                    made_for_group_id=group,
                )
            )
        return AppInfo(
            login=login,
            name=name,
            description="",
            created_at=now,
            published_at=None,
            accent=None,
            icon=None,
            title=None,
        )

    def app(self, login: str, name: str) -> AppInfo | None:
        """The app, or None when this owner has no such app."""
        with self._sessions.begin() as session:
            row = app_row(session, login, name)
            return None if row is None else app_info(row, login)

    def apps(self, login: str | None = None, *, published: bool = False) -> list[AppInfo]:
        """Every app, sorted by login then name; only one owner's, or only published ones."""
        query = select(App, Person.login).join(Person).order_by(Person.login, App.name)
        if login is not None:
            query = query.where(Person.login == login)
        if published:
            query = query.where(App.published_at.is_not(None))
        with self._sessions.begin() as session:
            return [app_info(row, owner) for row, owner in session.execute(query)]

    def keep_manifest(self, login: str, name: str, manifest: dict[str, Any]) -> None:
        """Keep the manifest of the app's live version, if there is such an app."""
        whole = json.dumps(manifest)
        for attempt in range(2):
            try:
                with self._sessions.begin() as session:
                    app = app_row(session, login, name)
                    if app is None:
                        return
                    kept = session.get(AppManifest, app.id)
                    if kept is None:
                        session.add(AppManifest(app_id=app.id, manifest=whole))
                    else:
                        kept.manifest = whole
                return
            except IntegrityError:
                # Another start or publish added the row meanwhile: replace it.
                if attempt:
                    raise

    def kept_roles(self, login: str, name: str) -> list[str] | None:
        """The roles of the app's kept manifest, else those kept before manifests were, or None
        for one published before either was kept."""
        manifest = self.kept_manifest(login, name)
        if manifest is not None:
            return list(manifest["roles"])
        return self._kept(AppRoles.roles, login, name)

    def kept_manifest(self, login: str, name: str) -> dict[str, Any] | None:
        """The manifest kept for the app, or None for one published before it was kept."""
        return self._kept(AppManifest.manifest, login, name)

    def _kept(self, column: InstrumentedAttribute[str], login: str, name: str) -> Any:
        """The JSON kept in `column` for the app, or None if there is none."""
        with self._sessions.begin() as session:
            app = app_row(session, login, name)
            if app is None:
                return None
            kept = session.scalar(select(column).filter_by(app_id=app.id))
            return json.loads(kept) if kept is not None else None

    def mark_published(
        self,
        login: str,
        name: str,
        now: datetime,
        description: str = "",
        *,
        accent: str | None = None,
        icon: str | None = None,
        title: str | None = None,
    ) -> None:
        """Keep the first publish time, and what the lists show of the app, as `keep_shown`
        does."""
        aware(now)
        with self._sessions.begin() as session:
            row = app_row(session, login, name)
            if row is None:
                raise ValueError(f"{login} has no app called {name}")
            if row.published_at is None:
                row.published_at = now
            _show(row, description, accent, icon, title)

    def keep_shown(
        self,
        login: str,
        name: str,
        description: str,
        *,
        accent: str | None,
        icon: str | None,
        title: str | None,
    ) -> AppInfo | None:
        """Keep what the lists show of the app: its description, cut to 500 characters, its
        accent, which must be `#rrggbb` or None, its icon's name or None, and its name as people
        read it or None. Give the app as they now show it, or None when there is no such app."""
        with self._sessions.begin() as session:
            row = app_row(session, login, name)
            if row is None:
                return None
            _show(row, description, accent, icon, title)
            return app_info(row, login)

    def delete_app(self, login: str, name: str) -> None:
        """Remove the app, if there is one."""
        with self._sessions.begin() as session:
            row = app_row(session, login, name)
            if row is None:
                return
            # Before its shares and invitations, as a sign-in that claims one holds it, so that
            # the two take turns.
            hold(session, App, row.id)
            drop_access(session, select(App.id).where(App.id == row.id))
            for table in (AppError, AppRoles, AppManifest):
                session.execute(delete(table).where(table.app_id == row.id))
            session.delete(row)

    def move_app(
        self, login: str, name: str, to: str, new_name: str, move_files: Callable[[], None]
    ) -> AppInfo | None:
        """Make the published app `to`'s, under `new_name`, and give it at its new address:
        None when there is no such app of an open account.

        All that hangs on the app follows it, but what `move_access` takes away, and the group
        whose token started it.

        `move_files` moves the app's files, once every row is written and before they are
        kept: when it raises, no row changes. Raises `MoveRefused` when the new owner has no
        account, has the app already or one named `new_name`, or when it isn't published."""
        with self._sessions.begin() as session:
            if not _held_to_move(session, login, name, to):
                return None
            # Read once held: an app that moved, or an account that closed meanwhile, is seen.
            app = app_row(session, login, name)
            both = select(Person).where(Person.login.in_((login, to)), LIVE)
            people = {person.login: person.id for person in session.scalars(both)}
            if app is None or login not in people:
                return None
            if to not in people:
                raise MoveRefused(f"Nobody has the login {to!r} here: make the account first.")
            if to == login:
                raise MoveRefused(f"{login}/{name} is {to}'s already: name another owner.")
            if app.published_at is None:
                raise MoveRefused(
                    f"{login}/{name} isn't published yet: publish it before you move it."
                )
            app.owner_id, app.name, app.made_for_group_id = people[to], new_name, None
            try:
                session.flush()
            except IntegrityError:
                raise MoveRefused(
                    f"{to} already has an app named {new_name!r}: give another name."
                ) from None
            move_access(session, app.id, people[login], people[to])
            move_files()
            return app_info(app, to)


def _held_to_move(session: Session, login: str, name: str, to: str) -> bool:
    """Hold the app, the groups it is shared with, then its owner and `to`, in the order a
    sign-in that claims an invitation holds them. False when there is no such app. Closing an
    account writes its person too, so it comes before all this, or after it."""
    of_owner = select(App.id).join(Person).where(Person.login == login, App.name == name)
    app_id = session.scalar(of_owner)
    if app_id is None:
        return False
    hold(session, App, app_id)
    shared = select(GroupShare.group_id).where(GroupShare.app_id == app_id).distinct()
    for group_id in session.scalars(shared.order_by(GroupShare.group_id)).all():
        hold(session, Group, group_id)
    both = select(Person.id).where(Person.login.in_((login, to))).order_by(Person.id)
    for person_id in session.scalars(both).all():
        hold(session, Person, person_id)
    return True


def _show(
    row: App, description: str, accent: str | None, icon: str | None, title: str | None
) -> None:
    """Keep what the lists show of the app, as `Database.keep_shown` says."""
    if accent is not None and not ACCENT.fullmatch(accent):
        raise ValueError(f"an accent is written #rrggbb: {accent!r} is not one")
    if title is not None and (problem := title_problem(title)) is not None:
        raise ValueError(f"{title!r} can't be an app's title: {problem}")
    row.description = description[:500]
    if title is None:
        row.titled = None
    elif row.titled is None:
        row.titled = AppTitle(app_id=row.id, title=title)
    else:
        row.titled.title = title
    look = row.look
    if look is None:
        look = row.look = AppLook(app_id=row.id)
    look.accent = accent
    look.icon = icon
