"""Who reaches which app: the one rule that grants access, which every check and every list
reads, and what goes when an app does."""

from sqlalchemy import Select, String, cast, delete, null, or_, select, union_all, update
from sqlalchemy.orm import Session
from sqlalchemy.sql import Subquery

from .infos import AppInfo, HeldRole
from .rows import Records, app_info, app_row, exists
from .tables import (
    App,
    Group,
    GroupMember,
    GroupShare,
    Invitation,
    Membership,
    Person,
    Share,
    Token,
    TokenApp,
    Webhook,
)


class AccessRecords(Records):
    """Who reaches which app, and as which roles."""

    def roles(
        self,
        person_id: int,
        app: tuple[str, str] | None = None,
        *,
        only_group: str | None = None,
    ) -> list[HeldRole]:
        """The roles the person holds in the apps they don't own, by app then role, or in the
        one app named by its owner and name: the one rule that says who reaches what, which
        every check and every list reads. A role comes from their own membership, or from a
        group they accepted that the app is shared with.

        With `only_group`, only the roles that group gives them, in their own apps too: what a
        token limited to the group holds, which never acts as an owner."""
        with self._sessions.begin() as session:
            return _roles(session, person_id, app, only_group)

    def may_use(
        self,
        login: str,
        app_login: str,
        app_name: str,
        role: str,
        *,
        only_group: str | None = None,
    ) -> bool:
        """True when the person owns the app or holds this exact role, or with `only_group`,
        when that group gives it to them."""
        return self._may(login, app_login, app_name, role, only_group)

    def may_open(
        self, login: str, app_login: str, app_name: str, *, only_group: str | None = None
    ) -> bool:
        """True when the person owns the app or holds any role in it, or with `only_group`,
        when that group gives them one."""
        return self._may(login, app_login, app_name, None, only_group)

    def _may(
        self,
        login: str,
        app_login: str,
        app_name: str,
        role: str | None,
        only_group: str | None,
    ) -> bool:
        """True when the person owns the app, unless `only_group` is given, or holds `role` in
        it, or with None any role, as `roles` reads them."""
        with self._sessions.begin() as session:
            app = app_row(session, app_login, app_name)
            if app is None:
                return False
            if login == app_login and only_group is None:
                return True
            person_id = session.scalar(select(Person.id).where(Person.login == login))
            return person_id is not None and holds(session, person_id, app.id, role, only_group)

    def visible_apps(self, login: str, *, only_group: str | None = None) -> list[AppInfo]:
        """Apps the person owns or holds a role in, sorted by owner and name, or with
        `only_group`, those the group gives them a role in."""
        with self._sessions.begin() as session:
            person_id = session.scalar(select(Person.id).where(Person.login == login))
            if person_id is None:
                return []
            reached = App.id.in_(select(_held(person_id, only_group).c.app_id))
            if only_group is None:
                reached = or_(App.owner_id == person_id, reached)
            rows = session.execute(
                select(App, Person.login)
                .join(Person)
                .where(reached)
                .order_by(Person.login, App.name)
            )
            return [app_info(row, owner) for row, owner in rows]

    def built_for_group(self, login: str, group: str) -> list[AppInfo]:
        """The person's own apps a token of theirs limited to the group may build, sorted by
        name: those it started for the group, drafts too. An app of theirs the group has but
        that was made elsewhere, it only uses."""
        with self._sessions.begin() as session:
            named = select(Group.id).where(Group.name == group).scalar_subquery()
            rows = session.scalars(
                select(App)
                .join(Person, App.owner_id == Person.id)
                .where(Person.login == login, App.made_for_group_id == named)
                .order_by(App.name)
            )
            return [app_info(row, login) for row in rows]


# Who reaches an app, and whom it calls. A token limited to the app loses that limit, so that
# it never reaches an app made later with the same name: limited still, it keeps its other
# apps, or none.
_ACCESS = (Membership, Share, Invitation, GroupShare, TokenApp, Webhook)


def drop_access(session: Session, apps: Select[int]) -> None:
    """Take away every access to the apps `apps` picks by id, and their webhooks: when one is
    deleted, and at once when their owner's account is closed, so that nobody's runner is
    called about apps on their way out."""
    for table in _ACCESS:
        session.execute(delete(table).where(table.app_id.in_(apps)))


def move_access(session: Session, app_id: int, old_id: int, new_id: int) -> None:
    """Take away what follows no app from its owner `old_id` to `new_id`: its webhooks, either
    one's own roles and shares in it, the old one's tokens' limits to it, and its shares with the
    groups the new one isn't a member of, as only members share with a group. The other groups'
    are the new owner's from now on."""
    session.execute(delete(Webhook).where(Webhook.app_id == app_id))
    for table in (Membership, Share):
        own = table.person_id.in_((old_id, new_id))
        session.execute(delete(table).where(table.app_id == app_id, own))
    tokens = select(Token.id).where(Token.person_id == old_id)
    limits = delete(TokenApp).where(TokenApp.app_id == app_id, TokenApp.token_id.in_(tokens))
    session.execute(limits)
    groups = select(GroupMember.group_id).where(
        GroupMember.person_id == new_id, GroupMember.accepted_at.is_not(None)
    )
    shared = GroupShare.app_id == app_id
    session.execute(delete(GroupShare).where(shared, GroupShare.group_id.not_in(groups)))
    session.execute(update(GroupShare).where(shared).values(shared_by_id=new_id))


def _held(person_id: int, only_group: str | None = None) -> Subquery:
    """The `app_id`, `role` and `group_name` of each role the person holds: the one rule that
    grants access, which `_roles`, `holds` and `Database.visible_apps` read. A role is theirs by
    their own membership, with no group, or by each group they accepted that the app is shared
    with under it, or with `only_group`, by that group alone."""
    through = (
        select(GroupShare.app_id, GroupShare.role, Group.name.label("group_name"))
        .join(Group, Group.id == GroupShare.group_id)
        .join(GroupMember, GroupMember.group_id == GroupShare.group_id)
        .where(GroupMember.person_id == person_id, GroupMember.accepted_at.is_not(None))
    )
    if only_group is not None:
        return through.where(Group.name == only_group).subquery()
    direct = select(
        Membership.app_id, Membership.role, cast(null(), String(39)).label("group_name")
    ).where(Membership.person_id == person_id)
    return union_all(direct, through).subquery()


def _roles(
    session: Session, person_id: int, app: tuple[str, str] | None, only_group: str | None
) -> list[HeldRole]:
    """The roles the person holds, as `Database.roles` says, each once with where it comes
    from."""
    held = _held(person_id, only_group)
    query = (
        select(App, Person.login, held.c.role, held.c.group_name)
        .join(held, held.c.app_id == App.id)
        .join(Person, App.owner_id == Person.id)
    )
    if only_group is None:
        # The owner holds every role: a group shares nothing more with them.
        query = query.where(App.owner_id != person_id)
    if app is not None:
        query = query.where(Person.login == app[0], App.name == app[1])
    apps: dict[int, AppInfo] = {}
    # Each role's sources: None for the person's own membership, else a group's name.
    sources: dict[tuple[int, str], set[str | None]] = {}
    for row, login, role, group in session.execute(query):
        apps.setdefault(row.id, app_info(row, login))
        sources.setdefault((row.id, role), set()).add(group)
    roles = [
        HeldRole(
            app=apps[app_id],
            role=role,
            own=None in given,
            groups=tuple(sorted(filter(None, given))),
        )
        for (app_id, role), given in sources.items()
    ]
    # In Python, the same whatever the database's collation.
    return sorted(roles, key=lambda one: (one.app.login, one.app.name, one.role))


def holds(
    session: Session, person_id: int, app_id: int, role: str | None, only_group: str | None = None
) -> bool:
    """Whether the person holds `role` in the app, or with None any role, as `_held` reads
    them."""
    held = _held(person_id, only_group)
    query = select(held.c.app_id).where(held.c.app_id == app_id)
    if role is not None:
        query = query.where(held.c.role == role)
    return exists(session, query)
